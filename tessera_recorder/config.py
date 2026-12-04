"""Where recordings land.

The recordings folder is chosen by the first of these that is set:

1. the add-on preference "Recordings folder" (or a folder passed to ``start()``
   by a script, which outranks everything);
2. the environment variable ``TESSERA_RECORDINGS_DIR``;
3. a config file in Blender's user config folder, ``tessera_recorder.toml``
   (checked first) or ``tessera_recorder.json``, with a ``recordings_dir`` key;
4. the default: a folder called "Tessera Recordings" in your Documents folder.

The folder is created if it is missing. A folder that cannot be created or
written to is refused with a clear message; the recorder never silently falls
back to a different place.
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .redact import redact_text

ENV_RECORDINGS_DIR = "TESSERA_RECORDINGS_DIR"
ENV_ACTOR = "TESSERA_RECORDER_ACTOR"
CONFIG_FILENAMES = ("tessera_recorder.toml", "tessera_recorder.json")
CONFIG_KEY = "recordings_dir"
DEFAULT_FOLDER_NAME = "Tessera Recordings"

SOURCE_API = "api"
SOURCE_PREFERENCES = "preferences"
SOURCE_ENVIRONMENT = "environment"
SOURCE_CONFIG = "config_file"
SOURCE_DEFAULT = "default"
SOURCE_LABELS = {
    SOURCE_API: "the script that started recording",
    SOURCE_PREFERENCES: "add-on preferences",
    SOURCE_ENVIRONMENT: "environment variable " + ENV_RECORDINGS_DIR,
    SOURCE_CONFIG: "config file",
    SOURCE_DEFAULT: "default (Documents folder)",
}


class RecordingsDirError(Exception):
    """The recordings folder cannot be used. The message is meant for the user."""


@dataclass(frozen=True)
class ResolvedLocation:
    path: Path
    source: str
    detail: str = ""

    def describe(self):
        label = SOURCE_LABELS.get(self.source, self.source)
        return "%s (set by %s)" % (self.path, label)


def platform_family(platform=None):
    platform = platform or sys.platform
    if platform.startswith("win"):
        return "windows"
    if platform == "darwin":
        return "macos"
    if platform.startswith("linux"):
        return "linux"
    return "other"


def _clean(value):
    if value is None:
        return None
    text = str(value).strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        text = text[1:-1].strip()
    if not text:
        return None
    return os.path.expandvars(os.path.expanduser(text))


def _absolute(text, base=None):
    path = Path(text)
    if not path.is_absolute():
        path = Path(base or os.getcwd()) / path
    return Path(os.path.normpath(str(path)))


def _windows_documents():
    try:
        import winreg
    except ImportError:
        return None
    keys = (
        r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
        r"Software\Microsoft\Windows\CurrentVersion\Explorer\Shell Folders",
    )
    for key_path in keys:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
                value, _ = winreg.QueryValueEx(key, "Personal")
        except OSError:
            continue
        if value:
            expanded = os.path.expandvars(str(value))
            if "%" not in expanded:
                return Path(expanded)
    return None


def _xdg_documents(home, environ):
    config_home = Path(environ.get("XDG_CONFIG_HOME") or (home / ".config"))
    try:
        lines = (config_home / "user-dirs.dirs").read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return None
    for line in lines:
        line = line.strip()
        if not line.startswith("XDG_DOCUMENTS_DIR="):
            continue
        value = line.split("=", 1)[1].strip().strip('"')
        value = value.replace("${HOME}", str(home)).replace("$HOME", str(home))
        if value and os.path.normpath(value) != os.path.normpath(str(home)):
            return Path(value)
    return None


def documents_dir(platform=None, environ=None, home=None, use_registry=True):
    """The user's Documents folder on Windows, macOS and Linux."""
    family = platform_family(platform)
    environ = os.environ if environ is None else environ
    home = Path(home) if home else Path.home()
    if family == "windows" and use_registry:
        found = _windows_documents()
        if found:
            return found
    if family == "linux":
        found = _xdg_documents(home, environ)
        if found:
            return found
    return home / "Documents"


def default_recordings_dir(**kwargs):
    return documents_dir(**kwargs) / DEFAULT_FOLDER_NAME


def _parse_toml_minimal(text):
    """Top-level ``key = "string"`` pairs only; used when tomllib is unavailable (Python < 3.11)."""
    out = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("["):
            break  # a table starts; only top-level keys are read
        match = re.match(r'^([A-Za-z0-9_-]+)\s*=\s*(.+)$', line)
        if not match:
            raise ValueError("cannot read line: %r" % raw)
        key, value = match.group(1), match.group(2).strip()
        if value.startswith('"'):
            end = value.rfind('"')
            out[key] = json.loads(value[: end + 1])
        elif value.startswith("'"):
            end = value.find("'", 1)
            if end < 0:
                raise ValueError("unterminated string: %r" % raw)
            out[key] = value[1:end]
    return out


