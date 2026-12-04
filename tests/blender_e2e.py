"""End-to-end check inside real Blender, in background mode.

Do not run this directly; use tests/run_blender_e2e.py, which gives Blender a
throwaway user profile. This script refuses to run unless Blender's user config,
scripts, data-files (and, on 4.2+, extensions) folders all point inside the
sandbox folder, so it cannot touch a real Blender setup.

It installs the built zip, checks the recordings-folder order, records a
scripted session (add a cube, move, scale, rename, a mesh edit, plus pause and
resume), stops, validates the session folder, runs the command line validator,
then disables the add-on and checks that it cleaned up after itself.

Arguments after "--":  --zip PATH  --sandbox DIR  [--result FILE]
"""
import argparse
import json
import os
import subprocess
import sys
import traceback

import addon_utils
import bpy

ADDON = "tessera_session_recorder"
RESULTS = []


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
    """Install as an extension on 4.2+, as a legacy add-on before that. Returns (module, method)."""
    if bpy.app.version >= (4, 2, 0):
        bpy.ops.extensions.package_install_files(filepath=zip_path, repo="user_default",
                                                 enable_on_install=True)
        return "bl_ext.user_default." + ADDON, "extension"
    bpy.ops.preferences.addon_install(filepath=zip_path, overwrite=True)
    addon_utils.enable(ADDON, default_set=True)
    return ADDON, "legacy"


def events_of(folder):
    out = []
    for name in sorted(os.listdir(folder)):
        if name.startswith("events-") and name.endswith(".jsonl"):
            with open(os.path.join(folder, name), encoding="utf-8") as stream:
                out.extend(json.loads(line) for line in stream if line.strip())
    return out


def all_text(folder):
    chunks = []
    for base, _dirs, files in os.walk(folder):
        for name in files:
            with open(os.path.join(base, name), encoding="utf-8", errors="replace") as stream:
                chunks.append(stream.read())
    return "\n".join(chunks)


