import json
import os

import pytest

from spotify_dl import sync
from spotify_dl.resolver import evaluate_candidates
from spotify_dl.sync import (
    apply_manual_decision,
    audit_match_decisions,
    classify_sync_actions,
    get_verified_cache_entry,
    load_manifest,
    record_download_outcome,
)


def decision(status="verified"):
    result = evaluate_candidates(
        {
            "spotify_id": "spotify-id",
            "name": "Track",
            "artist": "Artist",
            "album": "Album",
            "duration_ms": 180_000,
        },
        [
            {
                "videoId": "video-id",
                "title": "Track",
                "artists": [{"name": "Artist"}],
                "duration_seconds": 180,
            }
        ],
    )
    result["status"] = status
    return result


def test_load_manifest_migrates_match_contract(tmp_path):
    (tmp_path / ".spotify_dl_manifest.json").write_text(
        json.dumps({"version": 1, "cache": {}, "playlists": {}}),
        encoding="utf-8",
    )

    manifest = load_manifest(tmp_path)

    assert manifest["version"] == 2
    assert manifest["matches"] == {}
    assert manifest["playlist_url_cache"] == {}


def test_verified_or_manual_cache_entry_is_available():
    for status in ("verified", "manual"):
        entry = {
            "filename": "Artist - Track.mp3",
            "youtube_video_id": "video-id",
            "match": decision(status),
        }
        manifest = {"cache": {"spotify-id": entry}, "matches": {}}

        assert get_verified_cache_entry(manifest, "spotify-id") == entry


def test_unsafe_or_legacy_cache_entry_falls_back_as_unavailable():
    for entry in (
        {"filename": "legacy.mp3"},
        {"filename": "rejected.mp3", "match": decision("rejected")},
        {"filename": "ambiguous.mp3", "match": decision("ambiguous")},
    ):
        manifest = {"cache": {"spotify-id": entry}, "matches": {}}

        assert get_verified_cache_entry(manifest, "spotify-id") is None


def test_rejected_track_is_reconsidered_on_a_later_sync(tmp_path):
    cache_dir = tmp_path / ".cache"
    playlist_dir = tmp_path / "Playlist"
    cache_dir.mkdir()
    playlist_dir.mkdir()
    (cache_dir / "unsafe.mp3").write_text("opaque", encoding="utf-8")
    manifest = {
        "cache": {
            "spotify-id": {
                "filename": "unsafe.mp3",
                "match": decision("rejected"),
            }
        },
        "matches": {},
    }

    actions = classify_sync_actions(
        {"spotify-id"},
        {"spotify-id"},
        manifest,
        cache_dir,
        playlist_dir,
    )

    assert actions["needs_download"] == ["spotify-id"]
    assert actions["needs_copy"] == []


def test_verified_track_is_copied_only_when_playlist_file_is_missing(tmp_path):
    cache_dir = tmp_path / ".cache"
    playlist_dir = tmp_path / "Playlist"
    cache_dir.mkdir()
    playlist_dir.mkdir()
    (cache_dir / "verified.mp3").write_text("audio", encoding="utf-8")
    manifest = {
        "cache": {
            "spotify-id": {
                "filename": "verified.mp3",
                "youtube_video_id": "video-id",
                "match": decision("verified"),
            }
        },
        "matches": {},
    }

    missing = classify_sync_actions(
        {"spotify-id"}, {"spotify-id"}, manifest, cache_dir, playlist_dir
    )
    assert missing["needs_copy"] == ["spotify-id"]

    (playlist_dir / "verified.mp3").write_text("audio", encoding="utf-8")
    present = classify_sync_actions(
        {"spotify-id"}, {"spotify-id"}, manifest, cache_dir, playlist_dir
    )
    assert present["needs_copy"] == []
    assert present["needs_download"] == []


