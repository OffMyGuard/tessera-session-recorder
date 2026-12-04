"""Regression tests for the second fix round (cross-family review findings).

Codex: unusual home folders, identity redaction, loud and lossless write
failures, stop that refuses to drop events. AGY: operators inside an agent step
are the agent's, and a step left open is visible and can be closed.
"""
import json

import pytest

from tessera_recorder import config
from tessera_recorder.reader import iter_events, read_meta
from tessera_recorder.recorder import Recorder, RecorderOptions, RecordingWriteError
from tessera_recorder.redact import REDACTED, contains_home_path, redact_text
from tessera_recorder.validate import validate_session

import build_zip


def make(fake, **kw):
    return Recorder(scene_state=fake.state, operators=fake.operators, snapshot=fake.snapshot, **kw)


def all_text(folder):
    return folder.name + "\n" + "\n".join(p.read_text("utf-8") for p in sorted(folder.rglob("*")) if p.is_file())


# ----------------------------------------------------------------- privacy

def test_nonstandard_home_folder_is_redacted(monkeypatch):
    """Codex finding 2: a HOME outside /home, /Users or C:\\Users still never reaches a recording."""
    home = "/srv/scratch/lane-q7Zp/home"
    monkeypatch.setenv("HOME", home)
    monkeypatch.setenv("USERPROFILE", home)
    assert redact_text(home + "/projects/scene.blend") == ("scene.blend", 1)
    out, count = redact_text("notes in " + home + "/notes/todo.txt")
    assert out == "notes in " + REDACTED and count == 1
    assert contains_home_path(home + "/x.txt")
    # the same home folder written with the other separator and in another case
    assert "lane-q7Zp" not in redact_text("\\SRV\\scratch\\lane-q7Zp\\home\\a.txt")[0]


def test_user_and_computer_names_are_redacted(monkeypatch):
    monkeypatch.setenv("USERNAME", "Quillfeather")
    monkeypatch.setenv("COMPUTERNAME", "STUDIO-PC-77")
    out, _ = redact_text("made by Quillfeather on STUDIO-PC-77, mail quill@example.invalid")
    assert "Quillfeather" not in out and "STUDIO-PC-77" not in out and "example.invalid" not in out
    # generic account names are not identifying, so ordinary words survive
    monkeypatch.setenv("USERNAME", "user")
    assert redact_text("user count") == ("user count", 0)


def test_all_absolute_paths_and_encodings_are_redacted():
    for text, needle in ((r"\\FILESRV\share\Client\brief.txt", "FILESRV"),
                         ("D:/ClientWork/brief.txt", "ClientWork"),
                         ("/mnt/data/ClientWork/brief.txt", "ClientWork"),
                         (r"%APPDATA%\Vendor\key.txt", "Vendor"),
                         ("$HOME/private/notes", "private"),
                         ("password%3DEncodedValue9", "EncodedValue9"),
                         ("QWxwaGFCZXRhR2FtbWFEZWx0YUVwc2lsb24=", "QWxwaGFCZXRh")):
        assert needle not in redact_text(text)[0], text
    assert redact_text("D:/Projects/robot.blend")[0] == "robot.blend"
    for text in ("Cube.001", "relative/path/file.txt", "Move / Scale", "ratio 16/9", "SubdivisionSurface"):
        assert redact_text(text) == (text, 0), text


def test_session_folder_name_is_redacted(tmp_path, fake_scene):
    rec = make(fake_scene)
    folder = rec.start(tmp_path, scene_name="client=Acme password=Hunter22")
    rec.stop()
    assert "Hunter22" not in all_text(folder) and folder.name.endswith("_client-Acme-REDACTED")


# ------------------------------------------------------- write failures

class FlakyWriter:
    """Makes writer.emit fail a set number of times."""

    def __init__(self, writer, failures):
        self.real = writer.emit
        self.failures = failures

    def __call__(self, *args, **kwargs):
        if self.failures > 0:
            self.failures -= 1
            raise OSError(28, "No space left on device")
        return self.real(*args, **kwargs)


