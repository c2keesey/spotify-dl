import logging
from os import getenv
from dotenv import load_dotenv
import sentry_sdk

load_dotenv()
from rich.logging import RichHandler
from rich.console import Console

__all__ = ["log", "setLogLevel", "get_tokens", "console"]

logging.basicConfig(
    level=logging.INFO,
    format="%(message)s",
    datefmt="[%X]",
    handlers=[RichHandler(show_level=False, show_time=False)],
)
console = Console()
log = logging.getLogger("sdl")
# Error reports carry track names, file paths and the machine's hostname, so
# nothing is sent unless a destination is configured on this machine.
_SENTRY_DSN = getenv("SPOTIFY_DL_SENTRY_DSN")
if _SENTRY_DSN:
    sentry_sdk.init(_SENTRY_DSN)


def setLogLevel(level):
    """
    Sets the log level of the global logger to the passed level
    :param level: the log level
    """
    logging.getLogger().setLevel(level)


def get_tokens():
    """
    Checks if the required API keys for Spotify has been set.
    :param name: Name to be cleaned up
    :return string containing the cleaned name
    """
    log.debug("Checking for tokens")
    CLIENT_ID = getenv("SPOTIPY_CLIENT_ID")
    CLIENT_SECRET = getenv("SPOTIPY_CLIENT_SECRET")
    log.debug("Tokens fetched : %s %s ", CLIENT_ID, CLIENT_SECRET)

    if CLIENT_ID is None or CLIENT_SECRET is None:
        print(
            """
            You need to set your Spotify API credentials. You can do this by
            setting environment variables like so:
            Linux:
            export SPOTIPY_CLIENT_ID='your-spotify-client-id'
            export SPOTIPY_CLIENT_SECRET='your-spotify-client-secret'

            Windows Powershell:
            $env:SPOTIPY_CLIENT_ID='your-spotify-client-id'
            $env:SPOTIPY_CLIENT_SECRET='your-spotify-client-secret'

            Windows CMD:
            set SPOTIPY_CLIENT_ID=your-spotify-client-id
            set SPOTIPY_CLIENT_SECRET=your-spotify-client-secret

            Get your credentials at
                https://developer.spotify.com/dashboard
        """
        )
        return None
    return CLIENT_ID, CLIENT_SECRET
