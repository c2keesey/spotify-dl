"""
Playlist sync module for spotify-dl.
Keeps local directories in sync with specified Spotify playlists.
"""
import functools
import json
import os
import shutil
import sys
import tempfile
import unicodedata
from datetime import datetime
from pathlib import Path

import spotipy
from spotipy.oauth2 import SpotifyClientCredentials

from spotify_dl.constants import MANIFEST_FILENAME, MATCHES_FILENAME
from spotify_dl.manifest_lock import EXIT_TRY_LATER, ManifestBusy, manifest_lock
from spotify_dl.resolver import MatchStore, TrackResolver, is_approved_decision
from spotify_dl.scaffold import log, get_tokens
from spotify_dl.spotify import fetch_tracks, parse_spotify_url, get_item_name
from spotify_dl.utils import sanitize
from spotify_dl.youtube import download_songs, default_filename


def load_config(config_path):
    """Load and validate sync config file."""
    config_path = os.path.expanduser(config_path)
    if not os.path.exists(config_path):
        log.error("Config file not found: %s", config_path)
        sys.exit(1)

    with open(config_path, "r", encoding="utf-8") as f:
        config = json.load(f)

    if "output_dir" not in config:
        log.error("Config missing required 'output_dir' field")
        sys.exit(1)

    config["output_dir"] = os.path.expanduser(config["output_dir"])

    # Load folder mapping if specified
    folder_mapping, playlist_names = load_folder_mapping(config, config_path)
    config["_folder_mapping"] = folder_mapping
    config["_playlist_names"] = playlist_names

    # Either playlists or folders_file must be provided
    has_playlists = "playlists" in config and config["playlists"]
    has_folders = bool(playlist_names)
    if not has_playlists and not has_folders:
        log.error("Config must have 'playlists' or 'folders_file' with playlist names")
        sys.exit(1)

    return config


def load_folder_mapping(config, config_path):
    """
    Load folder mapping from config.
    Supports:
    - 'folders': inline dict mapping folder names to playlist names
    - 'folders_file': path to JSON file with folder mapping
    Returns:
    - reverse_mapping: playlist_name -> folder_name
    - all_playlist_names: set of all playlist names to sync
    """
    folder_mapping = {}

    if "folders_file" in config:
        folders_path = config["folders_file"]
        if not os.path.isabs(folders_path):
            # Relative to config file location
            folders_path = os.path.join(os.path.dirname(config_path), folders_path)
        folders_path = os.path.expanduser(folders_path)

        if os.path.exists(folders_path):
            with open(folders_path, "r", encoding="utf-8") as f:
                folder_mapping = json.load(f)
        else:
            log.warning("Folders file not found: %s", folders_path)

    elif "folders" in config:
        folder_mapping = config["folders"]

    # Build reverse mapping: playlist_name -> folder_name
    # Also collect all playlist names
    reverse_mapping = {}
    all_playlist_names = set()
    for folder_name, playlist_names in folder_mapping.items():
        for name in playlist_names:
            # Strip .json extension if present
            clean_name = name[:-5] if name.endswith(".json") else name
            reverse_mapping[clean_name] = folder_name
            all_playlist_names.add(clean_name)

    return reverse_mapping, all_playlist_names


def get_playlist_folder(playlist_name, folder_mapping):
    """
    Get the folder for a playlist based on the folder mapping.
    Returns the folder name if found, None otherwise.
    """
    return folder_mapping.get(playlist_name)


def fetch_user_playlists(sp, user_id):
    """
    Fetch all playlists for a user.
    Returns a dict mapping playlist_name -> (playlist_id, playlist_url)
    """
    playlists = {}
    offset = 0
    while True:
        results = sp.user_playlists(user_id, limit=50, offset=offset)
        items = results.get("items", [])
        if not items:
            break
        for playlist in items:
            if playlist:
                name = playlist.get("name")
                playlist_id = playlist["id"]
                playlist_url = playlist["external_urls"]["spotify"]
                playlists[name] = (playlist_id, playlist_url)
        offset += len(items)
        if not results.get("next"):
            break
    return playlists


