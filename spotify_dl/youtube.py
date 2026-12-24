import urllib.request
from os import path
import os
import copy
import functools
import shutil
import multiprocessing
import subprocess
import tempfile
import time

import json
import mutagen
import csv
import yt_dlp
from mutagen.easyid3 import EasyID3
from mutagen.id3 import APIC, ID3
from mutagen.mp3 import MP3
from spotify_dl.scaffold import log
from spotify_dl.utils import sanitize
from spotify_dl.constants import DOWNLOAD_LIST, FETCH_DIR_PREFIX, MATCHES_FILENAME
from spotify_dl.resolver import MatchStore, TrackResolver, is_approved_decision

HLS_FALLBACK_FORMAT = (
    "best[protocol=m3u8_native][height<=480]/best[protocol=m3u8_native]"
)
PROGRESSIVE_FALLBACK_FORMAT = (
    "18/best[acodec!=none][vcodec!=none][height<=480]"
)


def bounded_exponential_backoff(
    n=0,
    *,
    base_seconds=2.0,
    max_seconds=60.0,
):
    """Return a bounded exponential delay before retry number ``n + 1``.

    yt-dlp calls its retry sleep functions as ``f(n=retries_so_far)``. With
    any other parameter name the first retry raises TypeError and the whole
    download attempt is abandoned.
    """
    exponent = max(int(n), 0)
    return min(float(max_seconds), float(base_seconds) * (2 ** exponent))


def resilient_ydl_options(kwargs):
    """Build yt-dlp retry and pacing options from sync configuration."""
    backoff = functools.partial(
        bounded_exponential_backoff,
        base_seconds=float(kwargs.get("retry_backoff_seconds", 2.0)),
        max_seconds=float(kwargs.get("retry_backoff_max_seconds", 60.0)),
    )
    return {
        "retries": int(kwargs.get("download_retries", 10)),
        "fragment_retries": int(kwargs.get("fragment_retries", 10)),
        "extractor_retries": int(kwargs.get("extractor_retries", 5)),
        "retry_sleep_functions": {
            "http": backoff,
            "fragment": backoff,
            "file_access": backoff,
            "extractor": backoff,
        },
        "sleep_interval_requests": float(
            kwargs.get("sleep_interval_requests", 1.0)
        ),
        "sleep_interval": float(kwargs.get("sleep_interval", 1.0)),
        "max_sleep_interval": float(
            kwargs.get("max_sleep_interval", 3.0)
        ),
    }


def browser_cookie_spec(browser, profile=None):
    """Build the tuple yt-dlp expects without exporting cookie contents."""
    if not browser:
        return None
    return (browser, profile) if profile else (browser,)


def convert_webm_to_mp3(webm_path, mp3_path):
    """
    Convert a WebM file to MP3 using ffmpeg.
    Returns True if successful, False otherwise.
    """
    try:
        result = subprocess.run(
            [
                "ffmpeg", "-i", webm_path,
                "-vn", "-ab", "192k", "-ar", "44100",
                "-y", mp3_path
            ],
            capture_output=True,
            text=True,
            timeout=120
        )
        if result.returncode == 0 and path.exists(mp3_path):
            log.info("Converted fetched audio to MP3: %s", path.basename(mp3_path))
            return True
        else:
            log.warning("FFmpeg conversion failed for %s: %s", webm_path, result.stderr[:200])
            return False
    except subprocess.TimeoutExpired:
        log.warning("FFmpeg conversion timed out for %s", webm_path)
        return False
    except Exception as e:
        log.warning("Failed to convert %s: %s", webm_path, e)
        return False


INTERMEDIATE_SUFFIXES = (".webm", ".m4a", ".opus", ".ogg", ".mp4")
# A fetch directory untouched for this long belongs to a run that was killed.
ABANDONED_FETCH_SECONDS = 7 * 24 * 60 * 60
# An MP3 that differs from its approved source by more than this is not it.
DURATION_TOLERANCE_SECONDS = 3.0
COVER_TIMEOUT_SECONDS = 30


def _newest_change(directory):
    """Return when anything in a fetch directory was last written."""
    newest = os.stat(directory, follow_symlinks=False).st_mtime
    for root, folders, files in os.walk(directory):
        for name in folders + files:
            newest = max(
                newest,
                os.stat(path.join(root, name), follow_symlinks=False).st_mtime,
            )
    return newest


