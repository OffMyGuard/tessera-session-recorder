"""Preferences, operators, the sidebar panel, the replay panel and the status-bar indicator."""
import os
import re
import time

import bpy
from bpy.props import BoolProperty, EnumProperty, FloatProperty, IntProperty, StringProperty

from . import capture
from .tessera_recorder import explain as _explain
from .tessera_recorder import replay as _replay
from .tessera_recorder.reader import find_sessions
from .tessera_recorder.replay_blender import replay_session
from .tessera_recorder.config import (
    CONFIG_FILENAMES,
    DEFAULT_FOLDER_NAME,
    ENV_RECORDINGS_DIR,
    SOURCE_CONFIG,
    SOURCE_LABELS,
    RecordingsDirError,
    ensure_writable,
)


def _location_lines(layout):
    """Show the recordings folder in use (or the one the next session will use) and which setting chose it."""
    col = layout.column(align=True)
    active = capture.active_location()
    if active is not None:
        root, source = active
        col.label(text="Saving to:", icon='FILE_FOLDER')
        col.label(text=str(root))
        col.label(text="Set by " + SOURCE_LABELS.get(source, source))
        return active
    try:
        location = capture.resolve_location()
    except RecordingsDirError as exc:
        col.alert = True
        col.label(text="Recordings folder problem:", icon='ERROR')
        col.label(text=str(exc))
        return None
    col.label(text="Next session saves to:", icon='FILE_FOLDER')
    col.label(text=str(location.path))
    col.label(text="Set by " + SOURCE_LABELS.get(location.source, location.source))
    if location.source == SOURCE_CONFIG:
        col.label(text=location.detail)
    return location


class TESSERA_RECORDER_preferences(bpy.types.AddonPreferences):
    bl_idname = __package__

    recordings_dir: StringProperty(
        name="Recordings folder",
        description=("Folder where session recordings are saved. Leave empty to use "
                     + ENV_RECORDINGS_DIR + ", then the config file, then Documents/"
                     + DEFAULT_FOLDER_NAME),
        subtype='DIR_PATH',
        default="",
    )
    owner: StringProperty(
        name="Owner label",
        description="Optional name written into each session file. Leave empty to store none",
        default="",
    )
    snapshot_geometry: BoolProperty(
        name="Include mesh geometry in snapshots",
        description="Store vertex positions and faces of meshes under the vertex limit in snapshot files",
        default=False,
    )
    geometry_cap: IntProperty(
        name="Vertex limit",
        description="Meshes with more vertices get counts only (no geometry fingerprint or snapshot geometry)",
        default=20000,
        min=0,
        soft_max=200000,
    )
    replay_geometry: BoolProperty(
        name="Store exact geometry for replay",
        description=("Save the exact vertex positions and faces of meshes under the vertex limit in the session's "
                     "geometry folder whenever a mesh changes, so the session can be replayed exactly. Off: only "
                     "counts and fingerprints are stored, and mesh changes cannot be restored on replay"),
        default=True,
    )
    store_agent_code: BoolProperty(
        name="Store agent code",
        description="Save the (redacted) code an agent declares for each step. Off: only its hash is kept",
        default=False,
    )
    embed_trace_on_objects: BoolProperty(
        name="Embed trace in objects (FBX / glTF)",
        description=("When recording stops, attach the legible session trace as a custom property "
                     "(tessera_trace) on edited meshes so FBX/glTF/USD exports carry the build history"),
        default=False,
    )
    poll_interval: FloatProperty(
        name="Check interval (seconds)",
        description="How often the recorder looks for new operations and changes",
        default=0.5,
        min=0.1,
        max=5.0,
    )

    def draw(self, context):
        layout = self.layout
        layout.prop(self, "recordings_dir")
        box = layout.box()
        _location_lines(box)
        order = box.column(align=True)
        order.label(text="Folder order: this field, then the " + ENV_RECORDINGS_DIR + " variable,")
        order.label(text="then " + " or ".join(CONFIG_FILENAMES) + " in Blender's config folder,")
        order.label(text="then Documents/" + DEFAULT_FOLDER_NAME + ".")
        layout.prop(self, "owner")
        layout.prop(self, "snapshot_geometry")
        layout.prop(self, "geometry_cap")
        layout.prop(self, "replay_geometry")
        layout.prop(self, "store_agent_code")
        layout.prop(self, "embed_trace_on_objects")
        layout.prop(self, "poll_interval")
        note = layout.column(align=True)
        note.label(text="Nothing is recorded until you press Start Recording.", icon='INFO')
        note.label(text="The recorder makes no network connections. Recordings go to the folder above;")
        note.label(text="a synced or network folder will copy them wherever that folder syncs.")
        note.label(text="Redaction is automatic but heuristic: check a recording before you share it.")


class TESSERA_RECORDER_OT_start(bpy.types.Operator):
    bl_idname = "tessera_recorder.start"
    bl_label = "Start Recording"
    bl_description = "Start recording this session to your recordings folder"
    bl_options = set()

    directory: StringProperty(
        name="Folder",
        description="Record to this folder instead of the configured one (for scripts)",
        default="",
        options={'SKIP_SAVE'},
    )

    @classmethod
    def poll(cls, context):
        return capture.state() == "off"

    def execute(self, context):
        try:
            path = capture.start(self.directory or None)
        except RecordingsDirError as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        self.report({'INFO'}, "Recording to " + str(path))
        return {'FINISHED'}


class TESSERA_RECORDER_OT_stop(bpy.types.Operator):
    bl_idname = "tessera_recorder.stop"
    bl_label = "Stop Recording"
    bl_description = "Stop recording and finish the session files"
    bl_options = set()

    discard_unwritten: BoolProperty(
        name="Discard unwritten events",
        description="Finish even though some events could not be written; those events are lost",
        default=False,
        options={'SKIP_SAVE'},
    )

    @classmethod
    def poll(cls, context):
        return capture.state() != "off"

    def execute(self, context):
        try:
            path = capture.stop(discard_unwritten=bool(self.discard_unwritten))
        except capture.RecordingWriteError as exc:
            if capture.state() == "stopping":
                self.report({'WARNING'}, "Stopping: %s The session finishes by itself once the waiting events "
                            "are written; Stop and Discard Waiting Events finishes it now." % exc)
            else:
                self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        lost = capture.RECORDER.discarded_events
        if lost:
            self.report({'WARNING'}, "Session finished in %s; %d event(s) could not be written and were "
                        "discarded" % (path, lost))
        else:
            self.report({'INFO'}, "Session saved in " + str(path))
        return {'FINISHED'}


