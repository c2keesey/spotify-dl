"""Only audio fetched from the approved source, whole, may enter the cache."""

import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from spotify_dl import youtube as yt

SOURCE_SECONDS = 200.0
GOOD = b"approved audio"


class _Downloader:
    """Stands in for yt_dlp.YoutubeDL and records how it was used."""

    options_seen = []
    urls_seen = []
    found_on_arrival = []
    reported = {}

    def __init__(self, options):
        type(self).options_seen.append(options)
        self.options = options
        self.directory = Path(options["outtmpl"]).parent

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def download(self, urls):
        type(self).urls_seen.extend(urls)
        type(self).found_on_arrival.append(sorted(os.listdir(self.directory)))
        for hook in self.options.get("postprocessor_hooks", []):
            hook(
                {
                    "status": "started",
                    "postprocessor": "ExtractAudio",
                    "info_dict": dict(type(self).reported),
                }
            )
        self.fetch(len(type(self).urls_seen) - 1)

    def path(self, extension):
        return Path(self.options["outtmpl"].replace("%(ext)s", extension))

    def fetch(self, attempt):
        raise RuntimeError("HTTP Error 403: Forbidden")


class _Fetches(_Downloader):
    def fetch(self, attempt):
        self.path("mp3").write_bytes(GOOD)


@pytest.fixture
def lengths(monkeypatch):
    """Map file contents to a length, standing in for reading the MP3."""

    known = {GOOD: SOURCE_SECONDS, b"part of the audio": SOURCE_SECONDS / 3}
    monkeypatch.setattr(
        yt,
        "media_duration_seconds",
        lambda filename: known.get(Path(filename).read_bytes()),
    )
    return known


def _download_one(
    tmp_path,
    monkeypatch,
    downloader,
    *,
    convert=None,
    tag=None,
    reported=None,
    source=None,
    **overrides,
):
    downloader.options_seen = []
    downloader.urls_seen = []
    downloader.found_on_arrival = []
    downloader.reported = reported or {}
    reference = tmp_path / "download_list.txt"
    reference.write_text("Track;Artist;;;Album;0\n", encoding="utf-8")
    conversions = []

    def convert_and_record(origin, target):
        conversions.append(origin)
        return convert(origin, target) if convert else False

    monkeypatch.setattr(yt.yt_dlp, "YoutubeDL", downloader)
    monkeypatch.setattr(yt, "convert_webm_to_mp3", convert_and_record)
    monkeypatch.setattr(yt, "set_tags", tag or (lambda *args, **kwargs: None))
    yt.find_and_download_songs(
        {
            "reference_file": str(reference),
            "track_db": [
                {
                    "save_path": str(tmp_path),
                    "playlist_num": 1,
                    "match_decision": {
                        "status": "verified",
                        "source": source
                        or {
                            "video_id": "approved-video",
                            "duration_ms": int(SOURCE_SECONDS * 1000),
                        },
                    },
                }
            ],
            "file_name_f": yt.default_filename,
            "use_sponsorblock": "no",
            "no_overwrites": False,
            "skip_mp3": False,
            "remove_trailing_tracks": "n",
            **overrides,
        }
    )
    return conversions


def _everything_in(tmp_path):
    return sorted(
        str(found.relative_to(tmp_path))
        for found in tmp_path.rglob("*")
        if found.name != "download_list.txt"
    )


def _cached(tmp_path, content=b"old audio"):
    cached = tmp_path / "Artist - Track.mp3"
    cached.write_bytes(content)
    return cached


FALLBACKS = {"youtube_hls_fallback": True, "youtube_progressive_fallback": True}


# --- nothing on disk is reused ----------------------------------------------


