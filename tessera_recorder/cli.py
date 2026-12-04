"""Command line: python -m tessera_recorder {validate,summarize,explain,where,list,replay}."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path

from . import config
from .explain import explain_session, format_trace_markdown
from .reader import find_sessions, read_meta
from .summary import format_summary, summarize_session
from .validate import validate_session
from .version import __version__


def _print_json(value):
    print(json.dumps(value, indent=2, ensure_ascii=False, sort_keys=False))


def _config_dirs(args):
    dirs = list(args.config_dir or [])
    if not dirs and os.environ.get("BLENDER_USER_CONFIG"):
        dirs.append(os.environ["BLENDER_USER_CONFIG"])
    return dirs


def cmd_validate(args):
    target = Path(args.session_dir)
    if not target.is_dir():
        print("error: not a folder: %s" % target, file=sys.stderr)
        return 2
    report = validate_session(target)
    if args.json:
        _print_json(report.to_dict())
    else:
        print("%s  %s" % ("VALID" if report.ok else "INVALID", target))
        stats = report.stats
        if stats:
            print("  events %d, segments %d, snapshots %d, status %s"
                  % (stats["events"], stats["segments"], stats["snapshots"], stats["status"]))
        for message in report.errors[:50]:
            print("  error:   " + message)
        if len(report.errors) > 50:
            print("  ... %d more errors" % (len(report.errors) - 50))
        for message in report.warnings[:20]:
            print("  warning: " + message)
    return 0 if report.ok else 1


def cmd_summarize(args):
    target = Path(args.session_dir)
    try:
        summary = summarize_session(target)
    except (OSError, ValueError) as exc:
        print("error: cannot read session at %s (%s)" % (target, type(exc).__name__), file=sys.stderr)
        return 2
    if args.json:
        _print_json(summary)
    else:
        print(format_summary(summary))
    return 0


def cmd_explain(args):
    target = Path(args.session_dir)
    try:
        trace = explain_session(target)
        if args.json:
            _print_json(trace)
        else:
            print(format_trace_markdown(trace, max_steps=args.max_steps))
    except (OSError, ValueError, TypeError, OverflowError) as exc:
        print("error: cannot explain session at %s (%s)" % (target, type(exc).__name__), file=sys.stderr)
        return 2
    return 0


def cmd_where(args):
    try:
        location = config.resolve_recordings_dir(args.preference, os.environ, _config_dirs(args))
    except config.RecordingsDirError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 1
    if args.json:
        _print_json({"path": str(location.path), "source": location.source, "detail": location.detail,
                     "exists": location.path.is_dir()})
    else:
        print("Recordings folder: %s" % location.path)
        print("Set by:            %s" % config.SOURCE_LABELS.get(location.source, location.source))
        if location.source == config.SOURCE_CONFIG:
            print("Config file:       %s" % location.detail)
        if not location.path.is_dir():
            print("(the folder does not exist yet; it is created when recording starts)")
    return 0


def cmd_list(args):
    if args.root:
        root = Path(args.root)
    else:
        try:
            root = config.resolve_recordings_dir(None, os.environ, _config_dirs(args)).path
        except config.RecordingsDirError as exc:
            print("error: %s" % exc, file=sys.stderr)
            return 1
    sessions = find_sessions(root)
    rows = []
    for folder in sessions:
        try:
            meta = read_meta(folder)
        except (OSError, ValueError):
            meta = {}
        rows.append({"folder": folder.name, "status": meta.get("status"),
                     "events": meta.get("event_count"), "scene": meta.get("scene"),
                     "started_utc": meta.get("started_utc")})
    if args.json:
        _print_json({"root": str(root), "sessions": rows})
    else:
        print("%d session(s) in %s" % (len(rows), root))
        for row in rows:
            print("  %-40s %-10s %6s events" % (row["folder"], row["status"], row["events"]))
    return 0


def _replay_report_path(args, session_dir):
    if args.report:
        return Path(args.report)
    base = Path(args.out).with_suffix("") if args.out else Path.cwd() / session_dir.name
    return base.parent / (base.name + ".replay.jsonl")


def _print_replay(summary, as_json, extra=None):
    if as_json:
        _print_json(dict(summary, **(extra or {})))
        return
    first = summary.get("first_divergence")
    print("Replay %s: %s" % (summary.get("session"), summary.get("result")))
    print("  steps %d (ok %d, diverged %d, skipped %d, planned %d), operators executed %d"
          % (summary["steps"], summary["ok"], summary["diverged"], summary["skipped"], summary["planned"],
             summary["operators_executed"]))
    print("  snapshots matched %d of %d" % (summary["snapshots_matched"], summary["snapshots_checked"]))
    if first:
        print("  first divergence: step %s (%s): %s" % (first["seq"], first["type"], first.get("reason")))
    if summary.get("skipped_by_class"):
        print("  skipped: " + ", ".join("%s %d" % item for item in summary["skipped_by_class"].items()))
    if summary.get("report"):
        print("  report: %s" % summary["report"])


def cmd_replay(args):
    from . import replay as rp

    session_dir = Path(args.session_dir)
    try:
        session = rp.Session.load(session_dir)
    except rp.ReplayRefused as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    if args.until_step is not None and args.until_step < 0:
        print("error: --until-step must be 0 or more", file=sys.stderr)
        return 2
    report_path = _replay_report_path(args, session_dir)
    if rp._inside(report_path, session.path) or (args.out and rp._inside(args.out, session.path)):
        print("error: the report and the replayed .blend must not be written inside the session folder",
              file=sys.stderr)
        return 2
    if args.dry_run:
        rows, summary = rp.dry_run(session, args.until_step)
        summary["report"] = str(rp.write_report(report_path, rows, summary, session.path))
        _print_replay(summary, args.json)
        return 0
    try:
        from . import launch
    except ImportError:
        print("error: the Blender replay launcher is only in the source package. Inside Blender use the "
              "Tessera panel's Replay Session button, or run with --dry-run here.", file=sys.stderr)
        return 2
    if args.out and Path(args.out).exists():
        print("error: %s already exists; the replay never overwrites a file" % args.out, file=sys.stderr)
        return 2
    start_blend = args.start_blend
    if start_blend:
        expected = session.meta.get("blend_sha256")
        actual = hashlib.sha256(Path(start_blend).read_bytes()).hexdigest() if Path(start_blend).is_file() else None
        if actual is None or actual != expected:
            print("error: --start-blend is not the file this session started from (its sha256 differs from "
                  "the recorded blend_sha256)", file=sys.stderr)
            return 2
    blender = args.blender or os.environ.get("TESSERA_RECORDER_BLENDER")
    try:
        code, result = launch.run_replay(blender, session.path, report_path, until_step=args.until_step,
                                         out=args.out, start_blend=start_blend, timeout=args.timeout,
                                         max_memory_mb=args.max_memory_mb,
                                         max_system_ram_percent=args.max_system_ram_percent,
                                         keep_sandbox=args.keep_sandbox)
    except launch.LaunchRefused as exc:
        print("error: %s" % exc, file=sys.stderr)
        return launch.EXIT_REFUSED
    summary = result.pop("summary")
    if summary is None or summary.get("error"):
        problem = (summary or {}).get("error") or "Blender ended without a replay summary"
        if result.get("killed"):
            problem = "Blender was stopped by the watchdog (%s limit)" % result["killed"]
        if args.json:
            _print_json(dict(result, error=problem))
        else:
            print("error: %s" % problem, file=sys.stderr)
            for line in result.get("log_tail") or []:
                print("  | " + line, file=sys.stderr)
        return code
    run = {k: result[k] for k in ("blender", "peak_memory_mb", "elapsed_s", "system_ram_percent_before")}
    _print_replay(summary, args.json, {"run": run})
    if not args.json:
        print("  Blender: peak memory %.0f MB, %.1f s" % (run["peak_memory_mb"], run["elapsed_s"]))
    return code


def build_parser():
    parser = argparse.ArgumentParser(
        prog="python -m tessera_recorder",
        description="Validate and inspect Tessera session recordings (local files only).")
    parser.add_argument("--version", action="version", version="%(prog)s " + __version__)
    sub = parser.add_subparsers(dest="command")
    sub.required = True

    p = sub.add_parser("validate", help="check a session folder against the format")
    p.add_argument("session_dir")
    p.add_argument("--json", action="store_true", help="print a JSON report")
    p.set_defaults(func=cmd_validate)

    p = sub.add_parser("summarize", help="print an overview of a session folder")
    p.add_argument("session_dir")
    p.add_argument("--json", action="store_true", help="print JSON")
    p.set_defaults(func=cmd_summarize)

    p = sub.add_parser("explain", help="print an agent-readable step trace with mesh diffs and face-extrusion provenance")
    p.add_argument("session_dir")
    p.add_argument("--json", action="store_true", help="print structured JSON trace")
    p.add_argument("--max-steps", type=int, default=120, help="maximum steps shown in Markdown output (default 120)")
    p.set_defaults(func=cmd_explain)

    p = sub.add_parser("where", help="show which recordings folder would be used, and why")
    p.add_argument("--preference", default=None, help="simulate the add-on preference value")
    p.add_argument("--config-dir", action="append", help="folder holding tessera_recorder.toml/.json "
                   "(default: $BLENDER_USER_CONFIG if set)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_where)

    p = sub.add_parser("list", help="list sessions in a recordings folder")
    p.add_argument("root", nargs="?", help="recordings folder (default: the resolved one)")
    p.add_argument("--config-dir", action="append")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_list)

    # The add-on zip leaves out the Blender launcher (launch.py), so there replay is --dry-run only and
    # the launcher's options are hidden from --help (they are still accepted, and refused with a reason).
    launcher = Path(__file__).with_name("launch.py").is_file()

    def source_only(text):
        return text if launcher else argparse.SUPPRESS

    if launcher:
        replay_help = "replay a session in a background Blender and compare every snapshot"
        replay_description = ("Replay a recorded session step by step in ONE background Blender "
                              "(-b --factory-startup, temporary profile) and write a JSON Lines report. Exit "
                              "codes: 0 matched, 1 diverged, 2 refused, 3 time limit, 4 memory limit, 5 Blender "
                              "error.")
    else:
        replay_help = "plan a replay without Blender (--dry-run); replay itself runs in Blender's Replay panel"
        replay_description = ("Classify every step of a recorded session as a replay would (--dry-run) and write "
                              "a JSON Lines report. This copy is the add-on: it does not start Blender. To "
                              "replay, use Sidebar > Recorder > Replay in Blender.")
    p = sub.add_parser("replay", help=replay_help, description=replay_description)
    p.add_argument("session_dir")
    p.add_argument("--blender", help=source_only("Blender executable (default: $TESSERA_RECORDER_BLENDER)"))
    p.add_argument("--out", help=source_only("save the replayed scene as this .blend (never overwrites)"))
    p.add_argument("--until-step", type=int, default=None, metavar="N",
                   help="stop after the event with sequence number N (scrub)")
    p.add_argument("--report", help="report file (default: <out or session name>.replay.jsonl here)")
    p.add_argument("--start-blend", help=source_only("start from this .blend instead of rebuilding the first "
                                                     "snapshot; its sha256 must equal the recorded blend_sha256"))
    p.add_argument("--timeout", type=float, default=300.0,
                   help=source_only("seconds before Blender is stopped (300)"))
    p.add_argument("--max-memory-mb", type=int, default=4096, help=source_only("Blender memory limit in MB (4096)"))
    p.add_argument("--max-system-ram-percent", type=float, default=85.0,
                   help=source_only("do not start Blender when the computer's memory use is above this (85)"))
    p.add_argument("--keep-sandbox", action="store_true",
                   help=source_only("keep the temporary Blender profile folder"))
    p.add_argument("--dry-run", action="store_true", help="plan only: classify every step, no Blender")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_replay)
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    return args.func(args)