def test_preview_clip_cached_for_analysis_is_not_copied_into_a_playlist(tmp_path):
    cache_dir = tmp_path / ".cache"
    playlist_dir = tmp_path / "Playlist"
    cache_dir.mkdir()
    playlist_dir.mkdir()
    preview = decision()
    preview["resolution_method"] = "spotify_embed_preview"
    preview["source"]["provider"] = "spotify_embed"
    preview["source"]["video_id"] = "spotify-preview:clip"
    soundcloud = decision()
    soundcloud["resolution_method"] = "soundcloud_isrc"
    soundcloud["source"]["video_id"] = "soundcloud:whole"
    manifest = {
        "cache": {
            "clip": {
                "filename": "spotify-preview-clip.mp3",
                "source_id": "spotify-preview:clip",
                "match": preview,
            },
            "whole": {
                "filename": "soundcloud-whole.mp3",
                "source_id": "soundcloud:whole",
                "match": soundcloud,
            },
        },
        "matches": {"clip": preview, "whole": soundcloud},
    }
    for entry in manifest["cache"].values():
        (cache_dir / entry["filename"]).write_text("audio")

    actions = classify_sync_actions(
        {"clip": {}, "whole": {}}, {}, manifest, cache_dir, playlist_dir
    )

    assert actions["needs_copy"] == ["whole"]
    assert actions["needs_download"] == []
    assert actions["to_add"] == {"whole"}


def test_manual_rejection_invalidates_previously_verified_cache():
    entry = {"filename": "track.mp3", "match": decision("verified")}
    manifest = {
        "cache": {"spotify-id": entry},
        "matches": {"spotify-id": entry["match"]},
    }

    apply_manual_decision(manifest, "spotify-id", decision("rejected"))

    assert entry["match_status"] == "rejected"
    assert get_verified_cache_entry(manifest, "spotify-id") is None


def test_changed_manual_source_cannot_relabel_existing_audio():
    entry = {"filename": "track.mp3", "match": decision("verified")}
    manifest = {
        "cache": {"spotify-id": entry},
        "matches": {"spotify-id": entry["match"]},
    }
    manual = decision("manual")
    manual["source"]["video_id"] = "different-video"

    apply_manual_decision(manifest, "spotify-id", manual)

    assert entry["match_status"] == "stale"
    assert get_verified_cache_entry(manifest, "spotify-id") is None


def test_manual_approval_does_not_bless_a_file_of_unrecorded_origin():
    approved = decision()
    entry = {
        "filename": "Artist - Track.mp3",
        "reconciled": True,
        "match_status": "verified",
        "match": approved,
    }
    manifest = {"cache": {"spotify-id": entry}, "matches": {"spotify-id": approved}}

    apply_manual_decision(manifest, "spotify-id", decision("manual"))

    assert entry["match_status"] == "stale"
    assert get_verified_cache_entry(manifest, "spotify-id") is None


def test_same_source_manual_approval_keeps_existing_audio_available():
    entry = {
        "filename": "track.mp3",
        "youtube_video_id": "video-id",
        "match": decision("verified"),
    }
    manifest = {
        "cache": {"spotify-id": entry},
        "matches": {"spotify-id": entry["match"]},
    }
    manual = decision("manual")

    apply_manual_decision(manifest, "spotify-id", manual)

    assert entry["match_status"] == "manual"
    assert get_verified_cache_entry(manifest, "spotify-id") is entry


def test_failed_source_change_keeps_old_file_without_approving_it(
    monkeypatch, tmp_path
):
    cache_dir = tmp_path / ".cache"
    cache_dir.mkdir()
    existing = cache_dir / "Artist - Track.mp3"
    existing.write_text("old audio", encoding="utf-8")
    manual = decision("manual")
    manual["source"]["video_id"] = "different-video"

    monkeypatch.setattr(
        sync,
        "download_songs",
        lambda **kwargs: {"spotify-id": manual},
    )

    result = sync.download_to_cache_batch(
        [
            (
                "spotify-id",
                {
                    "spotify_id": "spotify-id",
                    "name": "Track",
                    "artist": "Artist",
                },
            )
        ],
        cache_dir,
        {"_match_store_path": str(tmp_path / "matches.json")},
    )

    assert result["spotify-id"]["filename"] is None
    assert existing.read_text(encoding="utf-8") == "old audio"
    assert [found.name for found in cache_dir.iterdir()] == ["Artist - Track.mp3"]


