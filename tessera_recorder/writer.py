"""Writes one session folder: session.json, events-NNNN.jsonl segments, snapshots.

Safety rules for everything written here:

* nothing is written through a symbolic link, junction or other reparse point
  inside the session folder, and nothing outside the session folder is touched;
* whole-file writes go to a freshly created (exclusive) temporary file in the
  same folder, which then replaces the target;
* an event line is either written completely or not at all: if a write fails
  half-way, the partial bytes are cut off again before the error is raised;
* the session folder itself is pinned when it is created: if it is later
  replaced (renamed away, swapped for a link, junction or another folder),
  every write by path is refused instead of following the replacement;
* when a new event segment is started, no event is written into it until
  session.json lists it, so a reader never misses a segment after a crash.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from . import schema
from .config import create_session_dir
from .redact import REDACTED, clean_label, redact_text, scrub, trusted_digest

DEFAULT_SEGMENT_BYTES = 8 * 1024 * 1024
AGENT_CODE_LIMIT = 256 * 1024
# While events are being written, ask the operating system to put them on disk
# at least this often (seconds). Each line is also handed to the OS at once.
SYNC_INTERVAL = 5.0
_ETYPE_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789_")
_TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z$")
_GEOMETRY_NAME = re.compile(r"^[0-9a-f]{16}$")


class UnsafePathError(OSError):
    """A path inside the session folder is a link or leads outside the folder."""


def utc_now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def is_valid_utc_timestamp(value):
    """True when value is a syntactically and calendar-valid ISO 8601 UTC timestamp."""
    if not isinstance(value, str) or not _TIMESTAMP.match(value):
        return False
    try:
        datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError:
        return False
    return True


def _dumps(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def is_link(path):
    """True for symbolic links, Windows junctions and other reparse points."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(info.st_mode):
        return True
    attributes = getattr(info, "st_file_attributes", 0)
    return bool(attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


def folder_identity(path):
    """(device, inode) of a real folder (not a link), used to notice a replaced session folder."""
    info = os.lstat(path)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode) or is_link(path):
        raise UnsafePathError("the session folder is not a plain folder")
    return (info.st_dev, info.st_ino)


def check_contained(base, target, identity=None):
    """Raise UnsafePathError unless target is base or inside it, with no links on the way.

    ``identity`` (from folder_identity) pins the session folder itself: if base
    is now a link or a different folder, the write is refused.
    """
    base, target = Path(base), Path(target)
    if is_link(base):
        raise UnsafePathError("the session folder was replaced by a link")
    if identity is not None:
        try:
            current = folder_identity(base)
        except OSError as exc:
            raise UnsafePathError("the session folder is missing or was replaced") from exc
        if current != identity:
            raise UnsafePathError("the session folder was replaced or moved")
    try:
        relative = target.relative_to(base)
    except ValueError:
        raise UnsafePathError("path is outside the session folder") from None
    current = base
    for part in relative.parts:
        if part in ("", ".", ".."):
            raise UnsafePathError("path is not a plain relative path")
        current = current / part
        if is_link(current):
            raise UnsafePathError("refusing to follow a link inside the session folder")
    try:
        if not target.resolve().is_relative_to(base.resolve()):
            raise UnsafePathError("path resolves outside the session folder")
    except OSError as exc:
        if isinstance(exc, UnsafePathError):
            raise
    return target


