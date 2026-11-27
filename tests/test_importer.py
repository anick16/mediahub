"""Tests for safe file importer: path security, hardlinks, cross-fs fallback, and idempotency."""

from __future__ import annotations

import errno
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from mediahub.db.repository import MediaRepository
from mediahub.services.importer import ImportErrorBase, MediaImporter, PathSafetyError


def _create_media_row(repo: MediaRepository, title: str = "Test Movie") -> int:
    row = repo.upsert_media_item(
        media_type="movie",
        tmdb_id=999111,
        title=title,
        year=2024,
    )
    return int(row["id"])


def test_path_traversal_and_escaping_symlinks_rejected(
    media_dirs: dict[str, Path],
) -> None:
    importer = MediaImporter()
    downloads = media_dirs["downloads"]
    movies = media_dirs["movies"]
    outside_file = media_dirs["root"] / "secret.mkv"
    outside_file.write_bytes(b"secret-video-data")

    # Relative '..' escape from downloads_root
    with pytest.raises(PathSafetyError):
        importer.validate_source_path(downloads / ".." / "secret.mkv", downloads)

    # Symlink inside downloads pointing outside downloads_root
    symlink_src = downloads / "evil-link.mkv"
    symlink_src.symlink_to(outside_file)
    with pytest.raises(PathSafetyError):
        importer.validate_source_path(symlink_src, downloads)

    # Destination '..' traversal rejected
    with pytest.raises(PathSafetyError):
        importer.validate_destination_path(Path("../outside.mkv"), movies)


def test_discover_video_files_filters_samples_and_non_video(
    media_dirs: dict[str, Path],
) -> None:
    importer = MediaImporter()
    downloads = media_dirs["downloads"]
    release_dir = downloads / "Dune.Part.Two.2024.1080p"
    (release_dir / "Sample").mkdir(parents=True)
    (release_dir / "Sample" / "dune-sample.mkv").write_bytes(b"sample")
    (release_dir / "movie.sample.mkv").write_bytes(b"sample2")
    (release_dir / "readme.nfo").write_text("info")
    main_file = release_dir / "Dune.Part.Two.2024.1080p.mkv"
    main_file.write_bytes(b"real-movie-bytes")

    # Also drop an escaping symlink inside the torrent folder
    outside = media_dirs["root"] / "outside.mkv"
    outside.write_bytes(b"outside")
    (release_dir / "escape.mkv").symlink_to(outside)

    files = importer.discover_video_files(release_dir, downloads, min_size_bytes=5)
    assert files == [main_file.resolve()]


def test_same_filesystem_hardlink_when_seeding(
    media_dirs: dict[str, Path], repo: MediaRepository
) -> None:
    importer = MediaImporter()
    downloads = media_dirs["downloads"]
    movies = media_dirs["movies"]
    media_id = _create_media_row(repo)

    src = downloads / "Inception.2010.1080p.mkv"
    src.write_bytes(b"inception-movie-payload" * 100)
    dest = movies / "Inception (2010)" / "Inception (2010) - 1080p.mkv"

    result = importer.import_file(
        src,
        dest,
        downloads_root=downloads,
        target_root=movies,
        is_seeding=True,
        strategy="auto",
        repo=repo,
        media_item_id=media_id,
    )

    assert result.import_mode == "hardlink"
    assert result.status == "succeeded"
    assert src.exists()
    assert dest.exists()
    assert os.stat(src).st_ino == os.stat(dest).st_ino
    assert os.stat(src).st_nlink == 2


def test_same_filesystem_atomic_move_when_not_seeding(
    media_dirs: dict[str, Path], repo: MediaRepository
) -> None:
    importer = MediaImporter()
    downloads = media_dirs["downloads"]
    movies = media_dirs["movies"]
    media_id = _create_media_row(repo)

    src = downloads / "Interstellar.2014.1080p.mkv"
    src.write_bytes(b"interstellar-payload")
    src_inode = os.stat(src).st_ino
    dest = movies / "Interstellar (2014)" / "Interstellar (2014) - 1080p.mkv"

    result = importer.import_file(
        src,
        dest,
        downloads_root=downloads,
        target_root=movies,
        is_seeding=False,
        strategy="auto",
        repo=repo,
        media_item_id=media_id,
    )

    assert result.import_mode == "move"
    assert result.status == "succeeded"
    assert not src.exists()
    assert dest.exists()
    assert os.stat(dest).st_ino == src_inode