def _track(spotify_id, name="Track", artist="Artist"):
    return (spotify_id, {"spotify_id": spotify_id, "name": name, "artist": artist})


def _approved(video_id):
    approved = decision("verified")
    approved["source"]["video_id"] = video_id
    return approved


class _FakeDownloader:
    """Stands in for download_songs: fetches what its script says it can."""

    def __init__(self, cache_dir, decisions, fetchable=None):
        self.cache_dir = cache_dir
        self.decisions = decisions
        self.fetchable = set(decisions) if fetchable is None else set(fetchable)
        self.calls = []

    def __call__(self, **kwargs):
        songs = kwargs["songs"]["urls"][0]["songs"]
        self.calls.append(
            ([song["spotify_id"] for song in songs], kwargs["no_overwrites"])
        )
        for song in songs:
            spotify_id = song["spotify_id"]
            target = self.cache_dir / f"{song['artist']} - {song['name']}.mp3"
            if kwargs["no_overwrites"] and target.exists():
                continue
            if spotify_id in self.fetchable and self.decisions[spotify_id][
                "status"
            ] in {"verified", "manual"}:
                fresh = self.cache_dir / f".fresh-{spotify_id}"
                fresh.write_text(
                    f"audio of {self.decisions[spotify_id]['source']['video_id']}"
                )
                os.replace(fresh, target)
        return {song["spotify_id"]: self.decisions[song["spotify_id"]] for song in songs}


def _run_batch(monkeypatch, tmp_path, downloader, tracks):
    monkeypatch.setattr(sync, "download_songs", downloader)
    return sync.download_to_cache_batch(
        tracks,
        downloader.cache_dir,
        {"_match_store_path": str(tmp_path / "matches.json")},
    )


def _cache(tmp_path):
    cache_dir = tmp_path / ".cache"
    cache_dir.mkdir()
    return cache_dir


def test_a_file_that_was_already_there_is_not_a_download(monkeypatch, tmp_path):
    """Approved, and a file at the name, but nothing was fetched."""

    cache_dir = _cache(tmp_path)
    existing = cache_dir / "Artist - Track.mp3"
    existing.write_text("audio of unrecorded origin")
    downloader = _FakeDownloader(
        cache_dir, {"spotify-id": _approved("approved-video")}, fetchable=[]
    )

    result = _run_batch(monkeypatch, tmp_path, downloader, [_track("spotify-id")])

    assert downloader.calls == [(["spotify-id"], False)]
    assert result["spotify-id"]["filename"] is None
    assert result["spotify-id"]["match"]["source"]["video_id"] == "approved-video"
    assert existing.read_text() == "audio of unrecorded origin"


def test_second_recording_of_a_title_does_not_take_the_firsts_file(
    monkeypatch, tmp_path
):
    cache_dir = _cache(tmp_path)
    downloader = _FakeDownloader(
        cache_dir,
        {
            "single": _approved("single-video"),
            "album": _approved("album-video"),
            "other": _approved("other-video"),
        },
    )

    result = _run_batch(
        monkeypatch,
        tmp_path,
        downloader,
        [_track("single"), _track("album"), _track("other", name="Other")],
    )

    # The album version is resolved on its own, without fetching.
    assert downloader.calls == [(["single", "other"], False), (["album"], True)]
    assert result["single"]["filename"] == "Artist - Track.mp3"
    assert result["other"]["filename"] == "Artist - Other.mp3"
    assert result["album"]["filename"] is None
    assert result["album"]["match"]["source"]["video_id"] == "album-video"
    assert (cache_dir / "Artist - Track.mp3").read_text() == "audio of single-video"


