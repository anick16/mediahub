"""Safe post-download file importer (path containment, hardlinks, atomic moves/copies)."""

from __future__ import annotations

import errno
import logging
import os
import re
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from mediahub.db.repository import MediaRepository

logger = logging.getLogger(__name__)

VIDEO_EXTENSIONS: frozenset[str] = frozenset(
    {".mkv", ".mp4", ".avi", ".m4v", ".mov", ".ts", ".webm"}
)
SUBTITLE_EXTENSIONS: frozenset[str] = frozenset({".srt", ".ass", ".ssa", ".vtt"})
_SUB_LANG_CODES: dict[str, str] = {
    "eng": "en",
    "english": "en",
    "kor": "ko",
    "korean": "ko",
    "jpn": "ja",
    "japanese": "ja",
    "chi": "zh",
    "zho": "zh",
    "chinese": "zh",
    "spa": "es",
    "spanish": "es",
    "fre": "fr",
    "fra": "fr",
    "french": "fr",
    "ger": "de",
    "deu": "de",
    "german": "de",
    "ita": "it",
    "italian": "it",
    "por": "pt",
    "portuguese": "pt",
    "rus": "ru",
    "russian": "ru",
    "ara": "ar",
    "arabic": "ar",
    "hin": "hi",
    "hindi": "hi",
    "dut": "nl",
    "nld": "nl",
    "dutch": "nl",
    "pol": "pl",
    "polish": "pl",
    "swe": "sv",
    "swedish": "sv",
    "tur": "tr",
    "turkish": "tr",
    "vie": "vi",
    "vietnamese": "vi",
    "tha": "th",
    "thai": "th",
    "ind": "id",
    "indonesian": "id",
}
_SUB_SHORT_LANG_CODES: dict[str, str] = {
    "en": "en",
    "ko": "ko",
    "ja": "ja",
    "jp": "ja",
    "zh": "zh",
    "es": "es",
    "fr": "fr",
    "de": "de",
    "it": "it",
    "pt": "pt",
    "ru": "ru",
    "ar": "ar",
    "hi": "hi",
    "nl": "nl",
    "pl": "pl",
    "sv": "sv",
    "tr": "tr",
    "vi": "vi",
    "th": "th",
    "id": "id",
}
_SUB_MODIFIER_TAGS: frozenset[str] = frozenset({"forced", "sdh", "cc", "default"})
_SUB_DIR_NAMES: frozenset[str] = frozenset({"subs", "subtitles", "sub"})
_EPISODE_TAG_RE = re.compile(r"(?i)S(\d{1,2})E(\d{1,3})")
_SKIP_DIR_NAMES: frozenset[str] = frozenset(
    {"sample", "samples", "extras", "featurettes", "__macosx", ".git"}
)
_SAMPLE_FILE_RE = re.compile(r"(?i)(^|[._ -])sample([._ -]|$)")


class ImportErrorBase(Exception):
    """Base error for post-download import failures."""


class PathSafetyError(ImportErrorBase):
    """Raised when a source, symlink, or destination path violates containment rules."""


@dataclass(slots=True)
class ImportResult:
    source_path: str
    destination_path: str
    import_mode: str
    status: str
    source_inode: str
    source_size: int
    error_message: str = ""