class TESSERA_RECORDER_OT_pause(bpy.types.Operator):
    bl_idname = "tessera_recorder.pause"
    bl_label = "Pause Recording"
    bl_description = ("Pause observation until you resume. Changes made while paused are not written as events, "
                      "but they can appear in later snapshots and as the before side of later changes")
    bl_options = set()

    @classmethod
    def poll(cls, context):
        return capture.state() == "recording"

    def execute(self, context):
        try:
            capture.pause()
        except capture.RecordingWriteError as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class TESSERA_RECORDER_OT_resume(bpy.types.Operator):
    bl_idname = "tessera_recorder.resume"
    bl_label = "Resume Recording"
    bl_description = "Continue recording into the same session"
    bl_options = set()

    @classmethod
    def poll(cls, context):
        return capture.state() == "paused"

    def execute(self, context):
        try:
            capture.resume()
        except capture.RecordingWriteError as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class TESSERA_RECORDER_OT_snapshot(bpy.types.Operator):
    bl_idname = "tessera_recorder.snapshot"
    bl_label = "Take Snapshot"
    bl_description = "Save the current scene (objects, transforms, mesh counts) into the session"
    bl_options = set()

    @classmethod
    def poll(cls, context):
        return capture.state() == "recording"

    def execute(self, context):
        capture.poll()
        try:
            rel = capture.snapshot()
        except capture.RecordingBackpressureError as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}
        if rel is None:
            self.report({'WARNING'}, "No snapshot written")
            return {'CANCELLED'}
        return {'FINISHED'}


class TESSERA_RECORDER_OT_flush(bpy.types.Operator):
    bl_idname = "tessera_recorder.flush"
    bl_label = "Record Pending Changes"
    bl_description = "Write changes now instead of waiting for them to settle (for scripts and agents)"
    bl_options = set()

    def execute(self, context):
        capture.poll()
        return {'FINISHED'}


class TESSERA_RECORDER_OT_agent_begin(bpy.types.Operator):
    bl_idname = "tessera_recorder.agent_begin"
    bl_label = "Begin Agent Step"
    bl_description = ("Tag the following changes as made by an agent until End Agent Step. "
                      "Call End Agent Step in a finally block so the step always closes")
    bl_options = set()

    label: StringProperty(name="Agent", default="agent", options={'SKIP_SAVE'})
    note: StringProperty(name="Note", default="", options={'SKIP_SAVE'})
    code: StringProperty(name="Code", description="Code the agent is about to run (only its hash is "
                         "stored unless Store agent code is on)", default="", options={'SKIP_SAVE'})

    def execute(self, context):
        capture.begin_agent(self.label, code=self.code or None, note=self.note or None)
        return {'FINISHED'}


class TESSERA_RECORDER_OT_agent_end(bpy.types.Operator):
    bl_idname = "tessera_recorder.agent_end"
    bl_label = "End Agent Step"
    bl_description = "Close the current agent step"
    bl_options = set()

    ok: BoolProperty(name="Succeeded", default=True, options={'SKIP_SAVE'})

    def execute(self, context):
        capture.end_agent(ok=self.ok)
        return {'FINISHED'}


class TESSERA_RECORDER_OT_agent_end_all(bpy.types.Operator):
    bl_idname = "tessera_recorder.agent_end_all"
    bl_label = "Close Open Agent Steps"
    bl_description = ("Close every agent step that is still open, so your own changes are no longer "
                      "credited to an agent")
    bl_options = set()

    @classmethod
    def poll(cls, context):
        return bool(capture.open_agent_steps())

    def execute(self, context):
        closed = capture.end_all_agents()
        self.report({'INFO'}, "Closed %d agent step(s)" % closed)
        return {'FINISHED'}


class TESSERA_RECORDER_OT_open_folder(bpy.types.Operator):
    bl_idname = "tessera_recorder.open_folder"
    bl_label = "Open Recordings Folder"
    bl_description = ("While recording: the current session's folder. Otherwise: the recordings folder the "
                      "next session will use")
    bl_options = set()

    def execute(self, context):
        target = capture.session_dir() if capture.state() != "off" else None
        try:
            if target is None:
                target = str(ensure_writable(capture.resolve_location().path))
        except RecordingsDirError as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        bpy.ops.wm.path_open(filepath=target)
        return {'FINISHED'}


class TESSERA_RECORDER_OT_open_last_session(bpy.types.Operator):
    bl_idname = "tessera_recorder.open_last_session"
    bl_label = "Open Last Session"
    bl_description = "Show the folder of the most recent session in your file browser"
    bl_options = set()

    @classmethod
    def poll(cls, context):
        return capture.session_dir() is not None

    def execute(self, context):
        target = capture.session_dir()
        if target is None:
            self.report({'WARNING'}, "No session recorded yet")
            return {'CANCELLED'}
        bpy.ops.wm.path_open(filepath=target)
        return {'FINISHED'}


# --------------------------------------------------------------------- replay
#
# Everything here runs on Blender's main thread: operators, panel drawing and
# one persistent bpy.app.timers callback (_scrub_timer). The slider's RNA update
# callback only hands a plain number (or, off the main thread, a flag) to that
# timer; it never replays anything itself.

STEP_SOFT_MAX = 100     # slider range before a session is loaded; a loaded session sets its own range
STEP_MAX = 10000000     # finite ceiling; the loaded session's last step is the real bound (_set_step_bounds)
SCRUB_DELAY = 0.15      # seconds the slider must rest before the replay follows it
SCRUB_TICK = 0.1        # how often the scrub timer looks