def run(args):
    sandbox = os.path.realpath(args.sandbox)
    guard_sandbox(sandbox)
    print("Blender %s, background=%s" % (bpy.app.version_string, bpy.app.background))
    os.environ.pop("TESSERA_RECORDINGS_DIR", None)
    os.environ.pop("TESSERA_RECORDER_ACTOR", None)

    module_name, method = install(os.path.realpath(args.zip))
    expected = "extension" if bpy.app.version >= (4, 2, 0) else "legacy"
    check("installed as %s" % expected, method == expected, method)
    check("add-on enabled", module_name in bpy.context.preferences.addons, module_name)
    rec = sys.modules[module_name]
    check("operators registered", "tessera_recorder" in dir(bpy.ops)
          and hasattr(bpy.types, "TESSERA_RECORDER_OT_start"))
    prefs = bpy.context.preferences.addons[module_name].preferences

    # ---- where recordings land: preference > environment > config file > default
    config_dir = bpy.utils.user_resource("CONFIG", create=True)
    config_file = os.path.join(config_dir, "tessera_recorder.toml")
    with open(config_file, "w", encoding="utf-8") as stream:
        stream.write("recordings_dir = '%s'\n" % os.path.join(sandbox, "from_config"))
    prefs.recordings_dir = ""
    loc = rec.resolve_location()
    check("config file layer", loc.source == "config_file"
          and os.path.realpath(str(loc.path)) == os.path.join(sandbox, "from_config"), loc)
    os.environ["TESSERA_RECORDINGS_DIR"] = os.path.join(sandbox, "from_env")
    loc = rec.resolve_location()
    check("environment beats config", loc.source == "environment", loc)
    target = os.path.join(sandbox, "recordings")
    prefs.recordings_dir = target
    loc = rec.resolve_location()
    check("preference beats environment", loc.source == "preferences"
          and os.path.realpath(str(loc.path)) == target, loc)
    os.environ.pop("TESSERA_RECORDINGS_DIR")
    os.remove(config_file)
    prefs.recordings_dir = ""
    loc = rec.resolve_location()
    check("default is Documents/Tessera Recordings", loc.source == "default"
          and loc.path.name == "Tessera Recordings", loc)

    blocker = os.path.join(sandbox, "not_a_folder")
    with open(blocker, "w", encoding="utf-8") as stream:
        stream.write("x")
    prefs.recordings_dir = blocker
    try:
        result = bpy.ops.tessera_recorder.start()
    except RuntimeError as exc:  # an operator that reports ERROR raises in background mode
        result = {"CANCELLED"} if "is a file" in str(exc) else {"UNEXPECTED: " + str(exc)}
    check("unwritable folder refused", result == {"CANCELLED"} and rec.state() == "off", result)
    prefs.recordings_dir = target

    # ---- a scripted session
    check("start", bpy.ops.tessera_recorder.start() == {"FINISHED"} and rec.state() == "recording")
    folder = rec.session_dir()
    check("session folder under the chosen folder", folder and inside(folder, target), folder)
    check("session folder named by time and scene",
          folder and os.path.basename(folder)[:4].isdigit() and folder.endswith("_" + bpy.context.scene.name),
          folder)

    layer = bpy.context.view_layer
    canary_home = os.path.join(os.path.expanduser("~"), "canary_private", "plan.txt")
    with rec.agent_step("e2e-agent", note="api_key=FAKECANARY0123456789 " + canary_home):
        bpy.ops.mesh.primitive_cube_add(size=1.0, location=(0.0, 0.0, 0.0))
        cube = layer.objects.active
    with rec.agent_step("e2e-agent"):
        cube.location = (2.0, 0.0, 0.0)
    with rec.agent_step("e2e-agent"):
        cube.scale = (1.5, 1.5, 1.5)
    with rec.agent_step("e2e-agent"):
        cube.name = "E2E_Block"
    edit_path = "edit-mode operators"
    with rec.agent_step("e2e-agent", code="bpy.ops.mesh.subdivide(number_cuts=1)"):
        try:
            bpy.ops.object.select_all(action="DESELECT")
            cube.select_set(True)
            layer.objects.active = cube
            bpy.ops.object.mode_set(mode="EDIT")
            rec.poll()
            bpy.ops.mesh.select_all(action="SELECT")
            bpy.ops.mesh.subdivide(number_cuts=1)
            bpy.ops.object.mode_set(mode="OBJECT")
        except RuntimeError:
            import bmesh
            edit_path = "bmesh fallback"
            if cube.mode != "OBJECT":
                bpy.ops.object.mode_set(mode="OBJECT")
            mesh = bmesh.new()
            mesh.from_mesh(cube.data)
            bmesh.ops.subdivide_edges(mesh, edges=mesh.edges[:], cuts=1, use_grid_fill=True)
            mesh.to_mesh(cube.data)
            mesh.free()
            cube.data.update()
    print("mesh edit via", edit_path)

    bpy.ops.tessera_recorder.agent_begin(label="e2e-ops")
    bpy.ops.mesh.primitive_uv_sphere_add(segments=8, ring_count=6, radius=0.5, location=(0.0, 3.0, 0.0))
    bpy.ops.tessera_recorder.agent_end()

    camera = bpy.data.objects.get("Camera")
    if camera is not None:
        camera.location.x += 1.0  # outside any agent step
        rec.poll()
    rec.note("e2e note")
    bpy.ops.tessera_recorder.snapshot()
    bpy.ops.tessera_recorder.pause()
    cube.location.z = 5.0  # made while paused: must not be recorded
    rec.poll()
    bpy.ops.tessera_recorder.resume()
    check("stop", bpy.ops.tessera_recorder.stop() == {"FINISHED"} and rec.state() == "off")

    # ---- what landed on disk
    names = set(os.listdir(folder))
    check("session.json and events-0000.jsonl exist", {"session.json", "events-0000.jsonl"} <= names, names)
    with open(os.path.join(folder, "session.json"), encoding="utf-8") as stream:
        meta = json.load(stream)
    check("session complete", meta.get("status") == "complete", meta.get("status"))
    from importlib import import_module
    core_validate = import_module(module_name + ".tessera_recorder.validate")
    report = core_validate.validate_session(folder)
    check("validate_session ok", report.ok, report.errors[:5])

    events = events_of(folder)
    types = [e["type"] for e in events]
    needed = {"session_start", "snapshot", "agent_step_start", "object_added", "transform_changed",
              "object_renamed", "mesh_changed", "mode_changed", "agent_step_end", "note", "session_pause",
              "session_resume", "session_stop"}
    check("all expected event types", needed <= set(types), sorted(needed - set(types)))
    check("at least 20 events", len(events) >= 20, len(events))

    def first(etype, predicate=lambda e: True):
        return next((e for e in events if e["type"] == etype and predicate(e)), None)

    added = first("object_added", lambda e: e["data"].get("type") == "MESH" and e.get("agent") == "e2e-agent")
    check("cube add tagged agent/e2e-agent/explicit", added and added["actor"] == "agent"
          and added["attribution"] == "explicit", added)
    moved = first("transform_changed", lambda e: "location" in e["data"]["changed"] and e.get("agent") == "e2e-agent")
    check("move recorded", moved and moved["data"]["after"]["location"][0] == 2.0, moved)
    scaled = first("transform_changed", lambda e: "scale" in e["data"]["changed"])
    check("scale recorded", scaled and scaled["data"]["after"]["scale"] == [1.5, 1.5, 1.5], scaled)
    renamed = first("object_renamed", lambda e: e["data"]["to"] == "E2E_Block")
    check("rename recorded", renamed is not None and renamed["actor"] == "agent", renamed)
    reshaped = first("mesh_changed", lambda e: e["data"]["object"] == "E2E_Block")
    check("mesh edit recorded", reshaped and reshaped["data"]["after"]["vertices"] > reshaped["data"]["before"]["vertices"],
          reshaped)
    sphere = first("object_added", lambda e: e.get("agent") == "e2e-ops")
    check("operator-driven agent step tagged", sphere is not None, [e.get("agent") for e in events])
    if camera is not None:
        cam = first("transform_changed", lambda e: e["data"]["object"] == "Camera")
        check("untagged background change is agent/background-script/inferred",
              cam and cam["actor"] == "agent" and cam.get("agent") == "background-script"
              and cam["attribution"] == "inferred", cam)
    check("paused change not recorded",
          not any(e["type"] == "transform_changed" and e["data"]["after"]["location"][2] == 5.0 for e in events))

    text = all_text(folder)
    check("canary secret redacted", "FAKECANARY" not in text)
    home = os.path.expanduser("~")
    check("home folder path absent", "canary_private" not in text and home not in text
          and json.dumps(home)[1:-1] not in text)
    check("sandbox path absent", sandbox not in text and json.dumps(sandbox)[1:-1] not in text)

    # ---- command line, with Blender's own Python
    addon_dir = os.path.dirname(rec.__file__)
    python = sys.executable
    if os.path.basename(python).lower().startswith("python"):
        out = subprocess.run([python, "-s", "-m", "tessera_recorder", "validate", folder, "--json"],
                             cwd=addon_dir, capture_output=True, text=True, timeout=120)
        check("CLI validate exit 0", out.returncode == 0, out.stdout[-400:] + out.stderr[-400:])
        out = subprocess.run([python, "-s", "-m", "tessera_recorder", "summarize", folder, "--json"],
                             cwd=addon_dir, capture_output=True, text=True, timeout=120)
        summary = json.loads(out.stdout) if out.returncode == 0 else {}
        check("CLI summarize sees the agent", summary.get("agents", {}).get("e2e-agent", 0) >= 5, summary)
    else:
        check("CLI (skipped: sys.executable is not Python)", True)

    # ---- disable cleans up
    timer = rec.capture._timer
    handler = rec.capture._on_depsgraph_update
    bpy.ops.preferences.addon_disable(module=module_name)
    check("timer removed on disable", not bpy.app.timers.is_registered(timer))
    check("handlers removed on disable", handler not in bpy.app.handlers.depsgraph_update_post)
    return meta, edit_path, method


def main():
    args = parse_args()
    result_path = args.result or os.path.join(args.sandbox, "e2e_result.json")
    meta, edit_path, method = None, None, None
    try:
        meta, edit_path, method = run(args)
    except SystemExit:
        raise
    except Exception:
        traceback.print_exc()
        check("no unexpected exception", False, traceback.format_exc()[-400:])
    passed = sum(r["ok"] for r in RESULTS)
    summary = {"blender": bpy.app.version_string, "install_method": method, "mesh_edit_path": edit_path,
               "passed": passed, "total": len(RESULTS), "ok": passed == len(RESULTS) and bool(RESULTS),
               "results": RESULTS, "session_status": (meta or {}).get("status")}
    with open(result_path, "w", encoding="utf-8") as stream:
        json.dump(summary, stream, indent=2)
    print("E2E %s %d/%d  (result: %s)" % ("PASS" if summary["ok"] else "FAIL", passed, len(RESULTS), result_path))
    sys.stdout.flush()
    sys.exit(0 if summary["ok"] else 1)


main()