def find_playlist_by_name(user_playlists, playlist_name):
    """
    Find a playlist by name from user's playlists.
    Returns (playlist_id, playlist_url) if found, (None, None) otherwise.
    """
    # Exact match
    if playlist_name in user_playlists:
        return user_playlists[playlist_name]

    # Case-insensitive match
    for name, info in user_playlists.items():
        if name.lower() == playlist_name.lower():
            return info

    return None, None


def load_manifest(output_dir):
    """Load manifest or return empty structure if not exists."""
    manifest_path = Path(output_dir) / MANIFEST_FILENAME
    if manifest_path.exists():
        with open(manifest_path, "r", encoding="utf-8") as f:
            manifest = json.load(f)
    else:
        manifest = {}

    manifest["version"] = 2
    manifest.setdefault("cache", {})
    manifest.setdefault("playlists", {})
    manifest.setdefault("matches", {})
    manifest.setdefault("playlist_url_cache", {})
    for spotify_id, entry in manifest["cache"].items():
        if entry.get("match"):
            manifest["matches"].setdefault(spotify_id, entry["match"])
    return manifest


def downloaded_source_id(entry):
    """Return the source a cached file was fetched from, as recorded then.

    Sync downloads record ``youtube_video_id``. spotify-macro stores previews
    and SoundCloud audio in the same cache under ``source_id``. Files that
    ``reconcile_cache.py`` registered from disk, and downloads older than
    source pinning, carry neither.
    """
    if not entry:
        return None
    return entry.get("youtube_video_id") or entry.get("source_id") or None


def get_verified_cache_entry(manifest, spotify_id):
    """Return a cache entry only when it records a download of its source.

    The decision stored with the file, the current decision and the source
    recorded at download time must all name the same approved source. The
    download record is what ties the bytes on disk to the decision: without
    it, an approved decision attached to a file that was already cached makes
    that file look verified whatever it contains.

    The record says what this entry downloaded, not what the file holds now:
    two recordings of one title share a cache filename, and the later
    download replaces the earlier one's audio.
    """
    entry = manifest.get("cache", {}).get(spotify_id)
    if not entry:
        return None
    cached_decision = entry.get("match")
    current_decision = manifest.get("matches", {}).get(spotify_id) or cached_decision
    if not (
        is_approved_decision(cached_decision)
        and is_approved_decision(current_decision)
    ):
        return None
    cached_video_id = (cached_decision.get("source") or {}).get("video_id")
    current_video_id = (current_decision.get("source") or {}).get("video_id")
    return (
        entry
        if cached_video_id
        and cached_video_id == current_video_id
        and downloaded_source_id(entry) == cached_video_id
        else None
    )


def is_preview_entry(entry):
    """Return True when a cache entry's file is a clip, not the whole track.

    spotify-macro stores 30-second previews in this cache for audio analysis,
    under decisions whose resolution method ends in "_preview". They are
    verified for that purpose and are not a download of the track.
    """
    method = ((entry or {}).get("match") or {}).get("resolution_method")
    return str(method or "").endswith("_preview")


def audit_match_decisions(tracks, manifest, resolver):
    """Resolve tracks without downloading or blessing opaque cache files."""
    counts = {"verified": 0, "ambiguous": 0, "rejected": 0, "manual": 0}
    for spotify_id in sorted(tracks):
        decision = resolver.resolve(tracks[spotify_id])
        manifest["matches"][spotify_id] = decision
        counts[decision["status"]] += 1

        entry = manifest["cache"].get(spotify_id)
        if not entry:
            continue
        _record_decision_for_cached_file(entry, decision)
    return counts


def _record_decision_for_cached_file(entry, decision):
    """Record a new decision beside a file that was not downloaded again.

    The file keeps its approval only when the decision it already carried
    pinned the same approved source and the entry records a download of that
    source. Otherwise the decision describes audio that is not on disk, and
    the file is marked stale, ambiguous or rejected instead of inheriting it.
    """
    cached_decision = entry.get("match")
    cached_video_id = ((cached_decision or {}).get("source") or {}).get(
        "video_id"
    )
    resolved_video_id = (decision.get("source") or {}).get("video_id")
    if (
        is_approved_decision(cached_decision)
        and is_approved_decision(decision)
        and cached_video_id
        and cached_video_id == resolved_video_id
        and downloaded_source_id(entry) == cached_video_id
    ):
        entry["match"] = decision
        entry["match_status"] = decision["status"]
    else:
        entry["match_status"] = (
            decision["status"]
            if decision["status"] in {"ambiguous", "rejected"}
            else "stale"
        )