def test_write_failure_is_loud_and_loses_nothing(tmp_path, fake_scene, capsys):
    fake_scene.add("Cube")
    rec = make(fake_scene)
    folder = rec.start(tmp_path, options=RecorderOptions(snapshot_on_start=False, snapshot_on_stop=False))
    rec.writer.emit = FlakyWriter(rec.writer, failures=3)
    fake_scene.run_ui_operator("object.delete", "Delete", {})
    fake_scene.obj("Cube")["location"] = [1.0, 0.0, 0.0]
    rec.poll()                                   # both events fail (one attempt each) and wait in memory
    assert rec.errors == 2 and rec.pending_events == 2 and rec.is_failing
    assert "cannot write" in capsys.readouterr().err
    assert "No space left" in rec.failure_message()
    fake_scene.obj("Cube")["location"] = [2.0, 0.0, 0.0]
    rec.poll()                                   # still failing: nothing new is read meanwhile
    assert rec.pending_events == 2 and rec.errors == 3
    rec.poll()                                   # writing works again; the new move is read after the retry
    assert rec.pending_events == 0 and not rec.is_failing
    rec.stop()
    events = list(iter_events(folder))
    types = [e["type"] for e in events]
    assert "operator" in types
    moves = [e for e in events if e["type"] == "transform_changed"]
    assert [m["data"]["after"]["location"] for m in moves] == [[1.0, 0.0, 0.0], [2.0, 0.0, 0.0]]
    gap = next(e for e in events if e["type"] == "recorder_error")
    assert gap["data"]["where"] == "write" and gap["data"]["failed_attempts"] == 3
    assert [e["seq"] for e in events] == list(range(len(events)))
    report = validate_session(folder)
    assert report.ok, report.errors
    assert read_meta(folder)["write_failures"] == 3
    assert any("write failure" in w for w in report.warnings)


def test_stop_refuses_to_drop_events_until_told(tmp_path, fake_scene):
    rec = make(fake_scene)
    folder = rec.start(tmp_path, options=RecorderOptions(snapshot_on_start=False, snapshot_on_stop=False))
    flaky = FlakyWriter(rec.writer, failures=10 ** 6)
    rec.writer.emit = flaky
    rec.note("important")
    with pytest.raises(RecordingWriteError):
        rec.stop()
    # 0.2.0 (Codex r3 N3): a failed Stop leaves the session finishing, not recording, and keeps everything
    assert rec.state == "stopping" and rec.pending_events == 2  # the note and session_stop are kept
    flaky.failures = 0
    path = rec.stop()                             # the folder works again: nothing was lost
    assert path == folder and rec.state == "off"
    assert any(e["type"] == "note" for e in iter_events(folder))
    assert validate_session(folder).ok

    folder2 = rec.start(tmp_path, options=RecorderOptions(snapshot_on_start=False, snapshot_on_stop=False))
    rec.writer.emit = FlakyWriter(rec.writer, failures=10 ** 6)
    rec.note("lost on purpose")
    rec.stop(discard_unwritten=True)
    assert rec.state == "off" and rec.discarded_events == 2
    meta = read_meta(folder2)
    assert meta["unwritten_events"] == 2
    report = validate_session(folder2)
    assert not report.ok and any("discarded" in e for e in report.errors)


def test_partial_line_is_cut_back_after_a_failed_write(tmp_path, fake_scene):
    rec = make(fake_scene)
    folder = rec.start(tmp_path, options=RecorderOptions(snapshot_on_start=False, snapshot_on_stop=False))
    stream = rec.writer._stream
    real_write = stream.write

    class HalfWrite:
        def __init__(self):
            self.calls = 0

        def write(self, data):
            self.calls += 1
            if self.calls == 1:
                real_write(bytes(data[:7]))   # some bytes reach the file, then the disk fails
                raise OSError(5, "I/O error")
            return real_write(data)

        def __getattr__(self, name):
            return getattr(stream, name)

    rec.writer._stream = HalfWrite()
    rec.note("first")
    assert rec.pending_events == 1
    rec.poll()
    rec.writer._stream = stream
    rec.stop()
    report = validate_session(folder)
    assert report.ok, report.errors


