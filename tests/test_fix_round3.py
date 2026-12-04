"""Regression tests for the Codex round-3 re-review (REVIEW.md, 3 Dec 2026): N1-N11.

Each test is named after the finding it closes. Session tampering in the
validator tests rewrites files and then recomputes the editable hashes, as an
attacker could, so that only the targeted defect is left for the validator.
"""
import hashlib
import json
import os

import pytest

from tessera_recorder.reader import iter_events, loads_strict, read_meta
from tessera_recorder.recorder import (
    Recorder,
    RecorderOptions,
    RecordingBackpressureError,
    RecordingWriteError,
)
from tessera_recorder.redact import REDACTED, contains_absolute_path, redact_text
from tessera_recorder.validate import validate_session
from tessera_recorder.writer import SessionWriter, UnsafePathError

from test_addon_fake_bpy import addon  # noqa: F401  (pytest fixture)


def make(fake, **kw):
    return Recorder(scene_state=fake.state, operators=fake.operators, snapshot=fake.snapshot, **kw)


def quiet():
    return RecorderOptions(snapshot_on_start=False, snapshot_on_stop=False)


def all_text(folder):
    return folder.name + "\n" + "\n".join(p.read_text("utf-8") for p in sorted(folder.rglob("*")) if p.is_file())


class Flaky:
    """Wraps a writer method so it fails while ``failures`` is above zero."""

    def __init__(self, real, failures=10 ** 6):
        self.real, self.failures, self.calls = real, failures, 0

    def __call__(self, *args, **kwargs):
        self.calls += 1
        if self.failures > 0:
            self.failures -= 1
            raise OSError(28, "No space left on device")
        return self.real(*args, **kwargs)


# ------------------------------------------------------------ N1 single-component paths

@pytest.mark.parametrize("text", ["/private.txt", "see /private.txt now", "/etc", "/root", "open /x.json"])
def test_n1_single_component_absolute_paths_are_redacted(text):
    out, count = redact_text(text)
    assert count >= 1 and "private.txt" not in out and "/root" not in out and "/etc" not in out
    assert contains_absolute_path(text)


def test_n1_blend_basename_exception_and_ordinary_slashes_are_kept():
    assert redact_text("/scene.blend") == ("scene.blend", 1)
    for text in ("a/b", "Add/Remove", "ratio 16/9", "geometry/0123456789abcdef.json", "Move / Scale"):
        assert redact_text(text) == (text, 0), text


def test_n1_exact_one_component_home_is_redacted(monkeypatch):
    monkeypatch.setenv("HOME", "/root")
    monkeypatch.setenv("USERPROFILE", "/root")
    assert "/root" not in redact_text("home is /root")[0]
    assert "/root" not in redact_text("/root")[0]


def test_n1_paths_never_reach_notes_keys_snapshots_or_stored_code(tmp_path, fake_scene, monkeypatch):
    monkeypatch.setenv("HOME", "/root")
    fake_scene.add("/private.txt")
    rec = make(fake_scene)
    folder = rec.start(tmp_path, options=RecorderOptions(store_agent_code=True))
    rec.note("look at /private.txt and /root")
    rec.record_event("x_custom", {"/private.txt": 1, "where": "/root"})
    with rec.agent_step("bot", code="open('/private.txt')\nprint('/root')"):
        pass
    rec.snapshot()
    rec.stop()
    text = all_text(folder)
    assert "private.txt" not in text and "/root" not in text
    assert (folder / "agent_code").is_dir()
    report = validate_session(folder)
    assert report.ok, report.errors


# -------------------------------------------------------------- N2 metadata recovery

def test_n2_persistent_metadata_failure_stays_one_pending_failure(tmp_path, fake_scene):
    rec = make(fake_scene)
    folder = rec.start(tmp_path, options=quiet())
    meta = Flaky(rec.writer.write_meta)
    rec.writer.write_meta = meta
    rec.pause()                                   # a status change: session.json must be rewritten
    assert rec.is_failing
    events_before = len(list(iter_events(folder)))
    for _ in range(5):
        rec.tick()                                # paused: retries only
    assert rec.is_failing and rec.errors == 6 and meta.calls == 6
    assert len(list(iter_events(folder))) == events_before   # nothing announced, no recursion
    assert not any(e["type"] == "recorder_error" for e in iter_events(folder))
    meta.failures = 0
    rec.tick()
    assert not rec.is_failing and rec.pending_events == 0
    gaps = [e for e in iter_events(folder) if e["type"] == "recorder_error"]
    assert len(gaps) == 1 and gaps[0]["data"]["failed_attempts"] == 6
    assert read_meta(folder)["status"] == "paused"
    rec.resume()
    rec.stop()
    assert validate_session(folder).ok