def test_one_recording_under_two_spotify_ids_shares_the_fetch(
    monkeypatch, tmp_path
):
    cache_dir = _cache(tmp_path)
    downloader = _FakeDownloader(
        cache_dir,
        {"single": _approved("same-video"), "reissue": _approved("same-video")},
    )

    result = _run_batch(
        monkeypatch, tmp_path, downloader, [_track("single"), _track("reissue")]
    )

    assert downloader.calls == [(["single"], False), (["reissue"], True)]
    assert result["single"]["filename"] == "Artist - Track.mp3"
    assert result["reissue"]["filename"] == "Artist - Track.mp3"


def test_a_track_that_cannot_be_fetched_does_not_block_its_namesake(
    monkeypatch, tmp_path
):
    cache_dir = _cache(tmp_path)
    for blocker in (decision("rejected"), _approved("gone-video")):
        downloader = _FakeDownloader(
            cache_dir,
            {"first": blocker, "second": _approved("second-video")},
            fetchable=["second"],
        )

        result = _run_batch(
            monkeypatch, tmp_path, downloader, [_track("first"), _track("second")]
        )

        assert downloader.calls == [(["first"], False), (["second"], False)]
        assert result["first"]["filename"] is None
        assert result["second"]["filename"] == "Artist - Track.mp3"
        (cache_dir / "Artist - Track.mp3").unlink()


def test_names_one_filesystem_entry_can_hold_are_not_fetched_together(
    monkeypatch, tmp_path
):
    """On a case-insensitive volume "Kiss Of Death" and "Kiss of Death" are one file."""

    cache_dir = _cache(tmp_path)
    downloader = _FakeDownloader(
        cache_dir,
        {"upper": _approved("upper-video"), "lower": _approved("lower-video")},
    )

    result = _run_batch(
        monkeypatch,
        tmp_path,
        downloader,
        [_track("upper", name="Kiss Of Death"), _track("lower", name="Kiss of Death")],
    )

    assert [ids for ids, _ in downloader.calls] == [["upper"], ["lower"]]
    one_file = len(list(cache_dir.glob("*.mp3"))) == 1
    assert result["upper"]["filename"] == "Artist - Kiss Of Death.mp3"
    if one_file:
        assert result["lower"]["filename"] is None
        assert (cache_dir / "Artist - Kiss Of Death.mp3").read_text() == (
            "audio of upper-video"
        )
    else:
        assert result["lower"]["filename"] == "Artist - Kiss of Death.mp3"


def test_names_that_match_only_after_folding_are_one_name():
    """Case folding can undo normalisation: these two are one file on APFS."""

    assert sync._name_key("\u0390x.mp3") == sync._name_key("\u03aa\u0301X.mp3")
    assert sync._name_key("Cafe\u0301.MP3") == sync._name_key("caf\u00e9.mp3")
    # Composing before folding splits this letter from its title-case form.
    assert sync._name_key("\u1fb7.mp3") == sync._name_key("\u0391\u0342\u0345.mp3")
    assert sync._name_key("Track.mp3") != sync._name_key("Other.mp3")


def test_a_file_only_an_unapproved_track_touched_is_nobodys_download(
    monkeypatch, tmp_path
):
    """Something wrote the file, but not a fetch of an approved source."""

    cache_dir = _cache(tmp_path)
    target = cache_dir / "Artist - Track.mp3"

    class WritesForTheRejectedTrack(_FakeDownloader):
        def __call__(self, **kwargs):
            decisions = super().__call__(**kwargs)
            if "first" in decisions:
                target.write_text("written while the rejected track was handled")
            return decisions

    downloader = WritesForTheRejectedTrack(
        cache_dir,
        {"first": decision("rejected"), "second": _approved("second-video")},
    )

    result = _run_batch(
        monkeypatch, tmp_path, downloader, [_track("first"), _track("second")]
    )

    # The second track is fetched for real rather than handed that file.
    assert downloader.calls == [(["first"], False), (["second"], False)]
    assert result["first"]["filename"] is None
    assert result["second"]["filename"] == "Artist - Track.mp3"
    assert target.read_text() == "audio of second-video"


