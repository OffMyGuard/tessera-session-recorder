#!/usr/bin/env python3
"""Real-Blender end-to-end check of replay v1: record, replay, compare, scrub. Prints one JSON result.

    python tests/e2e_replay_check.py --blender /path/to/blender [--zip dist/....zip] [--json-out FILE]
                                     [--timeout 300] [--max-memory-mb 4096] [--keep] [--also-cli]

Safety, in this order:

1. The computer's memory use is measured first; above 85% used (or when it
   cannot be measured) nothing is started and the result says why.
2. The Blender path must be the Blender executable (``blender-launcher`` is
   refused: it would start a second process).
3. ONE background Blender is started (``-b --factory-startup
   --disable-autoexec -noaudio``) with a temporary user profile (config,
   scripts, data files, extensions all inside a temporary folder), so no
   installed add-on, preference or startup file is used or changed. No window
   opens. Other Blender processes are never looked at or touched.
4. A watchdog stops that one process (and only it) above 4096 MB of memory or
   after 300 seconds.
5. Every mesh stays far below 20,000 vertices.

``--also-cli`` additionally runs ``python -m tessera_recorder replay`` on the
recorded session after the first Blender has exited (a second Blender process,
started only then, under the same limits). It is off by default.

Inside Blender (the same file, run by the outer part), it installs the zip in
the temporary profile, records a session with real operations (add a cube,
move it, extrude a face in Edit Mode, then an agent step that raises the cube
and adds a Subdivision modifier), validates it, replays it into the current
scene and checks every snapshot and the final scene digest, scrubs to earlier
steps, replays it through the add-on's "Replay Session..." operator into a new
scene and scrubs there with "Go to Step", saves the replayed scene as a .blend,
and times the recorder's checks on a scene of about 18,000 vertices.

Exit code: 0 pass, 1 fail, 2 refused, 3 time limit, 4 memory limit, 5 error.
"""
import argparse
import json
import os
import statistics
import sys
import time
import traceback
from pathlib import Path

try:
    import bpy  # noqa: F401  (present only inside Blender)
    INSIDE = True
except ImportError:
    INSIDE = False

ADDON = "tessera_session_recorder"
RESULT_NAME = "e2e_replay_result.json"


# =============================================================== outside Blender

