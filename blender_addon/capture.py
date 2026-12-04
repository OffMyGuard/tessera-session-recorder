"""Blender side of the recorder: reads scene state, wires handlers and the timer.

Everything that decides what to write lives in the bundled ``tessera_recorder``
package; this module only turns Blender data into plain dictionaries. The
readers themselves (mesh digest, modifier stack, Edit Mode selection, snapshot
contents) are in ``tessera_recorder.blender_scene`` so the replay uses the same
code.

Public API (also re-exported from the add-on package)::

    start(directory=None)    stop()    pause()    resume()
    poll()                   snapshot(include_geometry=None)
    note(text)               agent_step(label, code=None, note=None)  # context manager
    begin_agent(label, ...)  end_agent(ok=True)   end_all_agents()
    state()  is_recording()  session_dir()  event_count()  resolve_location()
    active_location()  failure_message()  open_agent_steps()

Always pair begin_agent() with end_agent() in try/finally, or use agent_step():
a step left open tags every later change, including a person's, as the agent's.
"""
import os
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import bpy

from .tessera_recorder import blender_scene as _read
from .tessera_recorder import config as _config
from .tessera_recorder import explain as _explain
from .tessera_recorder.recorder import (  # noqa: F401
    Recorder,
    RecorderOptions,
    RecordingBackpressureError,
    RecordingWriteError,
)

ADDON_ID = __package__

_STATE = {"scene_dirty": True, "full": True, "last_scan": 0.0, "last_redraw": 0.0, "started": None,
          "root": None, "source": None, "last_timer_error": None}
MAX_SELECTED_NAMES = 256
_DIRTY_OBJECTS = set()
_DIRTY_MESHES = set()
_DIGESTS = {}


# ---------------------------------------------------------------- preferences

class WrongThreadError(RuntimeError):
    """A recorder call that reads Blender data came from a thread other than Blender's main thread."""


def on_main_thread():
    return threading.current_thread() is threading.main_thread()


def require_main_thread(what):
    """Refuse a call from another thread before it touches any Blender data.

    Blender's data may only be read on its main thread. Scripts and agents that
    work from another thread (a tool server, for example) must hand the call to
    the main thread, for example through a bpy.app.timers callback.
    """
    if not on_main_thread():
        raise WrongThreadError("%s must be called from Blender's main thread (for example from a "
                               "bpy.app.timers callback), not from thread %r"
                               % (what, threading.current_thread().name))


def _prefs():
    try:
        addon = bpy.context.preferences.addons.get(ADDON_ID)
    except AttributeError:
        return None
    return addon.preferences if addon is not None else None


def _pref(name, default):
    prefs = _prefs()
    if prefs is None:
        return default
    return getattr(prefs, name, default)


def _config_dirs():
    try:
        folder = bpy.utils.user_resource('CONFIG')
    except Exception:
        return []
    return [folder] if folder else []


def resolve_location():
    """Which folder recordings go to and which setting chose it (nothing is created)."""
    preference = str(_pref("recordings_dir", "") or "")
    if preference.startswith("//"):
        preference = bpy.path.abspath(preference)
    return _config.resolve_recordings_dir(preference or None, os.environ, _config_dirs())


# -------------------------------------------------------------- scene reading

def _scene():
    scene = getattr(bpy.context, "scene", None)
    if scene is None and len(bpy.data.scenes):
        scene = bpy.data.scenes[0]
    return scene


def _view_layer(scene):
    layer = getattr(bpy.context, "view_layer", None)
    if layer is None and scene is not None and len(scene.view_layers):
        layer = scene.view_layers[0]
    return layer


def _key(obj):
    uid = getattr(obj, "session_uid", None)
    return ("uid", uid) if uid else ("name", obj.name)


_vec = _read.vec
_rotation = _read.rotation
_materials = _read.materials
_int_array = _read.int_array
_mesh_key = _read._mesh_key


def _mesh_digest(mesh, vertex_count, cap):
    """Short fingerprint of vertex positions and the whole topology; None above the vertex cap.

    See blender_scene.digest_arrays and FORMAT.md for the exact bytes.
    """
    return _read.mesh_digest(mesh, vertex_count, cap)