def test_n2_rollover_metadata_failure_is_repaired_before_events_go_on(tmp_path, fake_scene):
    rec = make(fake_scene)
    options = quiet()
    options.max_segment_bytes = 1024
    folder = rec.start(tmp_path, options=options)
    real = rec.writer.write_meta
    state = {"fired": False}

    def fail_once_at_rollover():
        if len(rec.writer.meta["segments"]) > 1 and not state["fired"]:
            state["fired"] = True
            raise OSError(5, "I/O error")
        return real()

    rec.writer.write_meta = fail_once_at_rollover
    for index in range(40):
        rec.note("note %02d %s" % (index, "x" * 40))
    assert state["fired"] and rec.pending_events == 0
    # A crash now: a reader must find every written event through session.json alone.
    meta = read_meta(folder)
    assert len(meta["segments"]) > 1
    written = list(iter_events(folder))
    assert len(written) == rec.writer.seq
    assert [e["seq"] for e in written] == list(range(len(written)))
    rec.stop()
    assert validate_session(folder).ok


# ------------------------------------------------------- N3 stopping and paused recovery

def test_n3_failed_stop_is_visible_and_finishes_by_itself(tmp_path, fake_scene):
    rec = make(fake_scene)
    folder = rec.start(tmp_path, options=quiet())
    flaky = Flaky(rec.writer.emit)
    rec.writer.emit = flaky
    rec.note("keep me")
    with pytest.raises(RecordingWriteError):
        rec.stop()
    assert rec.state == "stopping" and rec.is_stopping
    assert "finishes by itself" in rec.failure_message()
    fake_scene.add("Late")                        # not observed while finishing
    rec.tick()
    assert rec.state == "stopping"
    flaky.failures = 0
    rec.tick()                                    # writing works: the session is finished, no second Stop
    assert rec.state == "off"
    meta = read_meta(folder)
    assert meta["status"] == "complete" and meta["stop_reason"] == "user"
    assert not any(e["type"] == "object_added" for e in iter_events(folder))
    assert validate_session(folder).ok


def test_n3_pause_during_a_write_failure_keeps_retrying(tmp_path, fake_scene):
    rec = make(fake_scene)
    folder = rec.start(tmp_path, options=quiet())
    flaky = Flaky(rec.writer.emit)
    rec.writer.emit = flaky
    rec.note("waiting")
    assert rec.pause()
    assert rec.state == "paused" and rec.pending_events >= 2
    flaky.failures = 0
    rec.tick()                                    # paused, yet the waiting events are written
    assert rec.pending_events == 0 and not rec.is_failing and rec.state == "paused"
    types = [e["type"] for e in iter_events(folder)]
    assert "note" in types and "session_pause" in types
    rec.resume()
    rec.stop()
    assert validate_session(folder).ok


def test_paused_changes_are_not_events_but_can_appear_in_later_snapshots(tmp_path, fake_scene):
    """The supported Pause contract (README, Privacy): observation pause, not exclusion."""
    rec = make(fake_scene)
    folder = rec.start(tmp_path, options=RecorderOptions(snapshot_on_start=False))
    rec.pause()
    fake_scene.add("WhilePaused")
    rec.tick()
    rec.resume()
    rec.tick()
    rec.tick()
    rec.stop()
    events = list(iter_events(folder))
    assert not [e for e in events if e["type"] == "object_added"]
    resume = next(e for e in events if e["type"] == "session_resume")
    assert "not recorded as events" in resume["data"]["note"]
    snapshot = next(e for e in events if e["type"] == "snapshot")
    document = json.loads((folder / snapshot["data"]["file"]).read_text("utf-8"))
    assert [o["name"] for o in document["objects"]] == ["WhilePaused"]


# --------------------------------------------------------------- N4 queue admission

def test_n4_sustained_api_calls_during_an_outage_get_backpressure(tmp_path, fake_scene):
    rec = make(fake_scene)
    options = quiet()
    options.max_pending_events = 5
    folder = rec.start(tmp_path, options=options)
    flaky = Flaky(rec.writer.emit)
    rec.writer.emit = flaky
    accepted = refused = 0
    for index in range(50):
        try:
            rec.note("n%d" % index)
            accepted += 1
        except RecordingBackpressureError:
            refused += 1
    assert accepted == 5 and refused == 45 and rec.pending_events == 5
    with pytest.raises(RecordingBackpressureError):
        rec.record_event("x_custom", {"a": 1})
    with pytest.raises(RecordingBackpressureError):
        rec.begin_agent("bot")
    assert not rec.open_steps
    for _ in range(20):
        rec.record_history("undo")                # host callbacks are refused and counted, never raised
    assert rec.refused_events == 20 and rec.pending_events == 5
    assert "refused" in rec.failure_message()
    flaky.failures = 0
    rec.tick()
    gap = next(e for e in iter_events(folder) if e["type"] == "recorder_error")
    assert gap["data"]["refused_events"] == 20
    rec.stop()
    assert read_meta(folder)["refused_events"] == 20
    assert [e["data"]["text"] for e in iter_events(folder) if e["type"] == "note"] == ["n%d" % i for i in range(5)]
    assert validate_session(folder).ok


