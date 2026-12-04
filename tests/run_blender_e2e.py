#!/usr/bin/env python3
"""Run tests/blender_e2e.py in background Blender with a throwaway user profile.

Blender's user config, scripts, data-files and extensions folders are pointed
at a new temporary folder, Blender starts with --factory-startup (and
--offline-mode on 4.2+), the run is capped at five minutes, and the temporary
folder is deleted afterwards. Your own Blender add-ons, preferences and open
Blender windows are not touched. No window opens.

Usage:  python tests/run_blender_e2e.py --blender /path/to/blender [--zip dist/...zip]
        [--script tests/blender_ui_history_e2e.py]

The default script is tests/blender_e2e.py (install, folder order, scripted
session, clean uninstall). tests/blender_ui_history_e2e.py checks interface
capture through Blender's real operation history.
Exit code: 0 pass, 1 fail, 2 refused/bad setup, 3 timeout.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def blender_version(blender):
    out = subprocess.run([blender, "-b", "--factory-startup", "--version"], capture_output=True, text=True,
                         timeout=120)
    match = re.search(r"Blender (\d+)\.(\d+)(?:\.(\d+))?", out.stdout)
    if not match:
        raise SystemExit("could not read the Blender version from: %r" % out.stdout[:200])
    return tuple(int(x or 0) for x in match.groups())


def newest_zip():
    zips = sorted((ROOT / "dist").glob("tessera_session_recorder-*.zip"), key=lambda p: p.stat().st_mtime)
    if not zips:
        raise SystemExit("no zip in dist/; run: python build_zip.py")
    return zips[-1]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--blender", default=os.environ.get("BLENDER", "blender"))
    parser.add_argument("--zip", default=None)
    parser.add_argument("--script", default=str(ROOT / "tests" / "blender_e2e.py"))
    parser.add_argument("--timeout", type=int, default=300)
    parser.add_argument("--result", default=str(ROOT / "dist" / "blender_e2e_result.json"))
    parser.add_argument("--keep", action="store_true", help="keep the temporary folder for inspection")
    args = parser.parse_args(argv)

    zip_path = Path(args.zip) if args.zip else newest_zip()
    version = blender_version(args.blender)
    sandbox = Path(tempfile.mkdtemp(prefix="tessera-e2e-"))
    env = dict(os.environ)
    for kind in ("CONFIG", "SCRIPTS", "DATAFILES", "EXTENSIONS"):
        folder = sandbox / ("user_" + kind.lower())
        folder.mkdir()
        env["BLENDER_USER_" + kind] = str(folder)
    for name in ("TESSERA_RECORDINGS_DIR", "TESSERA_RECORDER_ACTOR", "PYTHONPATH", "PYTHONHOME"):
        env.pop(name, None)
    env["PYTHONNOUSERSITE"] = "1"

    command = [args.blender, "-b", "--factory-startup"]
    if version >= (4, 2, 0):
        command.append("--offline-mode")
    command += ["--python-exit-code", "1", "--python", str(Path(args.script).resolve()), "--",
                "--zip", str(zip_path.resolve()), "--sandbox", str(sandbox), "--result", args.result]
    print("Blender %s, zip %s" % (".".join(map(str, version)), zip_path.name))
    Path(args.result).parent.mkdir(parents=True, exist_ok=True)
    try:
        code = subprocess.run(command, env=env, timeout=args.timeout).returncode
    except subprocess.TimeoutExpired:
        print("TIMEOUT after %d s; Blender was stopped" % args.timeout)
        code = 3
    finally:
        if args.keep:
            print("kept", sandbox)
        else:
            shutil.rmtree(sandbox, ignore_errors=True)
    try:
        result = json.loads(Path(args.result).read_text(encoding="utf-8"))
        print("result: %s %d/%d checks" % ("PASS" if result["ok"] else "FAIL", result["passed"], result["total"]))
    except (OSError, ValueError, KeyError):
        print("no result file written")
    return code


if __name__ == "__main__":
    sys.exit(main())