def _mesh_info(obj, cap, full, scan, dirty_meshes):
    """Mesh counts and digest. A mesh shared by many objects is read once per scan."""
    mesh = obj.data
    mesh_key = _mesh_key(mesh)
    known = scan.get(mesh_key)
    if known is not None:
        return dict(known)
    counts = (len(mesh.vertices), len(mesh.edges), len(mesh.polygons))
    cached = _DIGESTS.get(mesh_key)
    if (not full and cached is not None and cached[0] == counts
            and mesh_key not in dirty_meshes and mesh.name not in _DIRTY_MESHES):
        digest = cached[1]
    else:
        digest = _mesh_digest(mesh, counts[0], cap)
        _DIGESTS[mesh_key] = (counts, digest)
    info = {"vertices": counts[0], "edges": counts[1], "faces": counts[2], "digest": digest}
    scan[mesh_key] = info
    return dict(info)


def _scene_state():
    scene = _scene()
    if scene is None:
        return {"mode": "OBJECT", "active": None, "selected": [], "objects": {}}
    layer = _view_layer(scene)
    full = _STATE["full"]
    _STATE["full"] = False
    cap = int(_pref("geometry_cap", 20000))
    objects, selected = {}, []
    selected_count = 0
    scan = {}
    dirty_meshes = set()
    if _DIRTY_OBJECTS:
        for obj in scene.objects:
            if obj.data is not None and _key(obj) in _DIRTY_OBJECTS:
                dirty_meshes.add(_mesh_key(obj.data))
    active = layer.objects.active if layer is not None else None
    for obj in scene.objects:
        key = _key(obj)
        editing = obj.mode == "EDIT"
        rotation_mode, rotation = _rotation(obj)
        entry = {
            "name": obj.name,
            "type": obj.type,
            "data": obj.data.name if obj.data is not None else None,
            "parent": obj.parent.name if obj.parent is not None else None,
            "editing": editing,
            "location": _vec(obj.location),
            "rotation_mode": rotation_mode,
            "rotation": rotation,
            "scale": _vec(obj.scale),
            "materials": _materials(obj),
            "modifiers": _read.read_modifiers(obj),
            "mesh": None,
        }
        if obj.type == "MESH" and obj.data is not None:
            if editing:
                update = getattr(obj, "update_from_editmode", None)
                if update is not None:
                    try:
                        update()
                    except (RuntimeError, ReferenceError):
                        pass
                dirty_meshes.add(_mesh_key(obj.data))
            entry["mesh"] = _mesh_info(obj, cap, full, scan, dirty_meshes)
        objects[key] = entry
        if layer is not None:
            try:
                if obj.select_get(view_layer=layer):
                    selected_count += 1
                    if len(selected) < MAX_SELECTED_NAMES:
                        selected.append(obj.name)
            except (RuntimeError, TypeError, ReferenceError):
                pass
    _DIRTY_OBJECTS.clear()
    _DIRTY_MESHES.clear()
    if len(_DIGESTS) > 2 * len(scan) + 64:
        for stale in [k for k in _DIGESTS if k not in scan]:
            del _DIGESTS[stale]
    edit = None
    if active is not None and getattr(active, "mode", None) == "EDIT":
        try:
            edit = _read.read_edit_selection(active, getattr(scene, "tool_settings", None), cap)
        except (AttributeError, RuntimeError, ReferenceError, TypeError):
            edit = None
    return {
        "mode": active.mode if active is not None else "OBJECT",
        "active": active.name if active is not None else None,
        "selected": selected,
        "selected_count": selected_count,
        "objects": objects,
        "edit": edit,
    }


def _py_idname(idname):
    if "_OT_" in idname:
        module, _, name = idname.partition("_OT_")
        return module.lower() + "." + name
    return idname


def _plain(value, prop):
    if isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (set, frozenset)):
        return sorted(str(v) for v in value)
    if getattr(prop, "is_array", False) or hasattr(value, "__len__"):
        try:
            return [v for v in value]
        except TypeError:
            return None
    return None


def _properties(props):
    out = {}
    for prop in props.bl_rna.properties:
        key = prop.identifier
        if key == "rna_type" or prop.type == "COLLECTION":
            continue
        try:
            value = getattr(props, key)
        except (AttributeError, ReferenceError, RuntimeError):
            continue
        if prop.type == "POINTER":
            if value is not None and hasattr(value, "bl_rna"):
                out[key] = _properties(value)  # sub-operator of a macro, one level
            continue
        out[key] = _plain(value, prop)
    return out


def _operator_params(op):
    props = getattr(op, "properties", None)
    if props is None:
        return {}
    try:
        return _properties(props)
    except (AttributeError, ReferenceError, RuntimeError, RecursionError):
        return {}