def load_config_file(path):
    """Read a tessera_recorder.toml / .json file into a dict."""
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise RecordingsDirError("Cannot read the config file '%s': %s" % (path, exc))
    try:
        if path.suffix.lower() == ".json":
            data = json.loads(text)
        else:
            try:
                import tomllib
            except ImportError:
                data = _parse_toml_minimal(text)
            else:
                data = tomllib.loads(text)
    except ValueError as exc:
        raise RecordingsDirError("The config file '%s' is not valid: %s" % (path, exc))
    if not isinstance(data, dict):
        raise RecordingsDirError("The config file '%s' must hold a table of settings." % path)
    return data


def find_config_value(config_dirs):
    """Return (config_file, recordings_dir) from the first config file that sets it, or None."""
    for folder in config_dirs or ():
        if not folder:
            continue
        for name in CONFIG_FILENAMES:
            path = Path(folder) / name
            if not path.is_file():
                continue
            value = load_config_file(path).get(CONFIG_KEY)
            if value is None:
                continue
            if not isinstance(value, str):
                raise RecordingsDirError(
                    "In the config file '%s', %s must be a text path." % (path, CONFIG_KEY))
            cleaned = _clean(value)
            if cleaned:
                return path, cleaned
    return None


def normalize_directory(value, base=None):
    """Apply the documented clean-up to a folder setting: quotes stripped, ``~`` and
    environment variables expanded (``$NAME`` everywhere, ``%NAME%`` on Windows),
    relative paths made absolute. Returns None for an empty value."""
    cleaned = _clean(value)
    return _absolute(cleaned, base=base) if cleaned else None


def resolve_recordings_dir(preference=None, environ=None, config_dirs=(), documents=None):
    """Decide which folder recordings go to, without creating it."""
    environ = os.environ if environ is None else environ
    pref = _clean(preference)
    if pref:
        return ResolvedLocation(_absolute(pref), SOURCE_PREFERENCES, "Recordings folder preference")
    env = _clean(environ.get(ENV_RECORDINGS_DIR))
    if env:
        return ResolvedLocation(_absolute(env), SOURCE_ENVIRONMENT, ENV_RECORDINGS_DIR)
    found = find_config_value(config_dirs)
    if found:
        config_file, value = found
        return ResolvedLocation(_absolute(value, base=config_file.parent), SOURCE_CONFIG, str(config_file))
    docs = Path(documents) if documents else documents_dir()
    return ResolvedLocation(docs / DEFAULT_FOLDER_NAME, SOURCE_DEFAULT, "Documents folder")


_HINT = ("Choose another folder in the add-on preferences, or set %s." % ENV_RECORDINGS_DIR)


def ensure_writable(path):
    """Create the folder if needed and prove a file can be written there."""
    path = Path(path)
    if path.exists() and not path.is_dir():
        raise RecordingsDirError(
            "Cannot record to '%s': it is a file, not a folder. %s" % (path, _HINT))
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise RecordingsDirError(
            "Cannot create the recordings folder '%s': %s. %s" % (path, exc.strerror or exc, _HINT))
    try:
        handle, probe = tempfile.mkstemp(prefix=".tessera-write-test-", dir=str(path))
        os.close(handle)
        os.remove(probe)
    except OSError as exc:
        raise RecordingsDirError(
            "The recordings folder '%s' is not writable: %s. %s" % (path, exc.strerror or exc, _HINT))
    return path


_SLUG_DROP = re.compile(r"[^\w-]+", re.UNICODE)


def scene_slug(scene_name, limit=48):
    """Folder-safe form of the scene name, redacted first so a name cannot leak through the folder."""
    clean, _ = redact_text(str(scene_name or ""))
    slug = _SLUG_DROP.sub("-", clean).strip("-_")[:limit].strip("-_")
    return slug or "scene"


def session_folder_name(started_local, scene_name):
    """Per-session folder name: local start time plus scene name, e.g. 2026-12-03_184512_Scene."""
    return "%s_%s" % (started_local.strftime("%Y-%m-%d_%H%M%S"), scene_slug(scene_name))


def create_session_dir(root, scene_name, started_local=None):
    """Create a new, empty session folder under root and return it."""
    root = Path(root)
    base = session_folder_name(started_local or datetime.now(), scene_name)
    for attempt in range(1, 1000):
        name = base if attempt == 1 else "%s_%d" % (base, attempt)
        candidate = root / name
        try:
            candidate.mkdir(parents=False, exist_ok=False)
        except FileExistsError:
            continue
        except OSError as exc:
            raise RecordingsDirError(
                "Cannot create a session folder in '%s': %s. %s" % (root, exc.strerror or exc, _HINT))
        return candidate
    raise RecordingsDirError("Too many sessions named '%s' in '%s'." % (base, root))
