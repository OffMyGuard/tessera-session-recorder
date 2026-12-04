"""Runs the real add-on code against tests/fake_bpy.py (a stand-in, not Blender).

This catches Python mistakes in registration, the timer, handlers, the panel and
scene reading. Behaviour inside real Blender is checked by tests/blender_e2e.py.
"""
import importlib
import sys
import types

import pytest

import build_zip
import fake_bpy
from tessera_recorder.reader import iter_events, read_meta
from tessera_recorder.validate import validate_session

ADDON = "tessera_session_recorder"


@pytest.fixture
def addon(tmp_path, monkeypatch):
    bpy, props = fake_bpy.make(tmp_path / "blender_config")
    (tmp_path / "blender_config").mkdir()
    monkeypatch.setitem(sys.modules, "bpy", bpy)
    monkeypatch.setitem(sys.modules, "bpy.props", props)
    staged = build_zip.assemble(tmp_path / "staged")
    monkeypatch.syspath_prepend(str(staged.parent))
    for name in [n for n in sys.modules if n == ADDON or n.startswith(ADDON + ".")]:
        monkeypatch.delitem(sys.modules, name)
    module = importlib.import_module(ADDON)
    module.register()
    yield types.SimpleNamespace(bpy=bpy, mod=module, cap=module.capture, ui=module.ui, tmp=tmp_path)
    try:
        module.unregister()
    except Exception:
        pass
    for name in [n for n in sys.modules if n == ADDON or n.startswith(ADDON + ".")]:
        sys.modules.pop(name, None)


def prefs(a):
    return a.bpy.context.preferences.addons[ADDON].preferences


def op(cls, **props):
    instance = cls.__new__(cls)
    for key, value in props.items():
        setattr(instance, key, value)
    for key, value in getattr(cls, "__annotations__", {}).items():
        if not hasattr(instance, key) or isinstance(getattr(instance, key), fake_bpy.Prop):
            setattr(instance, key, value.kw.get("default"))
    return instance


def add_cube(a, name="Cube"):
    scene = a.bpy.context.scene
    cube = fake_bpy.Object(name, fake_bpy.cube_mesh(name))
    cube.material_slots = [fake_bpy.Slot(fake_bpy.Material("Mat"))]
    scene.objects.append(cube)
    scene.active = cube
    for other in scene.objects:
        other.selected = other is cube
    return cube


def test_register_wires_everything(addon):
    bpy = addon.bpy
    assert bpy.app.timers.is_registered(addon.cap._timer)
    assert addon.cap._on_depsgraph_update in bpy.app.handlers.depsgraph_update_post
    assert addon.cap._on_load_pre in bpy.app.handlers.load_pre
    assert fake_bpy.Header.draw_funcs == [addon.ui._draw_status_indicator]
    assert addon.cap.state() == "off"
    addon.mod.unregister()
    assert not bpy.app.timers.is_registered(addon.cap._timer)
    assert not bpy.app.handlers.depsgraph_update_post and not bpy.app.handlers.undo_post
    assert fake_bpy.Header.draw_funcs == [] and bpy.utils.registered == []
    addon.mod.register()  # fixture teardown unregisters again