def remove_abandoned_fetch_dirs(save_path):
    """Delete working directories left in a folder by runs that were killed.

    Only directories with a download's own layout are touched: nothing inside
    but numbered attempt folders. Other workers and other runs clear the same
    folder at the same time, so a directory may vanish at any step; that is
    their success, not an error here.
    """
    cutoff = time.time() - ABANDONED_FETCH_SECONDS
    try:
        names = os.listdir(save_path)
    except OSError:
        return
    for name in names:
        if not name.startswith(FETCH_DIR_PREFIX):
            continue
        candidate = path.join(save_path, name)
        try:
            if path.islink(candidate) or not path.isdir(candidate):
                continue
            if not all(inner.isdigit() for inner in os.listdir(candidate)):
                continue
            if _newest_change(candidate) >= cutoff:
                continue
        except OSError:
            continue
        shutil.rmtree(candidate, ignore_errors=True)


def media_duration_seconds(file_path):
    """Return a media file's length in seconds, or None if it cannot be read."""
    try:
        media = mutagen.File(file_path)
    except Exception:  # skipcq: PYL-W0703
        return None
    length = getattr(getattr(media, "info", None), "length", None)
    return float(length) if length else None


def removed_seconds(chapters, categories):
    """Return how much audio SponsorBlock's segments in ``categories`` cover."""
    spans = sorted(
        (float(chapter["start_time"]), float(chapter["end_time"]))
        for chapter in chapters or []
        if chapter.get("category") in categories
    )
    total = 0.0
    covered_to = 0.0
    for start, stop in spans:
        start = max(start, covered_to)
        if stop > start:
            total += stop - start
            covered_to = stop
    return total


def source_length_problem(mp3_path, decision, *, fetched=None, cut_categories=()):
    """Say why a fetched MP3 cannot be its approved source, or return None.

    The resolver approved one video and recorded its length. A fetch that was
    cut short, lost or repeated fragments, or was converted only in part
    yields a file of another length, and nothing else in the pipeline looks at
    the audio again.

    ``fetched`` is what yt-dlp reported while fetching: the video's own
    ``duration``, used when the decision records none (manual approvals), and
    the SponsorBlock ``chapters`` it found. Segments in ``cut_categories`` are
    removed from the audio on purpose, so the file may be shorter by exactly
    that much and no more.
    """
    fetched = fetched or {}
    expected_ms = ((decision or {}).get("source") or {}).get("duration_ms")
    expected = float(expected_ms) / 1000.0 if expected_ms else fetched.get("duration")
    if not expected:
        return None
    actual = media_duration_seconds(mp3_path)
    if actual is None:
        return "its length cannot be read"
    shortest = (
        expected
        - removed_seconds(fetched.get("chapters"), cut_categories)
        - DURATION_TOLERANCE_SECONDS
    )
    if actual > expected + DURATION_TOLERANCE_SECONDS or actual < shortest:
        return f"it is {actual:.1f} s long and its approved source is {expected:.1f} s"
    return None