def test_every_attempt_starts_in_an_empty_directory_of_its_own(
    tmp_path, monkeypatch, lengths
):
    """yt-dlp adopts a file at a download's name and resumes a partial one."""

    stale = ("Artist - Track.webm", "Artist - Track.mp4.part", "Artist - Track.mp4")
    for name in stale:
        (tmp_path / name).write_bytes(b"audio of unknown origin")

    class LeavesAPartialFile(_Downloader):
        def fetch(self, attempt):
            self.path("mp4.part").write_bytes(b"half of the approved audio")
            raise RuntimeError("fragment 3 not found")

    _download_one(tmp_path, monkeypatch, LeavesAPartialFile, **FALLBACKS)

    assert LeavesAPartialFile.urls_seen == [
        "https://music.youtube.com/watch?v=approved-video",
        "https://www.youtube.com/watch?v=approved-video",
        "https://www.youtube.com/watch?v=approved-video",
    ]
    directories = [Path(o["outtmpl"]).parent for o in LeavesAPartialFile.options_seen]
    assert len(set(directories)) == 3
    assert LeavesAPartialFile.found_on_arrival == [[], [], []]
    for directory in directories:
        assert directory.parent.parent == tmp_path
        assert directory.parent.name.startswith(yt.FETCH_DIR_PREFIX)
    # Nothing was fetched: the working directory is gone and what was there
    # before is exactly as it was.
    assert _everything_in(tmp_path) == sorted(stale)


def test_failed_download_does_not_fall_back_to_an_old_leftover(
    tmp_path, monkeypatch, lengths
):
    (tmp_path / "Artist - Track.webm").write_bytes(b"audio of unknown origin")

    conversions = _download_one(tmp_path, monkeypatch, _Downloader)

    assert conversions == []
    assert _everything_in(tmp_path) == ["Artist - Track.webm"]


def test_a_missing_fragment_fails_the_attempt(tmp_path, monkeypatch, lengths):
    """By default yt-dlp skips a fragment it cannot fetch and reports success."""

    _download_one(tmp_path, monkeypatch, _Fetches, **FALLBACKS)

    assert [o["skip_unavailable_fragments"] for o in _Fetches.options_seen] == [False]


# --- the cached file changes in one step ------------------------------------


def test_finished_download_replaces_the_cached_file(tmp_path, monkeypatch, lengths):
    cached = _cached(tmp_path)
    fetched_as = []

    class FetchesAndRemembers(_Fetches):
        def fetch(self, attempt):
            super().fetch(attempt)
            fetched_as.append(self.path("mp3").stat().st_ino)

    conversions = _download_one(tmp_path, monkeypatch, FetchesAndRemembers)

    assert conversions == []
    assert cached.read_bytes() == GOOD
    # Moved into place, not copied over the old file: a copy can be caught
    # half-written, a rename cannot.
    assert [cached.stat().st_ino] == fetched_as
    assert _everything_in(tmp_path) == ["Artist - Track.mp3"]


def test_failed_download_leaves_the_cached_file_alone(tmp_path, monkeypatch, lengths):
    cached = _cached(tmp_path)

    _download_one(tmp_path, monkeypatch, _Downloader)

    assert cached.read_bytes() == b"old audio"
    assert _everything_in(tmp_path) == ["Artist - Track.mp3"]


def test_interrupted_download_leaves_the_cached_file_alone(
    tmp_path, monkeypatch, lengths
):
    cached = _cached(tmp_path)

    class Interrupted(_Downloader):
        def fetch(self, attempt):
            self.path("webm.part").write_bytes(b"half")
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        _download_one(tmp_path, monkeypatch, Interrupted)

    assert cached.read_bytes() == b"old audio"
    assert _everything_in(tmp_path) == ["Artist - Track.mp3"]


def test_tags_are_written_before_the_file_takes_its_place(
    tmp_path, monkeypatch, lengths
):
    """Tagging rewrites the whole file; a kill then must not hit the cache."""

    cached = _cached(tmp_path)
    tagged = []

    def tag(row, filename, kwargs):
        tagged.append((Path(filename), cached.read_bytes()))

    _download_one(tmp_path, monkeypatch, _Fetches, tag=tag)

    (tagged_path, cache_content_then), = tagged
    assert tagged_path != cached
    assert tagged_path.parent.parent.name.startswith(yt.FETCH_DIR_PREFIX)
    assert cache_content_then == b"old audio"
    assert cached.read_bytes() == GOOD

    def killed_while_tagging(row, filename, kwargs):
        Path(filename).write_bytes(b"half-written tags")
        raise KeyboardInterrupt

    cached.write_bytes(b"old audio")
    with pytest.raises(KeyboardInterrupt):
        _download_one(tmp_path, monkeypatch, _Fetches, tag=killed_while_tagging)

    assert cached.read_bytes() == b"old audio"
    assert _everything_in(tmp_path) == ["Artist - Track.mp3"]


