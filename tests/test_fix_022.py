"""Regression tests for Codex 0.2.1 review findings F1-F18 (closed in 0.2.2)."""
from __future__ import annotations

import json
import sys
import types
from pathlib import Path

import pytest

from tessera_recorder import blender_scene as bs
from tessera_recorder import redact, replay as rp, schema, validate, writer
from tessera_recorder.recorder import LIFECYCLE_RESERVE, RecordingBackpressureError, RecorderOptions, Recorder
from tessera_recorder.replay_blender import BlenderReplayer, ReplayAbort


def _make_writer(tmp_path, name="sess"):
    sdir = tmp_path / name
    sdir.mkdir(parents=True, exist_ok=True)
    meta = {
        "format": schema.FORMAT, "format_version": schema.FORMAT_VERSION,
        "session_id": "a" * 32, "started_utc": writer.utc_now_iso(),
        "scene": "Scene", "status": schema.RECORDING, "segments": [],
    }
    return writer.SessionWriter(sdir, meta)


# --- F1: bounded lifecycle admission under persistent write failure ---
def test_f1_pause_resume_bounded_under_write_failure(tmp_path):
    rec = Recorder()
    opts = RecorderOptions(max_pending_events=2, snapshot_on_start=False, snapshot_on_stop=False)
    rec.start(tmp_path, scene_name="Scene", options=opts)

    def boom(*_a, **_kw):
        raise OSError("disk full")

    rec.writer.emit = boom
    for i in range(2):
        rec.note("n%d" % i)
    with pytest.raises(RecordingBackpressureError):
        for _ in range(100):
            if rec.state == "recording":
                rec.pause()
            else:
                rec.resume()
    assert len(rec._pending) <= 2 + LIFECYCLE_RESERVE


# --- F2: validate.py malformed snapshot containers & required format-2 digest ---
def test_f2_validate_malformed_snapshot_containers_and_missing_v2_digest(tmp_path):
    w = _make_writer(tmp_path, "s1")
    snap_path = w.dir / "snapshots" / "s0.json"
    snap_path.parent.mkdir(parents=True, exist_ok=True)
    doc = {
        "format": schema.FORMAT, "kind": "snapshot", "session_id": w.meta["session_id"],
        "taken_utc": writer.utc_now_iso(), "geometry": False, "geometry_cap": 0,
        "objects": 1,
    }
    snap_path.write_text(json.dumps(doc), encoding="utf-8")
    w.emit("snapshot", {"file": "snapshots/s0.json", "sha256": writer.sha256_file(snap_path), "objects": 0})
    w.close()
    rep = validate.validate_session(w.dir)
    assert not rep.ok
    assert any("objects" in e for e in rep.errors)

    w2 = _make_writer(tmp_path, "s2")
    sp2 = w2.dir / "snapshots" / "s0.json"
    sp2.parent.mkdir(parents=True, exist_ok=True)
    doc2 = {
        "format": schema.FORMAT, "kind": "snapshot", "session_id": w2.meta["session_id"],
        "taken_utc": writer.utc_now_iso(), "geometry": False, "geometry_cap": 0,
        "objects": [{"name": "Cube", "type": "MESH", "modifiers": 1}],
    }
    sp2.write_text(json.dumps(doc2), encoding="utf-8")
    w2.emit("snapshot", {"file": "snapshots/s0.json", "sha256": writer.sha256_file(sp2), "objects": 1})
    w2.close()
    rep2 = validate.validate_session(w2.dir)
    assert not rep2.ok
    assert any("modifiers" in e for e in rep2.errors)
    assert any("scene_digest" in e for e in rep2.errors)


# --- F3: file:/// URI redaction and validator backstop ---
def test_f3_file_uri_redacted_and_detected():
    for sample in (
        "see file:///vault/private.txt now",
        "FILE://server/share/secret%20doc.txt",
        "encoded file%3A%2F%2F%2Fvault%2Fprivate.txt",
    ):
        cleaned, n = redact.redact_text(sample)
        assert n >= 1 and "private" not in cleaned and "secret" not in cleaned
        assert redact.contains_absolute_path(sample)