def test_a_batch_that_raises_reports_nothing_downloaded(monkeypatch, tmp_path):
    cache_dir = _cache(tmp_path)
    existing = cache_dir / "Artist - Track.mp3"
    existing.write_text("old audio")

    def broken(**kwargs):
        raise RuntimeError("cover art server unreachable")

    monkeypatch.setattr(sync, "download_songs", broken)

    result = sync.download_to_cache_batch(
        [_track("spotify-id")],
        cache_dir,
        {"_match_store_path": str(tmp_path / "matches.json")},
    )

    assert result == {"spotify-id": {"filename": None, "match": None}}
    assert existing.read_text() == "old audio"


def test_the_batch_is_fetched_with_the_cores_it_was_given(monkeypatch, tmp_path):
    cache_dir = _cache(tmp_path)
    cores = []

    def download(**kwargs):
        cores.append(kwargs["multi_core"])
        return {}

    monkeypatch.setattr(sync, "download_songs", download)

    sync.download_to_cache_batch(
        [_track("a"), _track("b", name="Other"), _track("c")],
        cache_dir,
        {"_match_store_path": str(tmp_path / "matches.json")},
        multi_core=4,
    )

    # The batch in parallel; the second track of a name alone afterwards.
    assert cores == [4, 0]


def test_a_copy_written_over_the_same_file_still_counts_as_fetched(
    monkeypatch, tmp_path
):
    """Same inode, new content: the downloader may rewrite in place."""

    cache_dir = _cache(tmp_path)
    existing = cache_dir / "Artist - Track.mp3"
    existing.write_text("old audio")

    def rewrite_in_place(**kwargs):
        with open(existing, "r+") as handle:
            handle.truncate(0)
            handle.write("new audio, longer")
        return {"spotify-id": _approved("approved-video")}

    monkeypatch.setattr(sync, "download_songs", rewrite_in_place)

    result = sync.download_to_cache_batch(
        [_track("spotify-id")],
        cache_dir,
        {"_match_store_path": str(tmp_path / "matches.json")},
    )

    assert result["spotify-id"]["filename"] == "Artist - Track.mp3"


def test_interrupted_batch_leaves_the_cached_files_in_place(monkeypatch, tmp_path):
    cache_dir = _cache(tmp_path)
    existing = cache_dir / "Artist - Track.mp3"
    existing.write_text("old audio", encoding="utf-8")

    def interrupted(**kwargs):
        assert existing.read_text(encoding="utf-8") == "old audio"
        raise KeyboardInterrupt

    monkeypatch.setattr(sync, "download_songs", interrupted)

    with pytest.raises(KeyboardInterrupt):
        sync.download_to_cache_batch(
            [_track("spotify-id"), _track("other", name="Other")],
            cache_dir,
            {"_match_store_path": str(tmp_path / "matches.json")},
        )

    assert [found.name for found in cache_dir.iterdir()] == ["Artist - Track.mp3"]
    assert existing.read_text(encoding="utf-8") == "old audio"


def test_failed_refetch_of_an_approved_file_of_unrecorded_origin_marks_it_stale():
    """The shape of the 363: approved decision on the entry, no download record."""

    approved = decision()
    entry = {
        "filename": "Artist - Track.mp3",
        "reconciled": True,
        "match_status": "verified",
        "match": approved,
    }
    manifest = {"cache": {"spotify-id": entry}, "matches": {"spotify-id": approved}}

    record_download_outcome(
        manifest,
        "spotify-id",
        {"name": "Track", "artist": "Artist"},
        {"filename": None, "match": approved},
    )

    assert entry["match_status"] == "stale"
    assert "youtube_video_id" not in entry
    assert get_verified_cache_entry(manifest, "spotify-id") is None