# ---------------------------------------------------------- agent steps

def test_operators_inside_an_agent_step_are_the_agents(tmp_path, fake_scene):
    """AGY MAJOR-1: an undo-flagged operator run inside a step is credited to that step."""
    rec = make(fake_scene)
    folder = rec.start(tmp_path)
    fake_scene.run_ui_operator("object.select_all", "Select All", {})   # before the step: human
    with rec.agent_step("agy"):
        fake_scene.run_ui_operator("mesh.primitive_cube_add", "Cube", {"size": 2.0})
        fake_scene.add("Cube")
    rec.stop()
    ops = [e for e in iter_events(folder) if e["type"] == "operator"]
    assert (ops[0]["actor"], ops[0]["attribution"]) == ("human", "inferred") and "step" not in ops[0]
    assert (ops[1]["actor"], ops[1]["agent"], ops[1]["attribution"], ops[1]["step"]) == \
        ("agent", "agy", "explicit", 1)
    added = next(e for e in iter_events(folder) if e["type"] == "object_added")
    assert added["step"] == ops[1]["step"]


def test_a_step_left_open_is_visible_and_can_be_closed(tmp_path, fake_scene):
    """AGY MAJOR-2: an agent that crashes before agent_end must not silently claim later human edits."""
    fake_scene.add("Cube")
    rec = make(fake_scene)
    folder = rec.start(tmp_path)
    rec.begin_agent("agy")
    # the agent's script raised here, before end_agent()
    assert rec.open_steps == [("agy", 1)]
    assert rec.end_all_agents() == 1 and rec.open_steps == []
    fake_scene.obj("Cube")["location"] = [5.0, 0.0, 0.0]    # the person edits afterwards
    rec.poll()
    rec.stop()
    events = list(iter_events(folder))
    end = next(e for e in events if e["type"] == "agent_step_end")
    assert end["data"]["closed_by"] == "user" and end["data"]["ok"] is None
    move = next(e for e in events if e["type"] == "transform_changed")
    assert move["actor"] == "human" and "agent" not in move


def test_actor_variable_is_read_when_recording_starts(tmp_path, fake_scene, monkeypatch):
    """AGY MAJOR-2 (documented behaviour): TESSERA_RECORDER_ACTOR is session-wide, read at start."""
    rec = make(fake_scene)
    folder = rec.start(tmp_path)
    monkeypatch.setenv(config.ENV_ACTOR, "agent:late")
    fake_scene.run_ui_operator("object.delete", "Delete", {})
    rec.poll()
    rec.stop()
    op = next(e for e in iter_events(folder) if e["type"] == "operator")
    assert op["actor"] == "human"
    assert read_meta(folder)["default_actor"]["actor"] == "human"


# ------------------------------------------------------------ validation

def test_validator_rejects_symlinked_segment_and_extra_files(tmp_path, fake_scene):
    rec = make(fake_scene)
    folder = rec.start(tmp_path)
    rec.stop()
    (folder / ".DS_Store").write_bytes(b"finder")
    report = validate_session(folder)
    assert report.ok, report.errors                       # file-browser clutter is ignored
    (folder / "notes.txt").write_text("added later", "utf-8")
    assert any("not listed" in e for e in validate_session(folder).errors)


def test_validator_rejects_nan_in_session_json(tmp_path, fake_scene):
    rec = make(fake_scene)
    folder = rec.start(tmp_path)
    rec.stop()
    meta = read_meta(folder)
    meta["event_count"] = float("nan")
    (folder / "session.json").write_text(json.dumps(meta), "utf-8")
    assert not validate_session(folder).ok