def record_download_outcome(manifest, spotify_id, track, outcome):
    """Persist one batch result and return the filename written, if any.

    When the batch fetched nothing for the track, whatever is already cached
    for it is still there, untouched. It must not take on the new decision:
    that is how files of unrecorded origin became "verified".
    """
    decision = outcome["match"]
    if decision:
        manifest["matches"][spotify_id] = decision
    filename = outcome["filename"]
    if not filename:
        entry = manifest["cache"].get(spotify_id)
        if entry and decision:
            _record_decision_for_cached_file(entry, decision)
        return None
    manifest["cache"][spotify_id] = {
        "name": track["name"],
        "artist": track["artist"],
        "filename": filename,
        "downloaded_at": datetime.now().isoformat(),
        "youtube_video_id": decision["source"]["video_id"],
        "match_status": decision["status"],
        "match": decision,
    }
    return filename


def apply_manual_decision(manifest, spotify_id, decision):
    """Make a manual override authoritative without relabeling old audio."""
    manifest["matches"][spotify_id] = decision
    entry = manifest["cache"].get(spotify_id)
    if not entry:
        return
    cached_video_id = ((entry.get("match") or {}).get("source") or {}).get(
        "video_id"
    )
    manual_video_id = (decision.get("source") or {}).get("video_id")
    if (
        decision["status"] == "manual"
        and cached_video_id
        and cached_video_id == manual_video_id
        and downloaded_source_id(entry) == cached_video_id
    ):
        entry["match"] = decision
        entry["match_status"] = "manual"
    else:
        entry["match_status"] = (
            "rejected" if decision["status"] == "rejected" else "stale"
        )


def classify_sync_actions(
    current_songs,
    previous_songs,
    manifest,
    cache_dir,
    playlist_dir,
):
    """Classify current membership by verified file availability."""
    needs_copy = []
    needs_download = []
    for spotify_id in sorted(current_songs):
        entry = get_verified_cache_entry(manifest, spotify_id)
        if entry and is_preview_entry(entry):
            # A clip cached for analysis. It does not belong in a playlist
            # folder, and its source is not one this downloader can fetch.
            continue
        if not entry or not (cache_dir / entry["filename"]).exists():
            needs_download.append(spotify_id)
        elif not (playlist_dir / entry["filename"]).exists():
            needs_copy.append(spotify_id)
    return {
        "to_add": set(needs_download) | set(needs_copy),
        "to_remove": set(previous_songs) - set(current_songs),
        "needs_copy": needs_copy,
        "needs_download": needs_download,
    }