def fetch_verified_mp3(attempts, workdir, file_name, decision, name):
    """Try each way of fetching the approved video; return a checked MP3 path.

    Every attempt runs in a new subdirectory of ``workdir``. yt-dlp takes a
    file already at a download's name for that download and resumes a partial
    one, and the fallbacks share partial-file names, so neither earlier runs
    nor earlier attempts may leave anything where an attempt works. The MP3 an
    attempt yields is accepted only if it has the approved source's length;
    otherwise the next attempt gets its turn. Returns None when none succeeds.
    """
    for index, (attempt_opts, source_url, description) in enumerate(attempts):
        attempt_dir = path.join(workdir, str(index))
        os.mkdir(attempt_dir)
        fetched = {}

        def remember(status, fetched=fetched):
            info = status.get("info_dict") or {}
            # Keep the first value: once segments are cut, later hooks
            # report the shortened length.
            if info.get("duration") and "duration" not in fetched:
                fetched["duration"] = float(info["duration"])
            if info.get("sponsorblock_chapters") is not None:
                fetched["chapters"] = info["sponsorblock_chapters"]

        options = {
            **attempt_opts,
            "outtmpl": path.join(attempt_dir, f"{file_name}.%(ext)s"),
            "postprocessor_hooks": [remember],
            # yt-dlp otherwise drops a fragment it cannot fetch and reports
            # the shortened download as a success.
            "skip_unavailable_fragments": False,
        }
        mp3_path = path.join(attempt_dir, f"{file_name}.mp3")
        try:
            with yt_dlp.YoutubeDL(options) as ydl:
                ydl.download([source_url])
            if not path.exists(mp3_path):
                continue
        except Exception as e:  # skipcq: PYL-W0703
            log.debug(e)
            # A conversion that died can leave part of an MP3 behind. Convert
            # the complete download again rather than keep it. Only a file at
            # the download's exact name counts: "<name>.temp.webm" and
            # "<name>.webm.part" are unfinished.
            if path.exists(mp3_path):
                os.remove(mp3_path)
            complete = [
                candidate
                for candidate in (
                    path.join(attempt_dir, f"{file_name}{suffix}")
                    for suffix in INTERMEDIATE_SUFFIXES
                )
                if path.exists(candidate)
            ]
            if not complete or not convert_webm_to_mp3(complete[0], mp3_path):
                continue
            print(f"Recovered {file_name}.mp3 via manual conversion")

        cut_categories = {
            category
            for postprocessor in options.get("postprocessors", [])
            for category in postprocessor.get("remove_sponsor_segments", [])
        }
        problem = source_length_problem(
            mp3_path, decision, fetched=fetched, cut_categories=cut_categories
        )
        if problem:
            log.warning("Discarded the %s of %s: %s", description, name, problem)
            continue
        log.info("Downloaded %s through %s", name, description)
        return mp3_path
    return None


def fetch_unconverted(attempts, workdir, file_name, name):
    """Fetch the approved video without converting it; return the file's path."""
    for index, (attempt_opts, source_url, description) in enumerate(attempts):
        attempt_dir = path.join(workdir, str(index))
        os.mkdir(attempt_dir)
        options = {
            **attempt_opts,
            "outtmpl": path.join(attempt_dir, f"{file_name}.%(ext)s"),
            "skip_unavailable_fragments": False,
        }
        try:
            with yt_dlp.YoutubeDL(options) as ydl:
                ydl.download([source_url])
        except Exception as e:  # skipcq: PYL-W0703
            log.debug(e)
            continue
        for suffix in INTERMEDIATE_SUFFIXES:
            candidate = path.join(attempt_dir, f"{file_name}{suffix}")
            if path.exists(candidate):
                log.info("Downloaded %s through %s", name, description)
                return candidate
    return None


def default_filename(**kwargs):
    """name without number"""
    return sanitize(
        f"{kwargs['artist']} - {kwargs['name']}", "#"
    )  # youtube-dl automatically replaces with #


def playlist_num_filename(**kwargs):
    """name with track number"""
    return f"{kwargs['track_num']} - {default_filename(**kwargs)}"


def dump_json(songs, match_store_path=None):
    """
    Outputs the JSON response of ydl.extract_info to stdout
    :param songs: the songs for which the JSON should be output
    """
    store_path = match_store_path or path.join(os.getcwd(), MATCHES_FILENAME)
    resolver = TrackResolver(MatchStore(store_path))

    for song in songs:
        decision = resolver.resolve(song)
        if not is_approved_decision(decision):
            log.error(
                "No verified source for %s - %s (%s)",
                song.get("artist"),
                song.get("name"),
                decision["status"],
            )
            continue
        video_id = decision["source"]["video_id"]
        ydl_opts = {"quiet": True}

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            try:
                ytJson = ydl.extract_info(
                    f"https://music.youtube.com/watch?v={video_id}", False
                )
                print(json.dumps([ytJson]))  # insert into array so that the format stays the same
            except Exception as e:  # skipcq: PYL-W0703
                log.debug(e)
                print(
                    f"Failed to download {song.get('name')}, make sure yt_dlp is up to date"
                )
                continue


