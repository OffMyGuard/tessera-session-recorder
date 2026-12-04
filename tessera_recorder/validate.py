"""Check that a session folder follows the format in FORMAT.md.

VALID means the folder is well formed and consistent: required keys and types,
event order, snapshot contents, the privacy rules, and (for a finished session)
that every file matches the hashes written at stop and nothing was added. The
hashes are stored in the session itself, so they catch accidental damage, not
deliberate edits: VALID does not establish authenticity.
"""
from __future__ import annotations

import math
import os
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath

from . import schema
from .blender_scene import geometry_digest, scene_digest
from .reader import loads_strict, segment_paths
from .redact import REDACTED, contains_absolute_path, contains_home_path, is_credential_key, redact_text
from .writer import is_link, sha256_file

_HEX16 = re.compile(r"^[0-9a-f]{16}$")
_HEX32 = re.compile(r"^[0-9a-f]{32}$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_SEGMENT = re.compile(r"^events-\d{4,}\.jsonl$")
_GEOMETRY_FILE = re.compile(r"^geometry/([0-9a-f]{16})\.json$")
_MAX_LISTED = 50
AUTHENTICITY_NOTICE = ("authenticity is not established: the hashes are stored inside the session, so they "
                       "catch accidental damage, not deliberate edits")

# Where the recorder writes its own hex digests and ids. Only a value of the
# right form is exempt from the privacy checks; anything else is checked like
# every other field.
_META_DIGESTS = {"session_id": _HEX32, "blend_sha256": _HEX64}
_EVENT_DIGESTS = {"session_start": {"session_id": _HEX32}, "snapshot": {"sha256": _HEX64},
                  "agent_step_start": {"code_sha256": _HEX64}}
_COUNTERS = ("write_failures", "unwritten_events", "refused_events")

# Required session.json keys: name -> (allowed types, may be null).
_META_KEYS = {
    "format": ((str,), False),
    "format_version": ((int,), False),
    "session_id": ((str,), False),
    "status": ((str,), False),
    "started_utc": ((str,), False),
    "ended_utc": ((str,), True),
    "recorder": ((dict,), False),
    "host": ((dict,), False),
    "scene": ((str,), False),
    "blend_name": ((str,), True),
    "blend_sha256": ((str,), True),
    "owner": ((str,), False),
    "default_actor": ((dict,), False),
    "location_source": ((str,), False),
    "options": ((dict,), False),
    "event_count": ((int,), False),
    "segments": ((list,), False),
    "files": ((dict,), False),
}


@dataclass
class ValidationReport:
    path: str
    errors: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    stats: dict = field(default_factory=dict)

    @property
    def ok(self):
        return not self.errors

    def error(self, message):
        self.errors.append(message)

    def warn(self, message):
        self.warnings.append(message)

    def to_dict(self):
        return {"path": self.path, "ok": self.ok, "errors": self.errors[:_MAX_LISTED],
                "error_count": len(self.errors), "warnings": self.warnings[:_MAX_LISTED],
                "warning_count": len(self.warnings), "stats": self.stats}


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _parse_ts(value):
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
        return True
    except (AttributeError, ValueError):
        return False


def _strings(value, digests=None):
    """(text, under_credential_key) for every string inside value, dictionary keys included.

    ``digests`` maps top-level keys to the form of the recorder's own digest
    there: a value of exactly that form is skipped; anything else is checked.
    Values under a credential key are yielded with the flag set (numbers too),
    so a value the recorder would have redacted is noticed.
    """
    yield from _walk(value, digests or {}, False, 0)


def _walk(value, digests, secret, depth):
    if depth > 64:
        return
    if isinstance(value, str):
        yield value, secret
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        if secret:
            yield str(value), True
    elif isinstance(value, dict):
        for name, item in value.items():
            if isinstance(name, str):
                yield name, False
                pattern = digests.get(name) if depth == 0 else None
                if pattern is not None and isinstance(item, str) and pattern.match(item):
                    continue
            yield from _walk(item, digests, secret or (isinstance(name, str) and is_credential_key(name)),
                             depth + 1)
    elif isinstance(value, list):
        for item in value:
            yield from _walk(item, digests, secret, depth + 1)


def _privacy(value, where, report, digests=None):
    """Errors for file paths in recorded strings; a warning for credential or identity look-alikes."""
    warned = False
    for text, secret in _strings(value, digests):
        if contains_home_path(text):
            report.error("%s: contains a path inside a home folder" % where)
            return
        if contains_absolute_path(text):
            report.error("%s: contains an absolute file path" % where)
            return
        if warned:
            continue
        if secret and text != REDACTED:
            report.warn("%s: a value under a credential key is not redacted" % where)
            warned = True
        elif redact_text(text)[1]:
            report.warn("%s: contains text that looks like a credential or personal identifier" % where)
            warned = True


def _check_meta(meta, report):
    for key, (kinds, nullable) in _META_KEYS.items():
        if key not in meta:
            report.error("session.json: missing %r" % key)
            continue
        value = meta[key]
        if value is None and nullable:
            continue
        if isinstance(value, bool) or not isinstance(value, kinds):
            report.error("session.json: %r has the wrong type" % key)
    if meta.get("format") != schema.FORMAT:
        report.error("session.json: format must be %r" % schema.FORMAT)
    version = meta.get("format_version")
    if _is_int(version) and version not in schema.SUPPORTED_FORMAT_VERSIONS:
        if version > max(schema.SUPPORTED_FORMAT_VERSIONS):
            report.error("session.json: format_version %d is newer than this reader (%d)"
                         % (version, schema.FORMAT_VERSION))
        else:
            report.error("session.json: format_version %d is not a defined version" % version)
    if not isinstance(meta.get("session_id"), str) or not _HEX32.match(meta.get("session_id")):
        report.error("session.json: session_id must be 32 lowercase hex characters")
    if meta.get("status") not in schema.STATUSES:
        report.error("session.json: status must be one of %s" % ", ".join(schema.STATUSES))
    if not _parse_ts(meta.get("started_utc")):
        report.error("session.json: started_utc must be an ISO 8601 time")
    ended = meta.get("ended_utc")
    if meta.get("status") == schema.COMPLETE and not _parse_ts(ended):
        report.error("session.json: ended_utc must be an ISO 8601 time in a complete session")
    elif ended is not None and not _parse_ts(ended):
        report.error("session.json: ended_utc must be an ISO 8601 time or null")
    recorder = meta.get("recorder")
    if isinstance(recorder, dict) and not (isinstance(recorder.get("name"), str)
                                           and isinstance(recorder.get("version"), str)):
        report.error("session.json: recorder must hold a name and a version")
    actor = meta.get("default_actor")
    if isinstance(actor, dict) and (actor.get("actor") not in schema.ACTORS
                                    or actor.get("attribution") not in schema.ATTRIBUTIONS):
        report.error("session.json: default_actor must hold a known actor and attribution")
    if isinstance(meta.get("location_source"), str) and meta["location_source"] not in schema.LOCATION_SOURCES:
        report.error("session.json: location_source must be one of %s" % ", ".join(schema.LOCATION_SOURCES))
    if _is_int(meta.get("event_count")) and meta["event_count"] < 0:
        report.error("session.json: event_count must not be negative")
    if meta.get("status") == schema.COMPLETE and not (isinstance(meta.get("stop_reason"), str)
                                                       and meta["stop_reason"]):
        report.error("session.json: a complete session must have a stop_reason")
    elif "stop_reason" in meta and not isinstance(meta["stop_reason"], str):
        report.error("session.json: stop_reason must be a string")
    for key in _COUNTERS:
        if key in meta and not (_is_int(meta[key]) and meta[key] >= 0):
            report.error("session.json: %s must be a whole number from 0" % key)
    blend = meta.get("blend_name")
    if isinstance(blend, str) and ("/" in blend or "\\" in blend):
        report.error("session.json: blend_name must be a file name without folders")
    digest = meta.get("blend_sha256")
    if isinstance(digest, str) and not _HEX64.match(digest):
        report.error("session.json: blend_sha256 must be 64 lowercase hex characters")
    _privacy({k: v for k, v in meta.items() if k != "files"}, "session.json", report, digests=_META_DIGESTS)
    files = meta.get("files")
    if isinstance(files, dict):
        for rel, info in files.items():
            _privacy({"file": rel}, "session.json files", report)
            _privacy(info, "session.json files", report, digests={"sha256": _HEX64})


def _check_event(event, where, expected_seq, last_t, report):
    if not isinstance(event, dict):
        report.error("%s: event must be a JSON object" % where)
        return False
    good = True
    for key, kind in schema.ENVELOPE.items():
        value = event.get(key)
        if key not in event:
            report.error("%s: missing %r" % (where, key))
            good = False
        elif isinstance(value, bool) or not isinstance(value, kind):
            report.error("%s: %r has the wrong type" % (where, key))
            good = False
    if not good:
        return False
    if event["seq"] != expected_seq:
        report.error("%s: seq is %d, expected %d" % (where, event["seq"], expected_seq))
    t = event["t"]
    if not math.isfinite(t) or t < 0:
        report.error("%s: time t must be a finite number from 0" % where)
    elif last_t is not None and t + 1e-9 < last_t:
        report.error("%s: time t went backwards" % where)
    if not _parse_ts(event["ts"]):
        report.error("%s: ts is not an ISO 8601 time" % where)
    etype = event["type"]
    if etype in schema.EVENT_TYPES:
        for key in schema.EVENT_TYPES[etype]:
            if key not in event["data"]:
                report.error("%s: %s event is missing data.%s" % (where, etype, key))
    elif not etype.startswith(schema.CUSTOM_TYPE_PREFIX):
        report.warn("%s: unknown event type %r" % (where, etype))
    if event["actor"] not in schema.ACTORS:
        report.error("%s: actor must be one of %s" % (where, ", ".join(schema.ACTORS)))
    if event["via"] not in schema.VIA:
        report.error("%s: via must be one of %s" % (where, ", ".join(schema.VIA)))
    if event["attribution"] not in schema.ATTRIBUTIONS:
        report.error("%s: attribution must be one of %s" % (where, ", ".join(schema.ATTRIBUTIONS)))
    if event["actor"] == "agent" and not isinstance(event.get("agent"), str):
        report.warn("%s: agent event without an agent label" % where)
    if "agent" in event and not isinstance(event["agent"], str):
        report.error("%s: agent must be a string" % where)
    if "step" in event and (not _is_int(event["step"]) or event["step"] < 1):
        report.error("%s: step must be a whole number from 1" % where)
    envelope = {k: v for k, v in event.items() if k not in ("data", "ts")}
    _privacy(envelope, where, report)
    _privacy(event["data"], where, report, digests=_EVENT_DIGESTS.get(etype))
    for key, pattern in (_EVENT_DIGESTS.get(etype) or {}).items():
        value = event["data"].get(key)
        if value is not None and not (isinstance(value, str) and pattern.match(value)):
            report.error("%s: %s.%s is not a valid digest" % (where, etype, key))
    return True


def _safe_relative(rel):
    path = PurePosixPath(rel)
    return (bool(rel) and not path.is_absolute() and ".." not in path.parts and ":" not in rel
            and "\\" not in rel)


def _contained_file(session_dir, rel, report, where):
    """The file at rel if it is a regular file inside the session with no links on the way, else None."""
    target = session_dir
    for part in PurePosixPath(rel).parts:
        target = target / part
        if is_link(target):
            report.error("%s: %s is a link; validation never follows links" % (where, rel))
            return None
    try:
        if not target.resolve().is_relative_to(session_dir.resolve()):
            report.error("%s: %s points outside the session folder" % (where, rel))
            return None
    except OSError:
        pass
    if not target.is_file():
        report.error("%s: %s is missing" % (where, rel))
        return None
    return target


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _vector(value, sizes):
    return isinstance(value, list) and len(value) in sizes and all(_is_number(v) for v in value)


_OBJECT_FIELDS = {
    "data": lambda v: v is None or isinstance(v, str),
    "parent": lambda v: v is None or isinstance(v, str),
    "location": lambda v: _vector(v, (3,)),
    "rotation_mode": lambda v: isinstance(v, str),
    "rotation": lambda v: _vector(v, (3, 4)),
    "scale": lambda v: _vector(v, (3,)),
    "dimensions": lambda v: _vector(v, (3,)),
    "materials": lambda v: isinstance(v, list) and all(m is None or isinstance(m, str) for m in v),
    "mesh_note": lambda v: isinstance(v, str),
    "geometry_omitted": lambda v: isinstance(v, str),
    "geometry": lambda v: isinstance(v, dict),
    "modifiers": lambda v: isinstance(v, list) and all(
        isinstance(m, dict) and isinstance(m.get("name"), str) and isinstance(m.get("type"), str)
        and isinstance(m.get("settings", {}), dict) for m in v),
}


def _mesh_problem(mesh):
    if mesh is None:
        return None
    if not isinstance(mesh, dict):
        return "mesh must be an object or null"
    for key in ("vertices", "edges", "faces"):
        if not (_is_int(mesh.get(key)) and mesh[key] >= 0):
            return "mesh.%s must be a whole number from 0" % key
    digest = mesh.get("digest")
    if digest is not None and not (isinstance(digest, str) and _HEX16.match(digest)):
        return "mesh.digest must be 16 hex characters or null"
    if "geometry_file" in mesh and not (isinstance(mesh["geometry_file"], str)
                                        and _GEOMETRY_FILE.match(mesh["geometry_file"])):
        return "mesh.geometry_file must be geometry/<digest>.json"
    return None


def _check_snapshot_structure(document, label, report, *, require_digest=False):
    """Header field and object-record types of a snapshot document."""
    if not isinstance(document.get("geometry"), bool):
        report.error("%s: geometry must be true or false" % label)
    if not (_is_int(document.get("geometry_cap")) and document["geometry_cap"] >= 0):
        report.error("%s: geometry_cap must be a whole number from 0" % label)
    if "scene" in document and not (document["scene"] is None or isinstance(document["scene"], str)):
        report.error("%s: scene must be a string or null" % label)
    if "frame" in document and not _is_int(document["frame"]):
        report.error("%s: frame must be a whole number" % label)
    for key in ("mode", "active"):
        if key in document and not (document[key] is None or isinstance(document[key], str)):
            report.error("%s: %s must be a string or null" % (label, key))
    if "selected" in document and not (isinstance(document["selected"], list)
                                       and all(isinstance(n, str) for n in document["selected"])):
        report.error("%s: selected must be a list of names" % label)
    raw_objects = document.get("objects")
    objects_ok = isinstance(raw_objects, list)
    struct_errors_before = len(report.errors)
    if objects_ok:
        for index, obj in enumerate(raw_objects):
            where = "%s object %d" % (label, index)
            if not isinstance(obj, dict):
                report.error("%s: must be an object" % where)
                continue
            if not isinstance(obj.get("name"), str):
                report.error("%s: name must be a string" % where)
            if "type" in obj and not isinstance(obj["type"], str):
                report.error("%s: type must be a string" % where)
            for key, ok in _OBJECT_FIELDS.items():
                if key in obj and not ok(obj[key]):
                    report.error("%s: %s has the wrong type" % (where, key))
            problem = _mesh_problem(obj.get("mesh"))
            if problem:
                report.error("%s: %s" % (where, problem))
    digest = document.get("scene_digest")
    if digest is None:
        if require_digest:
            report.error("%s: format-2 snapshot must include scene_digest" % label)
    else:
        if not (isinstance(digest, str) and _HEX16.match(digest)):
            report.error("%s: scene_digest must be 16 hex characters" % label)
        elif objects_ok and len(report.errors) == struct_errors_before:
            if scene_digest(raw_objects) != digest:
                report.error("%s: scene_digest does not match its objects" % label)


def _check_geometry_file(session_dir, rel, digest, meta, report, where, cache):
    """A geometry file referenced by an event or snapshot: present, well formed and matching its digest."""
    match = _GEOMETRY_FILE.match(rel) if isinstance(rel, str) else None
    if match is None:
        report.error("%s: geometry file path must be geometry/<digest>.json" % where)
        return
    if digest is not None and match.group(1) != digest:
        report.error("%s: %s does not belong to mesh digest %s" % (where, rel, digest))
    if rel in cache:
        return
    cache.add(rel)
    target = _contained_file(session_dir, rel, report, where)
    if target is None:
        return
    try:
        document = loads_strict(target.read_bytes().decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        report.error("%s: geometry file %s is not valid JSON" % (where, rel))
        return
    if not isinstance(document, dict):
        report.error("%s: geometry file %s must hold a JSON object" % (where, rel))
        return
    if document.get("format") != schema.FORMAT or document.get("kind") != "geometry":
        report.error("%s: %s is not a %s geometry file" % (where, rel, schema.FORMAT))
    if document.get("session_id") != meta.get("session_id"):
        report.error("%s: geometry file %s belongs to another session" % (where, rel))
    if document.get("digest") != match.group(1):
        report.error("%s: geometry file %s names another digest" % (where, rel))
    try:
        if geometry_digest(document) != match.group(1):
            report.error("%s: geometry in %s does not match its digest" % (where, rel))
    except ValueError as exc:
        report.error("%s: geometry file %s is malformed (%s)" % (where, rel, exc))
    _privacy(document, rel, report, digests={"session_id": _HEX32})


def _geometry_refs(etype, data):
    """(geometry_file, mesh digest) pairs an event refers to."""
    meshes = []
    if etype == "object_added":
        meshes.append(data.get("mesh"))
    elif etype == "mesh_changed":
        meshes.append(data.get("after"))
    return [(m["geometry_file"], m.get("digest")) for m in meshes
            if isinstance(m, dict) and "geometry_file" in m]


def _check_snapshot(session_dir, where, data, meta, report, geometry_cache=None):
    rel = data.get("file")
    if not isinstance(rel, str) or not _safe_relative(rel):
        report.error("%s: snapshot file path is not a safe relative path" % where)
        return
    target = _contained_file(session_dir, rel, report, where)
    if target is None:
        return
    raw = target.read_bytes()
    if sha256_file(target) != data.get("sha256"):
        report.error("%s: snapshot file %s does not match its sha256" % (where, rel))
    try:
        document = loads_strict(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        report.error("%s: snapshot file %s is not valid JSON" % (where, rel))
        return
    if not isinstance(document, dict):
        report.error("%s: snapshot file %s must hold a JSON object" % (where, rel))
        return
    if document.get("format") != schema.FORMAT or document.get("kind") != "snapshot":
        report.error("%s: snapshot file %s is not a %s snapshot" % (where, rel, schema.FORMAT))
    if document.get("session_id") != meta.get("session_id"):
        report.error("%s: snapshot file %s belongs to another session" % (where, rel))
    if not isinstance(document.get("objects"), list):
        report.error("%s: snapshot file %s has no objects list" % (where, rel))
    elif data.get("objects") != len(document["objects"]):
        report.error("%s: snapshot file %s holds %d objects, the event says %r"
                     % (where, rel, len(document["objects"]), data.get("objects")))
    if not _parse_ts(document.get("taken_utc")):
        report.error("%s: snapshot file %s has no valid taken_utc" % (where, rel))
    fmt_ver = meta.get("format_version") if isinstance(meta, dict) else None
    require_digest = isinstance(fmt_ver, int) and fmt_ver >= 2
    _check_snapshot_structure(document, "%s (%s)" % (rel, where), report, require_digest=require_digest)
    if require_digest and data.get("scene_digest") is None:
        report.error("%s: format-2 snapshot event must include scene_digest" % where)
    elif data.get("scene_digest") is not None and data.get("scene_digest") != document.get("scene_digest"):
        report.error("%s: snapshot event scene_digest does not match %s" % (where, rel))
    _privacy(document, "%s (%s)" % (rel, where), report, digests={"session_id": _HEX32})
    if geometry_cache is not None and isinstance(document.get("objects"), list):
        for obj in document["objects"]:
            mesh = obj.get("mesh") if isinstance(obj, dict) else None
            if isinstance(mesh, dict) and "geometry_file" in mesh:
                _check_geometry_file(session_dir, mesh["geometry_file"], mesh.get("digest"), meta, report,
                                     "%s (%s)" % (rel, where), geometry_cache)


def _files_on_disk(session_dir, report):
    """Relative names of every file in the session except session.json and file-browser clutter."""
    found = set()
    for folder, dirs, names in os.walk(session_dir, followlinks=False):
        base = Path(folder)
        for name in list(dirs):
            if is_link(base / name):
                report.error("%s is a link; a session folder must not contain links"
                             % (base / name).relative_to(session_dir).as_posix())
                dirs.remove(name)
        for name in names:
            rel = (base / name).relative_to(session_dir).as_posix()
            if rel == schema.SESSION_FILE:
                continue
            if name in schema.IGNORED_FILES:
                report.warn("%s ignored (added by a file browser)" % rel)
                continue
            found.add(rel)
    return found


def validate_session(session_dir):
    """Validate one session folder and return a ValidationReport."""
    session_dir = Path(session_dir)
    report = ValidationReport(path=str(session_dir))
    if not session_dir.is_dir():
        report.error("not a folder: %s" % session_dir)
        return report
    meta_path = session_dir / schema.SESSION_FILE
    if is_link(meta_path):
        report.error("session.json is a link; validation never follows links")
        return report
    try:
        meta = loads_strict(meta_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        report.error("session.json is missing")
        return report
    except (OSError, UnicodeDecodeError, ValueError):
        report.error("session.json is not valid JSON")
        return report
    if not isinstance(meta, dict):
        report.error("session.json must be a JSON object")
        return report
    _check_meta(meta, report)
    complete = meta.get("status") == schema.COMPLETE

    listed = meta.get("segments") if isinstance(meta.get("segments"), list) else []
    for name in listed:
        if not isinstance(name, str) or not _SEGMENT.match(name):
            report.error("session.json: bad segment name %r" % (name,))
    segments = segment_paths(session_dir, meta)
    on_disk = {p.name for p in session_dir.glob("events-*.jsonl")}
    for extra in sorted(on_disk - {p.name for p in segments}):
        report.error("%s is not listed in session.json" % extra)
    if not segments:
        report.error("no events-NNNN.jsonl files")

    by_type, by_actor = Counter(), Counter()
    expected_seq, last_t = 0, None
    first = last = None
    snapshots = []
    geometry_refs = []
    for index, path in enumerate(segments):
        if is_link(path):
            report.error("%s is a link; validation never follows links" % path.name)
            continue
        if not path.is_file():
            report.error("%s is listed but missing" % path.name)
            continue
        raw = path.read_bytes()
        lines = raw.split(b"\n")
        partial = bool(lines) and lines[-1] != b""
        if not partial:
            lines = lines[:-1]
        final_segment = index == len(segments) - 1
        for number, line in enumerate(lines, 1):
            where = "%s:%d" % (path.name, number)
            is_last_line = number == len(lines)
            try:
                event = loads_strict(line.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                if partial and is_last_line and final_segment and not complete:
                    report.warn("%s: incomplete last line (the session was not stopped cleanly)" % where)
                else:
                    report.error("%s: not valid JSON" % where)
                continue
            if partial and is_last_line:
                report.warn("%s: last line has no line ending" % where)
            if not _check_event(event, where, expected_seq, last_t, report):
                expected_seq += 1
                continue
            expected_seq = event["seq"] + 1
            if math.isfinite(event["t"]):
                last_t = event["t"]
            first = first or event
            last = event
            by_type[event["type"]] += 1
            by_actor[event["actor"]] += 1
            if event["type"] == "snapshot":
                snapshots.append((where, event["data"]))
            for ref in _geometry_refs(event["type"], event["data"]):
                geometry_refs.append((where, ref))

    total = sum(by_type.values())
    if first is None:
        report.error("the session has no events")
    else:
        if first["type"] != "session_start":
            report.error("the first event must be session_start")
        elif first["data"].get("session_id") != meta.get("session_id"):
            report.error("session_start.session_id does not match session.json")

    geometry_cache = set()
    for where, data in snapshots:
        _check_snapshot(session_dir, where, data, meta, report, geometry_cache)
    for where, (rel, digest) in geometry_refs:
        _check_geometry_file(session_dir, rel, digest, meta, report, where, geometry_cache)

    if complete:
        if last is not None and last["type"] != "session_stop":
            report.error("a complete session must end with session_stop")
        if meta.get("event_count") != total:
            report.error("session.json event_count is %r but %d events were read"
                         % (meta.get("event_count"), total))
        if last is not None and last["type"] == "session_stop" and last["data"].get("event_count") != total:
            report.error("session_stop.event_count does not match the number of events")
        if _is_int(meta.get("unwritten_events")) and meta["unwritten_events"] > 0:
            report.error("session.json: %d event(s) could not be written and were discarded"
                         % meta["unwritten_events"])
        files = meta.get("files")
        if not isinstance(files, dict):
            files = {}
        for rel, info in files.items():
            if not isinstance(rel, str) or not _safe_relative(rel):
                report.error("session.json: %r is not a safe relative path" % (rel,))
                continue
            target = _contained_file(session_dir, rel, report, "session.json files")
            if target is None:
                continue
            if not isinstance(info, dict) or not _HEX64.match(str(info.get("sha256", ""))):
                report.error("session.json: %s has no valid sha256" % rel)
                continue
            if sha256_file(target) != info["sha256"] or target.stat().st_size != info.get("bytes"):
                report.error("%s was changed after the session was stopped" % rel)
        for segment in segments:
            if segment.name not in files:
                report.error("%s has no hash in session.json" % segment.name)
        for extra in sorted(_files_on_disk(session_dir, report) - set(files)):
            report.error("%s is not listed in session.json (files were added after stop)" % extra)
    else:
        report.warn("the session was not stopped cleanly (status %r); file hashes are only written at stop"
                    % meta.get("status"))
    if _is_int(meta.get("write_failures")) and meta["write_failures"] > 0:
        report.warn("the recorder hit %d write failure(s) during this session; see recorder_error events"
                    % meta["write_failures"])
    report.warn(AUTHENTICITY_NOTICE)

    report.stats = {
        "events": total,
        "segments": len(segments),
        "snapshots": len(snapshots),
        "by_type": dict(sorted(by_type.items())),
        "by_actor": dict(sorted(by_actor.items())),
        "status": meta.get("status"),
    }
    return report