def _operator_entries():
    """Blender's operator history (the operations run from its interface)."""
    entries = []
    for op in bpy.context.window_manager.operators:
        try:
            idname = op.bl_idname
            key = op.as_pointer()
        except (AttributeError, ReferenceError):
            continue
        entries.append({"key": key, "id": _py_idname(idname), "name": getattr(op, "name", "") or "",
                        "params": _operator_params(op)})
    return entries


def _snapshot_payload(include_geometry, cap):
    scene = _scene()
    return _read.snapshot_payload(scene, _view_layer(scene) if scene is not None else None, cap,
                                  include_geometry)


def _find_object(scene, name):
    objects = scene.objects
    getter = getattr(objects, "get", None)
    if getter is not None:
        return getter(name)
    return next((obj for obj in objects if obj.name == name), None)


def _geometry(name, digest):
    """Exact mesh arrays of an object for replay, if its mesh still has this digest."""
    scene = _scene()
    if scene is None or not name:
        return None
    obj = _find_object(scene, name)
    if obj is None or obj.type != "MESH" or obj.data is None:
        return None
    if obj.mode == "EDIT":
        update = getattr(obj, "update_from_editmode", None)
        if update is not None:
            try:
                update()
            except (RuntimeError, ReferenceError):
                return None
    payload = _read.geometry_payload(obj.data, int(_pref("geometry_cap", 20000)))
    if payload is None or payload[0] != digest:
        return None
    return payload[1]


RECORDER = Recorder(scene_state=_scene_state, operators=_operator_entries, snapshot=_snapshot_payload,
                    background=bool(bpy.app.background), geometry=_geometry)


# ------------------------------------------------------------------ public API

def state():
    """"off", "recording", "paused" or "stopping" (Stop is waiting for the last events to be written)."""
    return RECORDER.state


def is_recording():
    return RECORDER.state == "recording"


def session_dir():
    """Folder of the current (or most recent) session, or None."""
    return str(RECORDER.session_dir) if RECORDER.session_dir is not None else None


def active_location():
    """(recordings folder, source) of the session being recorded, or None when off."""
    if RECORDER.state == "off" or _STATE["root"] is None:
        return None
    return _STATE["root"], _STATE["source"]


def failure_message():
    """A line for the user when recording cannot write, or None."""
    return RECORDER.failure_message()


def pending_events():
    return RECORDER.pending_events


def open_agent_steps():
    """[(label, step), ...] of agent steps that are still open."""
    return RECORDER.open_steps


def last_error():
    return RECORDER.last_error


def event_count():
    return RECORDER.event_count


def elapsed_seconds():
    started = _STATE["started"]
    return 0.0 if started is None or RECORDER.state == "off" else time.monotonic() - started


def _mark_all_dirty():
    _STATE["scene_dirty"] = True
    _STATE["full"] = True


def _platform():
    return _config.platform_family(sys.platform)


def start(directory=None):
    """Start recording. Uses the configured recordings folder unless a directory is given.

    Raises RecordingsDirError (with a message for the user) if the folder cannot be used.
    """
    require_main_thread("start()")
    if RECORDER.state != "off":
        return session_dir()
    if directory:
        directory = str(directory)
        if directory.startswith("//"):
            directory = bpy.path.abspath(directory)
        root, source = _config.normalize_directory(directory), _config.SOURCE_API
        if root is None:
            raise _config.RecordingsDirError("The folder passed to start() is empty.")
    else:
        location = resolve_location()
        root, source = location.path, location.source
    root = _config.ensure_writable(root)
    options = RecorderOptions(
        geometry_cap=max(0, int(_pref("geometry_cap", 20000))),
        snapshot_geometry=bool(_pref("snapshot_geometry", False)),
        store_agent_code=bool(_pref("store_agent_code", False)),
        replay_geometry=bool(_pref("replay_geometry", True)),
    )
    scene = _scene()
    blend = bpy.data.filepath or ""
    _mark_all_dirty()
    RECORDER.start(
        root,
        scene_name=scene.name if scene is not None else "Scene",
        blend_name=os.path.basename(blend) or None,
        blend_file=blend or None,
        owner=str(_pref("owner", "") or ""),
        host={"app": "blender", "app_version": bpy.app.version_string, "platform": _platform(),
              "background": bool(bpy.app.background)},
        location_source=source,
        options=options,
    )
    _STATE["started"] = time.monotonic()
    _STATE["root"], _STATE["source"] = Path(root), source
    _tag_redraw()
    return session_dir()