def write_tracks(tracks_file, song_dict):
    """
    Writes the information of all tracks in the playlist[s] to a text file in csv kind of format
    This includins the name, artist, and spotify URL. Each is delimited by a comma.
    :param tracks_file: name of file towhich the songs are to be written
    :param song_dict: the songs to be written to tracks_file
    """
    track_db = []

    with open(tracks_file, "w+", encoding="utf-8", newline="") as file_out:
        i = 0
        writer = csv.writer(file_out, delimiter=";")
        for url_dict in song_dict["urls"]:
            for track in url_dict["songs"]:
                track_url = track["track_url"]  # here
                track_name = track["name"]
                track_artist = track["artist"]
                track_num = track["num"]
                track_album = track["album"]
                track_tempo = track["tempo"]
                track["save_path"] = url_dict["save_path"]
                track_db.append(track)
                track_index = i
                i += 1
                csv_row = [
                    track_name,
                    track_artist,
                    track_url,
                    str(track_num),
                    track_album,
                    str(track_tempo),
                    str(track_index),
                ]
                try:
                    writer.writerow(csv_row)
                except UnicodeEncodeError:
                    print(
                        "Track named {track_name} failed due to an encoding error. This is \
                        most likely due to this song having a non-English name."
                    )
    return track_db


def set_tags(temp, filename, kwargs):
    """
     sets song tags after they are downloaded
    :param temp: contains index used to obtain more info about song being editted
    :param filename: location of song whose tags are to be editted
    :param kwargs: a dictionary of extra arguments to be used in tag editing
    """
    song = kwargs["track_db"][int(temp[-1])]
    try:
        song_file = MP3(filename, ID3=EasyID3)
    except mutagen.MutagenError as e:
        log.debug(e)
        print(
            f"Failed to download: {filename}, please ensure YouTubeDL is up-to-date. "
        )

        return
    song_file["date"] = song.get("year")
    if kwargs["keep_playlist_order"]:
        song_file["tracknumber"] = str(song.get("playlist_num"))
    else:
        song_file["tracknumber"] = (
            str(song.get("num")) + "/" + str(song.get("num_tracks"))
        )

    song_file["genre"] = song.get("genre")
    if song.get("tempo") is not None:
        song_file["bpm"] = str(song.get("tempo"))
    song_file.save()
    song_file = MP3(filename, ID3=ID3)
    cover = song.get("cover")
    if cover is not None:
        if cover.lower().startswith("http"):
            req = urllib.request.Request(cover)
        else:
            raise ValueError from None
        # The tags above are already saved. A cover that cannot be fetched
        # must neither hang the download nor cost the track.
        try:
            with urllib.request.urlopen(  # nosec
                req, timeout=COVER_TIMEOUT_SECONDS
            ) as resp:
                artwork = resp.read()
        except OSError as error:
            log.warning("No cover art for %s: %s", path.basename(filename), error)
            return
        song_file.tags["APIC"] = APIC(
            encoding=3,
            mime="image/jpeg",
            type=3,
            desc="Cover",
            data=artwork,
        )
    song_file.save()


