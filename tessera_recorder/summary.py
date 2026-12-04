"""Human-readable overview of a session."""
from __future__ import annotations

from collections import Counter
from pathlib import Path

from .reader import iter_events, read_meta

_OBJECT_EVENTS = ("object_added", "object_removed", "transform_changed", "mesh_changed",
                  "materials_changed", "parent_changed")


def summarize_session(session_dir, top=15):
    session_dir = Path(session_dir)
    meta = read_meta(session_dir)
    by_type, by_actor, agents, operators = Counter(), Counter(), Counter(), Counter()
    objects, steps = set(), set()
    duration = 0.0
    count = 0
    problems = []
    for event in iter_events(session_dir, problems=problems):
        count += 1
        etype = event.get("type")
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        by_type[etype] += 1
        by_actor[event.get("actor")] += 1
        if event.get("actor") == "agent":
            agents[event.get("agent") or "agent"] += 1
        if isinstance(event.get("t"), (int, float)):
            duration = max(duration, float(event["t"]))
        if etype == "operator":
            operators[data.get("id")] += 1
        if etype in _OBJECT_EVENTS and isinstance(data.get("object"), str):
            objects.add(data["object"])
        if etype == "object_renamed" and isinstance(data.get("to"), str):
            objects.add(data["to"])
        if etype == "agent_step_start" and isinstance(data.get("step"), int):
            steps.add(data["step"])
    return {
        "session_id": meta.get("session_id"),
        "status": meta.get("status"),
        "scene": meta.get("scene"),
        "blend_name": meta.get("blend_name"),
        "owner": meta.get("owner") or None,
        "started_utc": meta.get("started_utc"),
        "ended_utc": meta.get("ended_utc"),
        "recorder_version": (meta.get("recorder") or {}).get("version"),
        "host": meta.get("host"),
        "duration_seconds": round(duration, 3),
        "events": count,
        "by_type": dict(by_type.most_common()),
        "by_actor": dict(by_actor.most_common()),
        "agents": dict(agents.most_common()),
        "agent_steps": len(steps),
        "top_operators": [[op, n] for op, n in operators.most_common(top)],
        "objects_touched": len(objects),
        "objects_touched_names": sorted(objects)[:50],
        "snapshots": by_type.get("snapshot", 0),
        "segments": len(meta.get("segments") or []),
        "warnings": _warnings(meta, problems),
    }


def _warnings(meta, problems):
    """Notices a reader needs before trusting the counts above."""
    notes = []
    if problems:
        shown = "; ".join(problems[:5]) + ("; ..." if len(problems) > 5 else "")
        notes.append("%d line(s) could not be read and are not counted (%s). Run validate." % (len(problems), shown))
    status = meta.get("status")
    if status != "complete":
        notes.append("status %r: the session is still recording or paused, or was not stopped cleanly" % status)
    return notes


def format_summary(summary):
    minutes, seconds = divmod(int(summary["duration_seconds"]), 60)
    lines = [
        "Session   %s" % summary["session_id"],
        "Status    %s" % summary["status"],
        "Scene     %s%s" % (summary["scene"], ("  (%s)" % summary["blend_name"]) if summary["blend_name"] else ""),
        "Started   %s" % summary["started_utc"],
        "Duration  %dm %02ds" % (minutes, seconds),
        "Events    %d" % summary["events"],
    ]
    if summary["by_actor"]:
        lines.append("Actors    " + ", ".join("%s %d" % kv for kv in summary["by_actor"].items()))
    if summary["agents"]:
        lines.append("Agents    " + ", ".join("%s %d" % kv for kv in summary["agents"].items()))
    if summary["agent_steps"]:
        lines.append("Steps     %d agent steps" % summary["agent_steps"])
    lines.append("Objects   %d touched" % summary["objects_touched"])
    if summary["top_operators"]:
        lines.append("Top operations:")
        lines.extend("  %4d  %s" % (n, op) for op, n in summary["top_operators"])
    lines.append("By type:")
    lines.extend("  %4d  %s" % (n, t) for t, n in summary["by_type"].items())
    for note in summary.get("warnings") or ():
        lines.append("Warning: " + note)
    return "\n".join(lines)
