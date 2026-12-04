"""Runs inside a background Blender started by launch.py. Source-only (not in the add-on zip).

    blender -b --factory-startup [start.blend] --python blender_runner.py -- job.json

job.json: package_root, session, report, until_step, out, start_blend.
Prints one line ``TESSERA_REPLAY_SUMMARY {json}`` with the replay summary
(or {"error": ..., "refused": bool}).
"""
import json
import sys
import traceback
from pathlib import Path

PREFIX = "TESSERA_REPLAY_SUMMARY "


def _emit(value):
    sys.stdout.write(PREFIX + json.dumps(value, ensure_ascii=True, allow_nan=False) + "\n")
    sys.stdout.flush()


def main():
    argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
    if len(argv) != 1:
        _emit({"error": "usage: blender ... --python blender_runner.py -- job.json", "refused": True})
        return
    job = json.loads(Path(argv[0]).read_text(encoding="utf-8"))
    sys.path.insert(0, job["package_root"])
    import bpy  # noqa: E402  (Blender only)

    from tessera_recorder import replay as rp
    from tessera_recorder.redact import redact_text
    from tessera_recorder.replay_blender import replay_session

    try:
        session = rp.Session.load(job["session"])
        replayer = replay_session(bpy, session, until_step=job.get("until_step"), target="current",
                                  report_path=job["report"], rebuild=not job.get("start_blend"))
        summary = dict(replayer.summary)
        out = job.get("out")
        if out:
            if Path(out).exists():
                raise rp.ReplayRefused("%s already exists; the replay never overwrites a file" % Path(out).name)
            if rp._inside(out, session.path):
                raise rp.ReplayRefused("the replayed .blend must not be saved inside the session folder")
            bpy.ops.wm.save_as_mainfile(filepath=out, check_existing=False, copy=True)
            summary["saved"] = Path(out).name
        _emit(summary)
    except rp.ReplayRefused as exc:
        _emit({"error": redact_text(str(exc))[0], "refused": True})
    except Exception as exc:  # noqa: BLE001  report every failure as one line, then exit
        text = "%s: %s" % (type(exc).__name__, exc)
        _emit({"error": redact_text(text[:400])[0], "refused": False,
               "trace": redact_text(traceback.format_exc()[-1500:])[0]})


main()
