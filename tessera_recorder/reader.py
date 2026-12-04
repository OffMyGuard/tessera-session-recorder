"""Read session folders with strict containment and optional resource bounds."""
from __future__ import annotations

import json
import math
import re
from pathlib import Path

from . import schema
from .writer import UnsafePathError, check_contained

_SEGMENT = re.compile(r"^events-(\d{4,})\.jsonl$")
MAX_META_BYTES = 2 * 1024 * 1024


class ReaderLimitExceeded(ValueError):
    """A configured reader scan limit (line length, line count, or total bytes) was exceeded."""


def _reject_constant(name):
    raise ValueError("%s is not allowed in a session file" % name)


def _finite_float(text):
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("the number %s is too large for a session file" % text[:32])
    return value


def loads_strict(text):
    """json.loads that refuses NaN, Infinity and numbers that overflow to infinity (such as 1e999)."""
    return json.loads(text, parse_constant=_reject_constant, parse_float=_finite_float)


def read_meta(session_dir, max_bytes=MAX_META_BYTES):
    root = Path(session_dir)
    meta_path = root / schema.SESSION_FILE
    check_contained(root, meta_path)
    if not meta_path.is_file():
        raise FileNotFoundError(str(meta_path))
    if max_bytes is not None and meta_path.stat().st_size > max_bytes:
        raise ValueError("session.json exceeds %d bytes" % max_bytes)
    doc = loads_strict(meta_path.read_bytes().decode("utf-8"))
    if not isinstance(doc, dict):
        raise ValueError("session.json must be a JSON object")
    return doc


def segment_paths(session_dir, meta=None):
    """Event segment files in order: the ones session.json lists, else every events-NNNN.jsonl."""
    session_dir = Path(session_dir)
    listed = (meta or {}).get("segments") if isinstance(meta, dict) else None
    if isinstance(listed, list) and listed and all(isinstance(n, str) and _SEGMENT.match(n) for n in listed):
        return [session_dir / name for name in listed]
    found = [p for p in session_dir.glob("events-*.jsonl") if _SEGMENT.match(p.name)]
    return sorted(found, key=lambda p: int(_SEGMENT.match(p.name).group(1)))


def iter_events(session_dir, strict=False, problems=None, *,
                max_line_bytes=None, max_lines=None, max_total_bytes=None):
    """Yield event objects in order, enforcing session-folder containment on every segment.

    With strict=False, unreadable lines and lines that are not JSON objects are
    skipped; pass a list as ``problems`` to collect a description of each one.
    With strict=True they raise ValueError (or UnicodeDecodeError). Containment
    violations (symlinks, junctions, or path escape) always raise UnsafePathError.
    """
    root = Path(session_dir)
    try:
        meta = read_meta(root)
    except UnsafePathError:
        raise
    except (OSError, ValueError):
        meta = None

    scanned_lines = 0
    scanned_bytes = 0
    for path in segment_paths(root, meta):
        check_contained(root, path)
        with open(path, "rb") as stream:
            number = 0
            while True:
                if max_line_bytes is not None:
                    raw = stream.readline(max_line_bytes + 1)
                else:
                    raw = stream.readline()
                if not raw:
                    break
                number += 1
                scanned_lines += 1
                scanned_bytes += len(raw)
                if max_line_bytes is not None and len(raw) > max_line_bytes and not raw.endswith(b"\n"):
                    msg = "%s:%d exceeds max line length of %d bytes" % (path.name, number, max_line_bytes)
                    if strict:
                        raise ReaderLimitExceeded(msg)
                    if problems is not None:
                        problems.append(msg)
                    return
                if max_lines is not None and scanned_lines > max_lines:
                    msg = "scanned line limit (%d) exceeded" % max_lines
                    if strict:
                        raise ReaderLimitExceeded(msg)
                    if problems is not None:
                        problems.append(msg)
                    return
                if max_total_bytes is not None and scanned_bytes > max_total_bytes:
                    msg = "scanned byte limit (%d) exceeded" % max_total_bytes
                    if strict:
                        raise ReaderLimitExceeded(msg)
                    if problems is not None:
                        problems.append(msg)
                    return
                if not raw.strip():
                    continue
                try:
                    event = loads_strict(raw.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    if strict:
                        raise
                    if problems is not None:
                        problems.append("%s:%d is not valid JSON" % (path.name, number))
                    continue
                if not isinstance(event, dict):
                    if strict:
                        raise ValueError("%s:%d is not a JSON object" % (path.name, number))
                    if problems is not None:
                        problems.append("%s:%d is not a JSON object" % (path.name, number))
                    continue
                yield event


def read_session(session_dir):
    """Return (meta, [events])."""
    return read_meta(session_dir), list(iter_events(session_dir))


def find_sessions(root):
    """Session folders directly under root (folders that contain session.json), oldest first."""
    root = Path(root)
    if not root.is_dir():
        return []
    return sorted(p for p in root.iterdir() if p.is_dir() and (p / schema.SESSION_FILE).is_file())
