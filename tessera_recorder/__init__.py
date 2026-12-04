"""Tessera session recorder core.

Writes, reads and validates session recordings (see FORMAT.md). Pure Python
standard library: no Blender import and no network access. The Blender add-on
bundles a copy of this package and drives it.
"""
from .version import __version__
from .schema import FORMAT, FORMAT_VERSION
from .config import (
    ENV_ACTOR,
    ENV_RECORDINGS_DIR,
    RecordingsDirError,
    ResolvedLocation,
    default_recordings_dir,
    ensure_writable,
    resolve_recordings_dir,
)
from .recorder import Recorder, RecorderOptions
from .reader import find_sessions, iter_events, read_session
from .validate import validate_session
from .summary import summarize_session

__all__ = [
    "__version__", "FORMAT", "FORMAT_VERSION", "ENV_ACTOR", "ENV_RECORDINGS_DIR",
    "RecordingsDirError", "ResolvedLocation", "default_recordings_dir", "ensure_writable",
    "resolve_recordings_dir", "Recorder", "RecorderOptions", "find_sessions", "iter_events",
    "read_session", "validate_session", "summarize_session",
]