# --- unconverted audio from this fetch --------------------------------------


def test_audio_fetched_but_not_converted_is_converted(tmp_path, monkeypatch, lengths):
    class ConversionDied(_Downloader):
        def fetch(self, attempt):
            self.path("webm").write_bytes(b"approved audio, unconverted")
            # What a conversion that died leaves behind.
            self.path("mp3").write_bytes(b"part of the audio")
            raise RuntimeError("ffmpeg post-processing failed")

    def convert(origin, target):
        assert not Path(target).exists()
        Path(target).write_bytes(GOOD)
        return True

    conversions = _download_one(tmp_path, monkeypatch, ConversionDied, convert=convert)

    assert [Path(origin).name for origin in conversions] == ["Artist - Track.webm"]
    assert (tmp_path / "Artist - Track.mp3").read_bytes() == GOOD
    assert _everything_in(tmp_path) == ["Artist - Track.mp3"]


@pytest.mark.parametrize(
    "unfinished", ["webm.part", "temp.webm", "keyframes.temp.webm", "mp4.part"]
)
def test_an_unfinished_file_is_never_converted(
    tmp_path, monkeypatch, lengths, unfinished
):
    class LeavesUnfinished(_Downloader):
        def fetch(self, attempt):
            self.path(unfinished).write_bytes(b"half of the approved audio")
            raise RuntimeError("connection reset")

    assert _download_one(tmp_path, monkeypatch, LeavesUnfinished) == []
    assert _everything_in(tmp_path) == []


def test_the_fallback_stream_is_recognised_as_fetched_audio(
    tmp_path, monkeypatch, lengths
):
    class LeavesMp4(_Downloader):
        def fetch(self, attempt):
            self.path("mp4").write_bytes(b"approved audio and video")
            raise RuntimeError("ffmpeg post-processing failed")

    def convert(origin, target):
        Path(target).write_bytes(GOOD)
        return True

    conversions = _download_one(tmp_path, monkeypatch, LeavesMp4, convert=convert)

    assert [Path(origin).name for origin in conversions] == ["Artist - Track.mp4"]
    assert (tmp_path / "Artist - Track.mp3").read_bytes() == GOOD


# --- each attempt is checked, and a bad one hands over ----------------------


def test_part_of_an_mp3_from_a_failed_attempt_is_not_taken_for_the_fallbacks(
    tmp_path, monkeypatch, lengths
):
    cached = _cached(tmp_path)

    class PrimaryDiesConverting(_Downloader):
        def fetch(self, attempt):
            if attempt == 0:
                self.path("mp3").write_bytes(b"part of the audio")
                raise RuntimeError("ffmpeg post-processing failed")
            self.path("mp3").write_bytes(GOOD)

    _download_one(tmp_path, monkeypatch, PrimaryDiesConverting, **FALLBACKS)

    assert len(PrimaryDiesConverting.urls_seen) == 2
    assert cached.read_bytes() == GOOD


def test_a_discarded_attempt_hands_over_to_the_next(
    tmp_path, monkeypatch, lengths, capsys
):
    cached = _cached(tmp_path)

    class HlsLosesFragments(_Downloader):
        def fetch(self, attempt):
            self.path("mp3").write_bytes(
                b"part of the audio" if attempt < 2 else GOOD
            )

    _download_one(tmp_path, monkeypatch, HlsLosesFragments, **FALLBACKS)

    assert len(HlsLosesFragments.urls_seen) == 3
    assert cached.read_bytes() == GOOD
    printed = capsys.readouterr().out
    assert printed.count("Discarded Artist - Track.mp3, ") == 2
    assert "Failed to download" not in printed