def outside(argv=None):
    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root))
    from tessera_recorder import launch

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--blender", default=os.environ.get("TESSERA_RECORDER_BLENDER"))
    parser.add_argument("--zip", default=None, help="add-on zip to test (default: built fresh from this folder)")
    parser.add_argument("--json-out", default=None, help="also write the JSON result to this file")
    parser.add_argument("--timeout", type=float, default=300.0)
    parser.add_argument("--max-memory-mb", type=int, default=4096)
    parser.add_argument("--max-system-ram-percent", type=float, default=85.0)
    parser.add_argument("--keep", action="store_true", help="keep the temporary folder (session, report, .blend)")
    parser.add_argument("--also-cli", action="store_true",
                        help="after Blender exits, also run the replay command line (a second Blender)")
    args = parser.parse_args(argv)

    result = {"check": "tessera replay v1 e2e", "ok": False, "exit_code": launch.EXIT_ERROR}

    def finish(code):
        result["exit_code"] = code
        text = json.dumps(result, indent=2, sort_keys=False)
        print(text)
        if args.json_out:
            Path(args.json_out).write_text(text + "\n", encoding="utf-8")
        return code

    try:
        result["system_ram_percent_before"] = round(launch.check_system_ram(args.max_system_ram_percent), 1)
        blender = launch.resolve_blender(args.blender)
    except launch.LaunchRefused as exc:
        result["refused"] = str(exc)
        return finish(launch.EXIT_REFUSED)
    import tempfile

    sandbox = Path(tempfile.mkdtemp(prefix="tessera_replay_e2e_"))
    result["sandbox"] = str(sandbox) if args.keep else None
    try:
        if args.zip:
            zip_path = Path(args.zip).resolve()
        else:
            sys.path.insert(0, str(root))
            import build_zip

            zip_path, digest, count = build_zip.build(sandbox / "zip")
            result["zip_built"] = {"name": zip_path.name, "sha256": digest, "files": count}
        env = launch.sandbox_env(sandbox / "profile")
        env["TESSERA_RECORDER_ACTOR"] = "human"   # outside agent steps the scripted session is "a person"
        command = [str(blender), "-b", "--factory-startup", "--disable-autoexec", "-noaudio",
                   "--python-exit-code", "9", "--python", str(Path(__file__).resolve()), "--",
                   "--inside", "--zip", str(zip_path), "--sandbox", str(sandbox)]
        watched = launch.watch(command, env, args.timeout, args.max_memory_mb, cwd=str(sandbox))
        result["blender"] = {"path": str(blender), "exit_code": watched["exit_code"], "killed": watched["killed"],
                             "peak_memory_mb": watched["peak_memory_mb"], "elapsed_s": watched["elapsed_s"],
                             "pid": watched["pid"]}
        if watched["killed"]:
            result["log_tail"] = watched["lines"][-40:]
            return finish(launch.EXIT_TIMEOUT if watched["killed"] == "timeout" else launch.EXIT_MEMORY)
        inner_file = sandbox / RESULT_NAME
        if not inner_file.is_file():
            result["error"] = "Blender wrote no result file"
            result["log_tail"] = watched["lines"][-60:]
            return finish(launch.EXIT_ERROR)
        inner = json.loads(inner_file.read_text(encoding="utf-8"))
        result.update({k: v for k, v in inner.items() if k not in ("ok",)})
        ok = bool(inner.get("ok"))
        session = inner.get("info", {}).get("session")
        if session:
            # The command line on the same recording, without Blender: plan every step.
            from tessera_recorder import replay as rp

            rows, summary = rp.dry_run(rp.Session.load(session))
            result["cli_dry_run"] = {"steps": summary["steps"], "skipped_by_class": summary["skipped_by_class"],
                                     "result": summary["result"]}
            if args.also_cli:
                report = sandbox / "cli_report.jsonl"
                code, cli = launch.run_replay(blender, session, report, timeout=args.timeout,
                                              max_memory_mb=args.max_memory_mb,
                                              max_system_ram_percent=args.max_system_ram_percent)
                summary = cli.get("summary") or {}
                result["cli_replay"] = {"exit_code": code, "result": summary.get("result"),
                                        "snapshots_matched": summary.get("snapshots_matched"),
                                        "snapshots_checked": summary.get("snapshots_checked"),
                                        "peak_memory_mb": cli.get("peak_memory_mb"), "elapsed_s": cli.get("elapsed_s")}
                ok = ok and code == launch.EXIT_MATCHED
        if watched["exit_code"] != 0:
            ok = False
            result["log_tail"] = watched["lines"][-40:]
        result["ok"] = ok
        return finish(launch.EXIT_MATCHED if ok else launch.EXIT_DIVERGED)
    except Exception:  # noqa: BLE001 - always print a JSON result
        result["error"] = traceback.format_exc()[-1500:]
        return finish(launch.EXIT_ERROR)
    finally:
        if not args.keep:
            launch._remove_sandbox(sandbox)


# ================================================================ inside Blender

RESULTS = []
INFO = {}


def check(name, condition, detail=""):
    ok = bool(condition)
    RESULTS.append({"check": name, "ok": ok, "detail": "" if ok else str(detail)[:500]})
    print("%s  %s%s" % ("PASS" if ok else "FAIL", name, "" if ok else "  -- " + str(detail)[:500]))
    return ok


def inside_paths(path, root):
    path, root = os.path.realpath(path), os.path.realpath(root)
    return os.path.commonpath([path, root]) == root and path != root


def guard_sandbox(sandbox):
    import bpy

    kinds = ["CONFIG", "SCRIPTS", "DATAFILES"] + (["EXTENSIONS"] if bpy.app.version >= (4, 2, 0) else [])
    for kind in kinds:
        env = os.environ.get("BLENDER_USER_" + kind, "")
        resolved = bpy.utils.user_resource(kind)
        if not env or not inside_paths(env, sandbox) or not inside_paths(resolved, sandbox):
            raise SystemExit("REFUSED: Blender's %s folder (%s) is not inside %s" % (kind, resolved, sandbox))


