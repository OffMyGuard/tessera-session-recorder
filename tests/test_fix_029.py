"""Regression & feature tests for 0.2.9 (Codex 0.2.8 closure + explain/extrusion lineage + QOL UI)."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from tessera_recorder import cli
from tessera_recorder import explain as ex
from tessera_recorder import replay as rp
from tessera_recorder import replay_blender as rb
from tessera_recorder.recorder import Recorder


class _ObjList(list):
    def get(self, name):
        return next((o for o in self if o.name == name), None)


class _RemList(list):
    def remove(self, item, do_unlink=True):
        super().remove(item)


def _make_mesh(verts=8, edges=12, polys=6, loops=24, users=1, materials=None):
    props = {}

    class _Mesh:
        def __init__(self):
            self.vertices = [SimpleNamespace(co=(0.0, 0.0, 0.0)) for _ in range(verts)]
            self.edges = [0] * edges
            self.polygons = [0] * polys
            self.loops = [0] * loops
            self.materials = list(materials or [])
            self.users = users

        def as_pointer(self):
            return id(self)

        def get(self, k, default=None):
            return props.get(k, default)

        def __setitem__(self, k, v):
            props[k] = v

    return _Mesh()


def _make_mat(name="Mat", users=1):
    props = {}

    class _Mat:
        def __init__(self):
            self.name = name
            self.users = users

        def as_pointer(self):
            return id(self)

        def get(self, k, default=None):
            return props.get(k, default)

        def __setitem__(self, k, v):
            props[k] = v

    return _Mat()


def _make_obj(name, verts=8, edges=12, polys=6, loops=24, mode="OBJECT", scene=None, data=None):
    if data is None:
        data = _make_mesh(verts=verts, edges=edges, polys=polys, loops=loops)
    obj = SimpleNamespace(
        name=name, type="MESH", mode=mode, data=data, modifiers=[], material_slots=[],
        parent=None, location=(0.0, 0.0, 0.0), rotation_mode="XYZ",
        rotation_euler=(0.0, 0.0, 0.0), scale=(1.0, 1.0, 1.0),
        users_scene=(scene,) if scene else (), users_collection=(),
        update_from_editmode=lambda: True,
    )
    obj.as_pointer = lambda o=obj: id(o)
    obj.select_get = lambda view_layer=None: True
    obj.select_set = lambda v, view_layer=None: None
    return obj


def _op_stub(called, fn=None):
    def _wrap(*args, **kwargs):
        called.append((args, kwargs))
        return fn(*args, **kwargs) if fn else {"FINISHED"}
    _wrap.get_rna_type = lambda: SimpleNamespace(properties=[])
    _wrap.poll = lambda: True
    return _wrap


# --------------------------------------------------------------------------- Codex 0.2.8 #1: WIREFRAME -> TRIANGULATE -> SUBSURF -> ARRAY

def test_wireframe_triangulate_subsurf_array_refused():
    # Cube (8,12,6,24) -> WIREFRAME(use_replace=True) -> TRIANGULATE -> SUBSURF(1) -> ARRAY(64) -> ARRAY(16)
    # Blender evaluates 286,720 vertices > 250,000 -> MUST BE REFUSED!
    specs = [
        {"name": "Wire", "type": "WIREFRAME", "settings": {"use_replace": True}},
        {"name": "Tri", "type": "TRIANGULATE", "settings": {}},
        {"name": "Sub", "type": "SUBSURF", "settings": {"levels": 1, "render_levels": 1}},
        {"name": "A1", "type": "ARRAY", "settings": {"count": 64}},
        {"name": "A2", "type": "ARRAY", "settings": {"count": 16}},
    ]
    est, err = rp.estimate_modifier_vertices(8, specs, limit=250000, base_edges=12, base_faces=6, base_corners=24)
    assert est >= 286720 and err is not None
    assert rp.modifier_stack_problem(8, specs, limit=250000, base_edges=12, base_faces=6, base_corners=24) is not None


# --------------------------------------------------------------------------- Codex 0.2.8 #2: mesh.extrude_faces_move refused BEFORE _call()

def test_individual_face_extrusion_refused_before_call(tmp_path):
    # Two disconnected cubes (V=16, E=24, F=12, C=48) under ARRAY(64)->ARRAY(64) + mesh.extrude_faces_move
    # Actual = (16+48)*4096 = 262,144 > 250,000 -> REFUSED BEFORE _call()!
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 9901)
    obj = _make_obj("TwoCubes", verts=16, edges=24, polys=12, loops=48, mode="EDIT", scene=scene)
    arr_rna = SimpleNamespace(properties=[SimpleNamespace(identifier="count", is_readonly=False, type="INT")])
    obj.modifiers = [
        SimpleNamespace(name="A1", type="ARRAY", count=64, bl_rna=arr_rna),
        SimpleNamespace(name="A2", type="ARRAY", count=64, bl_rna=arr_rna),
    ]
    scene.objects = _ObjList([obj])
    vl = SimpleNamespace(objects=SimpleNamespace(active=obj))
    called = []
    fake_bpy = SimpleNamespace(
        data=SimpleNamespace(scenes=[scene], objects=[obj]),
        context=SimpleNamespace(scene=scene, view_layer=vl),
        ops=SimpleNamespace(mesh=SimpleNamespace(extrude_faces_move=_op_stub(called))),
        app=SimpleNamespace(background=True),
    )
    sess = rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, [])
    replayer = rb.BlenderReplayer(fake_bpy, sess)
    replayer.scene = scene
    replayer.view_layer = vl

    replayer._operator({
        "seq": 1, "type": "operator", "actor": "human", "apply_context": False,
        "data": {"id": "mesh.extrude_faces_move", "params": {}},
    })
    assert called == []
    assert replayer.rows[-1]["status"] == rp.SKIPPED


# --------------------------------------------------------------------------- Codex 0.2.8 #3: material.new auto-owned & reclaimed without manual mark

def test_material_new_auto_marked_and_reclaimed_across_scrubs(tmp_path):
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 9902)
    scene.collection = SimpleNamespace(
        objects=SimpleNamespace(unlink=lambda o: scene.objects.remove(o) if o in scene.objects else None),
        children=[],
        as_pointer=lambda: 9903,
    )
    user_mat = _make_mat("UserMat", users=0)  # pre-existing unowned material must NOT be removed
    mats = _RemList([user_mat])
    vl = SimpleNamespace(objects=SimpleNamespace(active=None))

    def _run_scrub():
        def _new_mat(*a, **kw):
            # Intentionally DO NOT set REPLAY_MAT_MARK manually: _operator() must acquire ownership!
            m = _make_mat(f"Mat_{len(mats)}", users=0)
            mats.append(m)
            return {"FINISHED"}
        _new_mat.get_rna_type = lambda: SimpleNamespace(properties=[])
        _new_mat.poll = lambda: True

        fake_bpy = SimpleNamespace(
            data=SimpleNamespace(
                scenes=[scene],
                objects=_RemList(),
                meshes=_RemList(),
                materials=mats,
            ),
            context=SimpleNamespace(scene=scene, view_layer=vl),
            ops=SimpleNamespace(material=SimpleNamespace(new=_new_mat)),
            app=SimpleNamespace(background=True),
        )
        sess = rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, [])
        replayer = rb.BlenderReplayer(fake_bpy, sess)
        replayer.scene = scene
        replayer.view_layer = vl
        replayer._operator({
            "seq": 1, "type": "operator", "actor": "human", "apply_context": False,
            "data": {"id": "material.new", "params": {}},
        })
        assert len(mats) == 2
        assert bool(mats[-1].get(rb.REPLAY_MAT_MARK)) is True
        replayer._clear()

    for _ in range(3):
        _run_scrub()
    assert mats == [user_mat]


# --------------------------------------------------------------------------- Feature: deterministic face-extrusion provenance & explain CLI

def _unit_cube_geom():
    # Verts 0..3 bottom (z=0), 4..7 top (z=1); face 0 = bottom, face 1 = top [4,5,6,7], faces 2..5 = sides
    verts = [
        0.0, 0.0, 0.0,  1.0, 0.0, 0.0,  1.0, 1.0, 0.0,  0.0, 1.0, 0.0,
        0.0, 0.0, 1.0,  1.0, 0.0, 1.0,  1.0, 1.0, 1.0,  0.0, 1.0, 1.0,
    ]
    faces = [
        (0, 3, 2, 1),  # 0: bottom (-Z)
        (4, 5, 6, 7),  # 1: top (+Z) <-- selected for extrusion
        (0, 1, 5, 4),  # 2: side
        (1, 2, 6, 5),  # 3: side
        (2, 3, 7, 6),  # 4: side
        (3, 0, 4, 7),  # 5: side
    ]
    corners, starts, sizes = [], [], []
    for f in faces:
        starts.append(len(corners))
        sizes.append(len(f))
        corners.extend(f)
    return {"vertices": verts, "corners": corners, "face_starts": starts, "face_sizes": sizes}


def _extruded_cube_geom(dz=0.5):
    # Top face [4,5,6,7] extruded by +dz along +Z -> new verts 8..11 at z=1+dz,
    # cap face = index 5 (8,9,10,11), 4 side walls = indices 6..9
    verts = [
        0.0, 0.0, 0.0,  1.0, 0.0, 0.0,  1.0, 1.0, 0.0,  0.0, 1.0, 0.0,
        0.0, 0.0, 1.0,  1.0, 0.0, 1.0,  1.0, 1.0, 1.0,  0.0, 1.0, 1.0,
        0.0, 0.0, 1.0 + dz,  1.0, 0.0, 1.0 + dz,  1.0, 1.0, 1.0 + dz,  0.0, 1.0, 1.0 + dz,
    ]
    faces = [
        (0, 3, 2, 1),    # 0: unchanged bottom
        (0, 1, 5, 4),    # 1: unchanged side
        (1, 2, 6, 5),    # 2: unchanged side
        (2, 3, 7, 6),    # 3: unchanged side
        (3, 0, 4, 7),    # 4: unchanged side
        (8, 9, 10, 11),  # 5: CAP face (extruded top)
        (4, 5, 9, 8),    # 6: WALL 1
        (5, 6, 10, 9),   # 7: WALL 2
        (6, 7, 11, 10),  # 8: WALL 3
        (7, 4, 8, 11),   # 9: WALL 4
    ]
    corners, starts, sizes = [], [], []
    for f in faces:
        starts.append(len(corners))
        sizes.append(len(f))
        corners.extend(f)
    return {"vertices": verts, "corners": corners, "face_starts": starts, "face_sizes": sizes}


def test_compute_extrusion_lineage_and_explain_cli_roundtrip(tmp_path, capsys):
    before = _unit_cube_geom()
    after = _extruded_cube_geom(dz=0.42)
    lin = ex.compute_extrusion_lineage(
        before, after, selected_face_ranges=[[1, 1]],
        op_params={"TRANSFORM_OT_translate": {"value": [0.0, 0.0, 0.42]}},
    )
    assert lin is not None
    assert lin["source_faces"] == [1]
    assert lin["cap_faces"] == [5]
    assert sorted(lin["wall_faces"]) == [6, 7, 8, 9]
    assert lin["distance"] == pytest.approx(0.42, abs=1e-4)
    assert lin["along_normal"] == pytest.approx(0.42, abs=1e-4)

    # Full end-to-end session + explain CLI (JSON & Markdown)
    sdir = tmp_path / "demo_extrude"
    (sdir / "geometry").mkdir(parents=True)
    (sdir / "snapshots").mkdir(parents=True)
    (sdir / "geometry" / "g0.json").write_text(json.dumps(before), encoding="utf-8")
    (sdir / "geometry" / "g1.json").write_text(json.dumps(after), encoding="utf-8")
    (sdir / "snapshots" / "0000.json").write_text(json.dumps({
        "objects": [{"name": "Cube", "type": "MESH", "mesh": {"vertices": 8, "faces": 6, "geometry_file": "geometry/g0.json"}}]
    }), encoding="utf-8")
    (sdir / "session.json").write_text(json.dumps({
        "format": "tessera-session", "format_version": 2, "session_id": "sess_extrude_demo",
        "scene": "Scene", "status": "complete", "segments": ["events-0001.jsonl"],
    }), encoding="utf-8")
    events = [
        {"seq": 0, "t": 0.0, "type": "snapshot", "actor": "system", "data": {"file": "snapshots/0000.json"}},
        {"seq": 1, "t": 0.5, "type": "edit_selection_changed", "actor": "human",
         "data": {"object": "Cube", "select_mode": ["FACE"], "verts": [], "edges": [], "faces": [[1, 1]]}},
        {"seq": 2, "t": 1.0, "type": "operator", "actor": "human",
         "data": {"id": "mesh.extrude_region_move", "label": "Extrude Region and Move", "active": "Cube",
                  "params": {"TRANSFORM_OT_translate": {"value": [0.0, 0.0, 0.42]}}}},
        {"seq": 3, "t": 1.1, "type": "mesh_changed", "actor": "human",
         "data": {"object": "Cube", "geometry_file": "geometry/g1.json"}},
        {"seq": 4, "t": 1.5, "type": "note", "actor": "human", "data": {"text": "finished top extrude"}},
    ]
    (sdir / "events-0001.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")

    # CLI --json
    assert cli.main(["explain", str(sdir), "--json"]) == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["schema"] == "tessera_session_trace_v1"
    op_step = next(s for s in parsed["steps"] if s["kind"] == "operator")
    assert op_step["extrusion_lineage"]["source_faces"] == [1]
    assert op_step["extrusion_lineage"]["cap_faces"] == [5]
    assert sorted(op_step["extrusion_lineage"]["wall_faces"]) == [6, 7, 8, 9]
    assert op_step["mesh_diff"]["delta_verts"] == 4
    assert op_step["mesh_diff"]["delta_faces"] == 4
    assert "+0.42m Z" in op_step["param_summary"]

    # CLI Markdown
    assert cli.main(["explain", str(sdir)]) == 0
    md = capsys.readouterr().out
    assert "extrude lineage: source_faces=[1] -> cap_faces=[5], wall_faces=[6, 7, 8, 9]" in md
    assert "finished top extrude" in md
