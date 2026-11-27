(() => {
  const TMDB_IMAGE_BASE = "https://image.tmdb.org/t/p/w342";
  const TMDB_BACKDROP_BASE = "https://image.tmdb.org/t/p/w780";

  const state = {
    activeTab: "discover",
    discoverMode: "feed",
    currentFeed: "trending-all",
    currentQuery: "",
    currentSearchType: "multi",
    currentPage: 1,
    hasMore: false,
    loadingDiscover: false,
    discoverSeq: 0,
    modalSeq: 0,
    discoverItems: [],
    seenKeys: new Set(),
    jellyfinUrl: "",
    readyItems: [],
    readyFilter: "all",
    readyExpanded: false,
    rootFolders: { movie: [], tv: [] },
    deleteModalItem: null,
    authEnabled: false,
    authenticated: false,
    dashboardStarted: false,
    healthTimer: null,
    modalItem: null,
    selectedSeasons: new Set(),
    selectedEpisodes: new Map(), // key "s:e" -> { season_number, episode_number }
  };

  async function api(path, options = {}) {
    const opts = {
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
      ...options,
    };
    const res = await fetch(path, opts);
    const text = await res.text();
    let data = null;
    try {
      data = text ? JSON.parse(text) : null;
    } catch {
      data = text;
    }
    if (!res.ok) {
      if (res.status === 401 && state.authEnabled && !path.startsWith("/api/v1/auth/")) {
        state.authenticated = false;
        showAuthScreen("Session expired. Please sign in again.");
      }
      const msg = (data && data.detail) || (data && data.message) || `HTTP ${res.status}`;
      throw new Error(msg);
    }
    return data;
  }

  function showAuthScreen(message = "") {
    const screen = document.getElementById("auth-screen");
    const errEl = document.getElementById("auth-error");
    const logoutBtn = document.getElementById("btn-logout");
    if (logoutBtn) logoutBtn.classList.add("hidden");
    if (errEl) {
      if (message) {
        errEl.textContent = message;
        errEl.classList.remove("hidden");
      } else {
        errEl.textContent = "";
        errEl.classList.add("hidden");
      }
    }
    if (screen) {
      screen.classList.remove("hidden");
      const userEl = document.getElementById("auth-username");
      if (userEl) userEl.focus();
    }
  }

  function hideAuthScreen() {
    const screen = document.getElementById("auth-screen");
    const errEl = document.getElementById("auth-error");
    const logoutBtn = document.getElementById("btn-logout");
    if (screen) screen.classList.add("hidden");
    if (errEl) {
      errEl.textContent = "";
      errEl.classList.add("hidden");
    }
    if (logoutBtn) {
      logoutBtn.classList.toggle("hidden", !state.authEnabled);
    }
  }

  function toast(message, kind = "info") {
    const container = document.getElementById("toast-container");
    const el = document.createElement("div");
    el.className = `toast ${kind}`;
    el.textContent = message;
    container.appendChild(el);
    setTimeout(() => el.remove(), 4200);
  }

  function makeBadge(label, statusClass) {
    const span = document.createElement("span");
    span.className = `badge badge-${statusClass}`;
    span.textContent = label;
    return span;
  }

  function buildJellyfinWatchUrl(jellyfinItemId) {
    const base = (state.jellyfinUrl || "").trim().replace(/\/+$/, "");
    if (!/^https?:\/\//i.test(base)) return "";
    if (jellyfinItemId) {
      return `${base}/web/index.html#!/details?id=${encodeURIComponent(jellyfinItemId)}`;
    }
    return `${base}/web/index.html`;
  }

  function resolvePosterUrl(item) {
    if (item && item.poster_path) {
      return item.poster_path.startsWith("http")
        ? item.poster_path
        : `${TMDB_IMAGE_BASE}${item.poster_path}`;
    }
    if (item && item.jellyfin_item_id) {
      return `/api/v1/jellyfin/image/${encodeURIComponent(item.jellyfin_item_id)}`;
    }
    return "";
  }

  function mountPosterImage(posterEl, item) {
    const posterUrl = resolvePosterUrl(item);
    const makeFallback = () => {
      const fb = document.createElement("div");
      fb.className = "poster-fallback";
      fb.textContent = item.title || "";
      return fb;
    };

    if (!posterUrl) {
      posterEl.appendChild(makeFallback());
      return;
    }

    const img = document.createElement("img");
    img.src = posterUrl;
    img.alt = item.title || "";
    img.loading = "lazy";
    img.addEventListener("error", () => {
      if (img.parentNode === posterEl) {
        img.replaceWith(makeFallback());
      }
    });
    posterEl.appendChild(img);
  }

  function buildReadyActionControl(item) {
    const watchUrl = buildJellyfinWatchUrl(item.jellyfin_item_id);
    if (watchUrl) {
      const link = document.createElement("a");
      link.className = "btn btn-success btn-sm";
      link.style.width = "100%";
      link.href = watchUrl;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      link.textContent = "Watch in Jellyfin ↗";
      link.addEventListener("click", (e) => e.stopPropagation());
      return link;
    }

    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "btn btn-success btn-sm";
    btn.style.width = "100%";
    btn.textContent = "Ready";
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      openRequestModal({ ...item, availability: item.availability || item.status || "available" });
    });
    return btn;
  }

  function switchTab(tabName) {
    state.activeTab = tabName;
    document.querySelectorAll(".nav-tab").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.tab === tabName);
    });
    document.querySelectorAll(".tab-panel").forEach((panel) => {
      panel.classList.toggle("active", panel.id === `tab-${tabName}`);
    });
    if (tabName === "discover") {
      loadReadyMedia();
    } else if (tabName === "requests") {
      loadRequests();
    } else if (tabName === "library") {
      loadLibrary();
    } else if (tabName === "downloads") {
      loadDownloadsAndImports();
    } else if (tabName === "settings") {
      loadSettings();
    }
  }

  // ------------------------------------------------------------------
  // Health Check
  // ------------------------------------------------------------------

  async function refreshHealth() {
    const dot = document.getElementById("health-dot");
    const label = document.getElementById("health-label");
    try {
      const data = await api("/health");
      dot.className = `health-dot ${data.status === "ok" ? "ok" : "degraded"}`;
      label.textContent = `${data.database_backend.toUpperCase()} · ${data.status.toUpperCase()}`;
      const nextJfUrl = (data.integrations && data.integrations.jellyfin_url) || "";
      if (nextJfUrl !== state.jellyfinUrl) {
        state.jellyfinUrl = nextJfUrl;
        renderReadySection();
        if (state.discoverItems.length) {
          renderDiscoverGrid(state.discoverItems);
        }
      }
    } catch {
      dot.className = "health-dot degraded";
      label.textContent = "Offline";
    }
  }

  // ------------------------------------------------------------------
  // Discover & Requests
  // ------------------------------------------------------------------

  function getFeedUrl(feed, page) {
    if (feed === "popular-movie") return `/api/v1/discover/popular?media_type=movie&page=${page}`;
    if (feed === "popular-tv") return `/api/v1/discover/popular?media_type=tv&page=${page}`;
    if (feed === "top-rated-movie") return `/api/v1/discover/top-rated?media_type=movie&page=${page}`;
    if (feed === "top-rated-tv") return `/api/v1/discover/top-rated?media_type=tv&page=${page}`;
    if (feed === "upcoming-movie") return `/api/v1/discover/upcoming?page=${page}`;
    return `/api/v1/discover/trending?media_type=all&page=${page}`;
  }

  function updateDiscoverPager() {
    const pager = document.getElementById("discover-pager");
    const btn = document.getElementById("btn-load-more");
    const info = document.getElementById("discover-page-info");
    if (!state.hasMore || !state.discoverItems.length) {
      pager.classList.add("hidden");
      return;
    }
    pager.classList.remove("hidden");
    btn.disabled = state.loadingDiscover;
    btn.textContent = state.loadingDiscover ? "Loading..." : "Load More";
    info.textContent = `Loaded ${state.discoverItems.length} title(s) · Page ${state.currentPage}`;
  }

  async function fetchDiscoverPage({ mode, feed, query, mediaType, append = false }) {
    if (append && state.loadingDiscover) return;

    const seq = ++state.discoverSeq;
    const nextPage = append ? state.currentPage + 1 : 1;
    state.loadingDiscover = true;
    state.discoverMode = mode;

    const meta = document.getElementById("discover-meta");
    if (!append) {
      state.currentPage = 1;
      state.hasMore = false;
      state.discoverItems = [];
      state.seenKeys.clear();
      meta.textContent = mode === "search" ? `Searching "${query}"...` : "Loading...";
      updateDiscoverPager();
    } else {
      updateDiscoverPager();
    }

    try {
      const url =
        mode === "search"
          ? `/api/v1/discover/search?q=${encodeURIComponent(query)}&media_type=${encodeURIComponent(mediaType)}&page=${nextPage}`
          : getFeedUrl(feed, nextPage);

      const rawItems = await api(url);
      if (seq !== state.discoverSeq) return;

      const newItems = [];
      rawItems.forEach((item) => {
        const key = `${item.media_type}:${item.tmdb_id}`;
        if (!state.seenKeys.has(key)) {
          state.seenKeys.add(key);
          state.discoverItems.push(item);
          newItems.push(item);
        }
      });

      if (append && (rawItems.length > 0 || newItems.length > 0)) {
        state.currentPage = nextPage;
        const grid = document.getElementById("discover-grid");
        newItems.forEach((item) => grid.appendChild(buildDiscoverCard(item)));
      } else if (!append) {
        state.currentPage = 1;
        renderDiscoverGrid(state.discoverItems);
      }

      state.hasMore = rawItems.length > 0 && newItems.length > 0 && state.currentPage < 50;
      meta.textContent =
        mode === "search"
          ? `${state.discoverItems.length} result(s) for "${query}" · Page ${state.currentPage}`
          : `${state.discoverItems.length} title(s) · Page ${state.currentPage}`;
    } catch (err) {
      if (seq !== state.discoverSeq) return;
      if (!append) {
        state.hasMore = false;
        renderDiscoverError(err.message);
        meta.textContent = "";
      } else {
        toast(`Could not load page ${nextPage}: ${err.message}`, "error");
      }
    } finally {
      if (seq === state.discoverSeq) {
        state.loadingDiscover = false;
        updateDiscoverPager();
      }
    }
  }

  async function loadDiscoverFeed(feed, options = {}) {
    state.currentFeed = feed;
    return fetchDiscoverPage({ mode: "feed", feed, append: Boolean(options.append) });
  }

  async function searchDiscover(query, mediaType, options = {}) {
    state.currentQuery = query;
    state.currentSearchType = mediaType;
    return fetchDiscoverPage({
      mode: "search",
      query,
      mediaType,
      append: Boolean(options.append),
    });
  }

  function loadNextDiscoverPage() {
    if (!state.hasMore || state.loadingDiscover || state.activeTab !== "discover") {
      return;
    }
    if (state.discoverMode === "search" && state.currentQuery) {
      searchDiscover(state.currentQuery, state.currentSearchType, { append: true });
    } else {
      loadDiscoverFeed(state.currentFeed, { append: true });
    }
  }

  function renderDiscoverError(msg) {
    const grid = document.getElementById("discover-grid");
    grid.innerHTML = "";
    const box = document.createElement("div");
    box.className = "card";
    box.textContent = `Discovery unavailable: ${msg}`;
    grid.appendChild(box);
    updateDiscoverPager();
  }

  async function loadReadyMedia() {
    try {
      const items = await api("/api/v1/library?status=available");
      state.readyItems = (items || []).slice().sort((a, b) => {
        const typeOrder = (t) => (t === "movie" ? 0 : 1);
        return typeOrder(a.media_type) - typeOrder(b.media_type);
      });
      renderReadySection();
    } catch {
      // Keep UI usable even if ready shelf fetch temporarily fails
    }
  }

  function renderReadySection() {
    const section = document.getElementById("ready-section");
    const grid = document.getElementById("ready-grid");
    const countEl = document.getElementById("ready-count");
    const openJfBtn = document.getElementById("btn-open-jellyfin");
    const toggleBtn = document.getElementById("btn-ready-toggle");
    if (!section || !grid) return;

    if (!state.readyItems.length) {
      section.classList.add("hidden");
      grid.innerHTML = "";
      return;
    }

    section.classList.remove("hidden");
    if (countEl) {
      countEl.textContent = `${state.readyItems.length} ready`;
    }

    if (openJfBtn) {
      const homeUrl = buildJellyfinWatchUrl(null);
      if (homeUrl) {
        openJfBtn.href = homeUrl;
        openJfBtn.classList.remove("hidden");
      } else {
        openJfBtn.removeAttribute("href");
        openJfBtn.classList.add("hidden");
      }
    }

    const filtered = state.readyItems.filter(
      (item) => state.readyFilter === "all" || item.media_type === state.readyFilter
    );

    grid.innerHTML = "";
    if (!filtered.length) {
      grid.classList.remove("expanded");
      if (toggleBtn) toggleBtn.classList.add("hidden");
      const empty = document.createElement("div");
      empty.className = "muted small";
      empty.textContent =
        state.readyFilter === "movie"
          ? "No available movies synced yet."
          : "No available TV shows synced yet.";
      grid.appendChild(empty);
      return;
    }

    if (toggleBtn) {
      if (filtered.length > 6) {
        toggleBtn.classList.remove("hidden");
        grid.classList.toggle("expanded", state.readyExpanded);
        toggleBtn.textContent = state.readyExpanded
          ? "Collapse"
          : `Show All (${filtered.length})`;
      } else {
        toggleBtn.classList.add("hidden");
        grid.classList.remove("expanded");
      }
    }

    filtered.forEach((rawItem) => {
      const item = { ...rawItem, availability: "available" };
      const card = document.createElement("article");
      card.className = "media-card ready-card";
      card.tabIndex = 0;
      card.setAttribute("role", "button");
      card.setAttribute("aria-label", `Inspect ${item.title}`);
      card.addEventListener("click", () => openRequestModal(item));
      card.addEventListener("keydown", (e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          openRequestModal(item);
        }
      });

      const poster = document.createElement("div");
      poster.className = "poster-box";
      mountPosterImage(poster, item);

      const badges = document.createElement("div");
      badges.className = "card-badges";
      badges.appendChild(makeBadge(item.media_type, "type"));
      badges.appendChild(makeBadge("Ready", "available"));
      poster.appendChild(badges);

      const body = document.createElement("div");
      body.className = "media-card-body";

      const title = document.createElement("h4");
      title.className = "media-card-title";
      title.textContent = item.title;

      const meta = document.createElement("div");
      meta.className = "media-card-meta";
      const yr = document.createElement("span");
      yr.textContent = item.year ? String(item.year) : "—";
      const readyText = document.createElement("span");
      readyText.textContent = "Ready";
      meta.append(yr, readyText);

      const actions = document.createElement("div");
      actions.className = "media-card-actions";
      actions.appendChild(buildReadyActionControl(item));

      body.append(title, meta, actions);
      card.append(poster, body);
      grid.appendChild(card);
    });
  }

  function buildDiscoverCard(item) {
    const card = document.createElement("article");
    card.className = "media-card";
    card.tabIndex = 0;
    card.setAttribute("role", "button");
    card.setAttribute("aria-label", `Inspect ${item.title}`);
    card.addEventListener("click", () => openRequestModal(item));
    card.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        openRequestModal(item);
      }
    });

    const poster = document.createElement("div");
    poster.className = "poster-box";
    mountPosterImage(poster, item);

    const badges = document.createElement("div");
    badges.className = "card-badges";
    badges.appendChild(makeBadge(item.media_type, "type"));
    badges.appendChild(
      makeBadge(item.availability === "available" ? "Ready" : item.availability, item.availability)
    );
    poster.appendChild(badges);

    const body = document.createElement("div");
    body.className = "media-card-body";

    const title = document.createElement("h4");
    title.className = "media-card-title";
    title.textContent = item.title;

    const meta = document.createElement("div");
    meta.className = "media-card-meta";
    const yr = document.createElement("span");
    yr.textContent = item.year ? String(item.year) : "—";
    const rating = document.createElement("span");
    rating.textContent = item.vote_average ? `★ ${item.vote_average.toFixed(1)}` : "";
    meta.append(yr, rating);

    const actions = document.createElement("div");
    actions.className = "media-card-actions";

    if (item.availability === "missing") {
      const btn = document.createElement("button");
      btn.style.width = "100%";
      btn.className = "btn btn-primary btn-sm";
      btn.textContent = "Request";
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        quickRequestMedia(item, btn);
      });
      actions.appendChild(btn);
    } else if (item.availability === "available") {
      actions.appendChild(buildReadyActionControl(item));
    } else {
      const labels = {
        downloading: "Downloading",
        requested: "Requested",
      };
      const btn = document.createElement("button");
      btn.style.width = "100%";
      btn.className = "btn btn-secondary btn-sm";
      btn.textContent = labels[item.availability] || item.availability;
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        openRequestModal(item);
      });
      actions.appendChild(btn);
    }

    body.append(title, meta, actions);
    card.append(poster, body);
    return card;
  }

  async function quickRequestMedia(item, btn) {
    const originalText = btn.textContent;
    btn.disabled = true;
    btn.textContent = "Requesting...";
    try {
      const req = await api("/api/v1/requests", {
        method: "POST",
        body: JSON.stringify({
          media_type: item.media_type,
          tmdb_id: item.tmdb_id,
          title: item.title,
          year: item.year,
          overview: item.overview,
          poster_path: item.poster_path,
          backdrop_path: item.backdrop_path,
          requested_by: "admin",
        }),
      });
      toast(`Request #${req.id} queued (${req.status})`, "success");
      const nextAvailability =
        req.media_status ||
        (req.status === "completed"
          ? "available"
          : req.status === "downloading"
            ? "downloading"
            : "requested");
      item.availability = nextAvailability;
      state.discoverItems = state.discoverItems.map((entry) =>
        entry.media_type === item.media_type && entry.tmdb_id === item.tmdb_id
          ? { ...entry, availability: nextAvailability }
          : entry
      );
      renderDiscoverGrid(state.discoverItems);
      await loadRequests();
    } catch (err) {
      btn.disabled = false;
      btn.textContent = originalText;
      toast(err.message, "error");
    }
  }

  function renderDiscoverGrid(items) {
    const grid = document.getElementById("discover-grid");
    grid.innerHTML = "";
    if (!items.length) {
      const empty = document.createElement("div");
      empty.className = "card muted";
      empty.textContent = "No matching media found.";
      grid.appendChild(empty);
      return;
    }

    items.forEach((item) => {
      grid.appendChild(buildDiscoverCard(item));
    });
  }

  function renderModalPoster(posterEl, item) {
    posterEl.innerHTML = "";
    mountPosterImage(posterEl, item);
  }

  function renderModalBackdrop(backdropPath, title) {
    const hero = document.getElementById("modal-backdrop-hero");
    const img = document.getElementById("modal-backdrop-img");
    if (backdropPath) {
      img.src = backdropPath.startsWith("http")
        ? backdropPath
        : `${TMDB_BACKDROP_BASE}${backdropPath}`;
      img.alt = title;
      hero.classList.remove("hidden");
    } else {
      img.removeAttribute("src");
      hero.classList.add("hidden");
    }
  }

  function renderModalLinks(mediaType, tmdbId, imdbId, jellyfinItemId, availability) {
    const linksEl = document.getElementById("modal-links");
    linksEl.innerHTML = "";

    const tmdbLink = document.createElement("a");
    tmdbLink.className = "modal-ext-link";
    tmdbLink.href = `https://www.themoviedb.org/${mediaType}/${tmdbId}`;
    tmdbLink.target = "_blank";
    tmdbLink.rel = "noopener noreferrer";
    tmdbLink.textContent = "TMDB ↗";
    linksEl.appendChild(tmdbLink);

    if (imdbId) {
      const imdbLink = document.createElement("a");
      imdbLink.className = "modal-ext-link";
      imdbLink.href = `https://www.imdb.com/title/${encodeURIComponent(imdbId)}/`;
      imdbLink.target = "_blank";
      imdbLink.rel = "noopener noreferrer";
      imdbLink.textContent = "IMDb ↗";
      linksEl.appendChild(imdbLink);
    }

    if (availability === "available") {
      const watchUrl = buildJellyfinWatchUrl(jellyfinItemId);
      if (watchUrl) {
        const jfLink = document.createElement("a");
        jfLink.className = "modal-ext-link";
        jfLink.href = watchUrl;
        jfLink.target = "_blank";
        jfLink.rel = "noopener noreferrer";
        jfLink.textContent = "Watch in Jellyfin ↗";
        linksEl.appendChild(jfLink);
      }
    }
  }

  function updateModalSubmitState(mediaType, availability) {
    const submitBtn = document.getElementById("modal-submit");
    if (!submitBtn) return;
    const isReadyMovie = mediaType === "movie" && availability === "available";
    submitBtn.disabled = isReadyMovie;
    submitBtn.textContent = isReadyMovie ? "Already Ready" : "Submit Request";
  }

  function renderModalTVSeasons(item, seasonsRaw) {
    const tvSection = document.getElementById("modal-tv-seasons");
    const seasonsList = document.getElementById("modal-seasons-list");
    seasonsList.innerHTML = "";
    if (item.media_type !== "tv") {
      tvSection.classList.add("hidden");
      return;
    }

    tvSection.classList.remove("hidden");
    const seasons = (seasonsRaw || []).filter((s) => s.season_number >= 0);
    if (!seasons.length) {
      const empty = document.createElement("p");
      empty.className = "muted small";
      empty.textContent = "No season details available.";
      seasonsList.appendChild(empty);
      return;
    }

    seasons.forEach((s) => {
      const box = document.createElement("div");
      box.className = "season-box";

      const header = document.createElement("div");
      header.className = "season-header";

      const label = document.createElement("label");
      label.style.display = "flex";
      label.style.alignItems = "center";
      label.style.gap = "0.5rem";

      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.addEventListener("change", () => {
        if (cb.checked) state.selectedSeasons.add(s.season_number);
        else state.selectedSeasons.delete(s.season_number);
      });

      const text = document.createElement("span");
      text.textContent = `${s.name || `Season ${s.season_number}`} (${s.episode_count} eps)`;
      label.append(cb, text);

      const loadEpsBtn = document.createElement("button");
      loadEpsBtn.type = "button";
      loadEpsBtn.className = "btn btn-secondary btn-sm";
      loadEpsBtn.textContent = "Episodes";

      const epsContainer = document.createElement("div");
      epsContainer.className = "episodes-list hidden";

      loadEpsBtn.addEventListener("click", async () => {
        if (!epsContainer.classList.contains("hidden")) {
          epsContainer.classList.add("hidden");
          return;
        }
        epsContainer.innerHTML = "<span class='muted small'>Loading episodes...</span>";
        epsContainer.classList.remove("hidden");
        try {
          const eps = await api(
            `/api/v1/discover/tv/${item.tmdb_id}/season/${s.season_number}`
          );
          epsContainer.innerHTML = "";
          eps.forEach((ep) => {
            const row = document.createElement("div");
            row.className = "episode-row";
            const epLabel = document.createElement("label");
            epLabel.style.display = "flex";
            epLabel.style.alignItems = "center";
            epLabel.style.gap = "0.45rem";

            const epCb = document.createElement("input");
            epCb.type = "checkbox";
            const key = `${ep.season_number}:${ep.episode_number}`;
            epCb.checked = state.selectedEpisodes.has(key);
            epCb.addEventListener("change", () => {
              if (epCb.checked) {
                state.selectedEpisodes.set(key, {
                  season_number: ep.season_number,
                  episode_number: ep.episode_number,
                });
              } else {
                state.selectedEpisodes.delete(key);
              }
            });

            const epTitle = document.createElement("span");
            epTitle.textContent = `E${String(ep.episode_number).padStart(2, "0")} — ${ep.title || "Episode"}`;
            epLabel.append(epCb, epTitle);

            row.append(epLabel, makeBadge(ep.availability, ep.availability));
            epsContainer.appendChild(row);
          });
        } catch (err) {
          epsContainer.textContent = err.message;
        }
      });

      header.append(label, loadEpsBtn);
      box.append(header, epsContainer);
      seasonsList.appendChild(box);
    });
  }

  async function loadRootFolders() {
    try {
      const data = await api("/api/v1/root-folders");
      state.rootFolders = {
        movie: Array.isArray(data && data.movie) ? data.movie : [],
        tv: Array.isArray(data && data.tv) ? data.tv : [],
      };
    } catch {
      // Non-fatal fallback
    }
  }

  function populateModalRootFolders(mediaType, preferredPath) {
    const sel = document.getElementById("modal-root-folder");
    if (!sel) return;
    const folders = state.rootFolders[mediaType] || [];
    sel.innerHTML = "";
    if (!folders.length) {
      const opt = document.createElement("option");
      opt.value = "";
      opt.textContent = mediaType === "movie" ? "Movies (Default)" : "TV Shows (Default)";
      sel.appendChild(opt);
      return;
    }
    folders.forEach((folder) => {
      const opt = document.createElement("option");
      opt.value = folder.path;
      opt.textContent = `${folder.name} (${folder.path})`;
      if (preferredPath ? folder.path === preferredPath : folder.is_default) {
        opt.selected = true;
      }
      sel.appendChild(opt);
    });
  }

  async function openRequestModal(item) {
    const seq = ++state.modalSeq;
    const initAvail = item.availability || item.status || "missing";
    state.modalItem = { ...item, availability: initAvail };
    state.selectedSeasons.clear();
    state.selectedEpisodes.clear();

    if (!(state.rootFolders[item.media_type] || []).length) {
      await loadRootFolders();
    }
    populateModalRootFolders(item.media_type, item.root_folder || null);

    const titleEl = document.getElementById("modal-title");
    const taglineEl = document.getElementById("modal-tagline");
    const subtitleEl = document.getElementById("modal-subtitle");
    const badgesEl = document.getElementById("modal-badges");
    const genresEl = document.getElementById("modal-genres");
    const overviewEl = document.getElementById("modal-overview");
    const creditsEl = document.getElementById("modal-credits");
    const posterEl = document.getElementById("modal-poster");

    titleEl.textContent = `${item.title}${item.year ? ` (${item.year})` : ""}`;
    taglineEl.textContent = "";
    taglineEl.classList.add("hidden");
    subtitleEl.textContent = `${item.media_type.toUpperCase()} · TMDB #${item.tmdb_id}`;

    renderModalBackdrop(item.backdrop_path, item.title);
    renderModalPoster(posterEl, state.modalItem);
    updateModalSubmitState(item.media_type, initAvail);

    badgesEl.innerHTML = "";
    badgesEl.appendChild(makeBadge(initAvail === "available" ? "Ready" : initAvail, initAvail));
    if (item.vote_average) {
      badgesEl.appendChild(makeBadge(`★ ${item.vote_average.toFixed(1)}`, "type"));
    }

    genresEl.innerHTML = "";
    overviewEl.textContent = item.overview || "Loading details...";
    creditsEl.textContent = "Loading full details...";
    renderModalLinks(
      item.media_type,
      item.tmdb_id,
      item.imdb_id || null,
      item.jellyfin_item_id || null,
      initAvail
    );

    const tvSection = document.getElementById("modal-tv-seasons");
    const seasonsList = document.getElementById("modal-seasons-list");
    seasonsList.innerHTML = "";
    if (item.media_type === "tv") {
      tvSection.classList.remove("hidden");
      seasonsList.innerHTML = "<span class='muted small'>Loading seasons...</span>";
    } else {
      tvSection.classList.add("hidden");
    }

    document.getElementById("request-modal").classList.remove("hidden");

    try {
      const details = await api(`/api/v1/discover/${item.media_type}/${item.tmdb_id}`);
      if (seq !== state.modalSeq || !state.modalItem) return;

      const avail = details.availability || initAvail;
      const jfItemId = details.jellyfin_item_id || state.modalItem.jellyfin_item_id || null;
      state.modalItem = {
        ...state.modalItem,
        title: details.title || state.modalItem.title,
        year: details.year ?? state.modalItem.year,
        overview: details.overview || state.modalItem.overview,
        poster_path: details.poster_path || state.modalItem.poster_path,
        backdrop_path: details.backdrop_path || state.modalItem.backdrop_path,
        availability: avail,
        jellyfin_item_id: jfItemId,
      };

      titleEl.textContent = `${details.title}${details.year ? ` (${details.year})` : ""}`;
      if (details.tagline) {
        taglineEl.textContent = details.tagline;
        taglineEl.classList.remove("hidden");
      }

      const subParts = [details.media_type.toUpperCase()];
      if (details.release_date) subParts.push(details.release_date);
      else if (details.year) subParts.push(String(details.year));
      if (details.status) subParts.push(details.status);
      subParts.push(`TMDB #${details.tmdb_id}`);
      subtitleEl.textContent = subParts.join(" · ");

      renderModalBackdrop(details.backdrop_path, details.title);
      renderModalPoster(posterEl, state.modalItem);
      updateModalSubmitState(details.media_type, avail);

      badgesEl.innerHTML = "";
      badgesEl.appendChild(makeBadge(avail === "available" ? "Ready" : avail, avail));
      if (details.vote_average) {
        badgesEl.appendChild(makeBadge(`★ ${details.vote_average.toFixed(1)}`, "type"));
      }
      if (details.runtime_minutes) {
        const rtText =
          details.media_type === "tv"
            ? `${details.runtime_minutes} min/ep`
            : `${details.runtime_minutes} min`;
        badgesEl.appendChild(makeBadge(rtText, "type"));
      }

      genresEl.innerHTML = "";
      (details.genres || []).forEach((g) => {
        const chip = document.createElement("span");
        chip.className = "genre-chip";
        chip.textContent = g;
        genresEl.appendChild(chip);
      });

      overviewEl.textContent = details.overview || "No overview available.";

      creditsEl.innerHTML = "";
      if (details.director_or_creator) {
        const row = document.createElement("div");
        const label = details.media_type === "movie" ? "Director" : "Creator";
        row.textContent = `${label}: ${details.director_or_creator}`;
        creditsEl.appendChild(row);
      }
      if (details.cast && details.cast.length) {
        const row = document.createElement("div");
        row.textContent = `Cast: ${details.cast.join(", ")}`;
        creditsEl.appendChild(row);
      }

      renderModalLinks(details.media_type, details.tmdb_id, details.imdb_id, jfItemId, avail);
      renderModalTVSeasons(item, details.seasons);
    } catch (err) {
      if (seq !== state.modalSeq || !state.modalItem) return;
      overviewEl.textContent = item.overview || "No overview available.";
      creditsEl.textContent = `Additional metadata unavailable: ${err.message}`;
      if (item.media_type === "tv") {
        seasonsList.textContent = `Could not load seasons: ${err.message}`;
      }
    }
  }

  function closeRequestModal() {
    state.modalSeq += 1;
    document.getElementById("request-modal").classList.add("hidden");
    state.modalItem = null;
  }

  async function submitModalRequest() {
    const item = state.modalItem;
    if (!item) return;

    const payload = {
      media_type: item.media_type,
      tmdb_id: item.tmdb_id,
      title: item.title,
      year: item.year,
      overview: item.overview,
      poster_path: item.poster_path,
      backdrop_path: item.backdrop_path,
      quality_profile: document.getElementById("modal-quality").value,
      requested_by: document.getElementById("modal-requester").value.trim() || "admin",
    };
    const rootSel = document.getElementById("modal-root-folder");
    if (rootSel && rootSel.value) {
      payload.root_folder = rootSel.value;
    }
    if (item.media_type === "tv") {
      if (state.selectedEpisodes.size > 0) {
        payload.episodes = Array.from(state.selectedEpisodes.values());
      } else if (state.selectedSeasons.size > 0) {
        payload.seasons = Array.from(state.selectedSeasons.values()).sort((a, b) => a - b);
      }
    }

    try {
      const req = await api("/api/v1/requests", {
        method: "POST",
        body: JSON.stringify(payload),
      });
      toast(`Request #${req.id} submitted (${req.status})`, "success");
      item.availability = req.media_status || item.availability;
      state.discoverItems = state.discoverItems.map((entry) =>
        entry.media_type === item.media_type && entry.tmdb_id === item.tmdb_id
          ? { ...entry, availability: item.availability }
          : entry
      );
      closeRequestModal();
      await loadRequests();
      renderDiscoverGrid(state.discoverItems);
    } catch (err) {
      toast(err.message, "error");
    }
  }

  const ACTIVE_REQUEST_STATUSES = new Set(["pending", "approved", "searching", "downloading"]);

  function updateRequestsBadgeFromRows(rows) {
    const badge = document.getElementById("requests-nav-badge");
    if (!badge) return;
    const activeCount = rows.filter((r) => ACTIVE_REQUEST_STATUSES.has(r.status)).length;
    if (activeCount > 0) {
      badge.textContent = String(activeCount);
      badge.classList.remove("hidden");
    } else {
      badge.classList.add("hidden");
    }
  }

  async function refreshRequestsBadge() {
    try {
      const rows = await api("/api/v1/requests");
      updateRequestsBadgeFromRows(rows);
    } catch {
      // ignore background badge refresh failure
    }
  }

  async function loadRequests() {
    const statusFilter = document.getElementById("requests-status-filter").value;
    const url = statusFilter
      ? `/api/v1/requests?status=${encodeURIComponent(statusFilter)}`
      : "/api/v1/requests";
    const tbody = document.getElementById("requests-tbody");
    try {
      const rows = await api(url);
      if (!statusFilter) {
        updateRequestsBadgeFromRows(rows);
      } else {
        refreshRequestsBadge();
      }
      tbody.innerHTML = "";
      if (!rows.length) {
        tbody.innerHTML = "<tr><td colspan='8' class='muted'>No requests yet.</td></tr>";
        return;
      }

      rows.forEach((r) => {
        const tr = document.createElement("tr");

        const tdTitle = document.createElement("td");
        tdTitle.textContent = r.year ? `${r.media_title} (${r.year})` : r.media_title;

        const tdType = document.createElement("td");
        tdType.appendChild(makeBadge(r.media_type, "type"));

        const tdScope = document.createElement("td");
        if (r.requested_episodes && r.requested_episodes.length) {
          tdScope.textContent = `${r.requested_episodes.length} ep(s)`;
        } else if (r.requested_seasons && r.requested_seasons.length) {
          tdScope.textContent = `S${r.requested_seasons.join(", S")}`;
        } else {
          tdScope.textContent = r.scope;
        }

        const tdQuality = document.createElement("td");
        tdQuality.textContent = r.quality_profile;

        const tdUser = document.createElement("td");
        tdUser.textContent = r.requested_by;

        const tdStatus = document.createElement("td");
        tdStatus.appendChild(makeBadge(r.status, r.status));

        const tdNotes = document.createElement("td");
        tdNotes.className = "small muted";
        tdNotes.textContent = r.notes || "—";

        const tdActions = document.createElement("td");
        tdActions.className = "row-actions";

        if (r.status === "pending") {
          const approveBtn = document.createElement("button");
          approveBtn.className = "btn btn-success btn-sm";
          approveBtn.textContent = "Approve";
          approveBtn.addEventListener("click", async () => {
            try {
              await api(`/api/v1/requests/${r.id}/approve`, { method: "POST", body: "{}" });
              toast(`Approved request #${r.id}`, "success");
              loadRequests();
            } catch (err) {
              toast(err.message, "error");
            }
          });
          tdActions.appendChild(approveBtn);
        }

        if (r.status === "pending" || r.status === "approved") {
          const rejectBtn = document.createElement("button");
          rejectBtn.className = "btn btn-danger btn-sm";
          rejectBtn.textContent = "Reject";
          rejectBtn.addEventListener("click", async () => {
            try {
              await api(`/api/v1/requests/${r.id}/reject`, { method: "POST", body: "{}" });
              toast(`Rejected request #${r.id}`);
              loadRequests();
            } catch (err) {
              toast(err.message, "error");
            }
          });
          tdActions.appendChild(rejectBtn);
        }

        if (r.status === "approved" || r.status === "failed") {
          const retryBtn = document.createElement("button");
          retryBtn.className = "btn btn-secondary btn-sm";
          retryBtn.textContent = "Search";
          retryBtn.addEventListener("click", async () => {
            try {
              const res = await api(`/api/v1/requests/${r.id}/retry`, { method: "POST" });
              toast(`Request #${r.id}: ${res.status}`, "success");
              loadRequests();
            } catch (err) {
              toast(err.message, "error");
            }
          });
          tdActions.appendChild(retryBtn);
        }

        const delBtn = document.createElement("button");
        delBtn.className = "btn btn-secondary btn-sm";
        delBtn.textContent = "Delete";
        delBtn.addEventListener("click", async () => {
          try {
            await api(`/api/v1/requests/${r.id}`, { method: "DELETE" });
            loadRequests();
          } catch (err) {
            toast(err.message, "error");
          }
        });
        tdActions.appendChild(delBtn);

        tr.append(tdTitle, tdType, tdScope, tdQuality, tdUser, tdStatus, tdNotes, tdActions);
        tbody.appendChild(tr);
      });
    } catch (err) {
      toast(err.message, "error");
    }
  }

  // ------------------------------------------------------------------
  // Library
  // ------------------------------------------------------------------

  async function loadLibrary() {
    const params = new URLSearchParams();
    const search = document.getElementById("library-search").value.trim();
    const mediaType = document.getElementById("library-type-filter").value;
    const status = document.getElementById("library-status-filter").value;
    if (search) params.set("search", search);
    if (mediaType) params.set("media_type", mediaType);
    if (status) params.set("status", status);

    const tbody = document.getElementById("library-tbody");
    try {
      const items = await api(`/api/v1/library?${params.toString()}`);
      tbody.innerHTML = "";
      if (!items.length) {
        tbody.innerHTML = "<tr><td colspan='8' class='muted'>Library is empty.</td></tr>";
        return;
      }

      items.forEach((item) => {
        const tr = document.createElement("tr");

        const tdTitle = document.createElement("td");
        tdTitle.textContent = item.title;

        const tdType = document.createElement("td");
        tdType.appendChild(makeBadge(item.media_type, "type"));

        const tdYear = document.createElement("td");
        tdYear.textContent = item.year ? String(item.year) : "—";

        const tdStatus = document.createElement("td");
        tdStatus.appendChild(makeBadge(item.status, item.status));

        const tdMon = document.createElement("td");
        const monCb = document.createElement("input");
        monCb.type = "checkbox";
        monCb.checked = Boolean(item.monitored);
        monCb.addEventListener("change", async () => {
          try {
            await api(`/api/v1/library/${item.id}`, {
              method: "PATCH",
              body: JSON.stringify({ monitored: monCb.checked }),
            });
            toast(`${item.title} ${monCb.checked ? "monitored" : "unmonitored"}`, "success");
          } catch (err) {
            toast(err.message, "error");
            monCb.checked = !monCb.checked;
          }
        });
        tdMon.appendChild(monCb);

        const tdQuality = document.createElement("td");
        const qSel = document.createElement("select");
        ["2160p", "1080p", "720p", "any"].forEach((q) => {
          const opt = document.createElement("option");
          opt.value = q;
          opt.textContent = q;
          opt.selected = item.quality_profile === q;
          qSel.appendChild(opt);
        });
        qSel.addEventListener("change", async () => {
          try {
            await api(`/api/v1/library/${item.id}`, {
              method: "PATCH",
              body: JSON.stringify({ quality_profile: qSel.value }),
            });
            toast(`Updated quality profile for ${item.title}`, "success");
          } catch (err) {
            toast(err.message, "error");
          }
        });
        tdQuality.appendChild(qSel);

        const tdPath = document.createElement("td");
        tdPath.className = "mono muted";
        const typeFolders = state.rootFolders[item.media_type] || [];
        if (typeFolders.length > 1 && item.status !== "available") {
          const rfSel = document.createElement("select");
          typeFolders.forEach((f) => {
            const opt = document.createElement("option");
            opt.value = f.path;
            opt.textContent = `${f.name} (${f.path})`;
            if (item.root_folder === f.path) opt.selected = true;
            rfSel.appendChild(opt);
          });
          rfSel.addEventListener("change", async () => {
            try {
              await api(`/api/v1/library/${item.id}`, {
                method: "PATCH",
                body: JSON.stringify({ root_folder: rfSel.value }),
              });
              item.root_folder = rfSel.value;
              toast(`Updated folder for ${item.title}`, "success");
            } catch (err) {
              toast(err.message, "error");
            }
          });
          tdPath.appendChild(rfSel);
          if (item.file_path) {
            const fpDiv = document.createElement("div");
            fpDiv.textContent = item.file_path;
            tdPath.appendChild(fpDiv);
          }
        } else {
          tdPath.textContent = item.file_path || item.root_folder || "—";
        }

        const tdActions = document.createElement("td");
        tdActions.className = "row-actions";

        if (item.media_type === "tv") {
          const epsBtn = document.createElement("button");
          epsBtn.className = "btn btn-secondary btn-sm";
          epsBtn.textContent = "Episodes";
          epsBtn.addEventListener("click", () => loadSeriesDetail(item.id));
          tdActions.appendChild(epsBtn);
        }

        const searchBtn = document.createElement("button");
        searchBtn.className = "btn btn-primary btn-sm";
        searchBtn.textContent = "Grab";
        searchBtn.addEventListener("click", async () => {
          searchBtn.disabled = true;
          try {
            const res = await api(`/api/v1/library/${item.id}/search`, { method: "POST" });
            const msg = res.notes
              ? `${item.title}: ${res.status} — ${res.notes}`
              : `Search for ${item.title}: ${res.status}`;
            toast(msg, res.status === "downloading" ? "success" : "error");
            loadLibrary();
            loadRequests();
          } catch (err) {
            toast(err.message, "error");
          } finally {
            searchBtn.disabled = false;
          }
        });

        const delBtn = document.createElement("button");
        delBtn.className = "btn btn-danger btn-sm";
        delBtn.textContent = "Remove";
        delBtn.addEventListener("click", () => openDeleteModal(item));

        tdActions.append(searchBtn, delBtn);
        tr.append(tdTitle, tdType, tdYear, tdStatus, tdMon, tdQuality, tdPath, tdActions);
        tbody.appendChild(tr);
      });
    } catch (err) {
      toast(err.message, "error");
    }
  }

  async function loadSeriesDetail(mediaId) {
    const card = document.getElementById("series-detail-card");
    const container = document.getElementById("series-seasons-container");
    try {
      const detail = await api(`/api/v1/library/${mediaId}`);
      document.getElementById("series-detail-title").textContent = `${detail.title} — Episodes`;
      document.getElementById("series-detail-subtitle").textContent =
        `${detail.seasons.length} season(s) · Status: ${detail.status}`;
      container.innerHTML = "";

      detail.seasons.forEach((s) => {
        const box = document.createElement("div");
        box.className = "season-box";
        box.style.marginBottom = "0.75rem";

        const head = document.createElement("div");
        head.className = "season-header";
        const title = document.createElement("strong");
        title.textContent = `Season ${s.season_number}`;
        head.append(title, makeBadge(s.status, s.status));
        box.appendChild(head);

        const list = document.createElement("div");
        list.className = "episodes-list";
        s.episodes.forEach((ep) => {
          const row = document.createElement("div");
          row.className = "episode-row";

          const left = document.createElement("label");
          left.style.display = "flex";
          left.style.alignItems = "center";
          left.style.gap = "0.45rem";

          const cb = document.createElement("input");
          cb.type = "checkbox";
          cb.checked = Boolean(ep.monitored);
          cb.addEventListener("change", async () => {
            try {
              await api(`/api/v1/library/${mediaId}/episodes/${ep.id}`, {
                method: "PATCH",
                body: JSON.stringify({ monitored: cb.checked }),
              });
            } catch (err) {
              toast(err.message, "error");
              cb.checked = !cb.checked;
            }
          });

          const name = document.createElement("span");
          name.textContent = `S${String(ep.season_number).padStart(2, "0")}E${String(ep.episode_number).padStart(2, "0")} — ${ep.title || "Episode"}`;
          left.append(cb, name);

          const right = document.createElement("div");
          right.className = "row-actions";
          if (ep.file_path) {
            const pathSpan = document.createElement("span");
            pathSpan.className = "mono muted";
            pathSpan.textContent = ep.file_path;
            right.appendChild(pathSpan);
          }
          right.appendChild(makeBadge(ep.status, ep.status));
          row.append(left, right);
          list.appendChild(row);
        });
        box.appendChild(list);
        container.appendChild(box);
      });

      card.classList.remove("hidden");
    } catch (err) {
      toast(err.message, "error");
    }
  }

  // ------------------------------------------------------------------
  // Downloads & Imports
  // ------------------------------------------------------------------

  async function loadDownloadsAndImports() {
    const dlBody = document.getElementById("downloads-tbody");
    const impBody = document.getElementById("imports-tbody");

    try {
      const [downloads, imports] = await Promise.all([
        api("/api/v1/downloads"),
        api("/api/v1/imports"),
      ]);

      dlBody.innerHTML = "";
      if (!downloads.length) {
        dlBody.innerHTML = "<tr><td colspan='8' class='muted'>No downloads recorded.</td></tr>";
      } else {
        downloads.forEach((d) => {
          const tr = document.createElement("tr");

          const tdRel = document.createElement("td");
          tdRel.textContent = d.title;
          if (d.error_message) {
            const errEl = document.createElement("div");
            errEl.className = "small";
            errEl.style.color = "#fca5a5";
            errEl.textContent = d.error_message;
            tdRel.appendChild(errEl);
          }

          const tdMedia = document.createElement("td");
          tdMedia.textContent = d.media_title;

          const tdCat = document.createElement("td");
          tdCat.textContent = d.category || "—";

          const tdQual = document.createElement("td");
          tdQual.textContent = d.quality || "—";

          const tdProg = document.createElement("td");
          const pct = Math.round((d.progress || 0) * 100);
          const track = document.createElement("div");
          track.className = "progress-track";
          const fill = document.createElement("div");
          fill.className = "progress-fill";
          fill.style.width = `${pct}%`;
          track.appendChild(fill);
          const pctLabel = document.createElement("span");
          pctLabel.className = "small muted";
          pctLabel.textContent = `${pct}%`;
          tdProg.append(track, pctLabel);

          const tdSeed = document.createElement("td");
          tdSeed.appendChild(
            makeBadge(d.is_seeding ? "Seeding" : "Idle", d.is_seeding ? "available" : "missing")
          );

          const tdState = document.createElement("td");
          tdState.appendChild(makeBadge(d.state, d.state));

          const tdAct = document.createElement("td");
          tdAct.className = "row-actions";
          if (
            d.state === "failed" ||
            d.state === "stalled" ||
            d.state === "completed" ||
            (d.state === "removed" && d.content_path)
          ) {
            const retryBtn = document.createElement("button");
            retryBtn.className = "btn btn-secondary btn-sm";
            retryBtn.textContent = "Retry";
            retryBtn.addEventListener("click", async () => {
              try {
                const updated = await api(`/api/v1/downloads/${d.id}/retry`, { method: "POST" });
                toast(`Download state: ${updated.state}`, "success");
                loadDownloadsAndImports();
              } catch (err) {
                toast(err.message, "error");
              }
            });
            tdAct.appendChild(retryBtn);
          }

          const rmBtn = document.createElement("button");
          rmBtn.className = "btn btn-danger btn-sm";
          rmBtn.textContent = "Remove";
          rmBtn.addEventListener("click", async () => {
            rmBtn.disabled = true;
            try {
              await api(`/api/v1/downloads/${d.id}`, { method: "DELETE" });
              toast("Download record removed", "success");
              loadDownloadsAndImports();
            } catch (err) {
              rmBtn.disabled = false;
              toast(err.message, "error");
            }
          });
          tdAct.appendChild(rmBtn);

          tr.append(tdRel, tdMedia, tdCat, tdQual, tdProg, tdSeed, tdState, tdAct);
          dlBody.appendChild(tr);
        });
      }

      impBody.innerHTML = "";
      if (!imports.length) {
        impBody.innerHTML = "<tr><td colspan='6' class='muted'>No imports recorded yet.</td></tr>";
      } else {
        imports.forEach((rec) => {
          const tr = document.createElement("tr");

          const tdMedia = document.createElement("td");
          tdMedia.textContent = rec.media_title;

          const tdSrc = document.createElement("td");
          tdSrc.className = "mono muted";
          tdSrc.textContent = rec.source_path;

          const tdDest = document.createElement("td");
          tdDest.className = "mono";
          tdDest.textContent = rec.destination_path;
          if (rec.error_message) {
            const err = document.createElement("div");
            err.className = "small";
            err.style.color = "#fca5a5";
            err.textContent = rec.error_message;
            tdDest.appendChild(err);
          }

          const tdMode = document.createElement("td");
          tdMode.appendChild(makeBadge(rec.import_mode, rec.import_mode));

          const tdStatus = document.createElement("td");
          tdStatus.appendChild(makeBadge(rec.status, rec.status));

          const tdAt = document.createElement("td");
          tdAt.className = "small muted";
          tdAt.textContent = rec.created_at.slice(0, 19).replace("T", " ");

          tr.append(tdMedia, tdSrc, tdDest, tdMode, tdStatus, tdAt);
          impBody.appendChild(tr);
        });
      }
    } catch (err) {
      toast(err.message, "error");
    }
  }

  // ------------------------------------------------------------------
  // Settings
  // ------------------------------------------------------------------

  async function loadSettings() {
    try {
      const s = await api("/api/v1/settings");
      const form = document.getElementById("settings-form");
      Array.from(form.elements).forEach((el) => {
        if (!el.name || !(el.name in s)) return;
        if (el.type === "checkbox") {
          el.checked = Boolean(s[el.name]);
        } else {
          el.value = s[el.name] ?? "";
        }
      });

      document.getElementById("jf-key-status").textContent = s.jellyfin_api_key_configured
        ? "(configured)"
        : "(not set)";
      document.getElementById("qbit-pass-status").textContent = s.qbittorrent_password_configured
        ? "(configured)"
        : "(not set)";
      document.getElementById("tmdb-key-status").textContent = s.tmdb_api_key_configured
        ? "(configured)"
        : "(not set)";
      document.getElementById("indexer-key-status").textContent = s.indexer_api_key_configured
        ? "(configured)"
        : "(not set)";

      await previewNaming();
    } catch (err) {
      toast(err.message, "error");
    }
  }

  async function saveSettings() {
    const form = document.getElementById("settings-form");
    const payload = {};
    Array.from(form.elements).forEach((el) => {
      if (!el.name) return;
      if (el.type === "checkbox") {
        payload[el.name] = el.checked;
      } else if (el.type === "number") {
        if (el.value !== "") payload[el.name] = Number(el.value);
      } else {
        payload[el.name] = el.value;
      }
    });

    try {
      await api("/api/v1/settings", {
        method: "PUT",
        body: JSON.stringify(payload),
      });
      toast("Settings saved", "success");
      await loadSettings();
      await loadRootFolders();
      await refreshHealth();
      await loadReadyMedia();
    } catch (err) {
      toast(err.message, "error");
    }
  }

  async function previewNaming() {
    const form = document.getElementById("settings-form");
    const movieTpl = form.elements.movie_naming_template.value;
    const tvTpl = form.elements.tv_naming_template.value;
    try {
      const res = await api("/api/v1/settings/preview-naming", {
        method: "POST",
        body: JSON.stringify({
          movie_naming_template: movieTpl,
          tv_naming_template: tvTpl,
        }),
      });
      document.getElementById("preview-movie").textContent = res.movie_example;
      document.getElementById("preview-tv").textContent = res.tv_example;
    } catch (err) {
      toast(err.message, "error");
    }
  }

  // ------------------------------------------------------------------
  // Event Wiring
  // ------------------------------------------------------------------

  document.querySelectorAll(".nav-tab").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });

  document.querySelectorAll("#ready-filter .seg-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document
        .querySelectorAll("#ready-filter .seg-btn")
        .forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      state.readyFilter = btn.dataset.readyFilter || "all";
      renderReadySection();
    });
  });

  document.getElementById("btn-ready-toggle").addEventListener("click", () => {
    state.readyExpanded = !state.readyExpanded;
    renderReadySection();
  });

  document.querySelectorAll("#feed-switcher .seg-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("#feed-switcher .seg-btn").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      document.getElementById("discover-query").value = "";
      loadDiscoverFeed(btn.dataset.feed);
    });
  });

  document.getElementById("discover-search-form").addEventListener("submit", (e) => {
    e.preventDefault();
    const q = document.getElementById("discover-query").value.trim();
    const mtype = document.getElementById("discover-media-type").value;
    if (!q) {
      loadDiscoverFeed(state.currentFeed);
      return;
    }
    searchDiscover(q, mtype);
  });

  document.getElementById("btn-load-more").addEventListener("click", loadNextDiscoverPage);

  // Automatic infinite scroll when reaching the end of the Discover grid
  const discoverSentinel = document.getElementById("discover-sentinel");
  if ("IntersectionObserver" in window && discoverSentinel) {
    const observer = new IntersectionObserver(
      (entries) => {
        if (entries.some((entry) => entry.isIntersecting)) {
          loadNextDiscoverPage();
        }
      },
      { rootMargin: "320px 0px" }
    );
    observer.observe(discoverSentinel);
  }

  let scrollCheckTimer = null;
  window.addEventListener(
    "scroll",
    () => {
      if (scrollCheckTimer !== null || !discoverSentinel) return;
      scrollCheckTimer = window.setTimeout(() => {
        scrollCheckTimer = null;
        if (!state.hasMore || state.loadingDiscover || state.activeTab !== "discover") {
          return;
        }
        const rect = discoverSentinel.getBoundingClientRect();
        if (rect.top <= window.innerHeight + 360 && rect.bottom >= -200) {
          loadNextDiscoverPage();
        }
      }, 120);
    },
    { passive: true }
  );

  document.getElementById("requests-status-filter").addEventListener("change", loadRequests);
  document.getElementById("btn-refresh-requests").addEventListener("click", loadRequests);
  document.getElementById("btn-process-requests").addEventListener("click", async () => {
    try {
      const res = await api("/api/v1/operations/process-requests", { method: "POST" });
      toast(`Processed ${res.details.processed} request(s)`, "success");
      loadRequests();
    } catch (err) {
      toast(err.message, "error");
    }
  });

  document.getElementById("library-search").addEventListener("input", loadLibrary);
  document.getElementById("library-type-filter").addEventListener("change", loadLibrary);
  document.getElementById("library-status-filter").addEventListener("change", loadLibrary);
  document.getElementById("btn-refresh-library").addEventListener("click", loadLibrary);
  document.getElementById("btn-close-series-detail").addEventListener("click", () => {
    document.getElementById("series-detail-card").classList.add("hidden");
  });

  document.getElementById("btn-refresh-downloads").addEventListener("click", loadDownloadsAndImports);

  async function triggerSyncJellyfin() {
    try {
      const res = await api("/api/v1/operations/sync-jellyfin", { method: "POST" });
      if (res.details.skipped) {
        toast(res.details.reason);
      } else {
        toast(
          `Jellyfin sync: ${res.details.movies_synced} movies, ${res.details.episodes_synced} episodes`,
          "success"
        );
      }
      if (state.activeTab === "library") loadLibrary();
      if (state.activeTab === "requests") loadRequests();
      else refreshRequestsBadge();
      if (state.activeTab === "discover") {
        loadReadyMedia();
        if (state.discoverMode === "search" && state.currentQuery) {
          searchDiscover(state.currentQuery, state.currentSearchType);
        } else {
          loadDiscoverFeed(state.currentFeed);
        }
      }
    } catch (err) {
      toast(err.message, "error");
    }
  }

  async function triggerPollQbit() {
    try {
      const res = await api("/api/v1/operations/poll-downloads", { method: "POST" });
      if (res.details.skipped) {
        toast(res.details.reason);
      } else {
        const extra = res.details.removed ? `, removed ${res.details.removed}` : "";
        toast(
          `Polled ${res.details.polled} torrent(s), imported ${res.details.imported}${extra}`,
          "success"
        );
      }
      if (state.activeTab === "downloads") loadDownloadsAndImports();
      if (state.activeTab === "library") loadLibrary();
      if (state.activeTab === "requests") loadRequests();
      else refreshRequestsBadge();
      if (state.activeTab === "discover") loadReadyMedia();
    } catch (err) {
      toast(err.message, "error");
    }
  }

  document.getElementById("btn-sync-jellyfin").addEventListener("click", triggerSyncJellyfin);
  document.getElementById("btn-poll-qbit").addEventListener("click", triggerPollQbit);
  document.getElementById("btn-poll-downloads-tab").addEventListener("click", triggerPollQbit);

  document.getElementById("btn-save-settings").addEventListener("click", saveSettings);
  document.getElementById("btn-preview-naming").addEventListener("click", previewNaming);

  document.getElementById("btn-test-jellyfin").addEventListener("click", async () => {
    const out = document.getElementById("test-jellyfin-result");
    out.textContent = "Testing...";
    try {
      const res = await api("/api/v1/settings/test-jellyfin", { method: "POST" });
      out.textContent = res.message;
      out.style.color = res.ok ? "#6ee7b7" : "#fca5a5";
    } catch (err) {
      out.textContent = err.message;
      out.style.color = "#fca5a5";
    }
  });

  document.getElementById("btn-test-qbit").addEventListener("click", async () => {
    const out = document.getElementById("test-qbit-result");
    out.textContent = "Testing...";
    try {
      const res = await api("/api/v1/settings/test-qbittorrent", { method: "POST" });
      out.textContent = res.message;
      out.style.color = res.ok ? "#6ee7b7" : "#fca5a5";
    } catch (err) {
      out.textContent = err.message;
      out.style.color = "#fca5a5";
    }
  });

  document.getElementById("btn-test-indexer").addEventListener("click", async () => {
    const out = document.getElementById("test-indexer-result");
    out.textContent = "Testing...";
    try {
      const res = await api("/api/v1/settings/test-indexer", { method: "POST" });
      out.textContent = res.message;
      out.style.color = res.ok ? "#6ee7b7" : "#fca5a5";
    } catch (err) {
      out.textContent = err.message;
      out.style.color = "#fca5a5";
    }
  });

  function updateDeleteModalWarning() {
    const delFiles = document.getElementById("delete-files-cb").checked;
    const delTorrents = document.getElementById("delete-torrents-cb").checked;
    const delTorrentFilesEl = document.getElementById("delete-torrent-files-cb");
    const warningEl = document.getElementById("delete-warning");
    if (delTorrentFilesEl) {
      delTorrentFilesEl.disabled = !delTorrents;
      if (!delTorrents) delTorrentFilesEl.checked = false;
    }
    const delTorrentFiles = Boolean(delTorrentFilesEl && delTorrentFilesEl.checked);
    if (warningEl) {
      warningEl.classList.toggle("hidden", !delFiles && !delTorrentFiles);
    }
  }

  function openDeleteModal(item) {
    state.deleteModalItem = item;
    document.getElementById("delete-modal-title").textContent =
      `Remove ${item.title}${item.year ? ` (${item.year})` : ""}`;
    document.getElementById("delete-modal-subtitle").textContent =
      `${item.media_type.toUpperCase()} · Status: ${item.status}`;
    document.getElementById("delete-modal-path").textContent =
      item.file_path || item.root_folder || "No file path recorded";

    document.getElementById("delete-files-cb").checked = false;
    document.getElementById("delete-torrents-cb").checked = false;
    document.getElementById("delete-torrent-files-cb").checked = false;
    updateDeleteModalWarning();
    document.getElementById("delete-modal").classList.remove("hidden");
  }

  function closeDeleteModal() {
    state.deleteModalItem = null;
    document.getElementById("delete-modal").classList.add("hidden");
  }

  async function confirmDeleteMedia() {
    const item = state.deleteModalItem;
    if (!item) return;
    const delFiles = document.getElementById("delete-files-cb").checked;
    const delTorrents = document.getElementById("delete-torrents-cb").checked;
    const delTorrentFiles = document.getElementById("delete-torrent-files-cb").checked;
    const btn = document.getElementById("delete-modal-confirm");
    btn.disabled = true;
    btn.textContent = "Removing...";

    try {
      const qs = new URLSearchParams({
        delete_files: String(delFiles),
        delete_torrents: String(delTorrents),
        delete_torrent_files: String(delTorrentFiles),
      });
      const res = await api(`/api/v1/library/${item.id}?${qs.toString()}`, {
        method: "DELETE",
      });
      const parts = [`Removed ${item.title}`];
      if (res.deleted_files && res.deleted_files.length) {
        parts.push(`deleted ${res.deleted_files.length} file(s)`);
      }
      if (res.deleted_torrents) {
        parts.push(`removed ${res.deleted_torrents} torrent(s)`);
      }
      toast(parts.join(" · "), "success");
      if (res.warnings && res.warnings.length) {
        toast(res.warnings[0], "error");
      }
      closeDeleteModal();
      loadLibrary();
      loadReadyMedia();
      loadRequests();
      if (state.activeTab === "downloads") loadDownloadsAndImports();
    } catch (err) {
      toast(err.message, "error");
    } finally {
      btn.disabled = false;
      btn.textContent = "Remove";
    }
  }

  document.getElementById("delete-files-cb").addEventListener("change", updateDeleteModalWarning);
  document.getElementById("delete-torrents-cb").addEventListener("change", updateDeleteModalWarning);
  document.getElementById("delete-torrent-files-cb").addEventListener("change", updateDeleteModalWarning);
  document.getElementById("delete-modal-close").addEventListener("click", closeDeleteModal);
  document.getElementById("delete-modal-cancel").addEventListener("click", closeDeleteModal);
  document.getElementById("delete-modal-confirm").addEventListener("click", confirmDeleteMedia);
  document.getElementById("delete-modal").addEventListener("click", (e) => {
    if (e.target && e.target.id === "delete-modal") {
      closeDeleteModal();
    }
  });

  document.getElementById("modal-close").addEventListener("click", closeRequestModal);
  document.getElementById("modal-cancel").addEventListener("click", closeRequestModal);
  document.getElementById("modal-submit").addEventListener("click", submitModalRequest);
  document.getElementById("request-modal").addEventListener("click", (e) => {
    if (e.target && e.target.id === "request-modal") {
      closeRequestModal();
    }
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      if (!document.getElementById("delete-modal").classList.contains("hidden")) {
        closeDeleteModal();
      } else if (!document.getElementById("request-modal").classList.contains("hidden")) {
        closeRequestModal();
      }
    }
  });

  function startDashboard() {
    hideAuthScreen();
    refreshHealth();
    loadRootFolders();
    loadReadyMedia();
    if (!state.dashboardStarted) {
      state.dashboardStarted = true;
      loadDiscoverFeed("trending-all");
      loadRequests();
      state.healthTimer = window.setInterval(refreshHealth, 30000);
    } else if (state.activeTab === "requests") {
      loadRequests();
    } else if (state.activeTab === "library") {
      loadLibrary();
    } else if (state.activeTab === "downloads") {
      loadDownloadsAndImports();
    } else if (state.activeTab === "settings") {
      loadSettings();
    } else {
      loadRequests();
      loadDiscoverFeed(state.currentFeed);
    }
  }

  async function bootstrapAuth() {
    try {
      const status = await api("/api/v1/auth/status");
      state.authEnabled = Boolean(status.auth_enabled);
      state.authenticated = Boolean(status.authenticated);
      if (state.authEnabled && !state.authenticated) {
        showAuthScreen();
        return;
      }
      startDashboard();
    } catch {
      startDashboard();
    }
  }

  const authForm = document.getElementById("auth-login-form");
  if (authForm) {
    authForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const userEl = document.getElementById("auth-username");
      const passEl = document.getElementById("auth-password");
      const submitBtn = document.getElementById("auth-submit");
      const errEl = document.getElementById("auth-error");
      if (errEl) {
        errEl.textContent = "";
        errEl.classList.add("hidden");
      }
      submitBtn.disabled = true;
      submitBtn.textContent = "Signing in...";
      try {
        await api("/api/v1/auth/login", {
          method: "POST",
          body: JSON.stringify({
            username: userEl.value.trim(),
            password: passEl.value,
          }),
        });
        passEl.value = "";
        state.authEnabled = true;
        state.authenticated = true;
        startDashboard();
      } catch (err) {
        showAuthScreen(err.message);
      } finally {
        submitBtn.disabled = false;
        submitBtn.textContent = "Sign In";
      }
    });
  }

  const logoutBtn = document.getElementById("btn-logout");
  if (logoutBtn) {
    logoutBtn.addEventListener("click", async () => {
      try {
        await api("/api/v1/auth/logout", { method: "POST" });
      } catch {
        // Proceed to locked UI regardless
      }
      state.authenticated = false;
      state.jellyfinUrl = "";
      showAuthScreen();
    });
  }

  // Initial load
  bootstrapAuth();
})();
