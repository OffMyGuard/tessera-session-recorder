# Session recording format, version 2

Format name `tessera-session`, `format_version` 2. Written by the Tessera
Session Recorder 0.2.0 and later; read and checked by
`python -m tessera_recorder validate`, which also accepts version 1 (0.1.0).
The replay report written by `python -m tessera_recorder replay` is described
at the end.

### Changes from version 1

Version 2 only adds; a version 1 reader that ignores unknown keys and event
types can still read a version 2 session.

- New event types `modifiers_changed` and `edit_selection_changed`.
- `object_added` data can carry `modifiers`; `operator` data can carry `edit`
  (the Edit Mode selection last observed before the operation).
- New folder `geometry/` with exact mesh geometry, referenced by
  `geometry_file` in `object_added` (`mesh`), `mesh_changed` (`after`) and
  snapshot objects (`mesh`). Written unless the **Store exact geometry for
  replay** preference (`options.replay_geometry`) is off.
- Snapshot files gain `scene_digest`, `mode`, `active`, `selected`,
  `selected_count` and per-object `modifiers`; `snapshot` events gain
  `scene_digest`.
- `session.json` gains the optional counter `refused_events`.
- Validation is stricter (see Validation rules): a complete session needs
  `stop_reason`, counters must be whole numbers from 0, snapshot structure and
  geometry files are checked, numbers that overflow to infinity are rejected,
  and digest fields are exempt from the privacy check only when they are
  well-formed digests.

## Folder layout

One folder per session, named `<local start time>_<scene name>`, for example
`2026-12-03_184512_Scene` (the scene name is redacted, then reduced to letters,
digits, `_` and `-`; `_2`, `_3`... is appended on a clash).

```
2026-12-03_184512_Scene/
  session.json          session header, status and (after stop) file hashes
  events-0000.jsonl     events, one JSON object per line
  events-0001.jsonl     next segment, started when the previous one reaches 8 MiB
  snapshots/0000.json   scene snapshots referenced by "snapshot" events
  geometry/<digest>.json exact mesh geometry for replay (format 2), one file per mesh state
  agent_code/<hash>.txt optional, only when "Store agent code" is on
```

All files are UTF-8 JSON (no `NaN` or `Infinity`). Lines end with `\n`. Readers
must ignore keys they do not know, so later versions can add keys without
breaking older readers. A session folder never contains symbolic links or
junctions; the writer refuses to write through one and the validator refuses to
follow one. `.DS_Store`, `Thumbs.db` and `desktop.ini`, which file browsers drop
into folders they show, are not part of a session.

## session.json

| Key | Type | Meaning |
|-----|------|---------|
| `format` | string | always `"tessera-session"` |
| `format_version` | integer | `2` (`1` for sessions written by 0.1.0) |
| `session_id` | string | 32 lowercase hex characters (random) |
| `status` | string | `recording`, `paused` or `complete` |
| `started_utc`, `ended_utc` | string / null | ISO 8601 UTC times with milliseconds, `Z` suffix. These are wall-clock times: if the computer's clock is adjusted during a session, `ended_utc` can even be earlier than `started_utc`. Use the events' `t` values for durations |
| `recorder` | object | `{"name": "tessera-session-recorder", "version": "0.2.1"}` |
| `host` | object | `app` (`"blender"`), `app_version`, `platform` (`windows`, `macos`, `linux`, `other`), `background` |
| `scene` | string | scene name at start |
| `blend_name` | string / null | .blend file name only, never its folder; null for an unsaved file |
| `blend_sha256` | string / null | SHA-256 of the .blend file at start (null if unsaved or over 128 MiB) |
| `owner` | string | the optional owner label; empty by default |
| `default_actor` | object | the actor used outside agent steps: `actor`, `agent`, `attribution` |
| `location_source` | string | which setting chose the recordings folder: `api`, `preferences`, `environment`, `config_file`, `default` (never the path itself) |
| `options` | object | recorder options in force (vertex limit, snapshot settings, `replay_geometry`, `max_pending_events`) |
| `segments` | array | event file names in order |
| `event_count` | integer | number of events; final after stop |
| `files` | object | after stop: every file in the folder except session.json, mapped to `{"sha256", "bytes"}` |
| `stop_reason` | string | after stop (required when `status` is `complete`): `user`, `file_changed`, `addon_disabled`, `blender_exit`, ... |
| `write_failures` | integer | optional, after stop: how many write attempts failed during the session (all retried) |
| `unwritten_events` | integer | optional, after stop: events that could not be written and were discarded on request; a session with this key above 0 does not validate |
| `refused_events` | integer | optional, after stop: changes reported by Blender itself (undo, redo, saves) that were refused because 10,000 events (`max_pending_events`) were already waiting to be written |

