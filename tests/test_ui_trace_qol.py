"""Tests for direct post-stop Copy Agent Trace QOL in the main Recorder panel."""
from pathlib import Path

import fake_bpy
from test_addon_fake_bpy import addon, op  # noqa: F401


def _draw_main_panel(a):
    layout = fake_bpy.Layout()
    panel = op(a.ui.TESSERA_RECORDER_PT_panel)
    panel.layout = layout
    panel.draw(a.bpy.context)
    return layout


def test_copy_trace_available_immediately_after_stop_without_replay(addon, tmp_path):  # noqa: F811
    a = addon
    rec_root = tmp_path / "recordings"
    rec_root.mkdir()
    a.mod.capture.start(str(rec_root))
    a.mod.capture.note("block out silhouette")
    a.mod.capture.stop()

    assert a.ui._REPLAY["dir"] is None
    assert a.ui.TESSERA_RECORDER_OT_copy_trace.poll(a.bpy.context) is True

    layout = _draw_main_panel(a)
    assert "[Copy Agent Trace]" in layout.texts, f"Expected [Copy Agent Trace] in main panel, got: {layout.texts}"

    runner = op(a.ui.TESSERA_RECORDER_OT_copy_trace)
    result = runner.execute(a.bpy.context)
    assert result == {'FINISHED'}
    clip = a.bpy.context.window_manager.clipboard
    assert clip.startswith("# Session Trace:")
    assert "block out silhouette" in clip


def test_copy_trace_disabled_while_recording_without_replay(addon, tmp_path):  # noqa: F811
    a = addon
    rec_root = tmp_path / "recordings"
    rec_root.mkdir()
    a.mod.capture.start(str(rec_root))
    try:
        assert a.ui._REPLAY["dir"] is None
        assert a.ui.TESSERA_RECORDER_OT_copy_trace.poll(a.bpy.context) is False
    finally:
        a.mod.capture.stop()


def test_copy_trace_prefers_loaded_replay_session(addon, tmp_path, monkeypatch):  # noqa: F811
    a = addon
    r1 = tmp_path / "r1"
    r2 = tmp_path / "r2"
    r1.mkdir()
    r2.mkdir()
    s1 = a.mod.capture.start(str(r1))
    a.mod.capture.note("first replay target")
    a.mod.capture.stop()

    a.mod.capture.start(str(r2))
    a.mod.capture.note("second live session")
    a.mod.capture.stop()

    monkeypatch.setitem(a.ui._REPLAY, "dir", str(s1))
    runner = op(a.ui.TESSERA_RECORDER_OT_copy_trace)
    assert runner.execute(a.bpy.context) == {'FINISHED'}
    clip = a.bpy.context.window_manager.clipboard
    assert "first replay target" in clip
    assert "second live session" not in clip