def install(zip_path):
    import addon_utils
    import bpy

    if bpy.app.version >= (4, 2, 0):
        bpy.ops.extensions.package_install_files(filepath=zip_path, repo="user_default", enable_on_install=True)
        return "bl_ext.user_default." + ADDON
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


def record(rec, bpy, recordings):
    """The scripted session. Interface-style calls (undo flag on) land in Blender's operation history."""
    import bmesh

    rec.start(directory=recordings)
    folder = rec.session_dir()
    check("recording started", rec.state() == "recording" and folder, rec.state())

    bpy.ops.mesh.primitive_cube_add('EXEC_DEFAULT', True, size=2.0, location=(0.0, 0.0, 0.0))
    rec.poll()
    cube = bpy.context.view_layer.objects.active
    INFO["cube"] = cube.name
    bpy.ops.transform.translate('EXEC_DEFAULT', True, value=(1.5, 0.0, 0.0))
    rec.poll()

    bpy.ops.object.mode_set('EXEC_DEFAULT', True, mode='EDIT')
    rec.poll()
    bpy.context.scene.tool_settings.mesh_select_mode = (False, False, True)
    mesh = bmesh.from_edit_mesh(cube.data)
    for face in mesh.faces:
        face.select_set(False)
    top = max(mesh.faces, key=lambda f: f.calc_center_median().z)
    top.select_set(True)
    mesh.select_flush_mode()
    bmesh.update_edit_mesh(cube.data)
    rec.poll()
    try:
        bpy.ops.mesh.extrude_region_move('EXEC_DEFAULT', True, TRANSFORM_OT_translate={"value": (0.0, 0.0, 1.0)})
        INFO["extrude"] = "mesh.extrude_region_move"
    except (RuntimeError, TypeError) as exc:
        INFO["extrude"] = "mesh.extrude_region + transform.translate (%s)" % type(exc).__name__
        bpy.ops.mesh.extrude_region('EXEC_DEFAULT', True)
        bpy.ops.transform.translate('EXEC_DEFAULT', True, value=(0.0, 0.0, 1.0))
    rec.poll()
    bpy.ops.object.mode_set('EXEC_DEFAULT', True, mode='OBJECT')
    rec.poll()
    check("extrude added four vertices", len(cube.data.vertices) == 12, len(cube.data.vertices))

    with rec.agent_step("e2e-agent", note="raise the cube and smooth it"):
        cube.location.z = 2.0                     # a property write: a scene change, no operator
        rec.poll()
        bpy.ops.object.modifier_add('EXEC_DEFAULT', True, type='SUBSURF')
        rec.poll()
        cube.modifiers[-1].levels = 2
        rec.poll()
    rec.snapshot()
    bpy.ops.object.select_all('EXEC_DEFAULT', True, action='DESELECT')
    rec.poll()
    rec.stop()
    check("recording stopped", rec.state() == "off", rec.state())
    return folder


