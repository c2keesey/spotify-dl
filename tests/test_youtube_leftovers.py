"""Only audio fetched from the approved source, whole, may enter the cache."""

import os
import time
from pathlib import Path

import pytest

from spotify_dl import youtube as yt

SOURCE_SECONDS = 200.0


class _Downloader:
    """Stands in for yt_dlp.YoutubeDL and records how it was used."""

    options_seen = []
    urls_seen = []
    found_on_arrival = []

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
        self.fetch()

    def path(self, extension):
        return Path(self.options["outtmpl"].replace("%(ext)s", extension))

    def fetch(self):
        raise RuntimeError("HTTP Error 403: Forbidden")


class _Fetches(_Downloader):
    def fetch(self):
        self.path("mp3").write_bytes(b"approved audio")


@pytest.fixture
def lengths(monkeypatch):
    """Map file contents to a length, standing in for reading the MP3."""

    known = {b"approved audio": SOURCE_SECONDS}
    monkeypatch.setattr(
        yt,
        "media_duration_seconds",
        lambda filename: known.get(Path(filename).read_bytes()),
    )
    return known


def _download_one(tmp_path, monkeypatch, downloader, *, convert=None, **overrides):
    downloader.options_seen = []
    downloader.urls_seen = []
    downloader.found_on_arrival = []
    reference = tmp_path / "download_list.txt"
    reference.write_text("Track;Artist;;;Album;0\n", encoding="utf-8")
    conversions = []

    def convert_and_record(source, target):
        conversions.append(source)
        return convert(source, target) if convert else False

    monkeypatch.setattr(yt.yt_dlp, "YoutubeDL", downloader)
    monkeypatch.setattr(yt, "convert_webm_to_mp3", convert_and_record)
    monkeypatch.setattr(yt, "set_tags", lambda *args, **kwargs: None)
    yt.find_and_download_songs(
        {
            "reference_file": str(reference),
            "track_db": [
                {
                    "save_path": str(tmp_path),
                    "playlist_num": 1,
                    "match_decision": {
                        "status": "verified",
                        "source": {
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


def _old(path, seconds=3600):
    stamp = time.time() - seconds
    os.utime(path, (stamp, stamp))


def _everything_in(tmp_path):
    return sorted(
        str(found.relative_to(tmp_path))
        for found in tmp_path.rglob("*")
        if found.name != "download_list.txt"
    )


def test_every_attempt_starts_in_an_empty_directory_of_its_own(
    tmp_path, monkeypatch, lengths
):
    """yt-dlp adopts a file at a download's name and resumes a partial one."""

    for stale in ("Artist - Track.webm", "Artist - Track.mp4.part", "Artist - Track.mp4"):
        (tmp_path / stale).write_bytes(b"audio of unknown origin")

    class LeavesAPartialFile(_Downloader):
        def fetch(self):
            self.path("mp4.part").write_bytes(b"half of the approved audio")
            raise RuntimeError("fragment 3 not found")

    _download_one(
        tmp_path,
        monkeypatch,
        LeavesAPartialFile,
        youtube_hls_fallback=True,
        youtube_progressive_fallback=True,
    )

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
    # Nothing was fetched: the fetch directories are gone and what was there
    # before is exactly as it was.
    assert _everything_in(tmp_path) == [
        "Artist - Track.mp4",
        "Artist - Track.mp4.part",
        "Artist - Track.webm",
    ]


def test_failed_download_does_not_fall_back_to_an_old_leftover(
    tmp_path, monkeypatch, lengths
):
    leftover = tmp_path / "Artist - Track.webm"
    leftover.write_bytes(b"audio of unknown origin")
    _old(leftover)

    conversions = _download_one(tmp_path, monkeypatch, _Downloader)

    assert conversions == []
    assert _everything_in(tmp_path) == ["Artist - Track.webm"]


def test_finished_download_replaces_the_cached_file(tmp_path, monkeypatch, lengths):
    cached = tmp_path / "Artist - Track.mp3"
    cached.write_bytes(b"old audio")

    conversions = _download_one(tmp_path, monkeypatch, _Fetches)

    assert conversions == []
    assert cached.read_bytes() == b"approved audio"
    assert _everything_in(tmp_path) == ["Artist - Track.mp3"]


def test_failed_download_leaves_the_cached_file_alone(tmp_path, monkeypatch, lengths):
    cached = tmp_path / "Artist - Track.mp3"
    cached.write_bytes(b"old audio")

    _download_one(tmp_path, monkeypatch, _Downloader)

    assert cached.read_bytes() == b"old audio"
    assert _everything_in(tmp_path) == ["Artist - Track.mp3"]


def test_interrupted_download_leaves_the_cached_file_alone(
    tmp_path, monkeypatch, lengths
):
    cached = tmp_path / "Artist - Track.mp3"
    cached.write_bytes(b"old audio")

    class Interrupted(_Downloader):
        def fetch(self):
            self.path("webm.part").write_bytes(b"half")
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        _download_one(tmp_path, monkeypatch, Interrupted)

    assert cached.read_bytes() == b"old audio"
    assert _everything_in(tmp_path) == ["Artist - Track.mp3"]


def test_audio_fetched_but_not_converted_is_converted(tmp_path, monkeypatch, lengths):
    class LeavesAudioUnconverted(_Downloader):
        def fetch(self):
            self.path("webm").write_bytes(b"approved audio, unconverted")
            raise RuntimeError("ffmpeg post-processing failed")

    def convert(source, target):
        Path(target).write_bytes(b"approved audio")
        return True

    conversions = _download_one(
        tmp_path, monkeypatch, LeavesAudioUnconverted, convert=convert
    )

    assert [Path(source).name for source in conversions] == ["Artist - Track.webm"]
    assert (tmp_path / "Artist - Track.mp3").read_bytes() == b"approved audio"
    assert _everything_in(tmp_path) == ["Artist - Track.mp3"]


def test_a_partial_file_is_never_converted(tmp_path, monkeypatch, lengths):
    class LeavesHalf(_Downloader):
        def fetch(self):
            self.path("webm.part").write_bytes(b"half of the approved audio")
            raise RuntimeError("connection reset")

    assert _download_one(tmp_path, monkeypatch, LeavesHalf) == []
    assert _everything_in(tmp_path) == []


@pytest.mark.parametrize(
    "seconds, sponsorblock, kept",
    [
        (SOURCE_SECONDS + 2.5, "no", True),
        (SOURCE_SECONDS - 2.5, "no", True),
        # Fragments fetched twice, or another video's partial file resumed.
        (SOURCE_SECONDS + 4.0, "no", False),
        # Conversion cut short.
        (SOURCE_SECONDS / 3, "no", False),
        # SponsorBlock removes segments, so shorter is expected; longer is not.
        (SOURCE_SECONDS - 40.0, "yes", True),
        (SOURCE_SECONDS + 4.0, "yes", False),
        # Not an MP3 at all.
        (None, "no", False),
    ],
)
def test_a_download_of_another_length_is_not_the_approved_source(
    tmp_path, monkeypatch, lengths, seconds, sponsorblock, kept
):
    cached = tmp_path / "Artist - Track.mp3"
    cached.write_bytes(b"old audio")
    lengths[b"approved audio"] = seconds

    _download_one(tmp_path, monkeypatch, _Fetches, use_sponsorblock=sponsorblock)

    assert cached.read_bytes() == (b"approved audio" if kept else b"old audio")
    assert _everything_in(tmp_path) == ["Artist - Track.mp3"]


def test_a_source_of_unrecorded_length_is_not_checked(tmp_path, monkeypatch):
    assert yt.source_length_problem("unused.mp3", {"source": {"video_id": "v"}}) is None
    assert yt.source_length_problem("unused.mp3", None) is None


def test_length_is_read_from_the_file_itself(tmp_path):
    assert yt.media_duration_seconds(tmp_path / "absent.mp3") is None
    not_audio = tmp_path / "text.mp3"
    not_audio.write_bytes(b"approved audio")
    assert yt.media_duration_seconds(not_audio) is None


def test_retry_delay_takes_the_argument_yt_dlp_passes():
    """yt-dlp calls f(n=retries_so_far); any other name raised TypeError."""

    delay = yt.resilient_ydl_options({})["retry_sleep_functions"]["fragment"]

    assert [delay(n=n) for n in range(7)] == [2, 4, 8, 16, 32, 60, 60]


def test_existing_mp3_is_kept_when_overwriting_is_off(tmp_path, monkeypatch, lengths):
    cached = tmp_path / "Artist - Track.mp3"
    cached.write_bytes(b"old audio")

    _download_one(tmp_path, monkeypatch, _Fetches, no_overwrites=True)

    assert _Fetches.urls_seen == []
    assert cached.read_bytes() == b"old audio"


def test_without_mp3_conversion_the_download_itself_is_the_result(
    tmp_path, monkeypatch
):
    class FetchesWebm(_Downloader):
        def fetch(self):
            self.path("webm").write_bytes(b"approved audio, unconverted")

    _download_one(tmp_path, monkeypatch, FetchesWebm, skip_mp3=True)
    assert _everything_in(tmp_path) == ["Artist - Track.webm"]

    # A second run keeps it, as yt-dlp itself does.
    _download_one(tmp_path, monkeypatch, FetchesWebm, skip_mp3=True)
    assert FetchesWebm.urls_seen == []