# ---------------------------------------------------- N5 replaced session folder

def _replace_session_folder(rec, folder):
    """Move the session folder away and put a different folder at its path (POSIX), or simulate it."""
    try:
        os.rename(folder, str(folder) + "_moved")
        os.mkdir(folder)
        return True
    except OSError:
        # Windows refuses to rename a folder holding an open file; give the writer a different identity instead.
        rec.writer.identity = (rec.writer.identity[0], rec.writer.identity[1] + 1)
        return False


def test_n5_replaced_session_folder_refuses_snapshot_meta_and_code_writes(tmp_path, fake_scene):
    fake_scene.add("Cube")
    rec = make(fake_scene)
    folder = rec.start(tmp_path, options=RecorderOptions(snapshot_on_start=False, snapshot_on_stop=False,
                                                         store_agent_code=True))
    renamed = _replace_session_folder(rec, folder)
    writer = rec.writer
    with pytest.raises(UnsafePathError):
        writer.write_snapshot({"objects": []})
    with pytest.raises(UnsafePathError):
        writer.write_meta()
    with pytest.raises(UnsafePathError):
        writer.write_agent_code("print(1)")
    with pytest.raises(UnsafePathError):
        writer.write_geometry("0123456789abcdef", {"vertices": []})
    assert rec.snapshot() is None and rec.last_error
    if renamed:
        assert os.listdir(folder) == []           # nothing was written through the replacement


