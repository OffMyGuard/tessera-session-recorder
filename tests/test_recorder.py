"""Whole sessions through the core Recorder with a dictionary scene: write, validate, summarize."""
import json

import pytest

from tessera_recorder import config, schema
from tessera_recorder.reader import iter_events, read_meta
from tessera_recorder.recorder import Recorder, RecorderOptions, resolve_default_actor
from tessera_recorder.summary import summarize_session
from tessera_recorder.validate import validate_session

CANARY = "api_key=" + "CANARY" + "9f8e7d6c5b4a"


def make(fake, **kw):
    return Recorder(scene_state=fake.state, operators=fake.operators, snapshot=fake.snapshot, **kw)


def events_of(folder):
    return list(iter_events(folder))


def test_full_session_human_and_agent(tmp_path, fake_scene):
    fake_scene.add("Cube")
    rec = make(fake_scene)
    folder = rec.start(tmp_path, scene_name="Scene", blend_name="C:/Users/zed/work/robot.blend", owner="Sam")
    assert folder.parent == tmp_path and folder.name.endswith("_Scene")
    assert read_meta(folder)["status"] == "recording"

    # a person adds a sphere from the menu
    fake_scene.run_ui_operator("mesh.primitive_uv_sphere_add", "UV Sphere", {"radius": 1.0, "filepath": "x"})
    fake_scene.add("Sphere")
    rec.tick()
    rec.tick()  # selection settles on the second look

    # an agent moves and scales the cube
    with rec.agent_step("bot", code="import bpy\n" + CANARY, note="tidy up " + CANARY):
        fake_scene.obj("Cube")["location"] = [2.0, 0.0, 0.0]
        fake_scene.obj("Cube")["scale"] = [1.5, 1.5, 1.5]
    rec.note("looks good")
    rec.record_history("undo")
    rec.record_file_saved("C:/Users/zed/work/robot.blend")
    path = rec.stop()
    assert path == folder and rec.state == "off"

    report = validate_session(folder)
    assert report.ok, report.errors
    meta = read_meta(folder)
    assert meta["status"] == "complete" and meta["blend_name"] == "robot.blend" and meta["owner"] == "Sam"
    assert meta["event_count"] == len(events_of(folder))

    evs = events_of(folder)
    assert [e["seq"] for e in evs] == list(range(len(evs)))
    assert evs[0]["type"] == "session_start" and evs[-1]["type"] == "session_stop"
    op = next(e for e in evs if e["type"] == "operator")
    assert op["actor"] == "human" and op["attribution"] == "inferred" and op["via"] == "operator"
    assert op["data"]["id"] == "mesh.primitive_uv_sphere_add" and op["data"]["params"] == {"radius": 1.0}
    added = next(e for e in evs if e["type"] == "object_added")
    assert added["actor"] == "human" and added["data"]["object"] == "Sphere"
    moved = next(e for e in evs if e["type"] == "transform_changed")
    assert moved["actor"] == "agent" and moved["agent"] == "bot" and moved["attribution"] == "explicit"
    assert moved["step"] == 1 and set(moved["data"]["changed"]) == {"location", "scale"}
    start = next(e for e in evs if e["type"] == "agent_step_start")
    end = next(e for e in evs if e["type"] == "agent_step_end")
    assert start["data"]["code_chars"] > 0 and len(start["data"]["code_sha256"]) == 64
    assert "code_file" not in start["data"]
    assert end["data"]["ok"] is True and end["data"]["events"] == 1
    assert {e["type"] for e in evs} >= {"snapshot", "note", "undo", "file_saved", "selection_changed"}

    text = "".join(p.read_text("utf-8") for p in folder.rglob("*") if p.is_file())
    assert "CANARY" not in text and "zed" not in text and "import bpy" not in text

    summary = summarize_session(folder)
    assert summary["by_actor"]["agent"] >= 3 and summary["by_actor"]["human"] >= 2
    assert summary["agents"]["bot"] >= 3 and summary["agent_steps"] == 1
    assert summary["top_operators"] == [["mesh.primitive_uv_sphere_add", 1]]