_REPLAY = {"dir": None, "summary": None, "last_seq": None, "first_seq": None, "scene": None, "scene_id": None,
           "prev_scene": None, "prev_scene_id": None, "report": None, "error": None, "busy": False,
           "pending": None, "pending_since": 0.0, "recheck": False, "syncing": False, "steps": (),
           "labels": {}, "params": {}, "rows": {}, "at": None, "requested": None, "bounds": None, "bounds_ok": True}

_ACTION_LABELS = {
    "executed": "re-ran operation",
    "verified": "matched scene",
    "applied": "restored from recording",
    "start_state": "start snapshot",
    "noop": "bookkeeping",
    "aborted": "stopped early",
}


def _wrap(text, width=42):
    """Word-wrap text for narrow Blender sidebars without importing textwrap, breaking overlong tokens."""
    raw_words = str(text or "").split()
    if not raw_words:
        return []
    words = []
    for w in raw_words:
        if len(w) <= width:
            words.append(w)
        else:
            for idx in range(0, len(w), width):
                words.append(w[idx:idx + width])
    lines, cur = [], words[0]
    for w in words[1:]:
        if len(cur) + 1 + len(w) <= width:
            cur += " " + w
        else:
            lines.append(cur)
            cur = w
    lines.append(cur)
    return lines


def _scene_id(scene):
    """Stable identity key for a live Blender scene (as_pointer when available, else object id)."""
    if scene is None:
        return None
    fn = getattr(scene, "as_pointer", None)
    if callable(fn):
        try:
            return ("ptr", int(fn()))
        except (ReferenceError, AttributeError, RuntimeError, TypeError, ValueError):
            return None
    return ("id", id(scene))


def _find_scene(scene_id, fallback_name=None):
    """Resolve a live scene in bpy.data.scenes by identity first (survives renames; None if deleted)."""
    scenes = getattr(getattr(bpy, "data", None), "scenes", None)
    if scenes is None:
        return None
    if scene_id is not None:
        try:
            for sc in scenes:
                if _scene_id(sc) == scene_id:
                    return sc
            return None
        except TypeError:
            pass
    if fallback_name and hasattr(scenes, "get"):
        return scenes.get(fallback_name)
    return None


def _reset_replay_state():
    """Clear all replay state and cancel pending scrub work (on file load or add-on unregister)."""
    _REPLAY.update(
        dir=None, summary=None, last_seq=None, first_seq=None, scene=None, scene_id=None,
        prev_scene=None, prev_scene_id=None, report=None,
        error=None, busy=False, pending=None, pending_since=0.0, recheck=False,
        syncing=False, steps=(), labels={}, params={}, rows={}, at=None, requested=None,
        bounds=None, bounds_ok=True,
    )


def _persistent(fn):
    handlers = getattr(getattr(bpy, "app", None), "handlers", None)
    dec = getattr(handlers, "persistent", None)
    return dec(fn) if callable(dec) else fn


@_persistent
def _on_load_pre(_dummy=None):
    _reset_replay_state()

_WHO = {"person": ("By a person", 'USER'), "agent": ("By an agent", 'SCRIPT'),
        "recorder": ("Recorder event", 'BLENDER'), "unknown": ("Author unknown", 'QUESTION')}
_JUMPS = (("FIRST", "First Step", "Jump to the start of the session"),
          ("PREV", "Previous Step", "Go back one step"),
          ("NEXT", "Next Step", "Go forward one step"),
          ("LAST", "Last Step", "Jump to the end of the session"))


def _report_path(session_name):
    folder = bpy.app.tempdir or os.path.join(os.path.expanduser("~"), ".tessera_replay")
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", session_name)[:80] or "session"
    return os.path.join(folder, "tessera_replay_%s.jsonl" % safe)


def _step_property(soft_min=0, soft_max=STEP_SOFT_MAX, max_value=STEP_MAX):
    return IntProperty(
        name="Replay step", description="Scrub the replay: rebuild the session up to and including this step",
        default=0, min=0, max=max_value, soft_min=soft_min, soft_max=soft_max, update=_on_step_changed)


def _step_num_property():
    return IntProperty(
        name="Replay step", description="Scrub the replay: rebuild the session up to and including this step",
        default=0, min=0, max=STEP_MAX, soft_min=0, soft_max=STEP_MAX, update=_on_step_num_changed)


def _set_step_bounds(first, last):
    """Give the step slider the loaded session's range, so it drags from its first step to its last."""
    top = max(last, first + 1)
    if _REPLAY["bounds"] == (first, top) and _REPLAY["bounds_ok"]:
        return True
    try:
        # Window-manager properties can be redefined while Blender runs; the stored value is kept.
        bpy.types.WindowManager.tessera_replay_step = _step_property(first, top, top)
        verified = False
        bl_rna = getattr(bpy.types.WindowManager, "bl_rna", None)
        rna_props = getattr(bl_rna, "properties", None) if bl_rna is not None else None
        if rna_props is not None:
            rna_prop = rna_props.get("tessera_replay_step")
            if rna_prop is not None and getattr(rna_prop, "hard_max", -1) >= top:
                verified = True
        else:
            prop = getattr(bpy.types.WindowManager, "tessera_replay_step", None)
            kw = getattr(prop, "keywords", None)
            if not isinstance(kw, dict):
                kw = getattr(prop, "kw", None)
            if isinstance(kw, dict) and kw.get("soft_max") == top and kw.get("max") == top:
                verified = True
        if not verified:
            _REPLAY["bounds"] = None
            _REPLAY["bounds_ok"] = False
            return False
        _REPLAY["bounds"] = (first, top)
        _REPLAY["bounds_ok"] = True
        return True
    except (TypeError, ValueError, AttributeError, RuntimeError):
        _REPLAY["bounds"] = None
        _REPLAY["bounds_ok"] = False
        return False