def test_successful_source_change_replaces_old_file(monkeypatch, tmp_path):
    cache_dir = tmp_path / ".cache"
    cache_dir.mkdir()
    existing = cache_dir / "Artist - Track.mp3"
    existing.write_text("old audio", encoding="utf-8")
    manual = decision("manual")
    manual["source"]["video_id"] = "different-video"

    def download_new_source(**kwargs):
        assert kwargs["cookies_from_browser"] == "chrome"
        assert kwargs["cookies_browser_profile"] == "Profile 1"
        assert kwargs["youtube_hls_fallback"] is True
        assert kwargs["youtube_hls_preferred"] is True
        assert kwargs["youtube_progressive_fallback"] is True
        assert kwargs["download_retries"] == 7
        assert kwargs["fragment_retries"] == 8
        assert kwargs["extractor_retries"] == 4
        assert kwargs["retry_backoff_seconds"] == 3
        assert kwargs["retry_backoff_max_seconds"] == 45
        assert kwargs["sleep_interval_requests"] == 1.5
        assert kwargs["sleep_interval"] == 2
        assert kwargs["max_sleep_interval"] == 5
        existing.write_text("new audio", encoding="utf-8")
        return {"spotify-id": manual}

    monkeypatch.setattr(sync, "download_songs", download_new_source)

    result = sync.download_to_cache_batch(
        [
            (
                "spotify-id",
                {
                    "spotify_id": "spotify-id",
                    "name": "Track",
                    "artist": "Artist",
                },
            )
        ],
        cache_dir,
        {
            "_match_store_path": str(tmp_path / "matches.json"),
            "cookies_from_browser": "chrome",
            "cookies_browser_profile": "Profile 1",
            "youtube_hls_fallback": True,
            "youtube_hls_preferred": True,
            "youtube_progressive_fallback": True,
            "download_retries": 7,
            "fragment_retries": 8,
            "extractor_retries": 4,
            "retry_backoff_seconds": 3,
            "retry_backoff_max_seconds": 45,
            "sleep_interval_requests": 1.5,
            "sleep_interval": 2,
            "max_sleep_interval": 5,
        },
    )

    assert result["spotify-id"]["filename"] == "Artist - Track.mp3"
    assert existing.read_text(encoding="utf-8") == "new audio"
    assert [found.name for found in cache_dir.iterdir()] == ["Artist - Track.mp3"]


def test_audit_emits_decision_without_blessing_opaque_cache():
    verified = decision("verified")
    manifest = {
        "cache": {"spotify-id": {"filename": "opaque.mp3"}},
        "matches": {},
    }

    class Resolver:
        def resolve(self, track):
            return verified

    counts = audit_match_decisions(
        {"spotify-id": {"spotify_id": "spotify-id"}},
        manifest,
        Resolver(),
    )

    assert counts["verified"] == 1
    assert manifest["matches"]["spotify-id"] == verified
    assert manifest["cache"]["spotify-id"]["match_status"] == "stale"
    assert get_verified_cache_entry(manifest, "spotify-id") is None


def test_audit_keeps_cache_available_when_provenance_matches():
    old = decision("verified")
    current = decision("verified")
    entry = {
        "filename": "verified.mp3",
        "youtube_video_id": "video-id",
        "match": old,
    }
    manifest = {
        "cache": {"spotify-id": entry},
        "matches": {"spotify-id": old},
    }

    class Resolver:
        def resolve(self, track):
            return current

    audit_match_decisions(
        {"spotify-id": {"spotify_id": "spotify-id"}},
        manifest,
        Resolver(),
    )

    assert entry["match"] == current
    assert entry["match_status"] == "verified"
    assert get_verified_cache_entry(manifest, "spotify-id") is entry