def embed_session_trace(session_path, objects=None):
    """Attach a bounded JSON trace custom property to edited mesh objects for FBX/glTF/USD export."""
    require_main_thread("embed_session_trace()")
    scene = _scene()
    if scene is None or not session_path:
        return []
    trace, _ = _explain.build_embedded_trace_payload(session_path)
    targets = []
    if objects is not None:
        targets = [obj for obj in objects if obj is not None and getattr(obj, "type", None) == "MESH"]
    else:
        seen_names = []
        for step in trace.get("steps") or ():
            oname = step.get("object") if isinstance(step, dict) else None
            if isinstance(oname, str) and oname and oname not in seen_names:
                seen_names.append(oname)
        for oname in seen_names:
            obj = _find_object(scene, oname)
            if obj is not None and getattr(obj, "type", None) == "MESH":
                targets.append(obj)
        if not targets:
            layer = _view_layer(scene)
            active = layer.objects.active if layer is not None else None
            if active is not None and getattr(active, "type", None) == "MESH":
                targets.append(active)
    updated = []
    session_id = str(trace.get("session_id") or "")
    for obj in targets:
        _, payload_json = _explain.build_embedded_trace_payload(session_path, object_name=obj.name)
        obj["tessera_session_id"] = session_id
        obj["tessera_trace"] = payload_json
        updated.append(obj.name)
    return updated


def stop(reason="user", discard_unwritten=False):
    """Stop recording and return the session folder.

    Raises RecordingWriteError (recording keeps going, nothing is lost) when the
    session cannot be finished because its folder cannot be written; pass
    discard_unwritten=True to finish anyway and lose the events that are waiting.
    """
    require_main_thread("stop()")
    _mark_all_dirty()
    try:
        path = RECORDER.stop(reason=reason, discard_unwritten=discard_unwritten)
    finally:
        _tag_redraw()
    _STATE["started"] = None
    _STATE["root"] = _STATE["source"] = None
    if path is not None and reason != "blender_exit" and bool(_pref("embed_trace_on_objects", False)):
        try:
            embed_session_trace(path)
        except Exception as exc:  # noqa: BLE001
            RECORDER.record_error("embed_trace", exc)
    return str(path) if path is not None else None


def _stop_for_good(reason):
    """Stop when the session must end now (file change, add-on disabled): never raises."""
    try:
        return stop(reason=reason)
    except Exception:  # noqa: BLE001 - fall through to a forced stop below
        pass
    try:
        return stop(reason=reason, discard_unwritten=True)
    except Exception as exc:  # noqa: BLE001
        RECORDER.record_error("stop", exc)
        return None


def pause():
    require_main_thread("pause()")
    _mark_all_dirty()
    done = RECORDER.pause()
    _tag_redraw()
    return done


def resume():
    require_main_thread("resume()")
    _mark_all_dirty()
    done = RECORDER.resume()
    _tag_redraw()
    return done


def poll():
    """Write every pending change now (scripts and agents call this after editing)."""
    require_main_thread("poll()")
    _mark_all_dirty()
    return RECORDER.poll()


def snapshot(include_geometry=None):
    require_main_thread("snapshot()")
    return RECORDER.snapshot(include_geometry)


def note(text):
    require_main_thread("note()")
    return RECORDER.note(text)


def begin_agent(label="agent", code=None, note=None):
    require_main_thread("begin_agent()")
    _mark_all_dirty()
    return RECORDER.begin_agent(label, code=code, note=note)


def end_agent(ok=True, error=None):
    require_main_thread("end_agent()")
    _mark_all_dirty()
    return RECORDER.end_agent(ok=ok, error=error)


def end_all_agents(ok=None):
    """Close every open agent step (for a step an agent forgot to close). Returns how many."""
    require_main_thread("end_all_agents()")
    _mark_all_dirty()
    return RECORDER.end_all_agents(ok=ok, closed_by="user")


@contextmanager
def agent_step(label="agent", code=None, note=None):
    """Tag every change made inside the block as this agent's work."""
    step = begin_agent(label, code=code, note=note)
    try:
        yield step
    except BaseException as exc:
        end_agent(ok=False, error=exc)
        raise
    else:
        end_agent(ok=True)


# ------------------------------------------------------------ handlers, timer

def _tag_redraw():
    try:
        windows = bpy.context.window_manager.windows
    except AttributeError:
        return
    for window in windows:
        screen = getattr(window, "screen", None)
        if screen is None:
            continue
        for area in screen.areas:
            if area.type in {"VIEW_3D", "STATUSBAR"}:
                area.tag_redraw()