def _set_step(wm, value):
    """Move the slider to the step the replay shows, through its registered property, without a new replay."""
    target = int(value)
    _REPLAY["syncing"] = True
    try:
        if hasattr(wm, "tessera_replay_step_num"):
            try:
                wm.tessera_replay_step_num = target
                if int(wm.tessera_replay_step_num) != target:
                    _REPLAY["error"] = "step %d exceeds supported UI range (max %d)" % (target, STEP_MAX)
            except (AttributeError, TypeError, ValueError):
                pass
        if _REPLAY["bounds_ok"]:
            wm.tessera_replay_step = target
            try:
                actual = int(wm.tessera_replay_step)
                if actual != target:
                    _REPLAY["bounds_ok"] = False
            except (AttributeError, TypeError, ValueError):
                _REPLAY["bounds_ok"] = False
    except (AttributeError, TypeError, ValueError):
        _REPLAY["bounds_ok"] = False
    finally:
        _REPLAY["syncing"] = False


def _slider_value(wm):
    try:
        if not _REPLAY["bounds_ok"] and hasattr(wm, "tessera_replay_step_num"):
            return int(wm.tessera_replay_step_num)
        return int(wm.tessera_replay_step)
    except (AttributeError, TypeError, ValueError):
        return _REPLAY["at"] or 0


def _clamp_step(value):
    first, last = _REPLAY["first_seq"], _REPLAY["last_seq"]
    if first is None or last is None:
        return int(value)
    return max(first, min(int(value), last))


def _run_replay(directory, until_step=None, *, new_scene=False):
    """Replay a session folder into its replay scene. Returns (summary, error message)."""
    if capture.state() != "off":
        return None, "Stop recording before replaying: the replay would be recorded too"
    cur_scene = getattr(getattr(bpy, "context", None), "scene", None)
    cur_id = _scene_id(cur_scene)
    live_replay = _find_scene(_REPLAY.get("scene_id"), _REPLAY.get("scene"))
    live_replay_id = _scene_id(live_replay) if live_replay is not None else _REPLAY.get("scene_id")
    if cur_scene is not None and cur_id != live_replay_id:
        _REPLAY["prev_scene"] = getattr(cur_scene, "name", None)
        _REPLAY["prev_scene_id"] = cur_id
    target_scene = None if new_scene else (getattr(live_replay, "name", None) or _REPLAY["scene"] or None)
    try:
        session = _replay.Session.load(directory)
        max_seq = max(
            (e["seq"] for e in session.events
             if isinstance(e.get("seq"), int) and not isinstance(e.get("seq"), bool)),
            default=0,
        )
        if max_seq > STEP_MAX:
            raise _replay.ReplayRefused(
                "session has step %d, above the UI maximum of %d" % (max_seq, STEP_MAX))
        replayer = replay_session(bpy, session, until_step=until_step, target="new",
                                  scene_name=target_scene, report_path=_report_path(session.name))
    except _replay.ReplayPostMutationError as exc:
        _REPLAY.update(summary=None, at=None, rows={}, report=None)
        return None, str(exc)
    except _replay.ReplayRefused as exc:
        return None, str(exc)
    except Exception as exc:  # noqa: BLE001 - never escape operator/timer; invalidate stale summary
        _REPLAY.update(summary=None, at=None, rows={}, report=None)
        return None, "%s: %s" % (type(exc).__name__, exc)
    summary = replayer.summary
    events = [e for e in session.events
              if isinstance(e.get("seq"), int) and not isinstance(e.get("seq"), bool)]
    seqs = sorted({e["seq"] for e in events})
    first, last = (seqs[0], seqs[-1]) if seqs else (0, 0)
    labels = {e["seq"]: (_replay.describe_event(e),) + _replay.describe_actor(e) for e in events}
    params = {}
    for e in events:
        if e.get("type") == "operator" and isinstance(e.get("data"), dict):
            ptxt = _explain.concise_op_param_text(e["data"].get("id"), e["data"].get("params"))
            if ptxt:
                params[e["seq"]] = ptxt
    rows = {row["seq"]: {k: row.get(k) for k in ("status", "action", "reason", "skip_class")}
            for row in replayer.rows if isinstance(row.get("seq"), int)}
    requested = last if until_step is None else max(first, min(int(until_step), last))
    if summary.get("aborted") and rows:
        at = max(rows)
    else:
        at = requested
    _REPLAY.update(dir=str(directory), summary=summary, scene=replayer.scene.name,
                   scene_id=_scene_id(replayer.scene), report=summary.get("report"),
                   last_seq=last, first_seq=first, error=None, steps=tuple(seqs), labels=labels, params=params,
                   rows=rows, at=at, requested=requested)
    _set_step_bounds(first, last)
    return summary, None


def _schedule(target):
    _REPLAY["pending"] = target
    _REPLAY["pending_since"] = time.monotonic()


def _scrub_timer():
    """Persistent main-thread timer: replays to the slider's step once the slider has rested."""
    try:
        if _REPLAY["recheck"]:
            _REPLAY["recheck"] = False
            if _REPLAY["dir"] is not None:
                target = _clamp_step(_slider_value(bpy.context.window_manager))
                if target != _REPLAY["at"]:
                    _schedule(target)
        target = _REPLAY["pending"]
        if target is None or _REPLAY["busy"] or time.monotonic() - _REPLAY["pending_since"] < SCRUB_DELAY:
            return SCRUB_TICK
        _REPLAY["pending"] = None
        if _REPLAY["dir"] is None or capture.state() != "off":
            return SCRUB_TICK
        _REPLAY["busy"] = True
        try:
            _summary, error = _run_replay(_REPLAY["dir"], target)
            _REPLAY["error"] = error
        finally:
            _REPLAY["busy"] = False
        if _REPLAY["at"] is not None and _slider_value(bpy.context.window_manager) != _REPLAY["at"]:
            _set_step(bpy.context.window_manager, _REPLAY["at"])
        capture._tag_redraw()
    except Exception as exc:  # noqa: BLE001 - shown in the panel, never raised into Blender's timer loop
        _REPLAY["busy"] = False
        _REPLAY["error"] = "%s: %s" % (type(exc).__name__, exc)
        try:
            capture._tag_redraw()
        except Exception:  # noqa: BLE001
            pass
    return SCRUB_TICK