def test_n5_session_folder_that_is_a_link_is_refused(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    try:
        os.symlink(real, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("this account cannot create symbolic links")
    with pytest.raises(UnsafePathError):
        SessionWriter(link, {"segments": []})


# ------------------------------------------------------------------ N6 validation

def finished_session(tmp_path, fake_scene):
    fake_scene.add("Cube")
    rec = make(fake_scene)
    folder = rec.start(tmp_path)
    rec.note("hello")
    rec.stop()
    assert validate_session(folder).ok
    return folder


def write_events(folder, events):
    path = folder / read_meta(folder)["segments"][0]
    path.write_bytes("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in events).encode("utf-8"))


def rehash(folder):
    meta = read_meta(folder)
    files = {}
    for path in sorted(folder.rglob("*")):
        if path.is_file() and path.name != "session.json":
            raw = path.read_bytes()
            files[path.relative_to(folder).as_posix()] = {"sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)}
    meta["files"] = files
    (folder / "session.json").write_text(json.dumps(meta, indent=2), "utf-8")


def set_meta(folder, **changes):
    meta = read_meta(folder)
    for key, value in changes.items():
        if value is None:
            meta.pop(key, None)
        else:
            meta[key] = value
    (folder / "session.json").write_text(json.dumps(meta, indent=2), "utf-8")


def rewrite_snapshot(folder, change):
    events = list(iter_events(folder))
    snap = next(e for e in events if e["type"] == "snapshot")
    path = folder / snap["data"]["file"]
    document = json.loads(path.read_text("utf-8"))
    change(document)
    raw = (json.dumps(document) + "\n").encode("utf-8")
    path.write_bytes(raw)
    snap["data"]["sha256"] = hashlib.sha256(raw).hexdigest()
    snap["data"]["bytes"] = len(raw)
    write_events(folder, events)
    rehash(folder)


def errors_of(folder):
    report = validate_session(folder)
    assert not report.ok
    return " | ".join(report.errors)


def test_n6_complete_session_needs_a_stop_reason(tmp_path, fake_scene):
    folder = finished_session(tmp_path, fake_scene)
    set_meta(folder, stop_reason=None)
    assert "stop_reason" in errors_of(folder)


@pytest.mark.parametrize("key, value", [("unwritten_events", "2"), ("write_failures", -1),
                                        ("refused_events", 1.5), ("write_failures", True)])
def test_n6_failure_counters_must_be_whole_numbers(tmp_path, fake_scene, key, value):
    folder = finished_session(tmp_path, fake_scene)
    set_meta(folder, **{key: value})
    assert key in errors_of(folder)


def test_n6_numeric_overflow_is_rejected_everywhere(tmp_path, fake_scene):
    with pytest.raises(ValueError):
        loads_strict('{"a": 1e999}')
    with pytest.raises(ValueError):
        loads_strict('{"a": -1e400}')
    folder = finished_session(tmp_path, fake_scene)
    path = folder / read_meta(folder)["segments"][0]
    text = path.read_text("utf-8").replace('"text":"hello"', '"text":1e999')
    path.write_text(text, "utf-8")
    rehash(folder)
    assert errors_of(folder)


@pytest.mark.parametrize("change, needle", [
    (lambda d: d.__setitem__("objects", [None]), "object"),
    (lambda d: d.__setitem__("objects", [{"type": "MESH"}]), "name"),
    (lambda d: d.pop("geometry"), "geometry"),
    (lambda d: d.__setitem__("geometry_cap", "big"), "geometry_cap"),
    (lambda d: d["objects"][0].__setitem__("location", [1, 2]), "location"),
    (lambda d: d["objects"][0]["mesh"].__setitem__("vertices", -1), "mesh"),
    (lambda d: d.__setitem__("scene_digest", "0" * 16), "scene_digest"),
])
def test_n6_snapshot_structure_is_validated(tmp_path, fake_scene, change, needle):
    folder = finished_session(tmp_path, fake_scene)
    rewrite_snapshot(folder, change)
    assert needle in errors_of(folder)


# ------------------------------------------------------------------- N7 privacy context

def _rewrite_first(folder, etype, change):
    events = list(iter_events(folder))
    event = next(e for e in events if e["type"] == etype)
    change(event)
    write_events(folder, events)
    rehash(folder)


def test_n7_malformed_digest_fields_are_not_exempt(tmp_path, fake_scene):
    fake_scene.add("Cube")
    rec = make(fake_scene)
    folder = rec.start(tmp_path, options=quiet())
    with rec.agent_step("bot", code="pass"):
        pass
    rec.stop()
    _rewrite_first(folder, "agent_step_start",
                   lambda e: e["data"].__setitem__("code_sha256", "/home/someone/secret.txt"))
    text = errors_of(folder)
    assert "code_sha256" in text or "path" in text


def test_n7_extra_inventory_fields_are_checked_for_paths(tmp_path, fake_scene):
    folder = finished_session(tmp_path, fake_scene)
    rehash(folder)
    meta = read_meta(folder)
    first = next(iter(meta["files"]))
    meta["files"][first]["note"] = "/private.txt"
    (folder / "session.json").write_text(json.dumps(meta, indent=2), "utf-8")
    assert "path" in errors_of(folder)


def test_n7_short_value_under_a_credential_key_warns(tmp_path, fake_scene):
    folder = finished_session(tmp_path, fake_scene)
    _rewrite_first(folder, "note", lambda e: e["data"].__setitem__("password", "Short9"))
    report = validate_session(folder)
    assert any("credential key" in w for w in report.warnings), report.warnings
    _rewrite_first(folder, "note", lambda e: e["data"].__setitem__("password", REDACTED))
    report = validate_session(folder)
    assert not any("credential key" in w for w in report.warnings)


# ------------------------------------------------------------------------- N8 UI wording

def test_n8_pause_tooltip_no_longer_promises_exclusion(addon):  # noqa: F811
    text = addon.ui.TESSERA_RECORDER_OT_pause.bl_description
    assert "not recorded" not in text and "later snapshots" in text


# --------------------------------------------------------------------- N9 timestamps

def test_n9_writer_rejects_a_caller_timestamp_that_is_not_a_utc_time(tmp_path, fake_scene):
    rec = make(fake_scene)
    rec.start(tmp_path, options=quiet())
    writer = rec.writer
    for bad in ("C:/Users/someone/secret.txt", "token=abc", "2026-12-03", 12345, "2026-12-03T23:45:20+01:00"):
        with pytest.raises(ValueError):
            writer.emit("note", {"text": "x"}, ts=bad)
    for bad_t in (float("nan"), float("inf"), -1.0):
        with pytest.raises(ValueError):
            writer.emit("note", {"text": "x"}, t=bad_t)
    event = writer.emit("note", {"text": "ok"}, ts="2026-12-03T23:45:20.412Z")
    assert event["ts"] == "2026-12-03T23:45:20.412Z"
    rec.stop()


# ------------------------------------------------------------------------ N10 README

def test_n10_readme_qualifies_the_no_other_programs_claim():
    from pathlib import Path

    text = (Path(__file__).resolve().parent.parent / "README.md").read_text("utf-8")
    assert "file browser" in text
    assert "starts no other programs" not in text