def test_cache_entry_needs_the_recorded_download_source():
    """An approved decision cannot vouch for audio that was already on disk."""
    verified = decision("verified")

    def available(entry):
        manifest = {"cache": {"spotify-id": entry}, "matches": {}}
        return get_verified_cache_entry(manifest, "spotify-id") is not None

    # Registered from disk by reconcile_cache.py, then handed a decision.
    assert not available(
        {"filename": "track.mp3", "reconciled": True, "match": verified}
    )
    # Downloaded before sources were recorded.
    assert not available({"filename": "track.mp3", "match": verified})
    # Downloaded from another video than the one now approved.
    assert not available(
        {
            "filename": "track.mp3",
            "youtube_video_id": "other-video",
            "match": verified,
        }
    )
    assert available(
        {
            "filename": "track.mp3",
            "youtube_video_id": "video-id",
            "match": verified,
        }
    )


def test_cache_entry_from_another_provider_uses_its_own_source_record():
    preview = decision("verified")
    preview["source"]["video_id"] = "spotify-preview:spotify-id"
    entry = {
        "filename": "spotify-preview-spotify-id.mp3",
        "source_id": "spotify-preview:spotify-id",
        "match": preview,
    }
    manifest = {"cache": {"spotify-id": entry}, "matches": {}}

    assert get_verified_cache_entry(manifest, "spotify-id") is entry


TRACK = {"spotify_id": "spotify-id", "name": "Track", "artist": "Artist"}


def test_failed_download_does_not_approve_the_file_already_in_the_cache():
    """The 2026-08-19 sync approved 363 old files this way."""
    verified = decision("verified")
    entry = {"filename": "Artist - Track.mp3", "reconciled": True}
    manifest = {"cache": {"spotify-id": entry}, "matches": {}}

    filename = record_download_outcome(
        manifest,
        "spotify-id",
        TRACK,
        {"filename": None, "match": verified},
    )

    assert filename is None
    assert manifest["matches"]["spotify-id"] == verified
    assert "match" not in entry
    assert entry["match_status"] == "stale"
    assert get_verified_cache_entry(manifest, "spotify-id") is None


def test_failed_download_keeps_a_file_that_already_came_from_that_source():
    old = decision("verified")
    current = decision("verified")
    entry = {
        "filename": "Artist - Track.mp3",
        "youtube_video_id": "video-id",
        "match": old,
    }
    manifest = {"cache": {"spotify-id": entry}, "matches": {"spotify-id": old}}

    record_download_outcome(
        manifest,
        "spotify-id",
        TRACK,
        {"filename": None, "match": current},
    )

    assert entry["match"] is current
    assert entry["match_status"] == "verified"
    assert get_verified_cache_entry(manifest, "spotify-id") is entry


def test_unapproved_outcome_revokes_the_cached_file_without_relabeling_it():
    old = decision("verified")
    entry = {
        "filename": "Artist - Track.mp3",
        "youtube_video_id": "video-id",
        "match": old,
    }
    manifest = {"cache": {"spotify-id": entry}, "matches": {"spotify-id": old}}
    rejected = decision("rejected")

    record_download_outcome(
        manifest,
        "spotify-id",
        TRACK,
        {"filename": None, "match": rejected},
    )

    assert manifest["matches"]["spotify-id"] == rejected
    assert entry["match"] is old
    assert entry["match_status"] == "rejected"
    assert get_verified_cache_entry(manifest, "spotify-id") is None


def test_successful_download_records_the_source_it_came_from():
    verified = decision("verified")
    manifest = {
        "cache": {"spotify-id": {"filename": "old.mp3", "reconciled": True}},
        "matches": {},
    }

    filename = record_download_outcome(
        manifest,
        "spotify-id",
        TRACK,
        {"filename": "Artist - Track.mp3", "match": verified},
    )

    entry = manifest["cache"]["spotify-id"]
    assert filename == "Artist - Track.mp3"
    assert entry["filename"] == "Artist - Track.mp3"
    assert entry["youtube_video_id"] == "video-id"
    assert entry["match_status"] == "verified"
    assert "reconciled" not in entry
    assert get_verified_cache_entry(manifest, "spotify-id") is entry