# --- F4: cumulative modifier stack evaluated geometry bound ---
def test_f4_cumulative_modifier_stack_refused_before_construction():
    stack = [
        {"name": "S1", "type": "SUBSURF", "settings": {"levels": 4, "render_levels": 4}},
        {"name": "S2", "type": "SUBSURF", "settings": {"levels": 4, "render_levels": 4}},
        {"name": "A1", "type": "ARRAY", "settings": {"count": 64}},
    ]
    assert all(rp.modifier_problem(m) is None for m in stack)
    prob = rp.modifier_stack_problem(8, stack, limit=250_000)
    assert prob is not None and "cumulative modifier stack" in prob


# --- F5: pre-mutation cross-scene linked object isolation ---
def test_f5_check_isolation_catches_object_linked_into_two_scenes():
    scene_replay = types.SimpleNamespace(name="Replay", objects=[], as_pointer=lambda: 1001)
    scene_user = types.SimpleNamespace(name="UserScene", objects=[], as_pointer=lambda: 1002)
    mesh_data = types.SimpleNamespace(as_pointer=lambda: 2001)
    shared_obj = types.SimpleNamespace(name="Cube", data=mesh_data, users_scene=[scene_replay, scene_user],
                                       material_slots=[], as_pointer=lambda: 3001)
    scene_replay.objects.append(shared_obj)
    scene_user.objects.append(shared_obj)
    fake_bpy = types.SimpleNamespace(data=types.SimpleNamespace(scenes=[scene_replay, scene_user], objects=[shared_obj]))
    replayer = object.__new__(BlenderReplayer)
    replayer.bpy = fake_bpy
    replayer.scene = scene_replay
    replayer._names = {3001: "Cube"}
    with pytest.raises(ReplayAbort, match="also linked into scene"):
        replayer._check_isolation()


# --- F6: geometry_problem boundary edges, duplicates, native range ---
def test_f6_geometry_problem_rejects_missing_boundary_edge_and_duplicates():
    doc = {
        "vertices": [0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0],
        "edges": [0, 1, 2, 0],
        "corners": [0, 1, 2],
        "face_starts": [0],
        "face_sizes": [3],
    }
    assert bs.geometry_problem(doc) == "face boundary edge is missing from edges"

    doc_dup_edge = dict(doc, edges=[0, 1, 1, 0, 1, 2, 2, 0])
    assert bs.geometry_problem(doc_dup_edge) == "duplicate edge in geometry"

    doc_huge = dict(doc, vertices=[1e35, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0], edges=[0, 1, 1, 2, 2, 0])
    assert "native-range" in (bs.geometry_problem(doc_huge) or "")


# --- F7: report destination preflight before scene mutation ---
def test_f7_report_preflight_refuses_inside_session_and_directory(tmp_path):
    sess = tmp_path / "sess"
    sess.mkdir()
    with pytest.raises(rp.ReplayRefused):
        rp.preflight_report_path(sess / "report.jsonl", session_dir=sess)
    target_dir = tmp_path / "existing_dir"
    target_dir.mkdir()
    with pytest.raises(rp.ReplayRefused):
        rp.preflight_report_path(target_dir)


# --- F9: coordinate-wise tolerance counterexample ---
def test_f9_distant_x_does_not_mask_y_discrepancy():
    a = [0.0, 0.0, 0.0, 10000.0, 0.0, 0.0]
    b = [0.0, 0.5, 0.0, 10000.0, 0.0, 0.0]
    assert bs.match_vertices(a, b, tolerance=1e-4) is None


# --- F11: multiplicity-preserving compare_scenes ---
def test_f11_compare_scenes_preserves_duplicate_redacted_names():
    rec = [
        {"name": "[REDACTED]", "type": "MESH", "location": [0, 0, 0]},
        {"name": "[REDACTED]", "type": "MESH", "location": [5, 0, 0]},
    ]
    rep = [
        {"name": "[REDACTED]", "type": "MESH", "location": [0, 0, 0]},
    ]
    diffs = bs.compare_scenes(rec, rep)
    assert any("count 2 != 1" in d for d in diffs)


# --- F18: impossible calendar timestamps rejected ---
def test_f18_writer_rejects_impossible_calendar_timestamp(tmp_path):
    assert writer.is_valid_utc_timestamp("2026-12-03T23:45:20.412Z")
    assert not writer.is_valid_utc_timestamp("2026-99-99T99:99:99Z")
    assert not writer.is_valid_utc_timestamp("2026-02-30T00:00:00Z")
    w = _make_writer(tmp_path, "s_ts")
    try:
        with pytest.raises(ValueError):
            w.emit("note", {"text": "hi"}, ts="2026-99-99T99:99:99Z")
    finally:
        w.close()