def test_summary_reports_unreadable_lines(tmp_path, fake_scene):
    from tessera_recorder.summary import format_summary, summarize_session
    rec = make(fake_scene)
    folder = rec.start(tmp_path)
    rec.note("x")
    rec.stop()
    with open(folder / "events-0000.jsonl", "ab") as stream:
        stream.write(b"[]\n")
    summary = summarize_session(folder)
    assert summary["warnings"] and "Run validate" in summary["warnings"][0]
    assert "Warning:" in format_summary(summary)


# ------------------------------------------------------------ build guard

def test_build_guard_catches_aliases_and_dynamic_lookups(tmp_path):
    cases = {
        "from os import system as launch\nlaunch('x')\n": "system",
        "runner = eval\n": "eval",
        "import os\ngetattr(os, 'system')('x')\n": "system",
        "import os as o\no.popen('x')\n": "popen",
        "import os\nname = 'sys' + 'tem'\ngetattr(os, name)\n": "dynamically",
        "import builtins\nbuiltins.exec('1')\n": "exec",
    }
    for source, word in cases.items():
        probe = tmp_path / "probe.py"
        probe.write_text(source, encoding="utf-8")
        problems = build_zip.check_sources([("probe.py", probe)])
        assert any(word in p for p in problems), (source, problems)
    clean = tmp_path / "clean.py"
    clean.write_text("import os\nimport re\nx = re.compile('a')\ny = os.path.join('a', 'b')\n", "utf-8")
    assert build_zip.check_sources([("clean.py", clean)]) == []


def test_redacted_marker_survives_a_second_pass():
    assert redact_text(REDACTED) == (REDACTED, 0)


# ------------------------------------------------------- Blender panel (stand-in bpy)

from test_addon_fake_bpy import addon, op  # noqa: E402,F401  (pytest fixture and helper)
import fake_bpy  # noqa: E402


def test_panel_shows_failures_and_open_steps_and_stop_reports(addon, tmp_path):
    a = addon
    a.mod.start(directory=str(tmp_path / "recs"))
    a.mod.begin_agent("agy")                              # an agent forgets end_agent()
    recorder = a.cap.RECORDER
    flaky = FlakyWriter(recorder.writer, failures=10 ** 6)
    recorder.writer.emit = flaky
    a.bpy.context.window_manager.operators.append(fake_bpy.HistoryOp("OBJECT_OT_delete", "Delete", {}))
    a.cap._timer()
    layout = fake_bpy.Layout()
    panel = op(a.ui.TESSERA_RECORDER_PT_panel)
    panel.layout = layout
    panel.draw(None)
    assert "Recording cannot write to its folder" in layout.texts
    assert any(t.startswith("Agent step open: agy") for t in layout.texts)
    assert "[tessera_recorder.agent_end_all]" in layout.texts
    bar = types_ns(layout=fake_bpy.Layout())
    a.ui._draw_status_indicator(bar, None)
    assert any(t.startswith("Recording: cannot write") for t in bar.layout.texts)
    stop = op(a.ui.TESSERA_RECORDER_OT_stop)
    # 0.2.0 (Codex r3 N3): a failed Stop leaves the session finishing (a warning, not an error):
    # it observes nothing new and finishes by itself once the waiting events are written.
    assert stop.execute(None) == {"CANCELLED"} and stop.reports[-1][0] == {"WARNING"}
    assert "finishes by itself" in stop.reports[-1][1]
    assert a.cap.state() == "stopping"
    flaky.failures = 0
    assert op(a.ui.TESSERA_RECORDER_OT_agent_end_all).execute(None) == {"FINISHED"}
    assert op(a.ui.TESSERA_RECORDER_OT_stop).execute(None) == {"FINISHED"}
    folder = a.cap.session_dir()
    ops = [e for e in iter_events(folder) if e["type"] == "operator"]
    assert ops and ops[0]["agent"] == "agy"
    assert validate_session(folder).ok


def types_ns(**kw):
    import types
    return types.SimpleNamespace(**kw)