@bpy.app.handlers.persistent
def _on_depsgraph_update(*args):
    if RECORDER.state != "recording":
        return
    if not on_main_thread():
        _STATE["full"] = True   # read nothing here; the next main-thread check rescans the scene
        return
    _STATE["scene_dirty"] = True
    depsgraph = args[1] if len(args) > 1 else None
    try:
        for update in depsgraph.updates:
            if not update.is_updated_geometry:
                continue
            datablock = getattr(update.id, "original", update.id)
            if isinstance(datablock, bpy.types.Object):
                _DIRTY_OBJECTS.add(_key(datablock))
            elif isinstance(datablock, bpy.types.Mesh):
                _DIRTY_MESHES.add(datablock.name)
    except Exception:
        _STATE["full"] = True


@bpy.app.handlers.persistent
def _on_undo(*args):
    if RECORDER.state == "recording" and on_main_thread():
        RECORDER.record_history("undo")
        _mark_all_dirty()


@bpy.app.handlers.persistent
def _on_redo(*args):
    if RECORDER.state == "recording" and on_main_thread():
        RECORDER.record_history("redo")
        _mark_all_dirty()


@bpy.app.handlers.persistent
def _on_load_pre(*args):
    if RECORDER.state != "off" and on_main_thread():
        _stop_for_good("file_changed")


@bpy.app.handlers.persistent
def _on_save_post(*args):
    if RECORDER.state == "recording" and on_main_thread():
        RECORDER.record_file_saved(os.path.basename(bpy.data.filepath or ""))


_HANDLERS = (
    ("depsgraph_update_post", _on_depsgraph_update),
    ("undo_post", _on_undo),
    ("redo_post", _on_redo),
    ("load_pre", _on_load_pre),
    ("save_post", _on_save_post),
)


def _interval():
    try:
        return min(5.0, max(0.1, float(_pref("poll_interval", 0.5))))
    except (TypeError, ValueError):
        return 0.5


def _timer():
    if not on_main_thread():  # Blender runs its timers on the main thread; anything else reads nothing
        return 0.5
    try:
        if RECORDER.state != "off":
            now = time.monotonic()
            scan = False
            if RECORDER.state == "recording":
                scan = (_STATE["scene_dirty"] or RECORDER.scene_tracker.has_pending
                        or now - _STATE["last_scan"] >= 5.0)
                if scan:
                    _STATE["scene_dirty"] = False
                    _STATE["last_scan"] = now
            # Paused or finishing: nothing is observed, but waiting writes are retried.
            RECORDER.tick(settle=True, scene=scan)
            if RECORDER.state == "off" and _STATE["started"] is not None:
                _STATE["started"] = None
                _STATE["root"] = _STATE["source"] = None
                print("Tessera Session Recorder: writing works again; the session was finished.", file=sys.stderr)
                _tag_redraw()
            if now - _STATE["last_redraw"] >= 1.0 or RECORDER.is_failing:
                _STATE["last_redraw"] = now
                _tag_redraw()
    except Exception as exc:  # noqa: BLE001 - counted, shown in the panel and logged, never hidden
        RECORDER.record_error("timer", exc)
        if _STATE["last_timer_error"] != type(exc).__name__:
            _STATE["last_timer_error"] = type(exc).__name__
            print("Tessera Session Recorder: the recording check failed (%s)." % type(exc).__name__,
                  file=sys.stderr)
        _tag_redraw()
    return _interval()


def _on_exit():
    # Blender is closing: finish the files without touching Blender data.
    if RECORDER.state != "off":
        try:
            RECORDER.stop(reason="blender_exit", flush=False)
        except Exception:  # noqa: BLE001 - last chance: finish and report what was lost
            try:
                RECORDER.stop(reason="blender_exit", flush=False, discard_unwritten=True)
            except Exception as exc:  # noqa: BLE001
                print("Tessera Session Recorder: the session could not be finished at exit (%s)."
                      % type(exc).__name__, file=sys.stderr)


def register():
    for name, func in _HANDLERS:
        handlers = getattr(bpy.app.handlers, name)
        if func not in handlers:
            handlers.append(func)
    if not bpy.app.timers.is_registered(_timer):
        bpy.app.timers.register(_timer, first_interval=1.0, persistent=True)
    import atexit
    atexit.register(_on_exit)


def unregister():
    if RECORDER.state != "off":
        _stop_for_good("addon_disabled")
    if bpy.app.timers.is_registered(_timer):
        bpy.app.timers.unregister(_timer)
    for name, func in _HANDLERS:
        handlers = getattr(bpy.app.handlers, name)
        while func in handlers:
            handlers.remove(func)
    import atexit
    atexit.unregister(_on_exit)
