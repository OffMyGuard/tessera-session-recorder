"""Names and rules of the session recording format (see FORMAT.md)."""

FORMAT = "tessera-session"
FORMAT_VERSION = 2
RECORDER_NAME = "tessera-session-recorder"

SESSION_FILE = "session.json"
SEGMENT_PREFIX = "events-"
SEGMENT_SUFFIX = ".jsonl"
SNAPSHOT_DIR = "snapshots"
GEOMETRY_DIR = "geometry"
AGENT_CODE_DIR = "agent_code"
# Files that file browsers drop into folders they show. They are not part of a
# session: the file list written at stop skips them and validation ignores them.
IGNORED_FILES = frozenset({".DS_Store", "Thumbs.db", "desktop.ini"})
SUPPORTED_FORMAT_VERSIONS = (1, 2)

# Recorder state, also written to session.json "status".
OFF = "off"
RECORDING = "recording"
PAUSED = "paused"
COMPLETE = "complete"
STATUSES = (RECORDING, PAUSED, COMPLETE)
# Recorder state only (never written to session.json): Stop was asked for but
# the last events could not be written yet; the session finishes on its own
# once writing works again.
STOPPING = "stopping"

# Which setting chose the recordings folder (session.json "location_source").
LOCATION_SOURCES = ("api", "preferences", "environment", "config_file", "default")

# Who made the change.
ACTORS = ("human", "agent", "system", "unknown")
# How the recorder saw it.
VIA = ("operator", "scene", "api", "handler", "recorder")
# "explicit": declared by an agent step, the API or TESSERA_RECORDER_ACTOR.
# "inferred": the recorder's best guess (for example, UI operators are taken to be human).
ATTRIBUTIONS = ("explicit", "inferred")

# Every event line carries these keys with these types.
ENVELOPE = {
    "seq": int,
    "t": (int, float),
    "ts": str,
    "type": str,
    "actor": str,
    "via": str,
    "attribution": str,
    "data": dict,
}
OPTIONAL_ENVELOPE = {"agent": str, "step": int}

# Known event types and the keys their "data" object must contain.
EVENT_TYPES = {
    "session_start": ("session_id", "recorder_version", "scene"),
    "session_pause": (),
    "session_resume": (),
    "session_stop": ("reason", "event_count"),
    "operator": ("id", "params"),
    "object_added": ("object", "type"),
    "object_removed": ("object", "type"),
    "object_renamed": ("from", "to"),
    "parent_changed": ("object", "from", "to"),
    "transform_changed": ("object", "before", "after", "changed"),
    "mesh_changed": ("object", "before", "after"),
    "materials_changed": ("object", "before", "after"),
    "modifiers_changed": ("object", "before", "after"),
    "selection_changed": ("selected", "active", "count"),
    "mode_changed": ("from", "to"),
    "edit_selection_changed": ("object", "select_mode"),
    "undo": (),
    "redo": (),
    "file_saved": ("blend_name",),
    "snapshot": ("file", "sha256", "objects", "geometry"),
    "agent_step_start": ("label", "step"),
    "agent_step_end": ("label", "step", "ok"),
    "note": ("text",),
    "recorder_error": ("where", "error"),
}

# Custom event types written through the API must start with this prefix.
CUSTOM_TYPE_PREFIX = "x_"

# The recorder's own Blender operators are never recorded as user operations.
OWN_OPERATOR_PREFIX = "tessera_recorder."


def segment_name(index):
    return "%s%04d%s" % (SEGMENT_PREFIX, index, SEGMENT_SUFFIX)