def test_agent_code_is_stored_only_when_enabled_and_redacted(tmp_path, fake_scene):
    rec = make(fake_scene)
    rec.start(tmp_path, options=RecorderOptions(store_agent_code=True))
    with rec.agent_step("bot", code="x = 1\n" + CANARY):
        pass
    with rec.agent_step("bot", code="x = 1\n" + CANARY):  # same code: stored once
        pass
    folder = rec.stop()
    files = list((folder / "agent_code").iterdir())
    assert len(files) == 1
    body = files[0].read_text("utf-8")
    assert "x = 1" in body and "CANARY" not in body
    assert validate_session(folder).ok


def test_pause_resume_skips_changes_while_paused(tmp_path, fake_scene):
    fake_scene.add("Cube")
    rec = make(fake_scene)
    folder = rec.start(tmp_path)
    assert rec.pause() and read_meta(folder)["status"] == "paused"
    fake_scene.obj("Cube")["location"] = [9.0, 9.0, 9.0]
    assert rec.tick(settle=False) == [] and rec.poll() == []
    assert rec.resume()
    fake_scene.obj("Cube")["location"] = [1.0, 0.0, 0.0]
    rec.poll()
    rec.stop()
    moves = [e for e in events_of(folder) if e["type"] == "transform_changed"]
    assert len(moves) == 1
    assert moves[0]["data"]["before"]["location"] == [9.0, 9.0, 9.0]
    assert moves[0]["data"]["after"]["location"] == [1.0, 0.0, 0.0]
    assert validate_session(folder).ok


def test_stop_while_paused_closes_open_agent_steps(tmp_path, fake_scene):
    rec = make(fake_scene)
    folder = rec.start(tmp_path)
    rec.begin_agent("bot")
    rec.pause()
    rec.stop()
    evs = events_of(folder)
    end = next(e for e in evs if e["type"] == "agent_step_end")
    assert end["data"]["ok"] is None and end["data"]["closed_by"] == "stop"
    assert sum(1 for e in evs if e["type"] == "snapshot") == 1  # no final snapshot while paused
    assert validate_session(folder).ok


def test_nothing_is_recorded_when_off(tmp_path, fake_scene):
    rec = make(fake_scene)
    assert rec.tick() == [] and rec.note("x") is None and rec.snapshot() is None
    with rec.agent_step("bot"):
        pass
    assert rec.stop() is None
    assert list(tmp_path.iterdir()) == []


def test_scene_errors_do_not_split_the_session(tmp_path, fake_scene):
    rec = make(fake_scene)
    folder = rec.start(tmp_path)
    session_id = rec.session_id
    fake_scene.fail_scene = True
    for _ in range(30):
        rec.tick()
    fake_scene.fail_scene = False
    fake_scene.add("Late")
    rec.poll()
    assert rec.session_id == session_id
    rec.stop()
    evs = events_of(folder)
    errors = [e for e in evs if e["type"] == "recorder_error"]
    assert len(errors) == 20 and errors[0]["data"] == {"where": "scene", "error": "RuntimeError"}
    assert any(e["type"] == "object_added" for e in evs)
    assert len(list(tmp_path.iterdir())) == 1
    assert validate_session(folder).ok


def test_segments_rotate_and_validate(tmp_path, fake_scene):
    rec = make(fake_scene)
    folder = rec.start(tmp_path, options=RecorderOptions(max_segment_bytes=2048))
    for i in range(60):
        rec.note("note number %d" % i)
    rec.stop()
    meta = read_meta(folder)
    assert len(meta["segments"]) > 2
    report = validate_session(folder)
    assert report.ok, report.errors
    assert report.stats["events"] == meta["event_count"]


def test_tampering_is_detected(tmp_path, fake_scene):
    rec = make(fake_scene)
    folder = rec.start(tmp_path)
    rec.note("original")
    rec.stop()
    seg = folder / "events-0000.jsonl"
    seg.write_text(seg.read_text("utf-8").replace("original", "edited!!"), "utf-8")
    report = validate_session(folder)
    assert not report.ok and any("changed after" in e for e in report.errors)


def test_crash_leaves_a_readable_session(tmp_path, fake_scene):
    rec = make(fake_scene)
    folder = rec.start(tmp_path)
    rec.note("before crash")
    with open(folder / "events-0000.jsonl", "ab") as stream:
        stream.write(b'{"seq": 3, "t": 1.0, "ts')  # torn last line
    report = validate_session(folder)
    assert report.ok, report.errors
    assert any("not stopped cleanly" in w for w in report.warnings)
    assert any("incomplete last line" in w for w in report.warnings)
    rec.writer._stream.close()  # simulate the process dying: no stop, no hashes