def find_and_download_songs(kwargs):
    """
    Download songs from source IDs approved during the resolve phase.

    This function intentionally has no search capability. It can only consume
    the persisted decision attached to each track.
    :param kwargs: dictionary of key value arguments to be used in download
    """
    sponsorblock_postprocessor = []
    reference_file = kwargs["reference_file"]
    files = {}
    with open(reference_file, "r", encoding="utf-8", newline="") as file:
        for temp in csv.reader(file, delimiter=";"):
            if not temp:
                continue
            name, artist, album, i = (
                temp[0],
                temp[1],
                temp[4],
                int(temp[-1]),
            )

            query = f"{artist} - {name}".replace(":", "").replace('"', "")
            print(f"Initiating download for {query}.")

            file_name = kwargs["file_name_f"](
                name=name, artist=artist, track_num=kwargs["track_db"][i].get("playlist_num")
            )

            if kwargs["use_sponsorblock"][0].lower() == "y":
                sponsorblock_postprocessor = [
                    {
                        "key": "SponsorBlock",
                        "categories": ["skip_non_music_sections"],
                    },
                    {
                        "key": "ModifyChapters",
                        "remove_sponsor_segments": ["music_offtopic"],
                        "force_keyframes": True,
                    },
                ]
            save_path = kwargs["track_db"][i]["save_path"]
            file_path = path.join(save_path, file_name)

            mp3file_path = f"{file_path}.mp3"
            decision = kwargs["track_db"][i].get("match_decision")
            if not is_approved_decision(decision):
                status = decision.get("status") if decision else "unresolved"
                log.warning(
                    "No verified source for %s - %s (%s), skipping.",
                    artist,
                    name,
                    status,
                )
                continue
            video_id = decision["source"]["video_id"]

            if save_path not in files:
                path_files = set()
                files[save_path] = path_files
                remove_abandoned_fetch_dirs(save_path)
            else:
                path_files = files[save_path]

            path_files.add(f"{file_name}.mp3")

            if (
                kwargs["no_overwrites"]
                and not kwargs["skip_mp3"]
                and path.exists(mp3file_path)
            ):
                print(f"File {mp3file_path} already exists, we do not overwrite it ")
                continue
            if kwargs["skip_mp3"] and any(
                path.exists(f"{file_path}{suffix}") for suffix in INTERMEDIATE_SUFFIXES
            ):
                # Without MP3 conversion the download itself is the result,
                # and one that is already there is kept.
                print(f"File {file_path} already exists, we do not overwrite it ")
                continue

            # "outtmpl" is set per attempt, below.
            ydl_opts = {
                "proxy": kwargs.get("proxy"),
                "default_search": "ytsearch",
                "format": kwargs.get("format_str", "bestaudio/best"),
                "postprocessors": sponsorblock_postprocessor.copy(),
                "noplaylist": True,
                "no_color": False,
                "postprocessor_args": [
                    "-metadata",
                    "title=" + name,
                    "-metadata",
                    "artist=" + artist,
                    "-metadata",
                    "album=" + album,
                ],
            }
            ydl_opts.update(resilient_ydl_options(kwargs))
            cookie_spec = browser_cookie_spec(
                kwargs.get("cookies_from_browser"),
                kwargs.get("cookies_browser_profile"),
            )
            if cookie_spec:
                ydl_opts["cookiesfrombrowser"] = cookie_spec
            if not kwargs["skip_mp3"]:
                mp3_postprocess_opts = {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "192",
                }
                ydl_opts["postprocessors"].append(mp3_postprocess_opts.copy())

            hls_opts = copy.deepcopy(ydl_opts)
            hls_opts["format"] = HLS_FALLBACK_FORMAT
            hls_opts["extractor_args"] = {
                "youtube": {"player_client": ["web_safari"]}
            }
            progressive_opts = copy.deepcopy(ydl_opts)
            progressive_opts.pop("cookiesfrombrowser", None)
            progressive_opts["format"] = PROGRESSIVE_FALLBACK_FORMAT
            progressive_opts["extractor_args"] = {
                "youtube": {"player_client": ["android_vr"]}
            }
            primary_attempt = (
                ydl_opts,
                f"https://music.youtube.com/watch?v={video_id}",
                "preferred audio-only stream",
            )
            hls_attempt = (
                hls_opts,
                f"https://www.youtube.com/watch?v={video_id}",
                "YouTube HLS stream",
            )
            progressive_attempt = (
                progressive_opts,
                f"https://www.youtube.com/watch?v={video_id}",
                "YouTube progressive fallback",
            )
            if kwargs.get("youtube_hls_preferred"):
                attempts = [hls_attempt, primary_attempt]
            elif kwargs.get("youtube_hls_fallback"):
                attempts = [primary_attempt, hls_attempt]
            else:
                attempts = [primary_attempt]
            if kwargs.get("youtube_progressive_fallback"):
                attempts.append(progressive_attempt)

            # Fetch into a directory that did not exist a moment ago, check
            # the result, tag it there, and only then move it over the cached
            # file in one step. Nothing on disk can be mistaken for this
            # download, and a fetch that fails or is killed, at any point,
            # leaves the old file exactly as it was.
            workdir = tempfile.mkdtemp(prefix=FETCH_DIR_PREFIX, dir=save_path)
            try:
                if kwargs["skip_mp3"]:
                    finished = fetch_unconverted(attempts, workdir, file_name, name)
                    if finished is None:
                        print(f"Failed to download {name}, make sure yt_dlp is up to date")
                        log.warning("Download may have failed for: %s", name)
                        continue
                    os.replace(
                        finished, path.join(save_path, path.basename(finished))
                    )
                    # machine-readable marker consumed by the web UI (web.py)
                    print(f"Saved {path.basename(finished)}")
                    continue

                fetched_mp3 = fetch_verified_mp3(
                    attempts, workdir, file_name, decision, name
                )
                if fetched_mp3 is None:
                    print(f"Failed to download {name}, make sure yt_dlp is up to date")
                    log.warning("Download may have failed for: %s", name)
                    continue
                set_tags(temp, fetched_mp3, kwargs)
                os.replace(fetched_mp3, mp3file_path)
                # machine-readable marker consumed by the web UI (web.py)
                print(f"Saved {file_name}.mp3")
            finally:
                shutil.rmtree(workdir, ignore_errors=True)
        if kwargs["remove_trailing_tracks"] == "y":
            for save_path in files:
                for f in os.listdir(save_path):
                    if path.isdir(path.join(save_path, f)):
                        continue
                    if f not in files[save_path]:
                        print(f"File {f} is not in the playlist anymore, we delete it")
                        os.remove(path.join(save_path, f))