def _atomic_write(base, path, data, identity=None):
    """Write data to path (inside base) through an exclusively created temporary file."""
    path = Path(path)
    check_contained(base, path.parent, identity)
    handle, tmp = tempfile.mkstemp(prefix="." + path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        check_contained(base, path, identity)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


class SessionWriter:
    """Append-only event writer for one session folder.

    Every event is redacted and written as one JSON line straight to the
    operating system, so a crash of the program loses at most the line being
    written. The file is also synced to disk at least every SYNC_INTERVAL
    seconds while events arrive, at segment changes and at pause and stop.
    """

    def __init__(self, session_dir, meta, max_segment_bytes=DEFAULT_SEGMENT_BYTES):
        self.dir = Path(session_dir)
        self.meta = meta
        self.max_segment_bytes = max(1024, int(max_segment_bytes))
        self._lock = threading.RLock()
        self._seq = 0
        self._t0 = time.monotonic()
        self._last_sync = self._t0
        self._segment_index = -1
        self._segment_bytes = 0
        self._stream = None
        self._torn = False
        self._snapshot_index = 0
        self._agent_code = set()
        self._geometry = set()
        self._meta_pending = False
        self.identity = folder_identity(self.dir)
        self.sync_failures = 0
        self.closed = False

    @classmethod
    def create(cls, root, meta, scene_name="Scene", started_local=None,
               max_segment_bytes=DEFAULT_SEGMENT_BYTES):
        session_dir = create_session_dir(root, scene_name, started_local)
        writer = cls(session_dir, meta, max_segment_bytes=max_segment_bytes)
        writer.meta.setdefault("segments", [])
        writer._open_next_segment()
        return writer

    @property
    def seq(self):
        """Sequence number the next event will get (equals the number written so far)."""
        return self._seq

    def clock(self):
        """Seconds since the session started, as written in each event's "t"."""
        return round(time.monotonic() - self._t0, 3)

    def _sync(self):
        if self._stream is None:
            return
        try:
            os.fsync(self._stream.fileno())
            self._last_sync = time.monotonic()
        except OSError:
            self.sync_failures += 1

    @property
    def meta_pending(self):
        """True while session.json does not yet list every segment (a failed rollover update)."""
        return self._meta_pending

    def sync(self):
        """Ask the operating system to put the current event file on disk."""
        with self._lock:
            self._sync()

    def _open_next_segment(self):
        if self._stream is not None:
            self._sync()
            self._stream.close()
            self._stream = None
        self._segment_index += 1
        name = schema.segment_name(self._segment_index)
        path = check_contained(self.dir, self.dir / name, self.identity)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND | getattr(os, "O_BINARY", 0)
        flags |= getattr(os, "O_NOFOLLOW", 0)
        handle = os.open(str(path), flags, 0o644)
        self._stream = os.fdopen(handle, "ab", buffering=0)
        self._segment_bytes = 0
        self._torn = False
        self.meta["segments"].append(name)
        self._meta_pending = True  # no event goes into the new segment until session.json lists it
        self.write_meta()

    def _write_line(self, line):
        """Write one whole line or nothing: a failed write is cut back off before raising."""
        if self._torn:
            self._stream.truncate(self._segment_bytes)  # raises again if the file still cannot be fixed
            self._torn = False
        start = self._segment_bytes
        view = memoryview(line)
        done = 0
        try:
            while done < len(line):
                count = self._stream.write(view[done:])
                if not count:
                    raise OSError("the disk accepted no more bytes")
                done += count
        except BaseException:
            try:
                self._stream.truncate(start)
            except OSError:
                self._torn = True
            raise
        self._segment_bytes += len(line)

    def emit(self, etype, data=None, actor="system", via="recorder", attribution="explicit",
             agent=None, step=None, t=None, ts=None):
        """Write one event and return it. Raises (and writes nothing) if the write fails."""
        with self._lock:
            if self.closed:
                raise RuntimeError("session is closed")
            etype = str(etype)
            if not etype or len(etype) > 48 or not set(etype) <= _ETYPE_CHARS:
                raise ValueError("event types use lowercase letters, digits and _")
            if t is not None:
                t = float(t)
                if not math.isfinite(t) or t < 0:
                    raise ValueError("t must be a finite number from 0")
            if ts is not None and not is_valid_utc_timestamp(ts):
                raise ValueError("ts must be a valid ISO 8601 UTC time such as 2026-12-03T23:45:20.412Z")
            event = {
                "seq": self._seq,
                "t": self.clock() if t is None else t,
                "ts": utc_now_iso() if ts is None else ts,
                "type": etype,
                "actor": actor if actor in schema.ACTORS else "unknown",
                "via": via if via in schema.VIA else "api",
                "attribution": attribution if attribution in schema.ATTRIBUTIONS else "inferred",
            }
            if agent is not None:
                event["agent"] = clean_label(agent)
            if step is not None:
                event["step"] = int(step)
            event["data"] = scrub(data or {})
            line = (_dumps(event) + "\n").encode("utf-8")
            if self._meta_pending and self._stream is not None:
                self.write_meta()  # finish a failed rollover update first; raises (writing nothing) if it fails
            if self._stream is None or (self._segment_bytes
                                        and self._segment_bytes + len(line) > self.max_segment_bytes):
                self._open_next_segment()
            self._write_line(line)
            self._seq += 1
            if time.monotonic() - self._last_sync >= SYNC_INTERVAL:
                self._sync()
            return event

    def _subfolder(self, name):
        folder = check_contained(self.dir, self.dir / name, self.identity)
        if not folder.exists():
            folder.mkdir()
        check_contained(self.dir, folder, self.identity)
        return folder

    def write_snapshot(self, document):
        """Write snapshots/NNNN.json and return (relative_path, sha256, bytes)."""
        with self._lock:
            self._subfolder(schema.SNAPSHOT_DIR)
            rel = "%s/%04d.json" % (schema.SNAPSHOT_DIR, self._snapshot_index)
            data = (_dumps(scrub(document)) + "\n").encode("utf-8")
            _atomic_write(self.dir, self.dir / rel, data, self.identity)
            self._snapshot_index += 1
            return rel, hashlib.sha256(data).hexdigest(), len(data)

    def write_geometry(self, digest, document):
        """Write geometry/<digest>.json once per mesh digest and return its relative path.

        The file is named by the mesh digest, so identical mesh states share one file.
        """
        with self._lock:
            digest = str(digest)
            if not _GEOMETRY_NAME.match(digest):
                raise ValueError("geometry files are named by a 16-character mesh digest")
            rel = "%s/%s.json" % (schema.GEOMETRY_DIR, digest)
            if digest in self._geometry:
                return rel
            self._subfolder(schema.GEOMETRY_DIR)
            data = (_dumps(scrub(document)) + "\n").encode("utf-8")
            _atomic_write(self.dir, self.dir / rel, data, self.identity)
            self._geometry.add(digest)
            return rel

    def write_agent_code(self, code):
        """Store redacted agent code once per distinct text; returns the relative path."""
        with self._lock:
            raw_sha = hashlib.sha256(code.encode("utf-8", "replace")).hexdigest()
            rel = "%s/%s.txt" % (schema.AGENT_CODE_DIR, raw_sha[:16])
            if raw_sha in self._agent_code:
                return rel
            text, _ = redact_text(code)
            data = text.encode("utf-8", "replace")
            if len(data) > AGENT_CODE_LIMIT:
                data = data[:AGENT_CODE_LIMIT].decode("utf-8", "ignore").encode("utf-8")
                data += ("\n# %s: truncated at %d bytes\n" % (REDACTED, AGENT_CODE_LIMIT)).encode("utf-8")
            self._subfolder(schema.AGENT_CODE_DIR)
            _atomic_write(self.dir, self.dir / rel, data, self.identity)
            self._agent_code.add(raw_sha)
            return rel

    def write_meta(self):
        with self._lock:
            data = (json.dumps(scrub(self.meta), ensure_ascii=False, indent=2, allow_nan=False) + "\n")
            _atomic_write(self.dir, self.dir / schema.SESSION_FILE, data.encode("utf-8"), self.identity)
            self._meta_pending = False

    def set_status(self, status):
        with self._lock:
            self.meta["status"] = status
            self._sync()
            self.write_meta()

    def _file_inventory(self):
        check_contained(self.dir, self.dir, self.identity)
        files = {}
        for folder, dirs, names in os.walk(self.dir, followlinks=False):
            dirs[:] = sorted(d for d in dirs if not is_link(Path(folder) / d))
            for name in sorted(names):
                path = Path(folder) / name
                rel = path.relative_to(self.dir).as_posix()
                if rel == schema.SESSION_FILE or name in schema.IGNORED_FILES or is_link(path):
                    continue
                files[rel] = {"sha256": trusted_digest(sha256_file(path)), "bytes": path.stat().st_size}
        return dict(sorted(files.items()))

    def close(self, reason="user"):
        """Finish the session: flush, record hashes of every file, mark it complete."""
        with self._lock:
            if self.closed:
                return self.dir
            if self._stream is not None:
                self._sync()
                self._stream.close()
                self._stream = None
            self.meta["status"] = schema.COMPLETE
            self.meta["ended_utc"] = utc_now_iso()
            self.meta["stop_reason"] = reason
            self.meta["event_count"] = self._seq
            self.meta["files"] = self._file_inventory()
            self.write_meta()
            self.closed = True
            return self.dir