def test_a_track_no_attempt_could_fetch_whole_is_reported_failed(
    tmp_path, monkeypatch, lengths, capsys
):
    cached = _cached(tmp_path)

    class AlwaysShort(_Downloader):
        def fetch(self, attempt):
            self.path("mp3").write_bytes(b"part of the audio")

    _download_one(tmp_path, monkeypatch, AlwaysShort, **FALLBACKS)

    assert cached.read_bytes() == b"old audio"
    printed = capsys.readouterr().out
    assert printed.count("Discarded Artist - Track.mp3, ") == 3
    assert "Failed to download Track, make sure yt_dlp is up to date" in printed


# --- the length check -------------------------------------------------------


@pytest.mark.parametrize(
    "seconds, kept",
    [
        (SOURCE_SECONDS, True),
        (SOURCE_SECONDS + 2.9, True),
        (SOURCE_SECONDS - 2.9, True),
        (SOURCE_SECONDS + 3.1, False),
        (SOURCE_SECONDS - 3.1, False),
        # Fragments fetched twice, or another video's partial file resumed.
        (SOURCE_SECONDS * 1.5, False),
        # Conversion cut short.
        (SOURCE_SECONDS / 3, False),
        # Not an MP3 at all.
        (None, False),
    ],
)
def test_a_download_of_another_length_is_not_the_approved_source(
    tmp_path, monkeypatch, lengths, seconds, kept
):
    cached = _cached(tmp_path)
    lengths[GOOD] = seconds

    _download_one(tmp_path, monkeypatch, _Fetches)

    assert cached.read_bytes() == (GOOD if kept else b"old audio")
    assert _everything_in(tmp_path) == ["Artist - Track.mp3"]


def _segment(start, stop, category="music_offtopic"):
    return {"start_time": start, "end_time": stop, "category": category}


@pytest.mark.parametrize(
    "seconds, chapters, kept",
    [
        # SponsorBlock cut 40 s of talking: the file is 40 s shorter, no more.
        (SOURCE_SECONDS - 40, [_segment(0, 25), _segment(185, 200)], True),
        (SOURCE_SECONDS - 44, [_segment(0, 25), _segment(185, 200)], False),
        # Overlapping segments are cut once.
        (SOURCE_SECONDS - 30, [_segment(0, 20), _segment(10, 30)], True),
        (SOURCE_SECONDS - 40, [_segment(0, 20), _segment(10, 30)], False),
        # Segments of a category that is not cut do not excuse a short file.
        (SOURCE_SECONDS - 40, [_segment(0, 40, "sponsor")], False),
        # Nothing reported: SponsorBlock being on excuses nothing by itself.
        (SOURCE_SECONDS - 40, None, False),
        (SOURCE_SECONDS, [], True),
        (SOURCE_SECONDS + 4, [_segment(0, 40)], False),
    ],
)
def test_with_sponsorblock_the_file_may_be_shorter_by_what_was_cut(
    tmp_path, monkeypatch, lengths, seconds, chapters, kept
):
    cached = _cached(tmp_path)
    lengths[GOOD] = seconds
    reported = {} if chapters is None else {"sponsorblock_chapters": chapters}

    _download_one(
        tmp_path, monkeypatch, _Fetches, reported=reported, use_sponsorblock="yes"
    )

    assert cached.read_bytes() == (GOOD if kept else b"old audio")


def test_cuts_are_only_excused_when_this_download_makes_them(
    tmp_path, monkeypatch, lengths
):
    cached = _cached(tmp_path)
    lengths[GOOD] = SOURCE_SECONDS - 40

    _download_one(
        tmp_path,
        monkeypatch,
        _Fetches,
        reported={"sponsorblock_chapters": [_segment(0, 40)]},
        use_sponsorblock="no",
    )

    assert cached.read_bytes() == b"old audio"


@pytest.mark.parametrize("seconds, kept", [(SOURCE_SECONDS, True), (60.0, False)])
def test_a_manual_approval_is_checked_against_the_videos_own_length(
    tmp_path, monkeypatch, lengths, seconds, kept
):
    """A manual override records no length; yt-dlp knows the video's."""

    cached = _cached(tmp_path)
    lengths[GOOD] = seconds

    _download_one(
        tmp_path,
        monkeypatch,
        _Fetches,
        reported={"duration": SOURCE_SECONDS},
        source={"video_id": "approved-video", "duration_ms": None},
    )

    assert cached.read_bytes() == (GOOD if kept else b"old audio")