def test_interactive_session_through_operators_and_timer(addon, monkeypatch):
    a = addon
    target = a.tmp / "recs"
    prefs(a).recordings_dir = str(target)
    loc = a.cap.resolve_location()
    assert loc.source == "preferences" and loc.path == target

    add_cube(a)
    start = op(a.ui.TESSERA_RECORDER_OT_start)
    assert start.execute(None) == {"FINISHED"}
    assert a.cap.state() == "recording"
    folder = a.cap.session_dir()
    assert folder.startswith(str(target))

    # a person adds a sphere from the menu; the timer notices on its next runs
    a.bpy.context.window_manager.operators.append(
        fake_bpy.HistoryOp("MESH_OT_primitive_uv_sphere_add", "UV Sphere",
                           {"radius": 1.0, "segments": 32, "filepath": "C:/x.blend",
                            "align": "WORLD", "location": [0.0, 0.0, 0.0]}))
    add_cube(a, "Sphere")
    a.cap._timer()
    a.cap._timer()

    # an agent moves the cube and adds geometry
    cube = a.bpy.context.scene.objects[0]
    with a.mod.agent_step("bot", note="move it"):
        cube.location = [3.0, 0.0, 0.0]
        cube.data.verts.append((0.0, 0.0, 2.0))
        cube.data.faces.append((0, 1, 8))

    # undo, save, a mode change by the person
    a.cap._on_undo(None)
    a.bpy.data.filepath = str(a.tmp / "work" / "model.blend")
    a.cap._on_save_post(None)
    cube.mode = "EDIT"
    a.bpy.context.scene.active = cube
    a.cap._timer()
    a.cap._timer()

    # panel and status bar draw without errors while recording
    layout = fake_bpy.Layout()
    panel = op(a.ui.TESSERA_RECORDER_PT_panel)
    panel.layout = layout
    panel.draw(None)
    assert any(t.startswith("REC") for t in layout.texts) and str(target) in layout.texts
    bar = types.SimpleNamespace(layout=fake_bpy.Layout())
    a.ui._draw_status_indicator(bar, None)
    assert "Recording session" in bar.layout.texts

    assert op(a.ui.TESSERA_RECORDER_OT_snapshot).execute(None) == {"FINISHED"}
    assert op(a.ui.TESSERA_RECORDER_OT_pause).execute(None) == {"FINISHED"}
    assert a.cap.state() == "paused"
    assert op(a.ui.TESSERA_RECORDER_OT_resume).execute(None) == {"FINISHED"}
    assert op(a.ui.TESSERA_RECORDER_OT_stop).execute(None) == {"FINISHED"}
    assert a.cap.state() == "off"

    report = validate_session(folder)
    assert report.ok, report.errors
    events = list(iter_events(folder))
    by_type = {}
    for event in events:
        by_type.setdefault(event["type"], []).append(event)
    operator = by_type["operator"][0]
    assert operator["data"]["id"] == "mesh.primitive_uv_sphere_add" and operator["actor"] == "human"
    assert operator["data"]["params"] == {"radius": 1.0, "segments": 32, "align": "WORLD",
                                          "location": [0.0, 0.0, 0.0]}
    assert by_type["object_added"][0]["data"]["object"] == "Sphere"
    moved = by_type["transform_changed"][0]
    assert moved["actor"] == "agent" and moved["agent"] == "bot" and moved["data"]["changed"] == ["location"]
    mesh = by_type["mesh_changed"][0]
    assert mesh["actor"] == "agent" and mesh["data"]["after"]["vertices"] == 9
    assert mesh["data"]["before"]["digest"] != mesh["data"]["after"]["digest"]
    assert by_type["mode_changed"][0]["data"]["to"] == "EDIT"
    assert by_type["file_saved"][0]["data"]["blend_name"] == "model.blend"
    assert "undo" in by_type and len(by_type["snapshot"]) == 3
    meta = read_meta(folder)
    assert meta["host"]["app"] == "blender" and meta["location_source"] == "preferences"
    assert meta["default_actor"]["actor"] == "human"


def test_start_refuses_unwritable_folder(addon):
    blocker = addon.tmp / "a_file"
    blocker.write_text("x", "utf-8")
    prefs(addon).recordings_dir = str(blocker)
    start = op(addon.ui.TESSERA_RECORDER_OT_start)
    assert start.execute(None) == {"CANCELLED"}
    level, message = start.reports[-1]
    assert level == {"ERROR"} and "it is a file" in message
    assert addon.cap.state() == "off"
    layout = fake_bpy.Layout()
    panel = op(addon.ui.TESSERA_RECORDER_PT_panel)
    panel.layout = layout
    panel.draw(None)
    assert "Not recording" in layout.texts


def test_env_and_config_layers_and_preferences_draw(addon, monkeypatch):
    config_dir = addon.tmp / "blender_config"
    (config_dir / "tessera_recorder.toml").write_text("recordings_dir = 'from_config'\n", "utf-8")
    loc = addon.cap.resolve_location()
    assert loc.source == "config_file" and loc.path == config_dir / "from_config"
    monkeypatch.setenv("TESSERA_RECORDINGS_DIR", str(addon.tmp / "from_env"))
    assert addon.cap.resolve_location().source == "environment"
    prefs(addon).recordings_dir = "//relative_to_blend"
    assert addon.cap.resolve_location().source == "preferences"
    layout = fake_bpy.Layout()
    p = prefs(addon)
    p.layout = layout
    type(p).draw(p, None)
    assert "<recordings_dir>" in layout.texts and any("Folder order" in t for t in layout.texts)


def test_background_scripts_are_tagged_as_agents(tmp_path, monkeypatch):
    bpy, props = fake_bpy.make(tmp_path / "cfg", background=True)
    (tmp_path / "cfg").mkdir()
    monkeypatch.setitem(sys.modules, "bpy", bpy)
    monkeypatch.setitem(sys.modules, "bpy.props", props)
    staged = build_zip.assemble(tmp_path / "staged")
    monkeypatch.syspath_prepend(str(staged.parent))
    for name in [n for n in sys.modules if n == ADDON or n.startswith(ADDON + ".")]:
        monkeypatch.delitem(sys.modules, name)
    mod = importlib.import_module(ADDON)
    mod.register()
    try:
        folder = mod.start(directory=str(tmp_path / "api_dir"))
        scene = bpy.context.scene
        scene.objects.append(fake_bpy.Object("Empty", None, type="EMPTY"))
        mod.poll()
        mod.stop()
        events = list(iter_events(folder))
        added = next(e for e in events if e["type"] == "object_added")
        assert (added["actor"], added["agent"], added["attribution"]) == ("agent", "background-script", "inferred")
        assert read_meta(folder)["location_source"] == "api"
        assert validate_session(folder).ok
    finally:
        mod.unregister()
        for name in [n for n in sys.modules if n == ADDON or n.startswith(ADDON + ".")]:
            sys.modules.pop(name, None)