def multicore_find_and_download_songs(kwargs):
    """
    function handles divinding songs to be downloaded among the specified number of CPU's
    extra songs are shared among the CPU's
    each cpu then handles its own batch through the multihandler fn
    """
    reference_file = kwargs["reference_file"]
    lines = []
    with open(reference_file, "r", encoding="utf-8") as file:
        for line in file:
            lines.append(line)
    cpu_count = kwargs["multi_core"]
    number_of_songs = len(lines)
    songs_per_cpu = number_of_songs // cpu_count
    extra_songs = number_of_songs % cpu_count

    cpu_count_list = []
    for cpu in range(cpu_count):
        songs = songs_per_cpu
        if cpu < extra_songs:
            songs = songs + 1
        cpu_count_list.append(songs)

    index = 0
    file_segments = []
    for cpu in cpu_count_list:
        right = cpu + index
        segment = lines[index:right]
        index = index + cpu
        file_segments.append(segment)

    processes = []
    segment_index = 0
    for segment in file_segments:
        p = multiprocessing.Process(
            target=multicore_handler, args=(segment_index, segment, kwargs.copy())
        )
        processes.append(p)
        segment_index += 1

    for p in processes:
        p.start()
    for p in processes:
        p.join()


def multicore_handler(segment_index, segment, kwargs):
    """
    function to handle each unique processor spawned download job
    :param segment_index: to be used for naming the reference file to be used for processor's download batch
    :param segment: list of songs to be downloaded using spawning processor
    """
    reference_filename = f"{segment_index}.txt"
    with open(reference_filename, "w+", encoding="utf-8") as file_out:
        for line in segment:
            file_out.write(line)

    kwargs["reference_file"] = reference_filename
    find_and_download_songs(kwargs)

    if os.path.exists(reference_filename):
        os.remove(reference_filename)


def download_songs(**kwargs):
    """
    Downloads songs from the YouTube URL passed to either current directory or download_directory, as it is passed.  [made small typo change]
    :param kwargs: keyword arguments to be passed on between functions when downloading
    """
    match_store_path = kwargs.get("match_store_path") or path.join(
        kwargs["output_dir"], MATCHES_FILENAME
    )
    resolver = kwargs.get("resolver") or TrackResolver(MatchStore(match_store_path))
    decisions = {}
    for url in kwargs["songs"]["urls"]:
        log.debug("Downloading to %s", url["save_path"])
        for track in url["songs"]:
            decision = resolver.resolve(track)
            track["match_decision"] = decision
            spotify_id = track.get("spotify_id")
            if spotify_id:
                decisions[spotify_id] = decision
    # machine-readable marker consumed by the web UI progress parser (web.py)
    print(f"Total songs: {sum(len(url['songs']) for url in kwargs['songs']['urls'])}")
    reference_file = DOWNLOAD_LIST
    track_db = write_tracks(reference_file, kwargs["songs"])
    if not shutil._samefile(reference_file, kwargs["output_dir"] + "/" + reference_file):
        shutil.copy(reference_file, kwargs["output_dir"] + "/" + reference_file)
        os.remove(reference_file)
    reference_file = str(kwargs["output_dir"]) + "/" + reference_file
    kwargs["reference_file"] = reference_file
    kwargs["track_db"] = track_db
    if kwargs["multi_core"] > 1:
        multicore_find_and_download_songs(kwargs)
    else:
        find_and_download_songs(kwargs)
    os.remove(reference_file)
    return decisions