def test_with_no_length_to_compare_the_download_is_kept(tmp_path, monkeypatch, lengths):
    cached = _cached(tmp_path)
    lengths[GOOD] = 60.0

    _download_one(
        tmp_path, monkeypatch, _Fetches, source={"video_id": "approved-video"}
    )

    assert cached.read_bytes() == GOOD


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
def test_length_is_read_from_the_file_itself(tmp_path):
    two_seconds = tmp_path / "tone.mp3"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
            "-ab", "64k", str(two_seconds),
        ],
        check=True,
    )

    assert yt.media_duration_seconds(two_seconds) == pytest.approx(2.0, abs=0.2)
    assert yt.media_duration_seconds(tmp_path / "absent.mp3") is None
    not_audio = tmp_path / "text.mp3"
    not_audio.write_bytes(GOOD)
    assert yt.media_duration_seconds(not_audio) is None


# --- retries, working directories, classic options --------------------------


def test_retry_delay_takes_the_argument_yt_dlp_passes():
    """yt-dlp calls f(n=retries_so_far); any other name raised TypeError."""

    delay = yt.resilient_ydl_options({})["retry_sleep_functions"]["fragment"]

    assert [delay(n=n) for n in range(7)] == [2, 4, 8, 16, 32, 60, 60]


def test_working_directories_of_killed_runs_are_cleared_away(
    tmp_path, monkeypatch, lengths
):
    abandoned = tmp_path / f"{yt.FETCH_DIR_PREFIX}killed" / "0"
    abandoned.mkdir(parents=True)
    (abandoned / "Artist - Other.mp3").write_bytes(b"finished by an orphaned ffmpeg")
    long_ago = time.time() - 2 * yt.ABANDONED_FETCH_SECONDS
    os.utime(abandoned.parent, (long_ago, long_ago))
    in_use = tmp_path / f"{yt.FETCH_DIR_PREFIX}running"
    in_use.mkdir()
    unrelated = tmp_path / ".stuff"
    unrelated.mkdir()
    os.utime(unrelated, (long_ago, long_ago))

    _download_one(tmp_path, monkeypatch, _Fetches)

    assert _everything_in(tmp_path) == [
        f"{yt.FETCH_DIR_PREFIX}running",
        ".stuff",
        "Artist - Track.mp3",
    ]


def test_removing_tracks_no_longer_in_a_playlist_spares_directories(
    tmp_path, monkeypatch, lengths
):
    (tmp_path / "Artist - Gone.mp3").write_bytes(b"left the playlist")
    (tmp_path / f"{yt.FETCH_DIR_PREFIX}another-worker").mkdir()

    _download_one(tmp_path, monkeypatch, _Fetches, remove_trailing_tracks="y")

    assert _everything_in(tmp_path) == [
        f"{yt.FETCH_DIR_PREFIX}another-worker",
        "Artist - Track.mp3",
    ]


def test_existing_mp3_is_kept_when_overwriting_is_off(tmp_path, monkeypatch, lengths):
    cached = _cached(tmp_path)

    _download_one(tmp_path, monkeypatch, _Fetches, no_overwrites=True)

    assert _Fetches.urls_seen == []
    assert cached.read_bytes() == b"old audio"


def test_without_mp3_conversion_the_download_itself_is_the_result(
    tmp_path, monkeypatch
):
    class FetchesWebm(_Downloader):
        def fetch(self, attempt):
            self.path("webm").write_bytes(b"approved audio, unconverted")

    _download_one(tmp_path, monkeypatch, FetchesWebm, skip_mp3=True)
    assert _everything_in(tmp_path) == ["Artist - Track.webm"]
    assert FetchesWebm.options_seen[0]["skip_unavailable_fragments"] is False

    # A second run keeps it, as yt-dlp itself does.
    _download_one(tmp_path, monkeypatch, FetchesWebm, skip_mp3=True)
    assert FetchesWebm.urls_seen == []