class MediaImporter:
    """Safely discovers and imports downloaded media files into the Jellyfin library."""

    @staticmethod
    def translate_source_path(
        raw_path: str, downloads_root: Path, remote_prefix: str = ""
    ) -> Path:
        """Translate an optional remote container download path into local downloads_root."""
        if not raw_path or not raw_path.strip():
            raise ImportErrorBase("Download content path is empty")

        cleaned = raw_path.strip()
        prefix = remote_prefix.strip().rstrip("/")
        if prefix:
            if cleaned == prefix:
                return downloads_root
            if cleaned.startswith(prefix + "/"):
                rel = cleaned[len(prefix) + 1 :]
                return downloads_root / rel

        candidate = Path(cleaned)
        if not candidate.is_absolute():
            return downloads_root / candidate
        return candidate

    @staticmethod
    def validate_source_path(source: Path, downloads_root: Path) -> Path:
        """Ensure source path (after symlink resolution) stays strictly within downloads_root."""
        resolved_root = downloads_root.resolve()
        resolved_source = source.resolve()
        if not resolved_source.is_relative_to(resolved_root):
            raise PathSafetyError(
                f"Source path {source!s} resolves outside downloads_root {resolved_root!s}"
            )
        return resolved_source

    @staticmethod
    def validate_destination_path(relative_or_abs: Path, target_root: Path) -> Path:
        """Ensure destination path stays strictly inside target_root without traversal."""
        if ".." in relative_or_abs.parts:
            raise PathSafetyError(f"Path traversal ('..') is forbidden: {relative_or_abs!s}")

        resolved_root = target_root.resolve()
        if relative_or_abs.is_absolute():
            candidate = relative_or_abs.resolve()
        else:
            candidate = (resolved_root / relative_or_abs).resolve()

        if candidate == resolved_root or not candidate.is_relative_to(resolved_root):
            raise PathSafetyError(
                f"Destination path {relative_or_abs!s} resolves outside target_root {resolved_root!s}"
            )
        return candidate

    def discover_video_files(
        self, source: Path, downloads_root: Path, min_size_bytes: int = 0
    ) -> list[Path]:
        """Find importable video files inside a torrent file or directory safely."""
        safe_source = self.validate_source_path(source, downloads_root)
        resolved_root = downloads_root.resolve()

        if not safe_source.exists():
            raise ImportErrorBase(f"Source path does not exist: {safe_source}")

        if safe_source.is_file():
            if safe_source.suffix.lower() not in VIDEO_EXTENSIONS:
                return []
            if safe_source.stat().st_size < min_size_bytes:
                return []
            return [safe_source]

        discovered: list[Path] = []
        for dirpath, dirnames, filenames in os.walk(safe_source, followlinks=False):
            # Prune non-content / sample directories
            dirnames[:] = sorted(
                d
                for d in dirnames
                if d.lower() not in _SKIP_DIR_NAMES
                and not (Path(dirpath) / d).is_symlink()
            )
            for fname in sorted(filenames):
                fpath = Path(dirpath) / fname
                if fpath.is_symlink():
                    resolved_target = fpath.resolve()
                    if not resolved_target.is_relative_to(resolved_root):
                        logger.warning(
                            "Skipping escaping symlink in downloads",
                            extra={"symlink": str(fpath), "target": str(resolved_target)},
                        )
                        continue
                if fpath.suffix.lower() not in VIDEO_EXTENSIONS:
                    continue
                if _SAMPLE_FILE_RE.search(fpath.stem):
                    continue
                try:
                    size = fpath.stat().st_size
                except OSError:
                    continue
                if size < min_size_bytes:
                    continue
                discovered.append(fpath)

        discovered.sort(key=lambda p: str(p))
        return discovered

    @staticmethod
    def has_incomplete_files(source: Path) -> bool:
        """Return True if qBittorrent temporary .!qB files still exist under source."""
        if not source.exists():
            return False
        if source.is_file():
            return source.name.lower().endswith(".!qb")
        for dirpath, dirnames, filenames in os.walk(source, followlinks=False):
            dirnames[:] = [d for d in dirnames if not (Path(dirpath) / d).is_symlink()]
            for fname in filenames:
                if fname.lower().endswith(".!qb"):
                    return True
        return False

    @staticmethod
    def _atomic_hardlink(src: Path, dest: Path) -> None:
        tmp_path = dest.parent / f".mediahub-tmp-{uuid.uuid4().hex}{dest.suffix}"
        try:
            os.link(src, tmp_path)
            os.replace(tmp_path, dest)
        finally:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)

    @staticmethod
    def _atomic_temp_copy(
        src: Path, dest: Path, expected_size: int, *, remove_source: bool
    ) -> None:
        tmp_path = dest.parent / f".mediahub-tmp-{uuid.uuid4().hex}{dest.suffix}"
        try:
            with open(src, "rb") as f_src, open(tmp_path, "wb") as f_dst:
                shutil.copyfileobj(f_src, f_dst, length=1024 * 1024)
                f_dst.flush()
                os.fsync(f_dst.fileno())
            actual_size = tmp_path.stat().st_size
            if actual_size != expected_size:
                raise ImportErrorBase(
                    f"Copied size mismatch for {dest}: expected {expected_size}, got {actual_size}"
                )
            os.replace(tmp_path, dest)
        finally:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)

        if remove_source:
            src.unlink(missing_ok=True)

    def _record(
        self,
        repo: MediaRepository | None,
        result: ImportResult,
        *,
        download_id: int | None,
        media_item_id: int | None,
        episode_id: int | None,
    ) -> None:
        if repo is not None and media_item_id is not None:
            repo.record_import(
                download_id=download_id,
                media_item_id=media_item_id,
                episode_id=episode_id,
                source_path=result.source_path,
                source_inode=result.source_inode,
                source_size=result.source_size,
                destination_path=result.destination_path,
                import_mode=result.import_mode,
                status=result.status,
                error_message=result.error_message,
            )

    @staticmethod
    def _transfer_file(
        safe_src: Path,
        safe_dest: Path,
        src_stat: os.stat_result,
        *,
        is_seeding: bool,
        strategy: str,
    ) -> str:
        safe_dest.parent.mkdir(parents=True, exist_ok=True)
        dest_dir_stat = os.stat(safe_dest.parent)
        same_fs = src_stat.st_dev == dest_dir_stat.st_dev
        source_size = int(src_stat.st_size)

        if strategy == "copy":
            MediaImporter._atomic_temp_copy(safe_src, safe_dest, source_size, remove_source=False)
            return "copy"
        if strategy == "hardlink" or (strategy == "auto" and is_seeding):
            if same_fs:
                try:
                    MediaImporter._atomic_hardlink(safe_src, safe_dest)
                    return "hardlink"
                except OSError as exc:
                    if exc.errno != errno.EXDEV:
                        raise
                    logger.warning(
                        "EXDEV encountered during hardlink; falling back to atomic copy. "
                        "Verify downloads_root and media roots share one Docker volume mount.",
                        extra={"source": str(safe_src), "destination": str(safe_dest)},
                    )
                    MediaImporter._atomic_temp_copy(
                        safe_src, safe_dest, source_size, remove_source=False
                    )
                    return "copy"
            logger.warning(
                "Source and destination are on different filesystems; falling back to copy "
                "while seeding. Mount a shared /data parent volume to enable zero-copy hardlinks.",
                extra={"source": str(safe_src), "destination": str(safe_dest)},
            )
            MediaImporter._atomic_temp_copy(
                safe_src, safe_dest, source_size, remove_source=False
            )
            return "copy"
        if strategy == "move" or (strategy == "auto" and not is_seeding):
            if same_fs:
                try:
                    os.replace(safe_src, safe_dest)
                    return "move"
                except OSError as exc:
                    if exc.errno != errno.EXDEV:
                        raise
                    logger.warning(
                        "EXDEV encountered during atomic rename; falling back to copy+unlink move.",
                        extra={"source": str(safe_src), "destination": str(safe_dest)},
                    )
                    MediaImporter._atomic_temp_copy(
                        safe_src, safe_dest, source_size, remove_source=True
                    )
                    return "move"
            logger.warning(
                "Cross-filesystem move detected; performing staged atomic copy+unlink.",
                extra={"source": str(safe_src), "destination": str(safe_dest)},
            )
            MediaImporter._atomic_temp_copy(safe_src, safe_dest, source_size, remove_source=True)
            return "move"
        raise ValueError(f"Unsupported import_strategy: {strategy}")

    @staticmethod
    def _extract_subtitle_suffix(sub_path: Path, video_stem: str) -> str:
        """Return Jellyfin-compatible language/modifier suffix such as '.en' or '.en.forced'."""
        sub_stem = sub_path.stem
        v_lower = video_stem.lower()
        s_lower = sub_stem.lower()

        stripped_prefix = False
        if s_lower == v_lower:
            return ""
        if (
            s_lower.startswith(v_lower)
            and len(sub_stem) > len(video_stem)
            and sub_stem[len(video_stem)] in "._- "
        ):
            tail = sub_stem[len(video_stem) + 1 :]
            stripped_prefix = True
        else:
            tail = sub_stem

        tokens = [t.lower() for t in re.split(r"[._\-\s()\[\]]+", tail) if t]
        if not tokens:
            return ""

        modifiers: list[str] = []
        for tok in tokens:
            if tok in _SUB_MODIFIER_TAGS and tok not in modifiers:
                modifiers.append(tok)

        lang_code: str | None = None
        for tok in reversed(tokens):
            if tok in _SUB_LANG_CODES:
                lang_code = _SUB_LANG_CODES[tok]
                break

        if lang_code is None:
            candidate_tokens = (
                tokens if stripped_prefix else [t for t in tokens[-2:] if not t.isdigit()]
            )
            for tok in reversed(candidate_tokens):
                if tok in _SUB_SHORT_LANG_CODES:
                    lang_code = _SUB_SHORT_LANG_CODES[tok]
                    break

        parts: list[str] = []
        if lang_code:
            parts.append(lang_code)
        parts.extend(modifiers)
        return ("." + ".".join(parts)) if parts else ""

    def import_sidecar_subtitles(
        self,
        video_src: Path,
        video_dest: Path,
        *,
        downloads_root: Path,
        target_root: Path,
        is_seeding: bool,
        strategy: str = "auto",
        allow_overwrite: bool = False,
    ) -> list[Path]:
        """Discover and import bundled sidecar subtitles alongside an imported video."""
        safe_video_src = self.validate_source_path(video_src, downloads_root)
        safe_video_dest = self.validate_destination_path(video_dest, target_root)
        resolved_downloads_root = downloads_root.resolve()
        parent_dir = safe_video_src.parent
        if not parent_dir.exists() or not parent_dir.is_dir():
            return []

        loose_mode = parent_dir == resolved_downloads_root
        sibling_videos = 0
        for entry in parent_dir.iterdir():
            if entry.is_file() and entry.suffix.lower() in VIDEO_EXTENSIONS:
                if not _SAMPLE_FILE_RE.search(entry.stem):
                    sibling_videos += 1
        multi_video_dir = loose_mode or sibling_videos > 1

        ep_match = _EPISODE_TAG_RE.search(safe_video_src.stem)
        ep_key = (int(ep_match.group(1)), int(ep_match.group(2))) if ep_match else None
        vid_stem_lower = safe_video_src.stem.lower()

        def _matches_video(candidate: Path) -> bool:
            if not multi_video_dir:
                return True
            cand_lower = candidate.stem.lower()
            if cand_lower == vid_stem_lower or (
                cand_lower.startswith(vid_stem_lower)
                and len(candidate.stem) > len(safe_video_src.stem)
                and candidate.stem[len(safe_video_src.stem)] in "._- "
            ):
                return True
            parent_lower = candidate.parent.name.lower()
            if parent_lower == vid_stem_lower or parent_lower.startswith(vid_stem_lower):
                return True
            if ep_key is not None:
                for text in (candidate.stem, candidate.parent.name):
                    m = _EPISODE_TAG_RE.search(text)
                    if m and (int(m.group(1)), int(m.group(2))) == ep_key:
                        return True
            return False

        def _safe_sub(candidate: Path) -> Path | None:
            if candidate.suffix.lower() not in SUBTITLE_EXTENSIONS:
                return None
            if candidate.is_symlink():
                target = candidate.resolve()
                if not target.is_relative_to(resolved_downloads_root):
                    logger.warning(
                        "Skipping escaping subtitle symlink in downloads",
                        extra={"symlink": str(candidate), "target": str(target)},
                    )
                    return None
            try:
                resolved = self.validate_source_path(candidate, downloads_root)
            except PathSafetyError:
                return None
            return resolved if resolved.is_file() else None

        sub_candidates: list[Path] = []
        seen_srcs: set[Path] = set()
        for entry in sorted(parent_dir.iterdir(), key=lambda p: p.name):
            if entry.is_dir():
                continue
            safe_sub = _safe_sub(entry)
            if safe_sub is not None and safe_sub not in seen_srcs and _matches_video(entry):
                seen_srcs.add(safe_sub)
                sub_candidates.append(safe_sub)

        if not loose_mode:
            for entry in sorted(parent_dir.iterdir(), key=lambda p: p.name):
                if (
                    entry.is_dir()
                    and not entry.is_symlink()
                    and entry.name.lower() in _SUB_DIR_NAMES
                ):
                    for dirpath, dirnames, filenames in os.walk(entry, followlinks=False):
                        dirnames[:] = sorted(
                            d
                            for d in dirnames
                            if d.lower() not in _SKIP_DIR_NAMES
                            and not (Path(dirpath) / d).is_symlink()
                        )
                        for fname in sorted(filenames):
                            fpath = Path(dirpath) / fname
                            safe_sub = _safe_sub(fpath)
                            if (
                                safe_sub is not None
                                and safe_sub not in seen_srcs
                                and _matches_video(fpath)
                            ):
                                seen_srcs.add(safe_sub)
                                sub_candidates.append(safe_sub)

        imported_paths: list[Path] = []
        used_dests: set[Path] = set()
        for safe_sub in sub_candidates:
            tag_suffix = self._extract_subtitle_suffix(safe_sub, safe_video_src.stem)
            ext = safe_sub.suffix.lower()
            candidate_dest = safe_video_dest.parent / f"{safe_video_dest.stem}{tag_suffix}{ext}"
            if candidate_dest in used_dests:
                idx = 2
                while True:
                    alt = safe_video_dest.parent / f"{safe_video_dest.stem}{tag_suffix}.{idx}{ext}"
                    if alt not in used_dests:
                        candidate_dest = alt
                        break
                    idx += 1

            safe_dest_sub = self.validate_destination_path(candidate_dest, target_root)
            used_dests.add(safe_dest_sub)
            sub_stat = os.stat(safe_sub)

            if safe_dest_sub.exists():
                dst_stat = os.stat(safe_dest_sub)
                if (dst_stat.st_dev, dst_stat.st_ino) == (sub_stat.st_dev, sub_stat.st_ino):
                    continue
                if not allow_overwrite:
                    continue

            self._transfer_file(
                safe_sub,
                safe_dest_sub,
                sub_stat,
                is_seeding=is_seeding,
                strategy=strategy,
            )
            imported_paths.append(safe_dest_sub)

        if imported_paths:
            logger.info(
                "Imported sidecar subtitles",
                extra={
                    "video": str(safe_video_dest),
                    "count": len(imported_paths),
                },
            )
        return imported_paths

    def import_file(
        self,
        src: Path,
        dest: Path,
        *,
        downloads_root: Path,
        target_root: Path,
        is_seeding: bool,
        strategy: str = "auto",
        allow_overwrite: bool = False,
        repo: MediaRepository | None = None,
        download_id: int | None = None,
        media_item_id: int | None = None,
        episode_id: int | None = None,
    ) -> ImportResult:
        """Import a single verified video file safely via hardlink, atomic move, or atomic copy."""
        safe_src = self.validate_source_path(src, downloads_root)
        safe_dest = self.validate_destination_path(dest, target_root)

        if not safe_src.exists() or not safe_src.is_file():
            raise ImportErrorBase(f"Source file missing or not a regular file: {safe_src}")

        src_stat = os.stat(safe_src)
        source_inode = f"{src_stat.st_dev}:{src_stat.st_ino}"
        source_size = int(src_stat.st_size)

        # Idempotency checks
        if safe_dest.exists():
            dst_stat = os.stat(safe_dest)
            if (dst_stat.st_dev, dst_stat.st_ino) == (src_stat.st_dev, src_stat.st_ino):
                res = ImportResult(
                    source_path=str(safe_src),
                    destination_path=str(safe_dest),
                    import_mode="skipped_existing",
                    status="skipped",
                    source_inode=source_inode,
                    source_size=source_size,
                )
                self._record(
                    repo,
                    res,
                    download_id=download_id,
                    media_item_id=media_item_id,
                    episode_id=episode_id,
                )
                return res

            if repo is not None:
                if repo.find_successful_import(str(safe_src), str(safe_dest)) or (
                    repo.find_successful_import_by_inode(source_inode, str(safe_dest))
                ):
                    return ImportResult(
                        source_path=str(safe_src),
                        destination_path=str(safe_dest),
                        import_mode="skipped_existing",
                        status="skipped",
                        source_inode=source_inode,
                        source_size=source_size,
                    )

            if not allow_overwrite:
                logger.warning(
                    "Destination already exists and allow_overwrite is false; skipping",
                    extra={"source": str(safe_src), "destination": str(safe_dest)},
                )
                res = ImportResult(
                    source_path=str(safe_src),
                    destination_path=str(safe_dest),
                    import_mode="skipped_existing",
                    status="skipped",
                    source_inode=source_inode,
                    source_size=source_size,
                )
                self._record(
                    repo,
                    res,
                    download_id=download_id,
                    media_item_id=media_item_id,
                    episode_id=episode_id,
                )
                return res

        chosen_mode = self._transfer_file(
            safe_src,
            safe_dest,
            src_stat,
            is_seeding=is_seeding,
            strategy=strategy,
        )

        result = ImportResult(
            source_path=str(safe_src),
            destination_path=str(safe_dest),
            import_mode=chosen_mode,
            status="succeeded",
            source_inode=source_inode,
            source_size=source_size,
        )
        self._record(
            repo,
            result,
            download_id=download_id,
            media_item_id=media_item_id,
            episode_id=episode_id,
        )
        logger.info(
            "Imported media file",
            extra={
                "source": result.source_path,
                "destination": result.destination_path,
                "mode": result.import_mode,
                "size": result.source_size,
            },
        )
        return result

    def delete_media_files(
        self, file_paths: list[Path], allowed_roots: list[Path]
    ) -> dict[str, list[str]]:
        """Safely delete media files, matching sidecars, and empty leaf folders inside allowed_roots."""
        resolved_roots: list[Path] = []
        seen_roots: set[Path] = set()
        for root in allowed_roots:
            if not str(root).strip():
                continue
            r = root.resolve()
            if r not in seen_roots:
                seen_roots.add(r)
                resolved_roots.append(r)

        if not resolved_roots:
            raise PathSafetyError("No allowed media root folders configured for deletion")

        deleted_files: list[str] = []
        deleted_dirs: list[str] = []
        warnings: list[str] = []
        seen_deleted_files: set[Path] = set()
        seen_deleted_dirs: set[Path] = set()

        def _find_owning_root(path_to_check: Path, *, is_symlink: bool) -> Path | None:
            if ".." in path_to_check.parts:
                return None
            check_target = (
                (path_to_check.parent.resolve() / path_to_check.name)
                if is_symlink
                else path_to_check.resolve()
            )
            best: Path | None = None
            for r in resolved_roots:
                if check_target != r and check_target.is_relative_to(r):
                    if best is None or len(str(r)) > len(str(best)):
                        best = r
            return best

        for raw_path in file_paths:
            if ".." in raw_path.parts:
                raise PathSafetyError(f"Path traversal ('..') is forbidden: {raw_path!s}")

            is_link = raw_path.is_symlink()
            owning_root = _find_owning_root(raw_path, is_symlink=is_link)
            if owning_root is None:
                raise PathSafetyError(
                    f"Deletion path {raw_path!s} is outside configured library roots"
                )

            if not raw_path.exists() and not is_link:
                warnings.append(f"File already missing on disk: {raw_path}")
                continue

            if raw_path.is_dir() and not is_link:
                raise PathSafetyError(f"Refusing recursive directory deletion: {raw_path!s}")

            raw_path.unlink()
            if raw_path not in seen_deleted_files:
                seen_deleted_files.add(raw_path)
                deleted_files.append(str(raw_path))

            # Clean matching sidecar subtitle files alongside the deleted video
            parent_dir = raw_path.parent
            stem_lower = raw_path.stem.lower()
            if parent_dir.exists() and parent_dir.is_dir():
                for sib in sorted(parent_dir.iterdir(), key=lambda p: p.name):
                    if sib.is_dir() and not sib.is_symlink():
                        continue
                    if sib.suffix.lower() not in SUBTITLE_EXTENSIONS:
                        continue
                    sib_stem = sib.stem.lower()
                    if sib_stem != stem_lower and not sib_stem.startswith(f"{stem_lower}."):
                        continue
                    sib_owner = _find_owning_root(sib, is_symlink=sib.is_symlink())
                    if sib_owner is None:
                        continue
                    sib.unlink()
                    if sib not in seen_deleted_files:
                        seen_deleted_files.add(sib)
                        deleted_files.append(str(sib))

            # Remove up to 2 empty leaf directories (e.g. Season dir -> Series dir, or Movie dir)
            cur = parent_dir
            for _ in range(2):
                cur_resolved = cur.resolve()
                if cur_resolved == owning_root or not cur_resolved.is_relative_to(owning_root):
                    break
                if not cur.is_dir() or cur.is_symlink():
                    break
                try:
                    if any(cur.iterdir()):
                        break
                    cur.rmdir()
                    if cur not in seen_deleted_dirs:
                        seen_deleted_dirs.add(cur)
                        deleted_dirs.append(str(cur))
                except OSError:
                    break
                cur = cur.parent

        return {
            "deleted_files": deleted_files,
            "deleted_dirs": deleted_dirs,
            "warnings": warnings,
        }
