"""Tessera Session Recorder: record what you or your agent did in a Blender session.

Nothing is recorded until you press Start Recording (View3D > Sidebar > Recorder).
Recordings are written as JSONL files to a folder you choose; the add-on makes no
network connections.

Scripts and agents can use the same recorder::

    import sys
    rec = next(m for n, m in sys.modules.items() if n.split(".")[-1] == "tessera_session_recorder")
    rec.start()
    with rec.agent_step("my-agent", note="add a cube"):
        bpy.ops.mesh.primitive_cube_add()
    rec.stop()

or, without importing anything, through operators:
``bpy.ops.tessera_recorder.start()``, ``agent_begin(label=...)``, ``agent_end()``,
``flush()``, ``snapshot()``, ``stop()``. Always close an agent step in a
``finally`` block: a step left open credits every later change to the agent.
"""

bl_info = {
    "name": "Tessera Session Recorder",
    "author": "Tessera",
    "version": (0, 1, 0),
    "blender": (3, 6, 0),
    "location": "View3D > Sidebar > Recorder",
    "description": "Record what you or your agent did in a session to local JSONL files",
    "category": "System",
}

from . import capture, ui  # noqa: E402
from .capture import (  # noqa: E402,F401
    RecordingWriteError,
    active_location,
    agent_step,
    begin_agent,
    end_agent,
    end_all_agents,
    failure_message,
    open_agent_steps,
    event_count,
    is_recording,
    note,
    pause,
    poll,
    resolve_location,
    resume,
    session_dir,
    snapshot,
    start,
    state,
    stop,
)


def register():
    ui.register()
    capture.register()


def unregister():
    capture.unregister()
    ui.unregister()