def benchmark(rec, bpy, recordings, capture):
    """Recorder check times on a scene of about 18,000 vertices (no Blender UI: background timings)."""
    for obj in list(bpy.context.scene.objects):
        bpy.data.objects.remove(obj, do_unlink=True)
    bpy.ops.mesh.primitive_grid_add(x_subdivisions=127, y_subdivisions=127, size=4.0)   # 16,384 vertices
    for index in range(200):
        bpy.ops.mesh.primitive_cube_add(size=0.2, location=((index % 20) * 0.3, (index // 20) * 0.3, 1.0))
    vertices = sum(len(o.data.vertices) for o in bpy.context.scene.objects if o.type == "MESH")
    rec.start(directory=recordings)
    idle, moved, full = [], [], []
    for index in range(30):
        start = time.perf_counter()
        capture._timer()                          # what Blender's timer calls every half second
        idle.append((time.perf_counter() - start) * 1000.0)
    grid = bpy.data.objects.get("Grid")
    for index in range(10):
        grid.location.x = 0.01 * (index + 1)
        start = time.perf_counter()
        rec.poll()                                # write the change now
        moved.append((time.perf_counter() - start) * 1000.0)
    for index in range(5):
        start = time.perf_counter()
        capture._mark_all_dirty()
        capture.RECORDER.tick(settle=False, scene=True)   # every mesh fingerprinted again
        full.append((time.perf_counter() - start) * 1000.0)
    rec.stop()

    def stats(values):
        return {"median_ms": round(statistics.median(values), 2), "max_ms": round(max(values), 2), "n": len(values)}

    INFO["benchmark"] = {"objects": len(bpy.context.scene.objects), "mesh_vertices": vertices,
                         "idle_timer_tick": stats(idle), "tick_after_a_move": stats(moved),
                         "full_rescan_tick": stats(full), "blender": bpy.app.version_string,
                         "note": "background mode, no viewport drawing; times include writing events"}
    check("benchmark scene stays under 20,000 vertices", vertices < 20000, vertices)


def run_inside(args):
    import bpy

    sandbox = os.path.realpath(args.sandbox)
    guard_sandbox(sandbox)
    INFO["blender"] = bpy.app.version_string
    module_name = install(os.path.realpath(args.zip))
    rec = sys.modules[module_name]
    core = module_name + ".tessera_recorder"
    replay_mod = sys.modules[core + ".replay"]
    executor = sys.modules[core + ".replay_blender"]
    validate = sys.modules[core + ".validate"]
    ui = sys.modules[module_name + ".ui"]
    capture = sys.modules[module_name + ".capture"]
    check("add-on enabled with the replay operators", hasattr(bpy.ops.tessera_recorder, "replay_session")
          and hasattr(bpy.ops.tessera_recorder, "replay_step"))
    check("actor setting is human for this run", capture.RECORDER.default_actor["actor"] == "human",
          capture.RECORDER.default_actor)

    recordings = os.path.join(sandbox, "recordings")
    default_cube = bpy.data.objects.get("Cube")
    if default_cube is not None:
        bpy.data.objects.remove(default_cube, do_unlink=True)   # the factory scene keeps its camera and light
    folder = record(rec, bpy, recordings)
    INFO["session"] = folder
    report = validate.validate_session(folder)
    check("session validates", report.ok, report.errors)
    events = events_of(folder)
    INFO["event_count"] = len(events)
    ops = [e for e in events if e["type"] == "operator"]
    INFO["operators"] = [(e["seq"], e["data"]["id"], e["actor"], e.get("agent")) for e in ops]
    agent_ops = [e for e in ops if e.get("agent") == "e2e-agent"]
    check("the agent's modifier_add is credited to the agent", agent_ops
          and agent_ops[0]["data"]["id"] == "object.modifier_add", INFO["operators"])
    check("human operations are credited to the human",
          all(e["actor"] == "human" for e in ops if not e.get("agent")), INFO["operators"])
    extrude = [e for e in ops if e["data"]["id"].startswith("mesh.extrude")]
    check("the extrude was recorded with its Edit Mode face selection",
          extrude and extrude[0]["data"].get("edit", {}).get("select_mode") == ["FACE"]
          and extrude[0]["data"]["edit"].get("faces"), extrude[:1])
    types = {e["type"] for e in events}
    check("format 2 events present", {"modifiers_changed", "edit_selection_changed", "mesh_changed"} <= types,
          sorted(types))
    check("geometry files written", os.path.isdir(os.path.join(folder, "geometry"))
          and len(os.listdir(os.path.join(folder, "geometry"))) >= 2)
    snapshots = [e for e in events if e["type"] == "snapshot"]
    recorded_final = snapshots[-1]["data"]["scene_digest"]

    # ---- 1. replay into the current scene (as the command line does)
    report_path = os.path.join(sandbox, "replay_report.jsonl")
    replayer = executor.replay_session(bpy, folder, target="current", report_path=report_path)
    summary = replayer.summary
    INFO["replay"] = {k: summary.get(k) for k in ("result", "steps", "ok", "diverged", "skipped",
                                                    "operators_executed", "snapshots_checked", "snapshots_matched",
                                                    "first_divergence", "skipped_by_class", "by_actor", "agents",
                                                    "final_scene_digest", "final_matches_last_snapshot")}
    rows, written = replay_mod.read_report(report_path)
    INFO["diverged_rows"] = [r for r in rows if r["status"] != "ok"][:10]
    check("replay result is matched", summary["result"] == "matched", INFO["diverged_rows"])
    check("every snapshot matched", summary["snapshots_checked"] == len(snapshots)
          and summary["snapshots_matched"] == len(snapshots), (summary["snapshots_matched"], len(snapshots)))
    check("final scene digest equals the recorded final snapshot",
          summary["final_scene_digest"] == recorded_final, (summary["final_scene_digest"], recorded_final))
    check("every recorded operation was re-executed", summary["operators_executed"] == len(ops),
          (summary["operators_executed"], len(ops)))
    check("report has one row per event plus a summary", len(rows) == len(events) and written["summary"],
          (len(rows), len(events)))
    check("agent attribution carried into the report",
          any(r.get("agent") == "e2e-agent" and r["actor"] == "agent" for r in rows))
    cube = replayer.object_for(INFO["cube"])
    check("replayed cube: 12 vertices, raised, Subdivision level 2",
          cube is not None and len(cube.data.vertices) == 12 and abs(cube.location.z - 2.0) < 1e-6
          and cube.modifiers and cube.modifiers[-1].levels == 2,
          cube and (len(cube.data.vertices), tuple(cube.location), [m.name for m in cube.modifiers]))

    # ---- 2. scrub (the --until-step equivalent)
    moved = next(e for e in events if e["type"] == "transform_changed")
    early = executor.replay_session(bpy, folder, target="current", until_step=moved["seq"])
    cube = early.object_for(INFO["cube"])
    check("scrub to the move: cube at x=1.5, 8 vertices, no modifier",
          cube is not None and abs(cube.location.x - 1.5) < 1e-6 and len(cube.data.vertices) == 8
          and not cube.modifiers and early.summary["diverged"] == 0,
          cube and (tuple(cube.location), len(cube.data.vertices), early.summary["first_divergence"]))
    reshaped = next(e for e in events if e["type"] == "mesh_changed")
    middle = executor.replay_session(bpy, folder, target="current", until_step=reshaped["seq"])
    cube = middle.object_for(INFO["cube"])
    check("scrub to the extrude: 12 vertices, not raised yet, no modifier",
          cube is not None and len(cube.data.vertices) == 12 and abs(cube.location.z) < 1e-6
          and not cube.modifiers and middle.summary["diverged"] == 0,
          cube and (tuple(cube.location), len(cube.data.vertices), middle.summary["first_divergence"]))
    INFO["scrub"] = {"to_move": moved["seq"], "to_extrude": reshaped["seq"]}

    # ---- 3. the panel's Replay Session... into a new scene, then Go to Step
    before_scenes = len(bpy.data.scenes)
    home = bpy.context.scene
    home_objects = sorted(o.name for o in home.objects)
    result = bpy.ops.tessera_recorder.replay_session(directory=folder)
    panel = dict(ui._REPLAY)
    replay_scene = bpy.data.scenes.get(panel["scene"] or "")
    check("panel replay finished into a new scene", result == {"FINISHED"} and replay_scene is not None
          and len(bpy.data.scenes) == before_scenes + 1 and replay_scene != home,
          (result, panel.get("error"), panel.get("scene")))
    check("panel replay matched", panel["summary"] and panel["summary"]["result"] == "matched",
          panel["summary"] and panel["summary"].get("first_divergence"))
    check("the scene that was open is unchanged", sorted(o.name for o in home.objects) == home_objects)
    result = bpy.ops.tessera_recorder.replay_step(step=moved["seq"])
    step_cube = next((o for o in replay_scene.objects if o.type == "MESH"), None)
    check("Go to Step scrubs the replay scene", result == {"FINISHED"} and step_cube is not None
          and len(step_cube.data.vertices) == 8 and len(bpy.data.scenes) == before_scenes + 1,
          step_cube and len(step_cube.data.vertices))
    check("the step slider follows", bpy.context.window_manager.tessera_replay_step == moved["seq"],
          bpy.context.window_manager.tessera_replay_step)

    # ---- 3b. (0.2.1) the panel's transport: Next / First / Last, dragging the slider, Replay Last Session
    wm = bpy.context.window_manager
    steps = panel_steps = list(ui._REPLAY["steps"])
    after_move = next(s for s in steps if s > moved["seq"])
    result = bpy.ops.tessera_recorder.replay_jump(where="NEXT")
    check("Next Step moves one step on", result == {"FINISHED"} and wm.tessera_replay_step == after_move
          and ui._REPLAY["at"] == after_move, (result, wm.tessera_replay_step, ui._REPLAY["at"]))
    result = bpy.ops.tessera_recorder.replay_jump(where="FIRST")
    check("First Step goes to the start", result == {"FINISHED"} and wm.tessera_replay_step == panel_steps[0],
          (result, wm.tessera_replay_step))
    wm.tessera_replay_step = reshaped["seq"]          # what dragging the slider does
    pending = ui._REPLAY["pending"]
    ui._REPLAY["pending_since"] = 0.0                 # background Blender runs no timers: run the scrub now
    ui._scrub_timer()
    step_cube = next((o for o in replay_scene.objects if o.type == "MESH"), None)
    check("dragging the slider scrubs the replay scene", pending == reshaped["seq"]
          and ui._REPLAY["at"] == reshaped["seq"] and step_cube is not None and len(step_cube.data.vertices) == 12,
          (pending, ui._REPLAY["at"], step_cube and len(step_cube.data.vertices)))
    wm.tessera_replay_step = 10 ** 6                  # past the end: held at the last step
    check("the slider cannot go past the last step", wm.tessera_replay_step <= panel_steps[-1],
          wm.tessera_replay_step)
    ui._REPLAY["pending"] = None
    result = bpy.ops.tessera_recorder.replay_jump(where="LAST")
    check("Last Step replays everything and matches", result == {"FINISHED"} and ui._REPLAY["at"] == panel_steps[-1]
          and ui._REPLAY["summary"]["result"] == "matched", (result, ui._REPLAY["summary"].get("first_divergence")))
    result = bpy.ops.tessera_recorder.replay_last()
    check("Replay Last Session replays the session just recorded", result == {"FINISHED"}
          and os.path.normcase(ui._REPLAY["dir"]) == os.path.normcase(folder)
          and ui._REPLAY["summary"]["result"] == "matched" and len(bpy.data.scenes) == before_scenes + 1,
          (result, ui._REPLAY.get("error"), len(bpy.data.scenes)))

    # ---- 4. save the fully replayed scene
    executor.replay_session(bpy, folder, target="current")
    out = os.path.join(sandbox, "replayed.blend")
    bpy.ops.wm.save_as_mainfile(filepath=out, copy=True)
    check("replayed scene saved as .blend", os.path.isfile(out) and os.path.getsize(out) > 0)

    # ---- 5. recorder overhead on a representative small scene
    benchmark(rec, bpy, os.path.join(sandbox, "bench"), capture)


def main_inside():
    argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
    parser = argparse.ArgumentParser()
    parser.add_argument("--inside", action="store_true")
    parser.add_argument("--zip", required=True)
    parser.add_argument("--sandbox", required=True)
    args = parser.parse_args(argv)
    try:
        run_inside(args)
    except SystemExit as exc:
        check("sandbox guard", False, exc)
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        check("script ran to the end", False, traceback.format_exc()[-800:])
    passed = sum(1 for r in RESULTS if r["ok"])
    result = {"ok": bool(RESULTS) and passed == len(RESULTS), "passed": passed, "total": len(RESULTS),
              "failed": [r for r in RESULTS if not r["ok"]], "info": INFO}
    Path(args.sandbox, RESULT_NAME).write_text(json.dumps(result, indent=2, default=str), encoding="utf-8")
    print("E2E %s %d/%d" % ("PASS" if result["ok"] else "FAIL", passed, len(RESULTS)))


if __name__ == "__main__":
    if INSIDE:
        main_inside()
    else:
        sys.exit(outside())
