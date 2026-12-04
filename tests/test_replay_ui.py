"""The Replay panel and its operators, against the stand-in bpy (tests/fake_bpy.py).

The full panel replay inside real Blender is checked by tests/e2e_replay_check.py.
"""
import fake_bpy
from test_addon_fake_bpy import addon, op  # noqa: F401  (pytest fixture and helper)


def draw(a, cls):
    layout = fake_bpy.Layout()
    panel = op(cls)
    panel.layout = layout
    panel.draw(a.bpy.context)
    return layout.texts


def test_replay_classes_and_step_property_are_registered_and_removed(addon):  # noqa: F811
    a = addon
    names = {cls.__name__ for cls in a.bpy.utils.registered}
    assert {"TESSERA_RECORDER_OT_replay_session", "TESSERA_RECORDER_OT_replay_step",
            "TESSERA_RECORDER_PT_replay"} <= names
    assert a.ui.TESSERA_RECORDER_PT_replay.bl_parent_id == "TESSERA_RECORDER_PT_panel"
    prop = a.bpy.types.WindowManager.tessera_replay_step
    assert prop.kw["min"] == 0 and prop.kw["update"] is a.ui._on_step_changed
    a.mod.unregister()
    assert not hasattr(a.bpy.types.WindowManager, "tessera_replay_step")
    a.mod.register()


def test_replay_is_unavailable_while_recording(addon, tmp_path):  # noqa: F811
    a = addon
    assert a.ui.TESSERA_RECORDER_OT_replay_session.poll(a.bpy.context)
    a.mod.start(directory=str(tmp_path / "recs"))
    assert not a.ui.TESSERA_RECORDER_OT_replay_session.poll(a.bpy.context)
    texts = draw(a, a.ui.TESSERA_RECORDER_PT_replay)
    assert "Stop recording to replay a session." in texts
    summary, error = a.ui._run_replay(str(tmp_path), None)
    assert summary is None and "Stop recording" in error
    a.mod.stop()


def test_replay_operator_reports_a_bad_folder_without_raising(addon, tmp_path):  # noqa: F811
    a = addon
    operator = op(a.ui.TESSERA_RECORDER_OT_replay_session, directory=str(tmp_path / "missing"))
    assert operator.execute(a.bpy.context) == {"CANCELLED"}
    assert operator.reports[-1][0] == {"ERROR"}
    (tmp_path / "not_a_session").mkdir()
    operator = op(a.ui.TESSERA_RECORDER_OT_replay_session, directory=str(tmp_path / "not_a_session"))
    assert operator.execute(a.bpy.context) == {"CANCELLED"}
    assert "validate" in operator.reports[-1][1] or "session" in operator.reports[-1][1]
    assert not a.ui._REPLAY["busy"]


def test_invoke_without_a_folder_opens_the_file_browser(addon):  # noqa: F811
    a = addon
    operator = op(a.ui.TESSERA_RECORDER_OT_replay_session)
    assert operator.invoke(a.bpy.context, None) == {"RUNNING_MODAL"}
    assert a.bpy.context.window_manager.file_selects == [operator]


def test_panel_shows_result_transport_and_current_step_after_a_replay(addon, monkeypatch):  # noqa: F811
    a = addon
    summary = {"result": "diverged", "snapshots_matched": 1, "snapshots_checked": 2, "steps": 9, "ok": 7,
               "diverged": 1, "skipped": 1, "operators_executed": 3,
               "first_divergence": {"seq": 5, "type": "transform_changed", "reason": "transform in the replay was ..."}}
    monkeypatch.setitem(a.ui._REPLAY, "summary", summary)
    monkeypatch.setitem(a.ui._REPLAY, "dir", "/x/2026-12-03_184512_Scene")
    monkeypatch.setitem(a.ui._REPLAY, "scene", "Replay 2026-12-03_184512_Scene")
    monkeypatch.setitem(a.ui._REPLAY, "first_seq", 0)
    monkeypatch.setitem(a.ui._REPLAY, "last_seq", 12)
    monkeypatch.setitem(a.ui._REPLAY, "at", 12)
    monkeypatch.setitem(a.ui._REPLAY, "labels", {12: ("Extrude Region and Move", "person", None)})
    monkeypatch.setitem(a.ui._REPLAY, "rows", {12: {"status": "ok"}})
    monkeypatch.setitem(a.ui._REPLAY, "report", "/tmp/r.jsonl")
    a.bpy.context.window_manager.tessera_replay_step = 12
    texts = draw(a, a.ui.TESSERA_RECORDER_PT_replay)
    assert texts[:2] == ["[Replay Last Session]", "[tessera_recorder.replay_session]"]
    assert "Diverged: 1 of 2 snapshots matched" in texts
    assert "First divergence: step 5 (transform_changed)" in texts and "[Show Step 5]" in texts
    assert texts.count("[tessera_recorder.replay_jump]") == 4 and "<tessera_replay_step>" in texts
    assert "Step 12 / 12  \u2014  Extrude Region and Move" in texts
    assert "By a person  \u00b7  replayed as recorded" in texts
    assert not any("Report:" in t for t in texts)                     # forensic detail lives in Details
    details = draw(a, a.ui.TESSERA_RECORDER_PT_replay_details)
    assert "Steps 9: ok 7, diverged 1, skipped 1" in details and "Report: /tmp/r.jsonl" in details


def test_moving_the_step_slider_schedules_one_debounced_replay(addon, monkeypatch):  # noqa: F811
    a = addon
    ui = a.ui
    clock = [100.0]
    monkeypatch.setattr(ui.time, "monotonic", lambda: clock[0])
    wm = type("WM", (dict,), {"tessera_replay_step": 3})()
    ui._on_step_changed(wm, a.bpy.context)
    assert ui._REPLAY["pending"] is None                               # nothing loaded: nothing to scrub
    for key, value in (("dir", "/x/session"), ("first_seq", 0), ("last_seq", 12), ("at", 12)):
        monkeypatch.setitem(ui._REPLAY, key, value)
    calls = []

    def fake_run(directory, step):
        calls.append((directory, step))
        ui._REPLAY["at"] = step
        return {}, None

    monkeypatch.setattr(ui, "_run_replay", fake_run)
    for step in (3, 4, 5):
        wm.tessera_replay_step = step
        ui._on_step_changed(wm, a.bpy.context)
    assert ui._REPLAY["pending"] == 5
    assert ui._scrub_timer() == ui.SCRUB_TICK and calls == []         # still moving: no replay yet
    clock[0] += 0.2
    assert ui._scrub_timer() == ui.SCRUB_TICK
    assert calls == [("/x/session", 5)] and not ui._REPLAY["busy"] and ui._REPLAY["pending"] is None
    clock[0] += 1.0
    ui._scrub_timer()
    assert calls == [("/x/session", 5)]                               # once per rest, never repeated