def save_manifest(output_dir, manifest):
    """Atomically write manifest (write to temp, then rename)."""
    manifest_path = Path(output_dir) / MANIFEST_FILENAME
    fd, tmp_path = tempfile.mkstemp(dir=output_dir, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(manifest, f, indent=2)
        os.replace(tmp_path, manifest_path)
    except Exception:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


def generate_filename(track, max_bytes=200):
    """
    Generate filename using existing default_filename pattern.
    Truncates to max_bytes to avoid filesystem limits (macOS: 255 bytes).
    Leaves room for .mp3 extension and some buffer.
    """
    filename = default_filename(name=track["name"], artist=track["artist"])

    # Truncate if too long (accounting for multibyte characters)
    encoded = filename.encode('utf-8')
    if len(encoded) > max_bytes:
        # Truncate and decode safely
        truncated = encoded[:max_bytes].decode('utf-8', errors='ignore')
        # Remove any partial character at the end
        filename = truncated.rstrip()

    return filename


def _file_identity(file_path):
    """Return what tells this file apart from any other written to its name."""
    try:
        stat = os.stat(file_path)
    except OSError:
        return None
    return (stat.st_ino, stat.st_size, stat.st_mtime_ns)


def _name_key(filename):
    """Return one key for names a filesystem may store as a single file.

    Canonical caseless matching: decompose, fold, decompose again. Folding
    can undo normalisation, and composing first misses some title-case forms.
    """
    return unicodedata.normalize(
        "NFD", unicodedata.normalize("NFD", filename).casefold()
    )


def _download_batch(batch, cache_dir, config, multi_core, *, no_overwrites):
    """Resolve and fetch one batch; return the decisions, or {} on an error."""
    songs_data = {
        "urls": [{"save_path": cache_dir, "songs": [track for _, track, _ in batch]}]
    }
    log.info("Downloading %d songs with %d cores", len(batch), multi_core or 1)
    try:
        return download_songs(
            songs=songs_data,
            output_dir=str(cache_dir),
            format_str=config.get("format_str", "bestaudio/best"),
            skip_mp3=config.get("skip_mp3", False),
            keep_playlist_order=False,
            no_overwrites=no_overwrites,
            remove_trailing_tracks="n",
            use_sponsorblock=config.get("use_sponsorblock", "no"),
            file_name_f=default_filename,
            multi_core=multi_core,
            proxy=config.get("proxy", ""),
            cookies_from_browser=config.get("cookies_from_browser"),
            cookies_browser_profile=config.get("cookies_browser_profile"),
            youtube_hls_fallback=config.get("youtube_hls_fallback", False),
            youtube_hls_preferred=config.get("youtube_hls_preferred", False),
            youtube_progressive_fallback=config.get(
                "youtube_progressive_fallback", False
            ),
            download_retries=config.get("download_retries", 10),
            fragment_retries=config.get("fragment_retries", 10),
            extractor_retries=config.get("extractor_retries", 5),
            retry_backoff_seconds=config.get("retry_backoff_seconds", 2.0),
            retry_backoff_max_seconds=config.get(
                "retry_backoff_max_seconds", 60.0
            ),
            sleep_interval_requests=config.get(
                "sleep_interval_requests", 1.0
            ),
            sleep_interval=config.get("sleep_interval", 1.0),
            max_sleep_interval=config.get("max_sleep_interval", 3.0),
            match_store_path=config.get("_match_store_path"),
        )
    except Exception as e:
        log.error("Batch download error: %s", e)
        return {}


def download_to_cache_batch(tracks, cache_dir, config, multi_core=0):
    """
    Download multiple songs to cache directory using multi-core support.
    Returns every match decision, and a filename only for a track whose
    approved source was fetched into that file during this call.

    The downloader replaces a cached file only with a finished download, so a
    track that could not be fetched keeps the file it had, and is reported
    without a filename. "The file exists" therefore proves nothing here; what
    counts is that the file at the name changed.

    Cache files are named from artist and title. Two recordings of one song,
    and names that differ only in case or Unicode form, can be one file. The
    first track for a name is fetched with the rest of the batch. A later one
    is taken on its own afterwards: it shares the file when it was approved
    for the same source, is reported without a filename when the file now
    holds a different recording, and is fetched normally when the first track
    produced nothing.

    Args:
        tracks: List of (spotify_id, track_dict) tuples
        cache_dir: Path to cache directory
        config: Sync configuration dict
        multi_core: Number of CPU cores to use (0 = single core)
    """
    cache_dir.mkdir(parents=True, exist_ok=True)

    first_for_name = []
    later_for_name = []
    claimed = set()
    for spotify_id, track in tracks:
        filename = generate_filename(track) + ".mp3"
        key = _name_key(filename)
        (later_for_name if key in claimed else first_for_name).append(
            (spotify_id, track, filename)
        )
        claimed.add(key)

    results = {}
    # identity of each file fetched during this call -> the source it holds
    fetched_sources = {}

    def fetch(batch, cores):
        before = {
            spotify_id: _file_identity(cache_dir / filename)
            for spotify_id, _, filename in batch
        }
        decisions = _download_batch(
            batch, cache_dir, config, cores, no_overwrites=False
        )
        for spotify_id, track, filename in batch:
            decision = decisions.get(spotify_id)
            identity = _file_identity(cache_dir / filename)
            fetched = (
                is_approved_decision(decision)
                and identity is not None
                and identity != before[spotify_id]
            )
            if fetched:
                fetched_sources[identity] = decision["source"]["video_id"]
            elif is_approved_decision(decision):
                log.warning("Download may have failed for: %s", track["name"])
            results[spotify_id] = {
                "filename": filename if fetched else None,
                "match": decision,
            }

    if first_for_name:
        fetch(first_for_name, multi_core)
    for item in later_for_name:
        spotify_id, track, filename = item
        held_source = fetched_sources.get(_file_identity(cache_dir / filename))
        if held_source is None:
            fetch([item], 0)
            continue
        # The file was fetched a moment ago for another track. Resolve this
        # one without fetching: with no_overwrites the existing file is kept.
        decision = _download_batch(
            [item], cache_dir, config, 0, no_overwrites=True
        ).get(spotify_id)
        same_source = (
            is_approved_decision(decision)
            and decision["source"]["video_id"] == held_source
        )
        if is_approved_decision(decision) and not same_source:
            log.warning(
                "%s was not fetched: %s holds another recording of that title",
                track["name"],
                filename,
            )
        results[spotify_id] = {
            "filename": filename if same_source else None,
            "match": decision,
        }

    return results


def _configured_output_dir(config_path):
    """Return the output directory a config names, or None if it names none."""
    try:
        with open(os.path.expanduser(config_path), "r", encoding="utf-8") as f:
            return Path(os.path.expanduser(json.load(f)["output_dir"]))
    except (OSError, ValueError, KeyError, TypeError):
        return None


def one_writer(purpose, create_output_dir=False):
    """Run a function of a config path only while it is the manifest's one writer.

    The function loads the manifest, changes it and saves it, often over many
    minutes. Anything else that saved it in between would be overwritten, and
    spotify-macro's scheduled audio refresh writes it every morning. If the
    lock is taken, nothing is read or changed and the process exits with
    EX_TEMPFAIL.
    """

    def decorate(function):
        @functools.wraps(function)
        def locked(config_path, *args, **kwargs):
            output_dir = _configured_output_dir(config_path)
            if output_dir is not None and create_output_dir:
                output_dir.mkdir(parents=True, exist_ok=True)
            if output_dir is None or not output_dir.is_dir():
                # Nothing to lock yet. The function reports a bad config or a
                # missing directory in its own words.
                return function(config_path, *args, **kwargs)
            try:
                with manifest_lock(output_dir, purpose=purpose):
                    return function(config_path, *args, **kwargs)
            except ManifestBusy as busy:
                log.error("%s", busy)
                sys.exit(EXIT_TRY_LATER)

        return locked

    return decorate


@one_writer("spotify-dl sync", create_output_dir=True)
def run_sync(
    config_path,
    dry_run=False,
    limit=0,
    limit_playlists=0,
    multi_core=0,
    match_store_path=None,
    audit_matches=False,
):
    """
    Main sync function.
    Fetches current playlist state from Spotify and syncs local directories.

    Args:
        config_path: Path to sync config file
        dry_run: If True, show what would happen without making changes
        limit: Max songs to download (0 = no limit)
        limit_playlists: Max playlists to process (0 = no limit)
        multi_core: Number of CPU cores for parallel downloads (0 = single core)
        match_store_path: Optional override for the persistent match store
        audit_matches: Resolve and persist decisions without downloading
    """
    config = load_config(config_path)
    output_dir = Path(config["output_dir"])
    output_dir.mkdir(parents=True, exist_ok=True)

    manifest = load_manifest(output_dir)
    cache_dir = output_dir / ".cache"
    config["_match_store_path"] = str(
        match_store_path or output_dir / MATCHES_FILENAME
    )
    match_store = MatchStore(config["_match_store_path"])

    tokens = get_tokens()
    if tokens is None:
        sys.exit(1)
    client_id, client_secret = tokens

    sp = spotipy.Spotify(
        auth_manager=SpotifyClientCredentials(
            client_id=client_id, client_secret=client_secret
        )
    )

    # Initialize playlist_url_cache in manifest if not present
    if "playlist_url_cache" not in manifest:
        manifest["playlist_url_cache"] = {}

    # Build list of playlists to sync
    # Either from URLs in config, or by looking up names from folders_file
    playlists_to_sync = []  # List of (playlist_id, playlist_url, playlist_name)

    # First, add any explicit playlist URLs from config
    for playlist_url in config.get("playlists", []):
        item_type, playlist_id = parse_spotify_url(playlist_url)
        if item_type != "playlist":
            log.warning("Skipping non-playlist URL: %s", playlist_url)
            continue
        playlist_name = get_item_name(sp, item_type, playlist_id)
        playlists_to_sync.append((playlist_id, playlist_url, playlist_name))

    # Then, look up playlists from folders_file by name
    playlist_names_to_find = config.get("_playlist_names", set())
    if playlist_names_to_find:
        # Fetch user's playlists if spotify_user_id is configured
        user_id = config.get("spotify_user_id")
        if not user_id:
            log.error("'spotify_user_id' required in config to look up playlists by name")
            sys.exit(1)

        log.info("Fetching playlists for user: %s", user_id)
        user_playlists = fetch_user_playlists(sp, user_id)
        log.info("Found %d playlists", len(user_playlists))

        for name in playlist_names_to_find:
            # Check if we already have this playlist from URLs
            if any(p[2] == name for p in playlists_to_sync):
                continue

            # Check manifest cache first
            if name in manifest["playlist_url_cache"]:
                cached = manifest["playlist_url_cache"][name]
                playlist_id = cached["id"]
                playlist_url = cached["url"]
            else:
                # Find in user's playlists
                playlist_id, playlist_url = find_playlist_by_name(user_playlists, name)
                if playlist_id is None:
                    log.warning("Could not find playlist: %s", name)
                    continue
                # Cache the found URL
                manifest["playlist_url_cache"][name] = {
                    "id": playlist_id,
                    "url": playlist_url,
                }
                save_manifest(output_dir, manifest)

            playlists_to_sync.append((playlist_id, playlist_url, name))

    # Apply playlist limit
    if limit_playlists and len(playlists_to_sync) > limit_playlists:
        log.info("Limiting to %d playlists (of %d total)", limit_playlists, len(playlists_to_sync))
        playlists_to_sync = playlists_to_sync[:limit_playlists]

    log.info("Syncing %d playlists to %s", len(playlists_to_sync), output_dir)

    playlist_songs = {}
    playlist_names = {}

    for playlist_id, playlist_url, playlist_name in playlists_to_sync:
        playlist_names[playlist_id] = playlist_name
        log.info("Fetching tracks from: %s", playlist_name)

        tracks = fetch_tracks(sp, "playlist", playlist_id)
        for track in tracks:
            manual_decision = match_store.manual_decision_for(track)
            if manual_decision is not None:
                apply_manual_decision(
                    manifest,
                    track["spotify_id"],
                    manual_decision,
                )
        playlist_songs[playlist_id] = {t["spotify_id"]: t for t in tracks}

        folder = get_playlist_folder(playlist_name, config.get("_folder_mapping", {}))
        if playlist_id not in manifest["playlists"]:
            manifest["playlists"][playlist_id] = {
                "name": playlist_name,
                "url": playlist_url,
                "folder": folder,
                "songs": [],
                "last_synced": None,
            }
        else:
            # Update folder if changed
            manifest["playlists"][playlist_id]["folder"] = folder

    if audit_matches:
        audit_tracks = {
            spotify_id: track
            for songs in playlist_songs.values()
            for spotify_id, track in songs.items()
            if spotify_id
        }
        for spotify_id in manifest["cache"]:
            if spotify_id in audit_tracks:
                continue
            try:
                fetched = fetch_tracks(sp, "track", spotify_id)
            except Exception as error:
                log.warning(
                    "Could not fetch Spotify metadata for cached track %s: %s",
                    spotify_id,
                    error,
                )
                continue
            if fetched:
                audit_tracks[spotify_id] = fetched[0]

        counts = audit_match_decisions(
            audit_tracks,
            manifest,
            TrackResolver(match_store),
        )
        save_manifest(output_dir, manifest)
        log.info(
            "Match audit complete: %d verified, %d manual, %d ambiguous, %d rejected",
            counts["verified"],
            counts["manual"],
            counts["ambiguous"],
            counts["rejected"],
        )
        return counts

    total_to_download = 0
    total_to_copy = 0
    total_to_remove = 0

    actions = {}

    folder_mapping = config.get("_folder_mapping", {})

    for playlist_id, songs in playlist_songs.items():
        playlist_name = playlist_names[playlist_id]
        folder = get_playlist_folder(playlist_name, folder_mapping)
        if folder:
            playlist_dir = output_dir / sanitize(folder) / sanitize(playlist_name)
        else:
            playlist_dir = output_dir / sanitize(playlist_name)

        prev_songs = set(manifest["playlists"].get(playlist_id, {}).get("songs", []))
        curr_songs = set(songs.keys())

        sync_actions = classify_sync_actions(
            curr_songs,
            prev_songs,
            manifest,
            cache_dir,
            playlist_dir,
        )
        to_add = sync_actions["to_add"]
        to_remove = sync_actions["to_remove"]
        needs_copy = sync_actions["needs_copy"]
        needs_download = sync_actions["needs_download"]

        total_to_download += len(needs_download)
        total_to_copy += len(needs_copy)
        total_to_remove += len(to_remove)

        actions[playlist_id] = {
            "playlist_name": playlist_name,
            "folder": folder,
            "playlist_dir": playlist_dir,
            "songs": songs,
            "to_add": to_add,
            "to_remove": to_remove,
            "needs_download": needs_download,
            "needs_copy": needs_copy,
        }

    if limit and total_to_download > limit:
        log.info(
            "Sync plan: %d to download (limited to %d), %d to copy from cache, %d to remove",
            total_to_download,
            limit,
            total_to_copy,
            total_to_remove,
        )
    else:
        log.info(
            "Sync plan: %d to download, %d to copy from cache, %d to remove",
            total_to_download,
            total_to_copy,
            total_to_remove,
        )

    if dry_run:
        for playlist_id, action in actions.items():
            if action["folder"]:
                log.info("\n[%s / %s]", action["folder"], action["playlist_name"])
            else:
                log.info("\n[%s]", action["playlist_name"])
            if action["needs_download"]:
                for sid in action["needs_download"]:
                    track = action["songs"][sid]
                    log.info("  + DOWNLOAD: %s - %s", track["artist"], track["name"])
            if action["needs_copy"]:
                for sid in action["needs_copy"]:
                    track = action["songs"][sid]
                    log.info("  + COPY: %s - %s", track["artist"], track["name"])
            if action["to_remove"]:
                for sid in action["to_remove"]:
                    if sid in manifest["cache"]:
                        log.info("  - REMOVE: %s", manifest["cache"][sid]["filename"])
        log.info("\nDry run complete. No changes made.")
        return

    # Build mapping: spotify_id -> list of (playlist_id, track) for songs needing download
    song_to_playlists = {}
    all_downloads = []
    for playlist_id, action in actions.items():
        for sid in action["needs_download"]:
            track = action["songs"][sid]
            if sid not in song_to_playlists:
                song_to_playlists[sid] = []
                all_downloads.append((sid, track))
            song_to_playlists[sid].append(playlist_id)

    # Apply download limit
    if limit and len(all_downloads) > limit:
        log.info("Limiting downloads to %d (of %d needed)", limit, len(all_downloads))
        all_downloads = all_downloads[:limit]
        # Update song_to_playlists to only include limited songs
        limited_sids = {sid for sid, _ in all_downloads}
        song_to_playlists = {k: v for k, v in song_to_playlists.items() if k in limited_sids}

    # First, copy any songs already in cache to their playlists
    for playlist_id, action in actions.items():
        playlist_dir = action["playlist_dir"]
        playlist_dir.mkdir(parents=True, exist_ok=True)
        for sid in action["needs_copy"]:
            entry = get_verified_cache_entry(manifest, sid)
            if not entry:
                continue
            filename = entry["filename"]
            src = cache_dir / filename
            dst = playlist_dir / filename
            if src.exists() and not dst.exists():
                log.info("Copying to %s: %s", action["playlist_name"], filename)
                shutil.copy2(src, dst)

    # Batch download and copy - process in chunks
    batch_size = config.get("batch_size", 25)
    total_batches = (len(all_downloads) + batch_size - 1) // batch_size if all_downloads else 0

    for batch_num in range(total_batches):
        batch_start = batch_num * batch_size
        batch_end = min(batch_start + batch_size, len(all_downloads))
        batch = all_downloads[batch_start:batch_end]

        log.info("Processing batch %d/%d (%d songs)", batch_num + 1, total_batches, len(batch))

        # Download this batch
        downloaded = download_to_cache_batch(batch, cache_dir, config, multi_core)

        # Update manifest and copy to playlists for this batch
        for sid, outcome in downloaded.items():
            track = next(t for s, t in batch if s == sid)
            filename = record_download_outcome(manifest, sid, track, outcome)
            if not filename:
                continue

            # Copy to all playlists that need this song
            src = cache_dir / filename
            for playlist_id in song_to_playlists.get(sid, []):
                playlist_dir = actions[playlist_id]["playlist_dir"]
                playlist_dir.mkdir(parents=True, exist_ok=True)
                dst = playlist_dir / filename
                if src.exists() and not dst.exists():
                    log.info("Copying to %s: %s", actions[playlist_id]["playlist_name"], filename)
                    shutil.copy2(src, dst)

        save_manifest(output_dir, manifest)

    # Final phase: cleanup removals and update playlist metadata
    for playlist_id, action in actions.items():
        playlist_dir = action["playlist_dir"]

        for sid in action["to_remove"]:
            if sid in manifest["cache"]:
                filename = manifest["cache"][sid]["filename"]
                file_path = playlist_dir / filename
                if file_path.exists():
                    log.info(
                        "Removing from %s: %s", action["playlist_name"], filename
                    )
                    file_path.unlink()

        manifest["playlists"][playlist_id]["songs"] = list(action["songs"].keys())
        manifest["playlists"][playlist_id]["last_synced"] = datetime.now().isoformat()
        save_manifest(output_dir, manifest)

    log.info("Sync complete!")


@one_writer("spotify-dl repair")
def run_repair(config_path, dry_run=False):
    """
    Repair function: copy cached songs to playlists without downloading.
    Useful for recovering from interrupted syncs or re-sorting existing cache.
    """
    config = load_config(config_path)
    output_dir = Path(config["output_dir"])

    if not output_dir.exists():
        log.error("Output directory does not exist: %s", output_dir)
        sys.exit(1)

    manifest = load_manifest(output_dir)
    cache_dir = output_dir / ".cache"

    if not manifest.get("cache"):
        log.info("No songs in cache, nothing to repair")
        return

    tokens = get_tokens()
    if tokens is None:
        sys.exit(1)
    client_id, client_secret = tokens

    sp = spotipy.Spotify(
        auth_manager=SpotifyClientCredentials(
            client_id=client_id, client_secret=client_secret
        )
    )

    # Get playlists from manifest
    if not manifest.get("playlists"):
        log.info("No playlists in manifest, nothing to repair")
        return

    folder_mapping = config.get("_folder_mapping", {})
    total_copied = 0
    total_missing = 0

    log.info("Checking %d playlists against %d cached songs",
             len(manifest["playlists"]), len(manifest["cache"]))

    for playlist_id, playlist_info in manifest["playlists"].items():
        playlist_name = playlist_info.get("name", "Unknown")
        folder = get_playlist_folder(playlist_name, folder_mapping)

        if folder:
            playlist_dir = output_dir / sanitize(folder) / sanitize(playlist_name)
        else:
            playlist_dir = output_dir / sanitize(playlist_name)

        # Fetch current tracks from Spotify
        try:
            tracks = fetch_tracks(sp, "playlist", playlist_id)
            current_songs = {t["spotify_id"]: t for t in tracks}
        except Exception as e:
            log.warning("Could not fetch playlist %s: %s", playlist_name, e)
            continue

        # Find songs that are in cache but not in playlist folder
        copied_this_playlist = 0
        for sid in current_songs:
            entry = get_verified_cache_entry(manifest, sid)
            if not entry or is_preview_entry(entry):
                continue

            filename = entry["filename"]
            src = cache_dir / filename
            dst = playlist_dir / filename

            if not src.exists():
                total_missing += 1
                continue

            if dst.exists():
                continue

            if dry_run:
                log.info("[DRY RUN] Would copy to %s: %s", playlist_name, filename)
                copied_this_playlist += 1
            else:
                playlist_dir.mkdir(parents=True, exist_ok=True)
                log.info("Copying to %s: %s", playlist_name, filename)
                shutil.copy2(src, dst)
                copied_this_playlist += 1

        if copied_this_playlist > 0:
            total_copied += copied_this_playlist
            if not dry_run:
                # Update manifest
                manifest["playlists"][playlist_id]["songs"] = list(current_songs.keys())
                manifest["playlists"][playlist_id]["last_synced"] = datetime.now().isoformat()
                save_manifest(output_dir, manifest)

    if dry_run:
        log.info("Dry run complete. Would copy %d files.", total_copied)
    else:
        log.info("Repair complete. Copied %d files.", total_copied)

    if total_missing > 0:
        log.warning("%d cached entries have missing files in cache", total_missing)