def test_validator_catches_bad_events(tmp_path, fake_scene):
    rec = make(fake_scene)
    folder = rec.start(tmp_path)
    rec.note("x")
    rec.stop()
    seg = folder / "events-0000.jsonl"
    lines = seg.read_text("utf-8").splitlines()
    bad = json.loads(lines[1])
    bad["seq"] = 7
    bad["actor"] = "robot"
    bad["data"] = {"text": "C:/Users/someone/private/file.txt"}
    del bad["via"]
    lines[1] = json.dumps(bad)
    seg.write_text("\n".join(lines) + "\n", "utf-8")
    report = validate_session(folder)
    joined = " | ".join(report.errors)
    assert "missing 'via'" in joined


def test_privacy_check_in_validator(tmp_path, fake_scene):
    rec = make(fake_scene)
    folder = rec.start(tmp_path)
    rec.stop()
    seg = folder / "events-0000.jsonl"
    lines = seg.read_text("utf-8").splitlines()
    event = json.loads(lines[0])
    event["data"]["scene"] = "/home/someone/secret"
    lines[0] = json.dumps(event)
    seg.write_text("\n".join(lines) + "\n", "utf-8")
    assert any("home folder" in e for e in validate_session(folder).errors)


def test_custom_events(tmp_path, fake_scene):
    rec = make(fake_scene)
    folder = rec.start(tmp_path)
    rec.record_event("x_review", {"score": 4})
    with pytest.raises(ValueError):
        rec.record_event("operator", {})
    rec.stop()
    report = validate_session(folder)
    assert report.ok and not any("unknown event type" in w for w in report.warnings)


def test_default_actor_rules(monkeypatch):
    assert resolve_default_actor({}, background=False) == {"actor": "human", "agent": None, "attribution": "inferred"}
    assert resolve_default_actor({}, background=True)["agent"] == "background-script"
    assert resolve_default_actor({config.ENV_ACTOR: "agent:Builder Bot"}) == \
        {"actor": "agent", "agent": "Builder Bot", "attribution": "explicit"}
    assert resolve_default_actor({config.ENV_ACTOR: "human"})["attribution"] == "explicit"
    assert resolve_default_actor({config.ENV_ACTOR: "robot"})["actor"] == "unknown"


def test_env_actor_applies_to_ui_operators(tmp_path, fake_scene, monkeypatch):
    monkeypatch.setenv(config.ENV_ACTOR, "agent:driver")
    rec = make(fake_scene)
    folder = rec.start(tmp_path)
    fake_scene.run_ui_operator("object.delete", "Delete", {})
    rec.tick()
    rec.stop()
    op = next(e for e in events_of(folder) if e["type"] == "operator")
    assert (op["actor"], op["agent"], op["attribution"]) == ("agent", "driver", "explicit")


def test_own_operators_are_not_recorded(tmp_path, fake_scene):
    rec = make(fake_scene)
    folder = rec.start(tmp_path)
    fake_scene.run_ui_operator(schema.OWN_OPERATOR_PREFIX + "snapshot", "Take Snapshot", {})
    rec.tick()
    rec.stop()
    assert not any(e["type"] == "operator" for e in events_of(folder))


def test_unwritable_root_leaves_recorder_off(tmp_path, fake_scene):
    blocker = tmp_path / "file"
    blocker.write_text("x", "utf-8")
    rec = make(fake_scene)
    with pytest.raises(config.RecordingsDirError):
        rec.start(blocker)
    assert rec.state == "off"


def test_snapshot_geometry_option(tmp_path, fake_scene):
    fake_scene.add("Cube")
    rec = make(fake_scene)
    folder = rec.start(tmp_path, options=RecorderOptions(snapshot_geometry=True))
    rec.stop()
    snap = json.loads((folder / "snapshots" / "0000.json").read_text("utf-8"))
    assert snap["kind"] == "snapshot" and snap["geometry"] is True
    assert snap["objects"][0]["geometry"]["faces"] == [[0, 1, 2]]
    assert validate_session(folder).ok


def test_start_creates_a_missing_recordings_folder(tmp_path, fake_scene):
    rec = make(fake_scene)
    folder = rec.start(tmp_path / "new" / "nested")
    rec.stop()
    assert folder.parent == tmp_path / "new" / "nested"
    assert validate_session(folder).ok