def _on_step_changed(self, context):
    """The slider moved: hand the step to the scrub timer (which replays once the slider rests)."""
    if _REPLAY["syncing"]:
        return  # the panel itself moved the slider to the step the replay shows
    if not capture.on_main_thread():
        _REPLAY["recheck"] = True  # a plain flag only; the main-thread timer reads the slider itself
        return
    if _REPLAY["dir"] is None:
        return
    value = int(self.tessera_replay_step)
    target = _clamp_step(value)
    if target != value:
        _set_step(self, target)
    if target == _REPLAY["at"]:
        _REPLAY["pending"] = None  # back where the replay already is
        return
    _schedule(target)


def _on_step_num_changed(self, context):
    """Fallback numeric step input changed: hand the step to the scrub timer."""
    if _REPLAY["syncing"]:
        return
    if not capture.on_main_thread():
        _REPLAY["recheck"] = True
        return
    if _REPLAY["dir"] is None:
        return
    value = int(self.tessera_replay_step_num)
    target = _clamp_step(value)
    if target != value:
        _set_step(self, target)
    if target == _REPLAY["at"]:
        _REPLAY["pending"] = None
        return
    _schedule(target)


def _step_text(seq):
    label = _REPLAY["labels"].get(seq)
    return label[0] if label else "Step %d" % seq


def _neighbour_step(where):
    """The step a First / Previous / Next / Last button goes to, or None when it would not move."""
    steps = _REPLAY["steps"]
    if not steps:
        return None
    at = _REPLAY["pending"] if _REPLAY["pending"] is not None else _REPLAY["at"]
    at = steps[-1] if at is None else at
    if where == "FIRST":
        target = steps[0]
    elif where == "LAST":
        target = steps[-1]
    elif where == "PREV":
        target = next((s for s in reversed(steps) if s < at), None)
    else:
        target = next((s for s in steps if s > at), None)
    return None if target is None or target == at else target


def _go_to_step(operator, context, target):
    """Replay the loaded session up to target from an operator. Returns the operator result."""
    _REPLAY["pending"] = None
    _REPLAY["busy"] = True
    try:
        summary, error = _run_replay(_REPLAY["dir"], target)
    finally:
        _REPLAY["busy"] = False
    if error:
        _REPLAY["error"] = error
        operator.report({'ERROR'}, error)
        return {'CANCELLED'}
    _set_step(context.window_manager, _REPLAY["at"])
    operator.report({'INFO'}, "Step %d / %d: %s" % (_REPLAY["at"], _REPLAY["last_seq"], _step_text(_REPLAY["at"])))
    return {'FINISHED'}


def _replay_folder(operator, context, directory, until_step=None):
    """Replay a session folder into a new scene from an operator. Returns the operator result."""
    directory = bpy.path.abspath(directory) if directory else ""
    if not directory or not os.path.isdir(directory):
        operator.report({'ERROR'}, "Choose a session folder to replay")
        return {'CANCELLED'}
    _REPLAY["pending"] = None
    _REPLAY["busy"] = True
    try:
        summary, error = _run_replay(directory, until_step, new_scene=True)
    finally:
        _REPLAY["busy"] = False
    if error:
        _REPLAY["error"] = error
        operator.report({'ERROR'}, error)
        return {'CANCELLED'}
    _set_step(context.window_manager, _REPLAY["at"])
    if summary.get("aborted"):
        operator.report({'WARNING'}, "Stopped at step %d: %s" % (_REPLAY["at"], summary["aborted"]))
        return {'FINISHED'}
    level = {'INFO'} if summary["result"] == "matched" else {'WARNING'}
    operator.report(level, "Replay %s: %d of %d snapshots matched, %d step(s) diverged, %d skipped"
                    % (summary["result"], summary["snapshots_matched"], summary["snapshots_checked"],
                       summary["diverged"], summary["skipped"]))
    return {'FINISHED'}


def _last_session_folder():
    """The session recorded last in this Blender, else the newest one in the recordings folder."""
    current = capture.session_dir()
    if current and os.path.isdir(current):
        return current
    try:
        sessions = find_sessions(capture.resolve_location().path)
    except (RecordingsDirError, OSError):
        return None
    return str(sessions[-1]) if sessions else None


def _can_replay():
    return capture.state() == "off" and not _REPLAY["busy"]


class TESSERA_RECORDER_OT_replay_last(bpy.types.Operator):
    bl_idname = "tessera_recorder.replay_last"
    bl_label = "Replay Last Session"
    bl_description = ("Rebuild the session you recorded last in a new scene, step by step, and check it "
                      "against every snapshot. Your own scenes are not changed")
    bl_options = set()

    @classmethod
    def poll(cls, context):
        return _can_replay()

    def execute(self, context):
        folder = _last_session_folder()
        if folder is None:
            self.report({'WARNING'}, "No recorded session yet: Start Recording, then Stop, then Replay")
            return {'CANCELLED'}
        return _replay_folder(self, context, folder)