The counters are whole numbers from 0 whenever they are present.

Every key above except the optional ones is required; `ended_utc`,
`blend_name` and `blend_sha256` may be null (`ended_utc` only while the
session is not `complete`).

`session.json` is rewritten atomically (through a freshly created temporary
file) on start, segment change, pause, resume and stop. A session whose status
is not `complete` is still recording or paused, or was not stopped cleanly (for
example Blender crashed); its events are still readable.

If rewriting `session.json` fails, the recorder writes no further event until
the rewrite succeeds, so `segments` always lists every segment that holds an
event. While Stop waits for writing to work again the recorder is in an
internal `stopping` state; that state is never written to `session.json`
(the status stays `recording` or `paused` until the session is `complete`).

## Events

Each line of `events-NNNN.jsonl` is one event:

```json
{"seq":12,"t":8.412,"ts":"2026-12-03T23:45:20.412Z","type":"transform_changed",
 "actor":"agent","via":"scene","attribution":"explicit","agent":"my-agent","step":3,
 "data":{"object":"Cube","before":{...},"after":{...},"changed":["location"]}}
```

| Key | Type | Meaning |
|-----|------|---------|
| `seq` | integer | 0, 1, 2... with no gaps, continuing across segments |
| `t` | number | seconds since the session started (monotonic clock, finite, from 0, never decreases); for an event that had to wait because writing failed, the time it was observed |
| `ts` | string | wall-clock UTC time (can jump if the clock is adjusted; order events by `seq`, time them by `t`) |
| `type` | string | event type, below |
| `actor` | string | `human`, `agent`, `system` (the recorder itself) or `unknown` |
| `via` | string | how it was seen: `operator` (Blender's operation history), `scene` (scene comparison), `api` (a script call), `handler` (an undo/redo/save notification), `recorder` (lifecycle) |
| `attribution` | string | `explicit` (declared by an agent step, the API or `TESSERA_RECORDER_ACTOR`) or `inferred` (the recorder's best guess) |
| `agent` | string | agent label; present when `actor` is `agent` |
| `step` | integer | agent step number (from 1) for events inside an agent step |
| `data` | object | type-specific, below |

### Event types and their `data`

Objects are named by their Blender name at the time of the event. Vectors are
arrays of numbers rounded to 6 decimals. `rotation` follows `rotation_mode`:
three Euler angles in radians, a quaternion `[w, x, y, z]` for `QUATERNION`,
or `[angle, x, y, z]` for `AXIS_ANGLE`.

| Type | Required keys | Other keys |
|------|---------------|------------|
| `session_start` | `session_id`, `recorder_version`, `scene` | `blend_name`, `host`, `default_actor` |
| `session_pause`, `session_resume` | | `note` |
| `session_stop` | `reason`, `event_count` (including this event) | |
| `operator` | `id` (Python form, e.g. `mesh.primitive_cube_add`), `params` | `name` (label), `mode`, `active`, `selected` (up to 64 names): the last scene context the recorder observed before it noticed the operation, not necessarily the context at the instant it ran; `edit` (format 2, only when that context was Edit Mode): the Edit Mode selection, as in `edit_selection_changed` |
| `object_added` | `object`, `type` | `data`, `parent`, `location`, `rotation_mode`, `rotation`, `scale`, `materials`, `modifiers` (format 2, when the object has any), `mesh` (with `geometry_file`, format 2) |
| `object_removed` | `object`, `type` | |
| `object_renamed` | `from`, `to` | |
| `parent_changed` | `object`, `from`, `to` | |
| `transform_changed` | `object`, `before`, `after`, `changed` | `before`/`after` hold `location`, `rotation_mode`, `rotation`, `scale`; `changed` lists which differ |
| `mesh_changed` | `object`, `before`, `after` | each `{vertices, edges, faces, digest}`; `after` can carry `geometry_file` (format 2) |
| `modifiers_changed` | `object`, `before`, `after` | format 2. Each a list of `{name, type, settings}` in stack order. `settings` holds the modifier's writable plain settings filtered like operator parameters; a setting that points at an object is `{"object": "<name>"}` (`""` for none). Settings that say nothing about the result (`show_expanded`, `is_active`, `persistent_uid`...) are left out |
| `edit_selection_changed` | `object`, `select_mode` | format 2. `select_mode`: any of `VERT`, `EDGE`, `FACE`; `counts`: `[vertices, edges, faces]` of the edited mesh; `verts`, `edges`, `faces`: selected indices as inclusive ranges `[[first, last], ...]` (at most 4096 ranges each). Above the vertex limit or the range limit only `counts` and `omitted` (`over_vertex_cap`, `too_many_ranges`) are written. Written while the active object is in Edit Mode and its selection settles; leaving Edit Mode is a `mode_changed` only |
| `materials_changed` | `object`, `before`, `after` | lists of material names per slot (`null` for an empty slot) |
| `selection_changed` | `selected` (up to 64 names), `active`, `count` (the whole selection, however many names are listed) | |
| `mode_changed` | `from`, `to` | `object` (active object), modes as Blender names them (`OBJECT`, `EDIT`, `SCULPT`...) |
| `undo`, `redo` | | |
| `file_saved` | `blend_name` | |
| `snapshot` | `file`, `sha256`, `objects`, `geometry` | `bytes`, `scene_digest` (format 2, the same as in the file) |
| `agent_step_start` | `label`, `step` | `parent_step`, `note`, `code_sha256`, `code_chars`, `code_file`, `code_file_error` |
| `agent_step_end` | `label`, `step`, `ok` (true, false, or null if closed by stop or by the user) | `events` (events written inside the step), `error` (exception type name only), `closed_by` (`stop`, or `user` for Close Open Agent Steps) |
| `note` | `text` | |
| `recorder_error` | `where`, `error` (exception type name only) | `failed_attempts`: with `where` `write` and `error` `retried`, written once writing works again after failures; every event observed meanwhile was written before it. `refused_events`: changes refused meanwhile because the waiting queue was full |

Custom events written through `Recorder.record_event()` must use a type
starting with `x_` (for example `x_review_flag`). Validators accept `x_` types
and warn about any other unknown type.

### Mesh `digest`

16 hex characters: BLAKE2b (8-byte digest) over four sections in this order,
each preceded by its item count as a little-endian unsigned 32-bit integer:

1. vertex coordinates, `x, y, z` per vertex as little-endian 32-bit floats;
2. edges, the two vertex indices of each edge as little-endian 32-bit integers;
3. face corners, each corner's vertex index as a little-endian 32-bit integer;
4. faces, each face's first corner and corner count as little-endian 32-bit integers.

Everything is in Blender's order. The digest changes when any vertex moves or
any part of the topology changes (edges, loose edges and face boundaries
included), even when the vertex, edge and face counts stay the same. It is
`null` when the mesh has more vertices than the vertex limit. A mesh shared by
several objects has one digest.

## Snapshot files

`snapshots/NNNN.json`, referenced by a `snapshot` event whose `sha256` is the
hash of the file bytes:

```json
{"format":"tessera-session","kind":"snapshot","session_id":"...","taken_utc":"...",
 "geometry":false,"geometry_cap":20000,"scene":"Scene","frame":1,
 "mode":"OBJECT","active":"Cube","selected":["Cube"],"selected_count":1,
 "objects":[{"name":"Cube","type":"MESH","data":"Cube","parent":null,
             "location":[0,0,0],"rotation_mode":"XYZ","rotation":[0,0,0],"scale":[1,1,1],
             "dimensions":[2,2,2],"materials":["Material"],
             "modifiers":[{"name":"Subdivision","type":"SUBSURF","settings":{"levels":2}}],
             "mesh":{"vertices":8,"edges":12,"faces":6,"digest":"...",
                     "geometry_file":"geometry/0123456789abcdef.json"}}],
 "scene_digest":"89abcdef01234567"}
```

`geometry` (true/false) and `geometry_cap` (whole number) are always present.
Each object has a string `name`; the other fields have the types shown when
present. `selected` lists up to 256 names; `selected_count` counts all of them.
A mesh in Edit Mode has `"mesh_note"` and the geometry as of the last mode
change.

With snapshot geometry on, each mesh at or under the vertex limit also has
`"geometry": {"vertices": [[x,y,z], ...], "faces": [[i,j,k,...], ...]}`
(object-local coordinates, rounded to 6 decimals); larger meshes get
`"geometry_omitted": "over_vertex_cap"`. Exact geometry for replay is in the
geometry files instead.

### Scene digest

16 hex characters: BLAKE2b (8-byte digest) of the canonical JSON (keys sorted,
separators `,` and `:`, ASCII) of a list with one entry per object, sorted by
name then type. Each entry holds the object's `name`, `type`, `parent`,
`rotation_mode`, `materials`, `location`, `rotation` and `scale` (numbers as
floats), `mesh` as `{vertices, edges, faces, digest}` (or null) and, in format
2, `modifiers` as `[{name, type, settings}]`. Data-block names, dimensions,
`geometry_file` and snapshot geometry are left out, so a replay that rebuilds
the same objects gets the same digest. It is computed after redaction, from the
objects as written. The validator recomputes it. Replay compares scenes with it
and, when it differs, field by field with a relative tolerance of 1e-5 (mesh
digests must match exactly).

## Geometry files (format 2)

`geometry/<digest>.json`, named by the mesh digest of the state it holds:

```json
{"format":"tessera-session","kind":"geometry","session_id":"...","digest":"0123456789abcdef",
 "vertices":[x0,y0,z0,x1,...],"edges":[a0,b0,a1,b1,...],"corners":[v0,v1,...],
 "face_starts":[0,4,...],"face_sizes":[4,4,...]}
```

`vertices` are the exact 32-bit float coordinates (object-local), flattened;
`edges` are vertex index pairs; `corners` are each face corner's vertex index;
face `i` uses `corners[face_starts[i] : face_starts[i] + face_sizes[i]]`. Every
array is in Blender's order, so the mesh digest of the arrays (computed as in
"Mesh digest") equals the file name. A file is written once per digest and only
for meshes at or under the vertex limit; the recorder checks the digest before
writing and skips the file if the mesh changed in between. Mesh geometry is
numbers, not text, so redaction does not change it.

## Redaction

Before anything is written, every string, dictionary keys included, is
redacted. Redaction fails closed: whatever matches becomes `[REDACTED]`.

- File paths: every absolute path (`D:\...`, `D:/...`, `/a/b...`), UNC paths
  (`\\server\share\...`, `//server/share/...`), paths that start with an
  environment variable (`%NAME%\...`, `$NAME/...`, `${NAME}/...`), `~/...` and
  `~name/...` paths, and the current user's real home folder in any spelling of
  its separators and case. A path that ends in a `.blend` file keeps only the
  file name.
- Personal identifiers: e-mail addresses; `name=value` / `name: value` pairs
  whose name is an identity variable (`USERNAME`, `USER`, `LOGNAME`,
  `COMPUTERNAME`, `HOSTNAME`, `USERDOMAIN`, `USERPROFILE`, `HOME`...); and the
  current user name, computer name and home-folder name as whole words (at
  least 3 characters, and not a generic name such as `user`, `admin` or
  `root`).
- Credentials: `name=value` / `name: value` pairs whose name is a credential
  word (api key, access token, token, auth, secret, password, cookie,
  credentials...), bearer headers of any length, well-known key prefixes
  (`sk-`, `ghp_`, `AKIA`...), JSON web tokens, private-key blocks, unbroken
  strings of 32 or more characters mixing letters and digits with high
  randomness, and base64 of 16 or more characters that decodes to readable
  text.
- Percent-encoded text (`%3D`...) is decoded once; if the decoded text would be
  redacted, the whole encoded run is.
- Every value under a dictionary key that names a credential (`password`,
  `token`, `api_key`, `secret`, `AWS_SECRET_ACCESS_KEY`...) becomes
  `[REDACTED]`, whatever it looks like. Keys that are redacted become
  `[REDACTED]` (`[REDACTED]#2`... when several collide).
- Strings longer than 512 characters are cut to 512.

Only the recorder's own hex digests and ids, at the places this document
defines them (`session_id` and `blend_sha256` in session.json, `sha256` in
`files` and in `snapshot` events, `session_id` in `session_start` and in
snapshot and geometry files, `code_sha256` in `agent_step_start`,
`scene_digest` in snapshots and `snapshot` events, `digest` in geometry files),
are kept as they are.
The same key names in custom event data get no special treatment. Operator
parameters are filtered further: only numbers, true/false, names of up to 64
characters and lists of up to 32 such values are kept, and parameters whose
names contain words such as path, file, directory, text, code, script, key,
token, secret, password or url are dropped.

Redaction is a heuristic: text in other encodings, unusual spellings and names
chosen by the user can still carry personal information.

## Validation rules

`python -m tessera_recorder validate <folder>` exits with 0 when the folder
passes and 1 when it does not. It checks that:

- every file is JSON without `NaN`/`Infinity`, and without numbers too large
  to be finite (`1e999`);
- `session.json` has every required key above with the right type, a
  supported `format_version` (`1` or `2`), a known `status`, `default_actor`
  and `location_source`, ISO 8601 times, a `stop_reason` when complete, and
  counters (`write_failures`, `unwritten_events`, `refused_events`) that are
  whole numbers from 0;
- every event line is a JSON object with the envelope keys and the right types,
  known `actor`, `via` and `attribution` values and the required `data` keys
  for its type; `seq` runs from 0 with no gaps; `t` is a finite number from 0
  that never decreases; the first event is `session_start` with the matching
  `session_id`;
- each snapshot file is a regular file inside the session (no links), matches
  its hash, is JSON, is a `tessera-session` snapshot of this session
  (`session_id`), holds as many objects as its event says, has `geometry` and
  `geometry_cap` of the right types, has objects that are JSON objects with a
  string `name` and correctly typed fields, and (format 2) a `scene_digest`
  that matches its objects;
- each geometry file referenced by an event or snapshot is a regular file
  inside the session, is a `tessera-session` geometry file of this session,
  has consistent arrays, and its recomputed mesh digest equals both its name
  and the digest it is referenced with;
- no recorded string (keys included, file inventory included) holds a file
  path (error); digest fields are skipped only when they are well-formed hex
  digests of the documented length; strings that look like credentials or
  personal identifiers, and any value under a credential key that is not
  `[REDACTED]`, give a warning;
- for a `complete` session: the last event is `session_stop`, the event counts
  agree, no events were discarded (`unwritten_events`), every file listed in
  `files` still matches its hash, and no file was added after stop (every file
  in the folder except `session.json` and file-browser clutter is listed).

Only a torn last line of an unfinished session is accepted (as a warning).

`VALID` means these checks passed. The hashes are stored inside the session
itself, so they catch accidental damage, not deliberate edits; `VALID` does
not establish authenticity or completeness against someone who edits the files
and recomputes the hashes, and `validate` says so in a warning every time.

## Replay report

`python -m tessera_recorder replay` and the add-on's Replay panel write a JSON
Lines report (`tessera-replay-report`, version 1), never inside the session
folder. One row per replayed event, in recorded order, then one summary line.

Row:

| Key | Meaning |
|-----|---------|
| `seq`, `type`, `actor` | the recorded event's sequence number, type and actor |
| `agent`, `attribution`, `agent_step` | copied from the recorded event when present |
| `op` | operator id, for `operator` rows |
| `status` | `ok`, `diverged` or `skipped` (`planned` in a `--dry-run` report) |
| `action` | `executed` (operator re-run), `verified` (the replay already matched the recorded change), `applied` (the recorded change was applied to the replay), `compare` / `start_state` (snapshot), `noop`, `skip`, `failed`, `aborted` |
| `reason` | for `diverged` and `skipped` rows: why |
| `skip_class` | for `skipped` rows: `history`, `file_or_dialog`, `view_or_ui`, `mouse_selection`, `brush_stroke`, `unsafe`, `not_allowlisted`, `invalid`, `parameter_limit`, `selection_not_stored`, `unknown_event` |
| `snapshot` | for snapshot rows: `file`, `recorded_digest`, `replayed_digest`, `matched`, `exact`, and up to 10 `differences` |
| `resynced` | true when the replay was brought back to the recorded state after a divergence |
| `context_changes`, `params_dropped`, `notes` | what was restored before an operator, parameters this Blender did not accept, remarks |

Summary (last line, `"summary": true`): `format`, `report_version`, `steps`,
`ok`, `diverged`, `skipped`, `planned`, `operators_executed`,
`snapshots_checked`, `snapshots_matched`, `first_divergence`
(`{seq, type, reason}` or null), `skipped_by_class`, `by_actor`, `agents`,
`result` (`matched` when nothing diverged and every snapshot matched,
`diverged` otherwise, `planned` for a dry run), and `session`,
`format_version`, `until_step`, `start_seq`, `last_seq`, `target`, `scene`,
`final_scene_digest`, `last_snapshot_seq`, `last_snapshot_recorded_digest`,
`final_matches_last_snapshot`, `blender`, `aborted` where they apply. Report
rows are redacted like recordings.