def test_cross_filesystem_st_dev_mismatch_and_exdev_fallback(
    media_dirs: dict[str, Path],
    repo: MediaRepository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    importer = MediaImporter()
    downloads = media_dirs["downloads"]
    movies = media_dirs["movies"]
    media_id = _create_media_row(repo)

    # Case 1: st_dev differs while seeding -> copy preserving source
    src_seed = downloads / "SeededCross.mkv"
    src_seed.write_bytes(b"cross-fs-seeding-bytes")
    dest_seed = movies / "SeededCross (2024)" / "SeededCross (2024) - 1080p.mkv"

    real_stat = os.stat
    movies_resolved = str(movies.resolve())

    def fake_stat(path: object, *args: object, **kwargs: object) -> os.stat_result | SimpleNamespace:
        res = real_stat(path, *args, **kwargs)  # type: ignore[arg-type]
        p_str = str(path)
        if p_str.startswith(movies_resolved):
            return SimpleNamespace(
                st_dev=res.st_dev + 999,
                st_ino=res.st_ino,
                st_size=res.st_size,
                st_nlink=res.st_nlink,
                st_mode=res.st_mode,
            )
        return res

    monkeypatch.setattr(os, "stat", fake_stat)
    res_copy = importer.import_file(
        src_seed,
        dest_seed,
        downloads_root=downloads,
        target_root=movies,
        is_seeding=True,
        strategy="auto",
        repo=repo,
        media_item_id=media_id,
    )
    assert res_copy.import_mode == "copy"
    assert src_seed.exists()
    assert dest_seed.read_bytes() == b"cross-fs-seeding-bytes"
    assert not list(dest_seed.parent.glob(".mediahub-tmp-*"))

    monkeypatch.undo()

    # Case 2: os.replace raises EXDEV when not seeding -> atomic temp-copy + unlink
    src_move = downloads / "MoveCross.mkv"
    src_move.write_bytes(b"cross-fs-move-bytes")
    dest_move = movies / "MoveCross (2024)" / "MoveCross (2024) - 1080p.mkv"

    real_replace = os.replace
    src_move_resolved = src_move.resolve()

    def fake_replace(a: os.PathLike[str] | str, b: os.PathLike[str] | str) -> None:
        if Path(a) == src_move_resolved:
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        real_replace(a, b)

    monkeypatch.setattr(os, "replace", fake_replace)
    res_move = importer.import_file(
        src_move,
        dest_move,
        downloads_root=downloads,
        target_root=movies,
        is_seeding=False,
        strategy="auto",
        repo=repo,
        media_item_id=media_id,
    )
    assert res_move.import_mode == "move"
    assert not src_move.exists()
    assert dest_move.read_bytes() == b"cross-fs-move-bytes"
    assert not list(dest_move.parent.glob(".mediahub-tmp-*"))


def test_import_idempotency_and_failed_copy_cleanup(
    media_dirs: dict[str, Path],
    repo: MediaRepository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    importer = MediaImporter()
    downloads = media_dirs["downloads"]
    movies = media_dirs["movies"]
    media_id = _create_media_row(repo)

    src = downloads / "Idempotent.mkv"
    src.write_bytes(b"idempotent-data")
    dest = movies / "Idempotent (2024)" / "Idempotent (2024) - 1080p.mkv"

    first = importer.import_file(
        src,
        dest,
        downloads_root=downloads,
        target_root=movies,
        is_seeding=True,
        repo=repo,
        media_item_id=media_id,
    )
    second = importer.import_file(
        src,
        dest,
        downloads_root=downloads,
        target_root=movies,
        is_seeding=True,
        repo=repo,
        media_item_id=media_id,
    )
    assert first.status == "succeeded"
    assert second.import_mode == "skipped_existing"
    assert second.status == "skipped"

    # Simulated copy failure cleans up .mediahub-tmp-* and preserves source
    src_fail = downloads / "BrokenCopy.mkv"
    src_fail.write_bytes(b"must-survive")
    dest_fail = movies / "BrokenCopy (2024)" / "BrokenCopy (2024) - 1080p.mkv"

    def fail_copy(*_args: object, **_kwargs: object) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr("shutil.copyfileobj", fail_copy)
    with pytest.raises(OSError):
        importer.import_file(
            src_fail,
            dest_fail,
            downloads_root=downloads,
            target_root=movies,
            is_seeding=False,
            strategy="copy",
        )
    assert src_fail.exists()
    assert not dest_fail.exists()
    assert not list(dest_fail.parent.glob(".mediahub-tmp-*"))

    # Missing source raises ImportErrorBase
    with pytest.raises(ImportErrorBase):
        importer.import_file(
            downloads / "nonexistent.mkv",
            dest_fail,
            downloads_root=downloads,
            target_root=movies,
            is_seeding=False,
        )


def test_import_sidecar_subtitles_and_multi_episode_isolation(
    media_dirs: dict[str, Path], tmp_path: Path
) -> None:
    importer = MediaImporter()
    downloads = media_dirs["downloads"]
    movies = media_dirs["movies"]
    tv = media_dirs["tv"]

    # 1. Single movie folder with sibling sub, Subs/ subfolder, and escaping symlink
    movie_dir = downloads / "Parasite.2019.1080p"
    movie_dir.mkdir()
    movie_src = movie_dir / "Parasite.2019.1080p.mkv"
    movie_src.write_bytes(b"movie-data")
    sub_ko = movie_dir / "Parasite.2019.1080p.ko.srt"
    sub_ko.write_text("1\n00:00:01,000 --> 00:00:02,000\n안녕\n", encoding="utf-8")

    subs_dir = movie_dir / "Subs"
    subs_dir.mkdir()
    sub_en = subs_dir / "2_English.srt"
    sub_en.write_text("1\n00:00:01,000 --> 00:00:02,000\nHello\n", encoding="utf-8")
    sub_en_forced = subs_dir / "3_English.forced.srt"
    sub_en_forced.write_text("1\n00:00:01,000 --> 00:00:02,000\nSign\n", encoding="utf-8")

    outside_secret = tmp_path / "outside.srt"
    outside_secret.write_text("secret", encoding="utf-8")
    (subs_dir / "escape.srt").symlink_to(outside_secret)

    movie_dest = movies / "Parasite (2019)" / "Parasite (2019) - 1080p.mkv"
    movie_dest.parent.mkdir(parents=True, exist_ok=True)
    movie_dest.write_bytes(b"movie-data")

    imported_subs = importer.import_sidecar_subtitles(
        movie_src,
        movie_dest,
        downloads_root=downloads,
        target_root=movies,
        is_seeding=True,
        strategy="auto",
    )
    imported_names = {p.name for p in imported_subs}
    assert imported_names == {
        "Parasite (2019) - 1080p.ko.srt",
        "Parasite (2019) - 1080p.en.srt",
        "Parasite (2019) - 1080p.en.forced.srt",
    }
    assert os.stat(movie_dest.parent / "Parasite (2019) - 1080p.en.srt").st_ino == os.stat(sub_en).st_ino
    assert not any("escape" in p.name for p in movie_dest.parent.iterdir())

    # Idempotent re-run creates no duplicates
    assert (
        importer.import_sidecar_subtitles(
            movie_src,
            movie_dest,
            downloads_root=downloads,
            target_root=movies,
            is_seeding=True,
            strategy="auto",
        )
        == []
    )

    # 2. Season pack folder isolates subtitles per episode
    pack_dir = downloads / "Show.S01.1080p"
    pack_dir.mkdir()
    ep1_src = pack_dir / "Show.S01E01.1080p.mkv"
    ep2_src = pack_dir / "Show.S01E02.1080p.mkv"
    ep1_src.write_bytes(b"ep1")
    ep2_src.write_bytes(b"ep2")
    (pack_dir / "Show.S01E01.1080p.en.srt").write_text("ep1 en", encoding="utf-8")
    (pack_dir / "Show.S01E02.1080p.en.srt").write_text("ep2 en", encoding="utf-8")
    ep1_sub_dir = pack_dir / "Subs" / "Show.S01E01"
    ep1_sub_dir.mkdir(parents=True)
    (ep1_sub_dir / "2_Korean.srt").write_text("ep1 ko", encoding="utf-8")

    ep1_dest = tv / "Show" / "Season 01" / "Show - S01E01.mkv"
    ep1_dest.parent.mkdir(parents=True, exist_ok=True)
    ep1_dest.write_bytes(b"ep1")

    ep1_subs = importer.import_sidecar_subtitles(
        ep1_src,
        ep1_dest,
        downloads_root=downloads,
        target_root=tv,
        is_seeding=True,
        strategy="auto",
    )
    assert {p.name for p in ep1_subs} == {"Show - S01E01.en.srt", "Show - S01E01.ko.srt"}
    assert (ep1_dest.parent / "Show - S01E01.en.srt").read_text(encoding="utf-8") == "ep1 en"


def test_delete_media_files_sidecars_empty_dir_and_path_safety(
    media_dirs: dict[str, Path], tmp_path: Path
) -> None:
    importer = MediaImporter()
    movies = media_dirs["movies"]
    kids_movies = media_dirs["root"] / "media" / "kids_movies"
    kids_movies.mkdir(parents=True, exist_ok=True)

    # 1. Movie + matching sidecar subtitles inside an allowed extra root
    movie_dir = kids_movies / "Finding Nemo (2003)"
    movie_dir.mkdir(parents=True)
    video = movie_dir / "Finding Nemo (2003) - 1080p.mkv"
    sub_en = movie_dir / "Finding Nemo (2003) - 1080p.en.srt"
    sub_exact = movie_dir / "Finding Nemo (2003) - 1080p.vtt"
    unrelated = movie_dir / "Finding Nemo (2003) - 1080p.nfo"
    video.write_bytes(b"video-bytes")
    sub_en.write_text("sub en", encoding="utf-8")
    sub_exact.write_text("sub vtt", encoding="utf-8")
    unrelated.write_text("keep-only-when-nonempty", encoding="utf-8")

    # Remove unrelated file to verify empty leaf folder cleanup
    unrelated.unlink()

    res = importer.delete_media_files([video], [movies, kids_movies])
    assert set(res["deleted_files"]) == {str(video), str(sub_en), str(sub_exact)}
    assert res["deleted_dirs"] == [str(movie_dir)]
    assert not video.exists()
    assert not sub_en.exists()
    assert not movie_dir.exists()
    assert kids_movies.exists()

    # 2. Shared non-empty parent directory is preserved
    shared_dir = movies / "Shared Folder"
    shared_dir.mkdir(parents=True)
    m1 = shared_dir / "MovieA.mkv"
    m2 = shared_dir / "MovieB.mkv"
    m1.write_bytes(b"a")
    m2.write_bytes(b"b")
    res_shared = importer.delete_media_files([m1], [movies])
    assert res_shared["deleted_files"] == [str(m1)]
    assert res_shared["deleted_dirs"] == []
    assert shared_dir.exists()
    assert m2.exists()

    # 3. Missing file produces warning without failing
    missing_file = movies / "Missing (2020)" / "Missing.mkv"
    res_missing = importer.delete_media_files([missing_file], [movies])
    assert res_missing["deleted_files"] == []
    assert any("already missing" in w for w in res_missing["warnings"])

    # 4. Path outside allowed roots and root directory itself are rejected
    outside = tmp_path / "secret.mkv"
    outside.write_bytes(b"no")
    with pytest.raises(PathSafetyError):
        importer.delete_media_files([outside], [movies, kids_movies])

    with pytest.raises(PathSafetyError):
        importer.delete_media_files([kids_movies], [movies, kids_movies])
