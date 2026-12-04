"""The recording session: start, pause, resume, stop, agent steps. No Blender import.

The host application (Blender, through the add-on) supplies these callables:

* ``scene_state()`` returns the plain scene description used by
  :class:`~tessera_recorder.tracker.SceneTracker`;
* ``operators()`` returns the operator-history entries (UI operations);
* ``snapshot(include_geometry, geometry_cap)`` returns ``{"scene": ..., "objects": [...]}``;
* ``geometry(object_name, digest)`` (optional) returns the exact mesh arrays of
  that object when its mesh still has that digest, for replay (format 2).

Who made a change ("actor") is decided like this:

* inside ``agent_step()`` / ``begin_agent()``: ``agent`` with the step's label
  (explicit). This includes operations that land in Blender's operation
  history while the step is open;
* otherwise, if ``TESSERA_RECORDER_ACTOR`` was set when recording started
  (``human``, ``agent`` or ``agent:<label>``): that value (explicit);
* otherwise, in a background (no UI) process: ``agent`` labelled
  ``background-script`` (inferred);
* otherwise: ``human`` (inferred).

Write failures are never silent. An event (or a session.json update) that
cannot be written stays in memory, in order, and is retried on the next check;
while anything is waiting, the recorder stops reading new changes (so nothing
is lost or duplicated), counts the failure in ``errors``, keeps the reason in
``write_error`` and prints it once to the console. Recovery is announced only
when every waiting event and session.json update has been written; then a
``recorder_error`` event records the gap. Retries continue while paused.

Memory stays bounded: once ``max_pending_events`` are waiting, calls that add
events (notes, custom events, agent steps, snapshots) raise
:class:`RecordingBackpressureError` and accept nothing; changes Blender reports
by itself (undo, redo, saves) are refused and counted in ``refused_events``.
Lifecycle events (pause, resume, closing agent steps) may use a small reserve
of ``LIFECYCLE_RESERVE`` places above the limit; once that is used up, pause()
and resume() raise :class:`RecordingBackpressureError` before anything changes.
Only the single ``session_stop`` is always accepted.

``stop()`` never drops events silently. If the last events cannot be written,
it raises :class:`RecordingWriteError` and the recorder enters the
``stopping`` state: it observes nothing more and finishes the session by
itself as soon as writing works again (or when Stop is called again, or with
``discard_unwritten=True``, which finishes at once and records the loss).
"""
from __future__ import annotations

import hashlib
import os
import re
import sys
import threading
import uuid
from collections import deque
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

from . import schema
from .config import ENV_ACTOR, ensure_writable
from .blender_scene import GEOMETRY_KIND, geometry_digest, scene_digest
from .redact import REDACTED, clean_label, redact_text, safe_params, scrub, trusted_digest, untrusted
from .tracker import OperatorWatcher, SceneTracker
from .version import __version__
from .writer import DEFAULT_SEGMENT_BYTES, SessionWriter, utc_now_iso

BLEND_HASH_LIMIT = 128 * 1024 * 1024
_OPERATOR_ID = re.compile(r"^[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)?$")
_CUSTOM_TYPE = re.compile(r"^x_[a-z0-9_]{1,46}$")


class RecordingWriteError(OSError):
    """Events could not be written to the session folder. The message is meant for the user."""


class RecordingBackpressureError(RecordingWriteError):
    """Writing fails and the waiting queue is full: nothing more is accepted until writing works."""


@dataclass
class RecorderOptions:
    geometry_cap: int = 20000
    snapshot_geometry: bool = False
    snapshot_on_start: bool = True
    snapshot_on_stop: bool = True
    store_agent_code: bool = False
    replay_geometry: bool = True
    max_segment_bytes: int = DEFAULT_SEGMENT_BYTES
    max_error_events: int = 20
    max_pending_events: int = 10000


#: Places above ``max_pending_events`` kept for lifecycle events, so Stop and
#: closing an agent step still work when the queue is full, while repeated
#: pause/resume cannot grow the queue without limit.
LIFECYCLE_RESERVE = 32


