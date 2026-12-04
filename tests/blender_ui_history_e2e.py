"""Interface-capture check inside real Blender, in background mode.

Background Blender has no windows, so nobody can click a menu. What the add-on
actually reads from the interface is Blender's operation history
(``window_manager.operators``), and Blender adds an operation to that history
when it is run with undo enabled, which is what a menu, shortcut or button
does. A script can do the same by passing the undo flag:
``bpy.ops.mesh.primitive_uv_sphere_add('EXEC_DEFAULT', True, ...)``. This
script uses that to put real entries into the real history, then runs the
add-on's real timer function and checks what was written.

It also checks the "Adjust Last Operation" path (the panel edits the last
history entry's properties in place; here the same properties are written
directly), that plain script calls without the undo flag stay out of the
history, the Open Recordings Folder target (Blender's own path_open is
replaced by a stand-in so no file browser opens) and the sidebar panel and
status-bar drawing against a stand-in layout.

What it cannot check: real mouse clicks, the real redo panel UI, real panel
pixels. Those need an interactive Blender session.

Do not run this directly: use the launcher in tests/run_blender_e2e.py
(``--script tests/blender_ui_history_e2e.py``), which gives Blender a
throwaway user profile. This script refuses to run unless Blender's user
folders all point inside the sandbox folder.

Arguments after "--":  --zip PATH  --sandbox DIR  [--result FILE]
"""
import argparse
import json
import os
import sys
import traceback
import types

import bpy

ADDON = "tessera_session_recorder"
RESULTS = []
INFO = {}


def check(name, condition, detail=""):
    ok = bool(condition)
    RESULTS.append({"check": name, "ok": ok, "detail": "" if ok else str(detail)[:400]})
    print("%s  %s%s" % ("PASS" if ok else "FAIL", name, "" if ok else "  -- " + str(detail)[:400]))
    return ok


def parse_args():
    argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
    parser = argparse.ArgumentParser()
    parser.add_argument("--zip", required=True)
    parser.add_argument("--sandbox", required=True)
    parser.add_argument("--result", default=None)
    return parser.parse_args(argv)


def inside(path, root):
    path, root = os.path.realpath(path), os.path.realpath(root)
    return os.path.commonpath([path, root]) == root and path != root


def guard_sandbox(sandbox):
    kinds = ["CONFIG", "SCRIPTS", "DATAFILES"]
    if bpy.app.version >= (4, 2, 0):
        kinds.append("EXTENSIONS")
    for kind in kinds:
        env = os.environ.get("BLENDER_USER_" + kind, "")
        resolved = bpy.utils.user_resource(kind)
        if not env or not inside(env, sandbox) or not inside(resolved, sandbox):
            print("REFUSED: Blender's %s folder (%s) is not inside the sandbox %s" % (kind, resolved, sandbox))
            sys.exit(2)


def install(zip_path):
    if bpy.app.version >= (4, 2, 0):
        bpy.ops.extensions.package_install_files(filepath=zip_path, repo="user_default",
                                                 enable_on_install=True)
        return "bl_ext.user_default." + ADDON
    import addon_utils
    bpy.ops.preferences.addon_install(filepath=zip_path, overwrite=True)
    addon_utils.enable(ADDON, default_set=True)
    return ADDON


def events_of(folder):
    out = []
    for name in sorted(os.listdir(folder)):
        if name.startswith("events-") and name.endswith(".jsonl"):
            with open(os.path.join(folder, name), encoding="utf-8") as stream:
                out.extend(json.loads(line) for line in stream if line.strip())
    return out


def history_ids():
    return [op.bl_idname for op in bpy.context.window_manager.operators]


class Layout:
    """Stand-in for bpy.types.UILayout that remembers labels and buttons."""

    def __init__(self, root=None):
        self.root = root or self
        if root is None:
            self.texts, self.buttons = [], []
        self.alert = False
        self.enabled = True
        self.scale_y = 1.0

    def _child(self, *args, **kwargs):
        return Layout(self.root)

    box = row = column = split = _child

    def label(self, text="", icon="NONE", **kwargs):
        self.root.texts.append(text)

    def operator(self, idname, text="", icon="NONE", **kwargs):
        self.root.buttons.append(idname)
        return types.SimpleNamespace()

    def prop(self, *args, **kwargs):
        pass

    def separator(self, *args, **kwargs):
        pass


def draw_panel(ui):
    layout = Layout()
    ui.TESSERA_RECORDER_PT_panel.draw(types.SimpleNamespace(layout=layout), bpy.context)
    bar = Layout()
    ui._draw_status_indicator(types.SimpleNamespace(layout=bar), bpy.context)
    return layout, bar


