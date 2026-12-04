"""Scene comparison and operator-history watching, without Blender."""
from tessera_recorder.tracker import OperatorWatcher, SceneTracker


def obj(name, loc=(0.0, 0.0, 0.0), scale=(1.0, 1.0, 1.0), verts=8, editing=False, mats=(), parent=None):
    return {"name": name, "type": "MESH", "data": name, "parent": parent, "editing": editing,
            "location": list(loc), "rotation_mode": "XYZ", "rotation": [0.0, 0.0, 0.0], "scale": list(scale),
            "materials": list(mats),
            "mesh": None if editing else {"vertices": verts, "edges": 12, "faces": 6, "digest": "d%d" % verts}}


def scene(objects, mode="OBJECT", active=None, selected=()):
    return {"mode": mode, "active": active, "selected": list(selected), "objects": objects}


def types(events):
    return [e[0] for e in events]


def test_baseline_writes_nothing():
    t = SceneTracker()
    assert t.observe(scene({1: obj("Cube")})) == []


def test_add_remove_rename_parent():
    t = SceneTracker()
    t.reset(scene({1: obj("Cube")}))
    ev = t.observe(scene({1: obj("Block"), 2: obj("Sphere", parent="Block")}))
    assert types(ev) == ["object_renamed", "object_added"]
    assert ev[0][1] == {"from": "Cube", "to": "Block"}
    assert ev[1][1]["object"] == "Sphere" and ev[1][1]["parent"] == "Block" and ev[1][1]["mesh"]["vertices"] == 8
    ev = t.observe(scene({2: obj("Sphere")}))
    assert types(ev) == ["object_removed", "parent_changed"]
    assert ev[0][1] == {"object": "Block", "type": "MESH"}


def test_transform_settles_before_it_is_written():
    t = SceneTracker()
    t.reset(scene({1: obj("Cube")}))
    assert t.observe(scene({1: obj("Cube", loc=(1, 0, 0))})) == []   # moving
    assert t.has_pending
    assert t.observe(scene({1: obj("Cube", loc=(2, 0, 0))})) == []   # still moving
    ev = t.observe(scene({1: obj("Cube", loc=(2, 0, 0))}))           # settled
    assert types(ev) == ["transform_changed"]
    data = ev[0][1]
    assert data["before"]["location"] == [0.0, 0.0, 0.0] and data["after"]["location"] == [2, 0, 0]
    assert data["changed"] == ["location"]
    assert not t.has_pending


def test_settle_false_writes_immediately():
    t = SceneTracker()
    t.reset(scene({1: obj("Cube")}))
    ev = t.observe(scene({1: obj("Cube", scale=(1.5, 1.5, 1.5), mats=["Red"])}), settle=False)
    assert types(ev) == ["transform_changed", "materials_changed"]
    assert ev[0][1]["changed"] == ["scale"]
    assert ev[1][1] == {"object": "Cube", "before": [], "after": ["Red"]}


def test_edit_mode_geometry_is_read_on_exit():
    t = SceneTracker()
    t.reset(scene({1: obj("Cube")}))
    ev = t.observe(scene({1: obj("Cube", editing=True)}, mode="EDIT", active="Cube"), settle=False)
    assert types(ev) == ["mode_changed", "selection_changed"]
    assert ev[0][1] == {"from": "OBJECT", "to": "EDIT", "object": "Cube"}
    ev = t.observe(scene({1: obj("Cube", verts=26)}, mode="OBJECT", active="Cube"), settle=False)
    assert types(ev) == ["mode_changed", "mesh_changed"]
    assert ev[1][1]["before"]["vertices"] == 8 and ev[1][1]["after"]["vertices"] == 26


def test_selection_changes_are_capped():
    t = SceneTracker()
    many = {i: obj("O%d" % i) for i in range(100)}
    t.reset(scene(many))
    ev = t.observe(scene(many, active="O1", selected=["O%d" % i for i in range(100)]), settle=False)
    assert types(ev) == ["selection_changed"]
    assert len(ev[0][1]["selected"]) == 64 and ev[0][1]["count"] == 100


def test_operator_watcher_new_and_adjusted_entries():
    w = OperatorWatcher()
    first = {"key": 1, "id": "mesh.primitive_cube_add", "params": {"size": 2.0}}
    w.reset([first])
    assert w.new_entries([first]) == []
    second = {"key": 2, "id": "transform.translate", "params": {"value": [1, 0, 0]}}
    assert w.new_entries([first, second]) == [second]
    adjusted = dict(second, params={"value": [2, 0, 0]})
    assert w.new_entries([first, adjusted]) == [adjusted]
    assert w.new_entries([adjusted]) == []