class TESSERA_RECORDER_OT_replay_session(bpy.types.Operator):
    bl_idname = "tessera_recorder.replay_session"
    bl_label = "Replay Session..."
    bl_description = ("Choose a recorded session folder and rebuild it step by step in a new scene, re-running "
                      "its recorded operations, and compare it with every snapshot. Your own scenes are not changed")
    bl_options = set()

    directory: StringProperty(name="Session folder", subtype='DIR_PATH', default="", options={'SKIP_SAVE'})
    until_step: IntProperty(name="Until step", description="Stop after this event (-1: replay everything)",
                            default=-1, min=-1, options={'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        return _can_replay()

    def invoke(self, context, event):
        if not self.directory:
            last = capture.session_dir()
            if last:
                self.directory = last
            context.window_manager.fileselect_add(self)
            return {'RUNNING_MODAL'}
        return self.execute(context)

    def execute(self, context):
        return _replay_folder(self, context, self.directory, None if self.until_step < 0 else self.until_step)


class TESSERA_RECORDER_OT_replay_step(bpy.types.Operator):
    bl_idname = "tessera_recorder.replay_step"
    bl_label = "Go to Step"
    bl_description = "Replay the loaded session again, up to and including this step"
    bl_options = set()

    step: IntProperty(name="Step", default=-1, min=-1, options={'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        return _can_replay() and _REPLAY["dir"] is not None

    def execute(self, context):
        target = self.step if self.step >= 0 else _slider_value(context.window_manager)
        return _go_to_step(self, context, target)


class TESSERA_RECORDER_OT_replay_jump(bpy.types.Operator):
    bl_idname = "tessera_recorder.replay_jump"
    bl_label = "Replay Step"
    bl_description = "Move the replay to another step"
    bl_options = set()

    where: EnumProperty(name="Where", items=_JUMPS, default='NEXT', options={'SKIP_SAVE'})

    @classmethod
    def description(cls, context, properties):
        return next((text for key, _label, text in _JUMPS if key == properties.where), cls.bl_description)

    @classmethod
    def poll(cls, context):
        return _can_replay() and _REPLAY["dir"] is not None

    def execute(self, context):
        target = _neighbour_step(self.where)
        if target is None:
            self.report({'INFO'}, "Already at the %s step" % ("first" if self.where in ("FIRST", "PREV") else "last"))
            return {'CANCELLED'}
        return _go_to_step(self, context, target)


class TESSERA_RECORDER_OT_add_note(bpy.types.Operator):
    bl_idname = "tessera_recorder.add_note"
    bl_label = "Add Note"
    bl_description = "Drop a timestamped note marker into the active recording"
    bl_options = set()

    text: StringProperty(
        name="Note",
        description="Short note saved into the session timeline (redacted automatically)",
        default="",
        options={'SKIP_SAVE'},
    )

    @classmethod
    def poll(cls, context):
        return capture.state() == "recording"

    def invoke(self, context, event):
        wm = getattr(context, "window_manager", None)
        if wm is not None and hasattr(wm, "invoke_props_dialog"):
            return wm.invoke_props_dialog(self, width=320)
        return self.execute(context)

    def execute(self, context):
        msg = (self.text or "").strip()
        if not msg:
            self.report({'WARNING'}, "Enter a short note first")
            return {'CANCELLED'}
        capture.note(msg)
        self.report({'INFO'}, "Note added to session")
        return {'FINISHED'}


class TESSERA_RECORDER_OT_return_scene(bpy.types.Operator):
    bl_idname = "tessera_recorder.return_scene"
    bl_label = "Return to My Scene"
    bl_description = "Switch back from the Replay scene to your original working scene"
    bl_options = set()

    @classmethod
    def poll(cls, context):
        target = _find_scene(_REPLAY.get("prev_scene_id"), _REPLAY.get("prev_scene"))
        cur = getattr(context, "scene", None)
        return target is not None and _scene_id(cur) != _scene_id(target)

    def execute(self, context):
        target = _find_scene(_REPLAY.get("prev_scene_id"), _REPLAY.get("prev_scene"))
        if target is None:
            self.report({'WARNING'}, "Original scene is no longer open")
            return {'CANCELLED'}
        win = getattr(context, "window", None)
        if win is None or not hasattr(win, "scene"):
            self.report({'WARNING'}, "No active window to switch scenes")
            return {'CANCELLED'}
        # Cancel any queued scrub timer so returning is never undone by a pending debounce replay.
        _REPLAY["pending"] = None
        _REPLAY["recheck"] = False
        _REPLAY["prev_scene"] = getattr(target, "name", _REPLAY.get("prev_scene"))
        if _REPLAY.get("at") is not None and getattr(context, "window_manager", None) is not None:
            _set_step(context.window_manager, _REPLAY["at"])
        win.scene = target
        self.report({'INFO'}, "Returned to scene %s" % target.name)
        return {'FINISHED'}


def _trace_session_folder():
    """Return the loaded replay session, else the most recent session once recording has stopped."""
    if _REPLAY.get("dir"):
        return _REPLAY["dir"]
    if capture.state() == "off":
        return _last_session_folder()
    return None


class TESSERA_RECORDER_OT_copy_trace(bpy.types.Operator):
    bl_idname = "tessera_recorder.copy_trace"
    bl_label = "Copy Agent Trace"
    bl_description = ("Copy a compact Markdown trace of your last (or replayed) session "
                      "with mesh diffs and face-extrusion provenance to the clipboard")
    bl_options = set()

    @classmethod
    def poll(cls, context):
        return bool(_trace_session_folder())

    def execute(self, context):
        target = _trace_session_folder()
        if not target:
            self.report({'WARNING'}, "No recorded session yet")
            return {'CANCELLED'}
        try:
            trace = _explain.explain_session(target)
            md = _explain.format_trace_markdown(trace)
            context.window_manager.clipboard = md
        except Exception as exc:  # noqa: BLE001
            self.report({'ERROR'}, "Could not build trace (%s)" % type(exc).__name__)
            return {'CANCELLED'}
        self.report({'INFO'}, "Copied %d-step agent trace to clipboard" % trace.get("step_count", 0))
        return {'FINISHED'}


def _clock(seconds):
    minutes, seconds = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return "%d:%02d:%02d" % (hours, minutes, seconds) if hours else "%02d:%02d" % (minutes, seconds)


class TESSERA_RECORDER_PT_panel(bpy.types.Panel):
    bl_label = "Session Recorder"
    bl_idname = "TESSERA_RECORDER_PT_panel"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "Recorder"

    def draw(self, context):
        layout = self.layout
        status = capture.state()
        box = layout.box()
        row = box.row()
        if status == "recording":
            row.alert = True
            row.label(text="REC  %s" % _clock(capture.elapsed_seconds()), icon='REC')
        elif status == "paused":
            row.label(text="Paused  %s" % _clock(capture.elapsed_seconds()), icon='PAUSE')
        elif status == "stopping":
            row.alert = True
            row.label(text="Finishing: %d event(s) waiting to be written" % capture.pending_events(), icon='TIME')
        else:
            row.label(text="Not recording", icon='RADIOBUT_OFF')

        row = layout.row(align=True)
        row.scale_y = 1.3
        if status == "off":
            row.operator("tessera_recorder.start", text="Start Recording", icon='REC')
        elif status == "stopping":
            row.operator("tessera_recorder.stop", text="Stop and Discard Waiting Events",
                         icon='CANCEL').discard_unwritten = True
        else:
            if status == "recording":
                row.operator("tessera_recorder.pause", text="Pause", icon='PAUSE')
            else:
                row.operator("tessera_recorder.resume", text="Resume", icon='PLAY')
            row.operator("tessera_recorder.stop", text="Stop", icon='CANCEL')

        failure = capture.failure_message()
        if failure:
            alert = layout.box().column(align=True)
            alert.alert = True
            alert.label(text="Recording cannot write to its folder", icon='ERROR')
            alert.label(text=failure)
            alert.label(text="New changes are read again once the waiting events are written.")
            alert.operator("tessera_recorder.stop", text="Stop and Discard Waiting Events",
                           icon='CANCEL').discard_unwritten = True
        elif capture.last_error() and status != "off":
            layout.label(text="Last recorder problem: " + str(capture.last_error()), icon='ERROR')

        steps = capture.open_agent_steps()
        if steps:
            box = layout.box().column(align=True)
            box.alert = True
            label, step = steps[-1]
            box.label(text="Agent step open: %s (step %d)" % (label, step), icon='ERROR')
            box.label(text="Every change, yours included, is credited to this agent until it closes.")
            box.operator("tessera_recorder.agent_end_all", icon='X')

        _location_lines(layout)
        current = capture.session_dir()
        if current:
            name = current.replace("\\", "/").rsplit("/", 1)[-1]
            layout.label(text=("Session: " if status != "off" else "Last session: ") + name)
        row = layout.row(align=True)
        row.operator("tessera_recorder.open_folder", icon='FILE_FOLDER')
        if status == "off" and current:
            row.operator("tessera_recorder.open_last_session", text="Last Session", icon='FILE_FOLDER')
        if status == "off" and _trace_session_folder():
            trace_row = layout.row(align=True)
            trace_row.scale_y = 1.2
            trace_row.operator("tessera_recorder.copy_trace", text="Copy Agent Trace", icon='TEXT')
        prefs = capture._prefs()
        if prefs is not None:
            layout.prop(prefs, "embed_trace_on_objects", text="Embed trace in FBX / glTF")
        actor = capture.RECORDER.default_actor
        tag = actor["actor"] + ((" (" + actor["agent"] + ")") if actor.get("agent") else "")
        layout.label(text="Changes outside agent steps are recorded as: " + tag, icon='INFO')


class TESSERA_RECORDER_PT_replay(bpy.types.Panel):
    bl_label = "Replay"
    bl_idname = "TESSERA_RECORDER_PT_replay"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "Recorder"
    bl_parent_id = "TESSERA_RECORDER_PT_panel"

    def draw(self, context):
        layout = self.layout
        recording = capture.state() != "off"
        row = layout.row(align=True)
        row.enabled = not recording and not _REPLAY["busy"]
        row.scale_y = 1.4
        row.operator("tessera_recorder.replay_last", text="Replay Last Session", icon='PLAY')
        row.operator("tessera_recorder.replay_session", text="", icon='FILEBROWSER')
        if recording:
            layout.label(text="Stop recording to replay a session.", icon='INFO')
        if _REPLAY["error"]:
            box = layout.box().column(align=True)
            box.alert = True
            box.label(text="Replay problem:", icon='ERROR')
            for line in _wrap(str(_REPLAY["error"])[:240], width=42):
                box.label(text=line)
        summary = _REPLAY["summary"]
        if summary is None:
            col = layout.column(align=True)
            col.label(text="Rebuilds a recording step by step in a new scene")
            col.label(text="and checks it against every snapshot.")
            return

        header = layout.box().column(align=True)
        name = str(_REPLAY["dir"]).replace("\\", "/").rsplit("/", 1)[-1]
        header.label(text=name, icon='SCENE_DATA')
        prev_target = _find_scene(_REPLAY.get("prev_scene_id"), _REPLAY.get("prev_scene"))
        if prev_target is not None and _scene_id(getattr(context, "scene", None)) != _scene_id(prev_target):
            header.operator("tessera_recorder.return_scene", text="Return to %s" % prev_target.name, icon='SCENE_DATA')
        matched = summary["result"] == "matched"
        header.label(text="%s: %d of %d snapshots matched" % (summary["result"].capitalize(),
                                                             summary["snapshots_matched"],
                                                             summary["snapshots_checked"]),
                     icon='CHECKMARK' if matched else 'ERROR')
        first = summary.get("first_divergence")
        if first:
            alert = header.column(align=True)
            alert.alert = True
            alert.label(text="First divergence: step %s (%s)" % (first["seq"], first["type"]))
            alert.operator("tessera_recorder.replay_step", text="Show Step %s" % first["seq"],
                           icon='VIEWZOOM').step = first["seq"]

        first_seq, last_seq = _REPLAY["first_seq"] or 0, _REPLAY["last_seq"] or 0
        shown = _clamp_step(_slider_value(context.window_manager))
        at = _REPLAY["at"] if _REPLAY["at"] is not None else last_seq
        transport = layout.row(align=True)
        transport.enabled = not recording and not _REPLAY["busy"]
        transport.scale_y = 1.25
        for where, icon, active in (("FIRST", 'REW', at > first_seq), ("PREV", 'FRAME_PREV', at > first_seq)):
            cell = transport.row(align=True)
            cell.enabled = active
            cell.operator("tessera_recorder.replay_jump", text="", icon=icon).where = where
        if _REPLAY["bounds_ok"]:
            transport.prop(context.window_manager, "tessera_replay_step", text="Step", slider=True)
        else:
            transport.prop(context.window_manager, "tessera_replay_step_num", text="Step", slider=False)
        for where, icon, active in (("NEXT", 'FRAME_NEXT', at < last_seq), ("LAST", 'FF', at < last_seq)):
            cell = transport.row(align=True)
            cell.enabled = active
            cell.operator("tessera_recorder.replay_jump", text="", icon=icon).where = where

        text, who, agent = _REPLAY["labels"].get(shown, ("Step %d" % shown, "unknown", None))
        card = layout.box().column(align=True)
        if summary.get("aborted"):
            card.label(text="Stopped at step %d / %d" % (at, last_seq), icon='ERROR')
            for line in _wrap(text, width=42):
                card.label(text=line)
        elif len(text) <= 28:
            card.label(text="Step %d / %d  —  %s" % (shown, last_seq, text), icon=_WHO[who][1])
        else:
            card.label(text="Step %d / %d" % (shown, last_seq), icon=_WHO[who][1])
            for line in _wrap(text, width=42):
                card.label(text=line)
        byline = ("By agent " + agent) if who == "agent" and agent else _WHO[who][0]
        ptxt = _REPLAY["params"].get(shown)
        if ptxt:
            card.label(text="Params: " + ptxt, icon='INFO')
        row = _REPLAY["rows"].get(shown) if shown <= at else None
        if _REPLAY["pending"] is not None or shown != at:
            card.label(text=byline + "  ·  replaying…")
        elif row is None:
            card.label(text=byline)
        elif row["status"] == "ok":
            act = _ACTION_LABELS.get(row.get("action"), "replayed as recorded")
            card.label(text=byline + "  ·  " + act)
        else:
            card.label(text=byline + "  ·  " + ("differs" if row["status"] == "diverged" else "skipped"))
            reason_col = card.column(align=True)
            reason_col.alert = row["status"] == "diverged"
            reason_txt = str(row.get("reason") or row.get("skip_class") or "")[:180]
            for line in _wrap(reason_txt, width=42):
                reason_col.label(text=line)


class TESSERA_RECORDER_PT_replay_details(bpy.types.Panel):
    bl_label = "Details"
    bl_idname = "TESSERA_RECORDER_PT_replay_details"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "Recorder"
    bl_parent_id = "TESSERA_RECORDER_PT_replay"
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        return _REPLAY["summary"] is not None

    def draw(self, context):
        summary = _REPLAY["summary"]
        col = self.layout.column(align=True)
        col.label(text="Scene: %s" % _REPLAY["scene"])
        col.label(text="Steps %d: ok %d, diverged %d, skipped %d" % (summary["steps"], summary["ok"],
                                                                    summary["diverged"], summary["skipped"]))
        col.label(text="Operations re-run: %d" % summary.get("operators_executed", 0))
        first = summary.get("first_divergence")
        if first and first.get("reason"):
            for line in _wrap(str(first["reason"])[:200], width=42):
                col.label(text=line)
        if _REPLAY["dir"]:
            col.operator("tessera_recorder.copy_trace", text="Copy Agent Trace", icon='TEXT')
        if _REPLAY["report"]:
            rep_lines = _wrap("Report: " + str(_REPLAY["report"]), width=42)
            for idx, line in enumerate(rep_lines):
                if idx == 0:
                    col.label(text=line, icon='TEXT')
                else:
                    col.label(text=line)


def _draw_status_indicator(self, context):
    status = capture.state()
    if status == "off":
        return
    row = self.layout.row(align=True)
    if capture.failure_message():
        row.alert = True
        row.label(text="Recording: cannot write (%d waiting)" % capture.pending_events(), icon='ERROR')
    elif status == "recording":
        row.alert = True
        row.label(text="Recording session", icon='REC')
    elif status == "stopping":
        row.alert = True
        row.label(text="Finishing recording", icon='TIME')
    else:
        row.label(text="Recording paused", icon='PAUSE')
    if capture.open_agent_steps():
        row.label(text="Agent step open", icon='ERROR')


classes = (
    TESSERA_RECORDER_preferences,
    TESSERA_RECORDER_OT_start,
    TESSERA_RECORDER_OT_stop,
    TESSERA_RECORDER_OT_pause,
    TESSERA_RECORDER_OT_resume,
    TESSERA_RECORDER_OT_snapshot,
    TESSERA_RECORDER_OT_add_note,
    TESSERA_RECORDER_OT_flush,
    TESSERA_RECORDER_OT_agent_begin,
    TESSERA_RECORDER_OT_agent_end,
    TESSERA_RECORDER_OT_agent_end_all,
    TESSERA_RECORDER_OT_open_folder,
    TESSERA_RECORDER_OT_open_last_session,
    TESSERA_RECORDER_OT_replay_last,
    TESSERA_RECORDER_OT_replay_session,
    TESSERA_RECORDER_OT_replay_step,
    TESSERA_RECORDER_OT_replay_jump,
    TESSERA_RECORDER_OT_return_scene,
    TESSERA_RECORDER_OT_copy_trace,
    TESSERA_RECORDER_PT_panel,
    TESSERA_RECORDER_PT_replay,
    TESSERA_RECORDER_PT_replay_details,
)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    # Window-manager properties live for this Blender session only and are never saved in a .blend.
    _reset_replay_state()
    bpy.types.WindowManager.tessera_replay_step = _step_property()
    bpy.types.WindowManager.tessera_replay_step_num = _step_num_property()
    bpy.types.STATUSBAR_HT_header.append(_draw_status_indicator)
    handlers = getattr(getattr(bpy, "app", None), "handlers", None)
    load_pre = getattr(handlers, "load_pre", None)
    if isinstance(load_pre, list) and _on_load_pre not in load_pre:
        load_pre.append(_on_load_pre)
    if not bpy.app.timers.is_registered(_scrub_timer):
        bpy.app.timers.register(_scrub_timer, first_interval=SCRUB_TICK, persistent=True)


def unregister():
    handlers = getattr(getattr(bpy, "app", None), "handlers", None)
    load_pre = getattr(handlers, "load_pre", None)
    if isinstance(load_pre, list) and _on_load_pre in load_pre:
        load_pre.remove(_on_load_pre)
    bpy.types.STATUSBAR_HT_header.remove(_draw_status_indicator)
    if bpy.app.timers.is_registered(_scrub_timer):
        bpy.app.timers.unregister(_scrub_timer)
    _reset_replay_state()
    del bpy.types.WindowManager.tessera_replay_step
    if hasattr(bpy.types.WindowManager, "tessera_replay_step_num"):
        del bpy.types.WindowManager.tessera_replay_step_num
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