def resolve_default_actor(environ=None, background=False):
    environ = os.environ if environ is None else environ
    raw = str(environ.get(ENV_ACTOR) or "").strip()
    if raw:
        kind, _, label = raw.partition(":")
        kind = kind.strip().lower()
        if kind == "human":
            return {"actor": "human", "agent": None, "attribution": "explicit"}
        if kind == "agent":
            return {"actor": "agent", "agent": clean_label(label or None), "attribution": "explicit"}
        return {"actor": "unknown", "agent": None, "attribution": "inferred"}
    if background:
        return {"actor": "agent", "agent": "background-script", "attribution": "inferred"}
    return {"actor": "human", "agent": None, "attribution": "inferred"}


def _blend_digest(path):
    try:
        path = Path(path)
        if not path.is_file() or path.stat().st_size > BLEND_HASH_LIMIT:
            return None
        digest = hashlib.sha256()
        with open(path, "rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


class Recorder:
    def __init__(self, scene_state=None, operators=None, snapshot=None, environ=None, background=False,
                 geometry=None):
        self._scene_state = scene_state
        self._operators = operators
        self._snapshot = snapshot
        self._geometry = geometry
        self._environ = environ
        self._background = background
        self._lock = threading.RLock()
        self.options = RecorderOptions()
        self.default_actor = resolve_default_actor(environ, background)
        self.state = schema.OFF
        self.writer = None
        self.session_dir = None
        self.scene_tracker = SceneTracker()
        self.op_watcher = OperatorWatcher()
        self._agent_stack = []
        self._step_counter = 0
        self._step_start_seq = {}
        self._error_events = 0
        self._pending = deque()
        self._failed_writes = 0
        self._episode_failures = 0
        self._meta_dirty = False
        self._stopping = False
        self._stop_reason = None
        self._seen_sync_failures = 0
        self._geometry_files = {}
        self._refused_unreported = 0
        self.errors = 0
        self.write_error = None
        self.last_error = None
        self.discarded_events = 0
        self.refused_events = 0

    # ------------------------------------------------------------------ status

    @property
    def is_recording(self):
        return self.state == schema.RECORDING

    @property
    def event_count(self):
        return self.writer.seq if self.writer is not None else 0

    @property
    def pending_events(self):
        """Events observed but not yet written because writing is failing."""
        return len(self._pending)

    @property
    def is_failing(self):
        return self.write_error is not None

    @property
    def is_stopping(self):
        """Stop was asked for and the session is finishing (waiting for writing to work)."""
        return self.state == schema.STOPPING

    @property
    def open_steps(self):
        """[(label, step), ...] of agent steps that are still open, outermost first."""
        return list(self._agent_stack)

    @property
    def session_id(self):
        return self.writer.meta.get("session_id") if self.writer is not None else None

    def current_actor(self):
        """(actor, agent_label, attribution, step) used for changes seen right now."""
        if self._agent_stack:
            label, step = self._agent_stack[-1]
            return "agent", label, "explicit", step
        d = self.default_actor
        return d["actor"], d.get("agent"), d["attribution"], None

    # --------------------------------------------------------------- emitting

    def _queue_full(self):
        return len(self._pending) >= max(1, int(self.options.max_pending_events))

    def _lifecycle_full(self):
        return len(self._pending) >= max(1, int(self.options.max_pending_events)) + LIFECYCLE_RESERVE

    def _check_lifecycle_admission(self):
        """Raise RecordingBackpressureError when even the lifecycle reserve is used up."""
        if self._lifecycle_full():
            raise RecordingBackpressureError(
                "Recording cannot write to its folder (%s) and %d event(s) are already waiting, including the "
                "reserve kept for pause, resume and agent steps; nothing changes until the folder works again "
                "(Stop still works)." % (self.write_error, len(self._pending)))

    def _check_admission(self):
        """Raise RecordingBackpressureError when writing fails and the waiting queue is full."""
        if self._queue_full():
            raise RecordingBackpressureError(
                "Recording cannot write to its folder (%s) and %d event(s) are already waiting; nothing more "
                "is accepted until the folder works again." % (self.write_error, len(self._pending)))

    def _emit(self, etype, data, via, actor=None, agent=None, attribution=None, step=None, admission="host"):
        """Queue one event and write everything queued. Returns the event dict, or None if it is waiting.

        ``admission`` says what happens when the waiting queue is full: "api"
        raises RecordingBackpressureError, "host" refuses and counts the event
        (refused_events), "lifecycle" is always accepted.
        """
        if self.writer is None or (self._stopping and etype != "session_stop"):
            return None  # once session_stop is queued, nothing may follow it
        if admission == "final":
            pass  # forced stop finalization (open agent steps + session_stop) is always admitted
        elif admission == "lifecycle":
            if etype != "session_stop":
                self._check_lifecycle_admission()  # callers check first; this is the backstop
        elif self._queue_full():
            if admission == "api":
                self._check_admission()
            self.refused_events += 1
            self._refused_unreported += 1
            return None
        if actor is None:
            actor, agent, attribution, step = self.current_actor()
        if actor != "agent":
            agent = None
        record = {
            "etype": etype, "data": scrub(data or {}), "actor": actor, "via": via,
            "attribution": attribution or "inferred", "agent": agent, "step": step,
            "t": self.writer.clock(), "ts": utc_now_iso(),
        }
        self._pending.append(record)
        self._drain()
        return record.get("event")

    def _drain(self):
        """Write the waiting session.json update and events in order. Returns the events written.

        One loop, no recursion: it stops at the first failure (which stays
        waiting). Recovery is announced only once nothing is waiting any more.
        """
        written = []
        while True:
            if self._meta_dirty:
                try:
                    self.writer.write_meta()
                except Exception as exc:  # noqa: BLE001 - every failure is surfaced, none is swallowed
                    self._write_failed(exc)
                    return written
                self._meta_dirty = False
            while self._pending:
                record = self._pending[0]
                try:
                    event = self.writer.emit(record["etype"], record["data"], actor=record["actor"],
                                             via=record["via"], attribution=record["attribution"],
                                             agent=record["agent"], step=record["step"],
                                             t=record["t"], ts=record["ts"])
                except Exception as exc:  # noqa: BLE001
                    self._write_failed(exc)
                    return written
                self._pending.popleft()
                record["event"] = event
                written.append(event)
            if self.write_error is None:
                break
            self._announce_recovery()
            if not self._pending:
                break
        self._check_sync()
        return written

    def _write_failed(self, exc):
        self.errors += 1
        self._failed_writes += 1
        self._episode_failures += 1
        first = self.write_error is None
        self.write_error = "%s: %s" % (type(exc).__name__, exc)
        self.last_error = self.write_error
        if first:
            self._console("cannot write to the session folder (%s). %d event(s) are kept in memory and "
                          "will be written when writing works again; Stop refuses to finish until then."
                          % (type(exc).__name__, len(self._pending)))

    def _announce_recovery(self):
        """Everything waiting was written: clear the failure and queue the event that records the gap."""
        failures, refused = self._episode_failures, self._refused_unreported
        self.write_error = None
        self._episode_failures = 0
        self._refused_unreported = 0
        lost = (" %d event(s) were refused while the queue was full." % refused) if refused else ""
        self._console("writing works again; %d failed attempt(s) were retried and every waiting event was "
                      "written.%s" % (failures, lost))
        if self._stopping:
            return  # session_stop is already queued; stop() records the failures in session.json
        data = {"where": "write", "error": "retried", "failed_attempts": failures}
        if refused:
            data["refused_events"] = refused
        self._pending.append({
            "etype": "recorder_error", "data": scrub(data), "actor": "system", "via": "recorder",
            "attribution": "explicit", "agent": None, "step": None, "t": self.writer.clock(), "ts": utc_now_iso(),
        })

    def _check_sync(self):
        failures = getattr(self.writer, "sync_failures", 0)
        if failures > self._seen_sync_failures:
            self.errors += failures - self._seen_sync_failures
            self._seen_sync_failures = failures
            self.last_error = "the operating system refused to flush the session file to disk"
            self._console(self.last_error + ".")

    def _set_status(self, status):
        """Record a status change in session.json; if that fails it waits with the events and is retried."""
        self.writer.meta["status"] = status
        try:
            self.writer.sync()
        except Exception:  # noqa: BLE001 - counted by the writer
            pass
        self._meta_dirty = True
        self._drain()

    @staticmethod
    def _console(message):
        try:
            print("Tessera Session Recorder: " + message, file=sys.stderr)
        except Exception:  # noqa: BLE001 - a broken console must not break recording
            pass

    def _system(self, etype, data=None, admission="lifecycle"):
        return self._emit(etype, data or {}, via="recorder", actor="system", attribution="explicit",
                          admission=admission)

    def record_error(self, where, exc):
        """Count an internal error, keep its description for the UI and log its type into the session."""
        self.errors += 1
        self.last_error = "%s in %s" % (type(exc).__name__, where)
        if self.writer is None or self._error_events >= self.options.max_error_events or self._stopping:
            return
        self._error_events += 1
        # Only the exception type: messages can contain paths or data.
        self._system("recorder_error", {"where": str(where), "error": type(exc).__name__}, admission="host")

    _error = record_error

    def failure_message(self):
        """One line for the user describing a write failure, or None."""
        if self.write_error is None:
            return None
        message = ("Recording cannot write to its folder (%s). %d event(s) are waiting in memory and will be "
                   "written when the folder works again." % (self.write_error, len(self._pending)))
        if self._refused_unreported:
            message += " The queue is full: %d change(s) were refused." % self._refused_unreported
        if self._stopping:
            message += " The session finishes by itself once they are written."
        return message

    # --------------------------------------------------------------- lifecycle

    def start(self, root, scene_name="Scene", blend_name=None, blend_file=None, owner="", host=None,
              location_source=None, options=None):
        """Create a new session folder under root and start recording. Returns the folder."""
        with self._lock:
            if self.state != schema.OFF:
                return self.session_dir
            if options is not None:
                self.options = options
            self.default_actor = resolve_default_actor(self._environ, self._background)
            name = os.path.basename(str(blend_name)) if blend_name else None
            if location_source not in schema.LOCATION_SOURCES:
                location_source = "api"
            session_id = uuid.uuid4().hex
            meta = {
                "format": schema.FORMAT,
                "format_version": schema.FORMAT_VERSION,
                "session_id": trusted_digest(session_id),
                "status": schema.RECORDING,
                "started_utc": utc_now_iso(),
                "ended_utc": None,
                "recorder": {"name": schema.RECORDER_NAME, "version": __version__},
                "host": dict(host or {}),
                "scene": str(scene_name or "Scene"),
                "blend_name": name,
                "blend_sha256": trusted_digest(_blend_digest(blend_file)) if blend_file else None,
                "owner": clean_label(owner, default="") if owner else "",
                "default_actor": dict(self.default_actor),
                "location_source": location_source,
                "options": asdict(self.options),
                "event_count": 0,
                "segments": [],
                "files": {},
            }
            root = ensure_writable(root)  # creates it; raises RecordingsDirError with a clear message
            self.writer = SessionWriter.create(root, meta, scene_name=meta["scene"],
                                               max_segment_bytes=self.options.max_segment_bytes)
            self.session_dir = self.writer.dir
            self._agent_stack = []
            self._step_counter = 0
            self._step_start_seq = {}
            self._error_events = 0
            self._pending.clear()
            self._failed_writes = 0
            self._episode_failures = 0
            self._seen_sync_failures = 0
            self._meta_dirty = False
            self._stopping = False
            self._stop_reason = None
            self._geometry_files = {}
            self._refused_unreported = 0
            self.write_error = None
            self.discarded_events = 0
            self.refused_events = 0
            self.state = schema.RECORDING
            self._system("session_start", {
                "session_id": trusted_digest(session_id),
                "recorder_version": __version__,
                "scene": meta["scene"],
                "blend_name": name,
                "host": meta["host"],
                "default_actor": meta["default_actor"],
            })
            self._baseline()
            if self.options.snapshot_on_start and self._snapshot is not None:
                self.snapshot()
            return self.session_dir

    def _baseline(self):
        if self._operators is not None:
            try:
                self.op_watcher.reset(self._operators())
            except Exception as exc:  # noqa: BLE001
                self.op_watcher.reset(())
                self.record_error("operators", exc)
        if self._scene_state is not None:
            try:
                self.scene_tracker.reset(self._scene_state())
            except Exception as exc:  # noqa: BLE001
                self.scene_tracker.reset(None)
                self.record_error("scene", exc)

    def pause(self):
        with self._lock:
            if self.state != schema.RECORDING or self._stopping:
                return False
            self._check_lifecycle_admission()  # before anything changes
            self.tick(settle=False)
            self._system("session_pause")
            self.state = schema.PAUSED
            self._set_status(schema.PAUSED)
            return True

    def resume(self):
        with self._lock:
            if self.state != schema.PAUSED or self._stopping:
                return False
            self._check_lifecycle_admission()  # before anything changes
            self.state = schema.RECORDING
            self._set_status(schema.RECORDING)
            self._system("session_resume", {"note": "changes made while paused were not recorded as events"})
            self._baseline()
            return True

    def stop(self, reason="user", flush=True, discard_unwritten=False):
        """Finish the session and return its folder (None if nothing was recording).

        If the last events cannot be written it raises RecordingWriteError and
        keeps every waiting event; the recorder is then in the ``stopping``
        state, observes nothing more, and finishes the session by itself on a
        later check once writing works (or call stop() again). Pass
        ``discard_unwritten=True`` to finish at once; the number of lost events
        is then kept in ``discarded_events`` and in session.json
        (``unwritten_events``) if that can still be written.
        """
        with self._lock:
            if self.state == schema.OFF:
                return None
            if not self._stopping:
                was_recording = self.state == schema.RECORDING
                if flush and was_recording:
                    self.tick(settle=False)
                while self._agent_stack:
                    self._finish_step(ok=None, error=None, closed_by="stop", flush=False, force=True)
                if (flush and was_recording and self.options.snapshot_on_stop and self._snapshot is not None
                        and not self._pending):
                    self.snapshot()
                self._stopping = True
                self._stop_reason = str(reason)
                self.state = schema.STOPPING
                self._system("session_stop", {"reason": self._stop_reason,
                                              "event_count": self.writer.seq + len(self._pending) + 1})
            return self._finish(discard_unwritten, raise_errors=True)

    def _finish(self, discard_unwritten, raise_errors):
        """Write what is waiting and close the session. Returns the folder, or None if it must wait."""
        self._drain()
        if (self._pending or self._meta_dirty) and not discard_unwritten:
            if not raise_errors:
                return None
            raise RecordingWriteError(
                "The session could not be finished: %d event(s) cannot be written to %s (%s). Nothing was "
                "discarded. The session finishes by itself once the folder works again (free space, fix "
                "permissions), or stop again." % (len(self._pending), self.session_dir, self.write_error))
        lost = len(self._pending)
        if lost:
            self.writer.meta["unwritten_events"] = lost
        if self._failed_writes:
            self.writer.meta["write_failures"] = self._failed_writes
        if self.refused_events:
            self.writer.meta["refused_events"] = self.refused_events
        try:
            path = self.writer.close(self._stop_reason or "user")
        except Exception as exc:  # noqa: BLE001
            self._write_failed(exc)
            if not discard_unwritten:
                if not raise_errors:
                    return None
                raise RecordingWriteError(
                    "The session could not be finished: session.json cannot be written in %s (%s). "
                    "Nothing was discarded. The session finishes by itself once the folder works again, or "
                    "stop again." % (self.session_dir, exc)) from exc
            path = self.writer.dir
        self.discarded_events = lost
        if lost:
            self._console("%d event(s) were discarded because they could not be written." % lost)
        self._pending.clear()
        self.writer = None
        self.state = schema.OFF
        self._stopping = False
        self._meta_dirty = False
        self.write_error = None
        self.scene_tracker.reset(None)
        self.op_watcher.reset(())
        return path

    # ----------------------------------------------------------------- polling

    def tick(self, settle=True, scene=True, operators=True):
        """Look for new operations and scene changes and write them. Returns the new events.

        While earlier events are still waiting to be written, nothing new is
        read: the waiting events are retried first. Changes made meanwhile are
        picked up (combined) on the first check after writing works again.
        """
        with self._lock:
            if self.state == schema.STOPPING:
                self._finish(discard_unwritten=False, raise_errors=False)  # finishes once writing works
                return []
            if self.state == schema.PAUSED:
                # Paused: observe nothing, but keep retrying what is already waiting.
                return self._drain() if (self._pending or self._meta_dirty) else []
            if self.state != schema.RECORDING:
                return []
            written = []
            if self._pending or self._meta_dirty:
                written = self._drain()
                if self._pending or self._meta_dirty:
                    return written
            emitted_ops = 0
            if operators and self._operators is not None:
                try:
                    entries = self._operators()
                except Exception as exc:  # noqa: BLE001
                    entries = None
                    self.record_error("operators", exc)
                if entries is not None:
                    for entry in self.op_watcher.new_entries(entries):
                        if str(entry.get("id", "")).startswith(schema.OWN_OPERATOR_PREFIX):
                            continue
                        event = self._emit_operator(entry)
                        if event is not None:
                            written.append(event)
                            emitted_ops += 1
            if scene and self._scene_state is not None:
                try:
                    state = self._scene_state()
                except Exception as exc:  # noqa: BLE001
                    state = None
                    self.record_error("scene", exc)
                if state is not None:
                    scene_settle = False if emitted_ops else settle
                    for etype, data in self.scene_tracker.observe(state, settle=scene_settle):
                        event = self._emit(etype, self._with_geometry(etype, data), via="scene")
                        if event is not None:
                            written.append(event)
            return written

    def poll(self):
        """Write every pending change now, without waiting for it to settle."""
        return self.tick(settle=False)

    def _emit_operator(self, entry):
        if self._agent_stack:
            # The step was opened after earlier history was written (begin_agent ticks first),
            # so anything new in the history now happened inside the step.
            actor, agent, attribution, step = self.current_actor()
        else:
            d = self.default_actor
            step = None
            if d["attribution"] == "explicit":
                actor, agent, attribution = d["actor"], d.get("agent"), "explicit"
            else:
                actor, agent, attribution = "human", None, "inferred"
        op_id = str(entry.get("id") or "")
        if not _OPERATOR_ID.match(op_id) or redact_text(op_id)[1]:
            op_id = REDACTED
        name, _ = redact_text(str(entry.get("name") or ""))
        last = self.scene_tracker.last_state or {}
        data = {
            "id": op_id,
            "name": name[:96],
            "params": safe_params(entry.get("params") or {}),
            "mode": last.get("mode"),
            "active": last.get("active"),
            "selected": list(last.get("selected") or [])[:64],
        }
        if last.get("mode") == "EDIT" and isinstance(last.get("edit"), dict):
            data["edit"] = dict(last["edit"])  # Edit Mode selection last observed before the operation
        return self._emit("operator", data, via="operator", actor=actor, agent=agent,
                          attribution=attribution, step=step)

    # -------------------------------------------------------------- agent steps

    def begin_agent(self, label="agent", code=None, note=None):
        """Mark the start of an agent's work. Changes until end_agent() are tagged as that agent.

        Always pair it with end_agent() in a ``try/finally`` (or use agent_step()):
        a step left open tags every later change, including a person's, as the agent's.
        """
        with self._lock:
            label = clean_label(label)
            if self.state == schema.RECORDING and not self._stopping:
                self._check_admission()  # raise before anything changes, so no half-open step is left
                self.tick(settle=False)  # earlier changes keep their own attribution
            self._step_counter += 1
            step = self._step_counter
            parent = self._agent_stack[-1][1] if self._agent_stack else None
            self._agent_stack.append((label, step))
            if self.state != schema.RECORDING or self._stopping:
                return step
            data = {"label": label, "step": step}
            if parent is not None:
                data["parent_step"] = parent
            if code is not None:
                text = str(code)
                data["code_sha256"] = trusted_digest(hashlib.sha256(text.encode("utf-8", "replace")).hexdigest())
                data["code_chars"] = len(text)
                if self.options.store_agent_code:
                    try:
                        data["code_file"] = self.writer.write_agent_code(text)
                    except Exception as exc:  # noqa: BLE001
                        self.record_error("agent_code_write", exc)
                        data["code_file_error"] = type(exc).__name__
            if note:
                data["note"] = str(note)
            self._step_start_seq[step] = self.writer.seq + len(self._pending)
            self._emit("agent_step_start", data, via="api", actor="agent", agent=label,
                       attribution="explicit", step=step, admission="lifecycle")
            return step

    def end_agent(self, ok=True, error=None):
        """Close the innermost agent step."""
        with self._lock:
            if not self._agent_stack:
                return None
            return self._finish_step(ok=ok, error=error, closed_by=None, flush=True, force=False)

    def end_all_agents(self, ok=None, closed_by="user"):
        """Close every open agent step (for a step an agent left open by mistake). Returns how many."""
        with self._lock:
            closed = 0
            while self._agent_stack:
                self._finish_step(ok=ok, error=None, closed_by=closed_by, flush=closed == 0, force=False)
                closed += 1
            return closed

    def _finish_step(self, ok, error, closed_by, flush, force):
        if not force and self.writer is not None and self.state == schema.RECORDING:
            self._check_lifecycle_admission()  # before the step is closed, so it can be closed later
        if flush and self.state == schema.RECORDING:
            self.tick(settle=False)  # the step's changes belong to the agent
        label, step = self._agent_stack.pop()
        start_seq = self._step_start_seq.pop(step, None)
        if self.writer is None or (self.state != schema.RECORDING and not force):
            return step
        data = {"label": label, "step": step, "ok": ok}
        if start_seq is not None:
            data["events"] = self.writer.seq + len(self._pending) - start_seq - 1
        if error is not None:
            data["error"] = error if isinstance(error, str) else type(error).__name__
        if closed_by:
            data["closed_by"] = closed_by
        self._emit("agent_step_end", data, via="api", actor="agent", agent=label,
                   attribution="explicit", step=step, admission="final" if force else "lifecycle")
        return step

    @contextmanager
    def agent_step(self, label="agent", code=None, note=None):
        step = self.begin_agent(label, code=code, note=note)
        try:
            yield step
        except BaseException as exc:
            self.end_agent(ok=False, error=exc)
            raise
        else:
            self.end_agent(ok=True)

    # ------------------------------------------------------------ other events

    def snapshot(self, include_geometry=None):
        """Write a scene snapshot file and a "snapshot" event. Returns the relative path, or None."""
        with self._lock:
            if self.state != schema.RECORDING or self._snapshot is None or self._stopping:
                return None
            self._check_admission()
            geometry = self.options.snapshot_geometry if include_geometry is None else bool(include_geometry)
            try:
                payload = self._snapshot(geometry, self.options.geometry_cap) or {}
            except Exception as exc:  # noqa: BLE001
                self.record_error("snapshot", exc)
                return None
            document = {
                "format": schema.FORMAT,
                "kind": "snapshot",
                "session_id": trusted_digest(self.writer.meta["session_id"]),
                "taken_utc": utc_now_iso(),
                "geometry": geometry,
                "geometry_cap": self.options.geometry_cap,
            }
            document.update(untrusted({k: v for k, v in dict(payload).items() if k not in document}))
            if not isinstance(document.get("objects"), list):
                document["objects"] = []
            for entry in document["objects"]:
                mesh = entry.get("mesh") if isinstance(entry, dict) else None
                if isinstance(mesh, dict) and mesh.get("digest"):
                    rel = self._store_geometry(entry.get("name"), mesh["digest"])
                    if rel is not None:
                        mesh["geometry_file"] = rel
            document["scene_digest"] = trusted_digest(scene_digest(scrub(document["objects"])))
            try:
                rel, digest, size = self.writer.write_snapshot(document)
            except Exception as exc:  # noqa: BLE001
                self.record_error("snapshot_write", exc)
                self._console("the snapshot could not be written (%s)." % type(exc).__name__)
                return None
            self._system("snapshot", {"file": rel, "sha256": trusted_digest(digest), "bytes": size,
                                      "objects": len(document["objects"]), "geometry": geometry,
                                      "scene_digest": document["scene_digest"]})
            return rel

    # ------------------------------------------------------- replay geometry

    def _store_geometry(self, name, digest):
        """Write the exact mesh of an object to geometry/<digest>.json once; returns its path or None."""
        if not self.options.replay_geometry or self._geometry is None or not digest or self.writer is None:
            return None
        digest = str(digest)
        if digest in self._geometry_files:
            return self._geometry_files[digest]
        try:
            arrays = self._geometry(name, digest)
        except Exception as exc:  # noqa: BLE001
            self.record_error("geometry", exc)
            return None
        if not arrays:
            return None
        document = {"format": schema.FORMAT, "kind": GEOMETRY_KIND,
                    "session_id": trusted_digest(self.writer.meta["session_id"]), "digest": trusted_digest(digest)}
        document.update({k: arrays[k] for k in ("vertices", "edges", "corners", "face_starts", "face_sizes")})
        try:
            if geometry_digest(document) != digest:
                raise ValueError("the mesh changed before its geometry was read")
            rel = self.writer.write_geometry(digest, document)
        except Exception as exc:  # noqa: BLE001
            self.record_error("geometry", exc)
            return None
        self._geometry_files[digest] = rel
        return rel

    def _with_geometry(self, etype, data):
        """Add the geometry file of the new mesh state to object_added / mesh_changed data (a copy)."""
        if etype == "object_added":
            key = "mesh"
        elif etype == "mesh_changed":
            key = "after"
        else:
            return data
        mesh = data.get(key)
        if not isinstance(mesh, dict) or not mesh.get("digest"):
            return data
        rel = self._store_geometry(data.get("object"), mesh["digest"])
        if rel is None:
            return data
        data = dict(data)
        data[key] = dict(mesh, geometry_file=rel)
        return data

    def note(self, text):
        """Free-text annotation from a person or agent."""
        with self._lock:
            if self.state != schema.RECORDING:
                return None
            return self._emit("note", {"text": str.__str__(str(text))}, via="api", admission="api")

    def record_history(self, kind):
        """Undo or redo seen by the host."""
        with self._lock:
            if self.state != schema.RECORDING or kind not in ("undo", "redo"):
                return None
            return self._emit(kind, {}, via="handler")

    def record_file_saved(self, blend_name):
        with self._lock:
            if self.state != schema.RECORDING:
                return None
            name = os.path.basename(str(blend_name or "")) or None
            return self._emit("file_saved", {"blend_name": name}, via="handler")

    def record_event(self, etype, data=None):
        """Write a custom event. The type must start with "x_" (see FORMAT.md)."""
        with self._lock:
            if self.state != schema.RECORDING:
                return None
            if not _CUSTOM_TYPE.match(str(etype)):
                raise ValueError("custom event types must match x_[a-z0-9_]+")
            return self._emit(str(etype), untrusted(dict(data or {})), via="api", admission="api")