def run(args):
    sandbox = os.path.realpath(args.sandbox)
    guard_sandbox(sandbox)
    print("Blender %s, background=%s" % (bpy.app.version_string, bpy.app.background))
    INFO["blender"] = bpy.app.version_string
    os.environ.pop("TESSERA_RECORDINGS_DIR", None)
    os.environ.pop("TESSERA_RECORDER_ACTOR", None)

    module_name = install(os.path.realpath(args.zip))
    check("add-on installed and enabled", module_name in bpy.context.preferences.addons, module_name)
    rec = sys.modules[module_name]
    capture = sys.modules[module_name + ".capture"]
    ui = sys.modules[module_name + ".ui"]
    check("the add-on's timer is registered with Blender", bpy.app.timers.is_registered(capture._timer))
    prefs = bpy.context.preferences.addons[module_name].preferences
    target = os.path.join(sandbox, "ui_recordings")
    prefs.recordings_dir = target

    # ---- Open Recordings Folder, panel and status bar while off
    opened = []
    real_bpy = ui.bpy
    ui.bpy = types.SimpleNamespace(ops=types.SimpleNamespace(wm=types.SimpleNamespace(
        path_open=lambda filepath: opened.append(filepath) or {"FINISHED"})))
    try:
        result = bpy.ops.tessera_recorder.open_folder()
    finally:
        ui.bpy = real_bpy
    check("Open Recordings Folder (off) opens the configured folder and creates it",
          result == {"FINISHED"} and len(opened) == 1 and os.path.realpath(opened[0]) == target
          and os.path.isdir(target), (result, opened))
    layout, bar = draw_panel(ui)
    check("panel (off) shows Not recording, Start, the folder and its source",
          "Not recording" in layout.texts and "tessera_recorder.start" in layout.buttons
          and any(target in t or os.path.basename(target) in t for t in layout.texts), layout.texts)
    check("status bar (off) shows nothing", bar.texts == [], bar.texts)

    # ---- history baseline: Blender's own history works in background mode
    wm = bpy.context.window_manager
    before = history_ids()
    bpy.ops.mesh.primitive_cube_add(size=1.0)
    plain = history_ids()
    check("a plain script call (no undo flag) is NOT added to Blender's operation history",
          plain == before, (before, plain))

    rec.start()
    folder = rec.session_dir()
    check("recording started in the configured folder", rec.state() == "recording"
          and folder and inside(folder, target), folder)
    meta_actor = capture.RECORDER.default_actor
    INFO["default_actor"] = meta_actor

    # A plain script call while recording: no operator event expected.
    bpy.ops.mesh.primitive_cube_add(size=0.5, location=(4.0, 0.0, 0.0))
    capture._timer()

    # The same call the interface makes: undo enabled, so Blender records it in its history.
    bpy.ops.mesh.primitive_uv_sphere_add('EXEC_DEFAULT', True, segments=8, ring_count=6, radius=0.75)
    ids = history_ids()
    INFO["history_after_sphere"] = ids[-5:]
    check("an undo-enabled call is added to Blender's operation history (what menus and buttons do)",
          ids and ids[-1] == "MESH_OT_primitive_uv_sphere_add", ids[-5:])
    capture._timer()

    # "Adjust Last Operation": the redo panel edits the last history entry's properties in place.
    last = wm.operators[-1]
    pointer_before = last.as_pointer()
    last.properties.segments = 12
    capture._timer()
    check("the adjusted entry is still the same history entry", wm.operators[-1].as_pointer() == pointer_before)

    # Two more interface-style operations: a transform with a value and an object-mode toggle.
    bpy.ops.transform.translate('EXEC_DEFAULT', True, value=(0.0, 2.0, 0.0))
    capture._timer()
    bpy.ops.object.mode_set('EXEC_DEFAULT', True, mode='EDIT')
    bpy.ops.mesh.subdivide('EXEC_DEFAULT', True, number_cuts=1)
    bpy.ops.object.mode_set('EXEC_DEFAULT', True, mode='OBJECT')
    capture._timer()
    capture._timer()  # a second tick with nothing new must not repeat anything

    layout, bar = draw_panel(ui)
    check("panel (recording) shows REC, Pause, Stop, Open Folder",
          any(t.startswith("REC") for t in layout.texts)
          and {"tessera_recorder.pause", "tessera_recorder.stop",
               "tessera_recorder.open_folder"} <= set(layout.buttons), (layout.texts, layout.buttons))
    check("status bar (recording) shows Recording session", "Recording session" in bar.texts, bar.texts)

    opened.clear()
    ui.bpy = types.SimpleNamespace(ops=types.SimpleNamespace(wm=types.SimpleNamespace(
        path_open=lambda filepath: opened.append(filepath) or {"FINISHED"})))
    try:
        result = bpy.ops.tessera_recorder.open_folder()
    finally:
        ui.bpy = real_bpy
    check("Open Recordings Folder (recording) opens the current session folder",
          result == {"FINISHED"} and opened and os.path.realpath(opened[0]) == os.path.realpath(folder), opened)

    rec.pause()
    layout, bar = draw_panel(ui)
    check("panel (paused) shows Paused and Resume", any(t.startswith("Paused") for t in layout.texts)
          and "tessera_recorder.resume" in layout.buttons, (layout.texts, layout.buttons))
    bpy.ops.mesh.primitive_cone_add('EXEC_DEFAULT', True, vertices=6)
    capture._timer()
    rec.resume()
    capture._timer()  # the cone was added while paused: must not be written on resume either
    rec.stop()
    check("stopped", rec.state() == "off")

    events = events_of(folder)
    ops = [e for e in events if e["type"] == "operator"]
    INFO["operator_events"] = [{"id": e["data"]["id"], "actor": e["actor"], "attribution": e["attribution"],
                                "params": e["data"]["params"]} for e in ops]
    print(json.dumps(INFO["operator_events"], indent=1))
    ids = [e["data"]["id"] for e in ops]
    spheres = [e for e in ops if e["data"]["id"] == "mesh.primitive_uv_sphere_add"]
    check("the interface-style sphere was written as an operator event",
          len(spheres) >= 1 and spheres[0]["data"]["params"].get("segments") == 8, ids)
    check("the Adjust Last Operation change was written as a second event with the new value",
          len(spheres) == 2 and spheres[1]["data"]["params"].get("segments") == 12,
          [s["data"]["params"] for s in spheres])
    check("operator events are tagged human (inferred), even though Blender runs in background",
          ops and all(e["actor"] == "human" and e["attribution"] == "inferred" for e in ops),
          [(e["actor"], e["attribution"]) for e in ops])
    # Blender lists a mode switch under the operator that did the work: object.mode_set
    # to or from Edit Mode shows up as object.editmode_toggle in its history (5.0).
    mode_ops = ("object.mode_set", "object.editmode_toggle")
    seen = ["mode" if i in mode_ops else i for i in ids
            if i in ("transform.translate", "mesh.subdivide") + mode_ops]
    check("translate, mode changes and subdivide were written in order",
          seen == ["transform.translate", "mode", "mesh.subdivide", "mode"], ids)
    check("plain script calls produced no operator events",
          ids.count("mesh.primitive_cube_add") == 0, ids)
    check("no operator was written twice by the idle tick", len(ids) == 6, ids)
    check("the operation while paused was not written", "mesh.primitive_cone_add" not in ids, ids)
    check("the add-on's own operators are not recorded as operations",
          not any(i.startswith("tessera_recorder.") for i in ids), ids)
    added = [e["data"].get("object") for e in events if e["type"] == "object_added"]
    check("scene changes were recorded alongside (cube and sphere added, cone not)",
          "Sphere" in added and "Cone" not in added, added)
    check("no recorder errors", not [e for e in events if e["type"] == "recorder_error"],
          [e["data"] for e in events if e["type"] == "recorder_error"])

    from importlib import import_module  # test script only; the add-on itself never does this
    core = import_module(module_name + ".tessera_recorder.validate")
    report = core.validate_session(folder)
    check("session validates", report.ok, getattr(report, "errors", report))
    INFO["session"] = folder

    bpy.ops.preferences.addon_disable(module=module_name)
    check("timer removed after disable", not bpy.app.timers.is_registered(capture._timer))


def main():
    args = parse_args()
    try:
        run(args)
    except SystemExit:
        raise
    except Exception:
        traceback.print_exc()
        check("script ran to the end", False, traceback.format_exc()[-400:])
    passed = sum(1 for r in RESULTS if r["ok"])
    result = {"ok": passed == len(RESULTS) and bool(RESULTS), "passed": passed, "total": len(RESULTS),
              "checks": RESULTS, "info": INFO}
    if args.result:
        with open(args.result, "w", encoding="utf-8") as stream:
            json.dump(result, stream, indent=1, default=str)
    print("UI-HISTORY %s %d/%d" % ("PASS" if result["ok"] else "FAIL", passed, len(RESULTS)))
    if not result["ok"]:
        sys.exit(1)


main()
