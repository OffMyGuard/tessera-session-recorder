# Tessera Session Recorder

> Record every modeling step, face extrusion, and human or AI edit locally in Blender, then turn it into a clean step-by-step trace any AI agent can read or replay.

## Quickstart

1. **Install (10 seconds, no Python setup needed):** Download `tessera_session_recorder-0.1.0.zip` from **Releases** and drag-and-drop it onto Blender 4.2–5.0 (or `Edit > Preferences > Add-ons > Install...` on Blender 3.6 LTS–4.1).
2. **Open the panel:** Press `N` in the 3D Viewport, then open the **Recorder** tab.
3. **Record:** Press **Start Recording** and model as usual (human or agent). Press **Stop** when done.
4. **Hand to your AI agent (1 click):** Press **Copy Agent Trace** right in the Recorder panel and paste straight into any AI assistant — or press **Replay Last Session** to scrub through every step safely in an isolated scene (`Replay <session>`) without touching your work.

### What Your AI Agent Sees

Instead of parsing raw JSONL or guessing from a finished `.fbx`, your agent gets a compact, deterministic trace (from **Copy Agent Trace** or `python -m tessera_recorder explain <session> [--json]`):

```markdown
# Session Trace: 044c99785fe44ffd9baceaf1aceca8a8
- Scene: `Scene` | Status: `complete` | Steps: 6

- **#3 [human] NOTE:** Block out stylized pedestal chalice
- **#7 [human]** `mesh.extrude_region_move` on `Pedestal` — `+0.75m Z (dist 0.75)`
  - mesh: verts 8 -> 16 (+8), faces 6 -> 12 (+6), bbox +0.75m Z
  - extrusion lineage: source faces [0] -> cap [6], walls [0, 7, 8, 9] (dist 0.75m, along normal 0.75m)
- **#12 [agent:my-agent]** `modifiers_changed` on `Pedestal` — *Add EdgeBevel (width 0.05, segments 2)*
- **#15 [agent:my-agent]** `object_renamed` on `ChaliceHero` — *Polish chalice silhouette*
```

Everything below is the detail: what is recorded, privacy, limits and the file format.

A Blender add-on that records what you, or an agent working in Blender for you,
did during a session: the operations you ran, the objects that were added,
moved, scaled, renamed or reshaped, modifier and Edit Mode selection changes,
mode changes, undo and redo, and scene snapshots. Each recording is a folder of
plain JSON Lines files that you can read, validate, share and **replay**: the
replay rebuilds the session step by step in Blender, re-running the recorded
operations, and checks the result against every snapshot (see Replay).

- **Off until you turn it on.** Nothing is recorded until you press
  **Start Recording**. A red "Recording session" indicator shows in the status
  bar while it runs.
- **No network.** The add-on makes no network connections, and recording and
  replaying start no other programs (the build refuses network, subprocess and
  dynamic-code imports in shipped code). The one exception is yours to trigger:
  **Open Recordings Folder** and **Last Session** ask Blender (its
  `wm.path_open` operation) to show the folder in your system's file browser.
  Recordings are written to a folder you choose; if that folder is synced or on
  a network drive, they travel wherever that folder goes.
- **Private by default.** Paths, user and computer names, e-mail addresses and
  anything that looks like a credential are replaced by `[REDACTED]` before
  they are written (details under Privacy).
- **Human and agent work kept apart.** Every event says who made the change
  (`human`, `agent`, `system`) and whether that was declared or inferred.
- **Never loses data quietly.** If the folder stops accepting writes, the
  panel and status bar say so at once and nothing observed is thrown away
  (see "If writing fails").
- **Open format.** See [FORMAT.md](FORMAT.md). A small pure-Python package
  (`tessera_recorder`, no Blender needed) reads and validates recordings.

## Why this add-on (vs. timelapse or macro tools)

Timelapse add-ons (like MeshTape, ReplayCam, or Shaping Recorder) are built for rendering videos, and macro tools (like Action Recorder) repeat button clicks. **Tessera Session Recorder** is built specifically for **Human + AI Agent workflows**: every step records who did it (`human` vs. `agent`), writes an open local `.jsonl` log (`FORMAT.md`), replays deterministically in an isolated scene with strict geometry safety budgets, and can generate a compact **agent-readable trace** (`python -m tessera_recorder explain <session>`) with per-step mesh diffs and deterministic **face-extrusion provenance** (`source_faces -> cap_faces + wall_faces`, vector, distance, and normal alignment).

## Install & Verified Compatibility

One universal `.zip` works across **Blender 3.6 LTS through 5.0** with zero Python setup and zero external dependencies (verified end-to-end across all five series: `33/33` E2E checks passing on each, `0.23–0.29 ms` idle timer overhead):

| Blender Version | Install Method | E2E Status |
|---|---|---|
| **3.6.23 LTS** | Edit > Preferences > Add-ons > Install... | Verified (`33/33`) |
| **4.0.2** | Edit > Preferences > Add-ons > Install... | Verified (`33/33`) |
| **4.2.23 LTS** | Edit > Preferences > Get Extensions > Install from Disk... | Verified (`33/33`) |
| **4.5.17 LTS** | Edit > Preferences > Get Extensions > Install from Disk... | Verified (`33/33`) |
| **5.0.1** | Edit > Preferences > Get Extensions > Install from Disk... | Verified (`33/33`) |

1. **Download the universal zip** from GitHub **Releases** (`tessera_session_recorder-0.1.0.zip`).
2. **Blender 4.2 and newer:** Drag and drop the `.zip` onto the Blender window (or open **Edit > Preferences > Get Extensions** → top-right drop-down → **Install from Disk...**).
3. **Blender 3.6 LTS – 4.1:** Open **Edit > Preferences > Add-ons > Install...**, pick the `.zip`, then tick **Tessera Session Recorder**.
4. **Build from source (optional, for developers):** `python build_zip.py` reproduces `dist/tessera_session_recorder-<version>.zip` byte-for-byte using only the Python 3.10+ standard library.

The controls live in the 3D Viewport sidebar (press `N`), tab **Recorder**:
Start Recording, Pause / Resume, Stop, **Copy Agent Trace** (available right
after stopping — copies a compact Markdown trace with mesh diffs and
face-extrusion provenance straight to your clipboard), and Open Recordings
Folder. In the **Replay** sub-panel you get one-click **Replay Last Session**,
step scrubbing with parameter previews, and **Return to My Scene**. You can
also run `python -m tessera_recorder explain <session_dir> [--json]` from any
terminal or agent script.

## Where recordings land

The recordings folder is the first of these that is set:

| Order | Setting | Example |
|------|---------|---------|
| 0 | A folder a script passes for one session: `start(directory=...)` or `bpy.ops.tessera_recorder.start(directory=...)` | `bpy.ops.tessera_recorder.start(directory="D:/Takes")` |
| 1 | Add-on preference **Recordings folder** (Edit > Preferences > Add-ons > Tessera Session Recorder) | `D:/Recordings` |
| 2 | Environment variable `TESSERA_RECORDINGS_DIR` | `TESSERA_RECORDINGS_DIR=/data/recordings blender` |
| 3 | Config file `tessera_recorder.toml` (or `tessera_recorder.json`) in Blender's user config folder, the folder that holds `userpref.blend` | `recordings_dir = "D:/Recordings"` |
| 4 | Default: `Tessera Recordings` inside your Documents folder | |

Row 0 applies only to the session that script starts; the next session goes
back to rows 1 to 4.

Details:

- The folder is created if it does not exist. If it cannot be created or
  written to, recording does not start and you get a message naming the folder
  and the reason. The recorder never falls back to a different folder on its own.
- Each session gets its own subfolder named by local start time and scene name,
  for example `2026-12-03_184512_Scene`. The scene name is redacted first, so a
  scene called `password=...` gives a folder ending in `_REDACTED`. A second
  session in the same second gets `_2` appended.
- Every setting, row 0 included, is cleaned the same way: surrounding quotes
  are removed, `~` becomes your home folder and environment variables are
  expanded, then a relative path is made absolute. `$NAME` and `${NAME}` work
  on every system; `%NAME%` works on Windows only. A preference or row-0 folder
  that starts with `//` is relative to the open .blend file. In the config
  file, a relative path is relative to the config file's folder. TOML example:

  ```toml
  # tessera_recorder.toml
  recordings_dir = 'D:\Recordings'      # single quotes: backslashes kept as written
  ```

  JSON example: `{"recordings_dir": "D:/Recordings"}`. If both files exist, the
  TOML file is read first.
- Changing the setting while recording affects the next session.
- To check what would be used without starting Blender:
  `python -m tessera_recorder where --config-dir "<Blender config folder>"`.

## What gets recorded

| Event | What it holds |
|-------|---------------|
| `operator` | Operations you run from Blender's interface (menus, shortcuts, buttons, the Adjust Last Operation panel): operator id, label, safe parameters, and the mode, active object and selection the recorder last observed before it noticed the operation (it checks every half second, so this is the last observed context, not necessarily the context at the exact moment of the operation) |
| `object_added`, `object_removed`, `object_renamed`, `parent_changed` | The object's name, type, transform, materials, modifier stack and mesh counts |
| `transform_changed` | Location, rotation and scale before and after, plus which of them changed |
| `mesh_changed` | Vertex, edge and face counts before and after, plus a 16-character fingerprint of the vertex positions and the whole topology (edges and face boundaries included) for meshes under the vertex limit (20,000 by default) |
| `materials_changed`, `selection_changed`, `mode_changed`, `undo`, `redo`, `file_saved` | What the name says. `selection_changed` lists up to 64 names and counts the whole selection |
| `modifiers_changed` | An object's modifier stack before and after: each modifier's name, type and settings (numbers, true/false values, short names, and the names of objects it points at) |
| `edit_selection_changed` | In Edit Mode: which vertices, edges and faces of the edited mesh are selected (as index ranges) and the select mode, so a replay can run the next Edit Mode operation on the same faces |
| `snapshot` | A snapshot file of the scene (objects, transforms, dimensions, mesh counts, modifiers, selection, mode; optionally full mesh geometry) at start, at stop and when you press Take Snapshot, with a 16-character scene fingerprint the replay compares against |
| `agent_step_start` / `agent_step_end` | An agent's declared unit of work: label, step number, optional note, hash and length of the code it ran |
| `note`, `session_*`, `recorder_error` | Notes, start / pause / resume / stop, and the type name of any internal error or write failure |

Operation parameters are filtered: only numbers, true/false values, short names
and short lists are kept, and any parameter whose name suggests a file path,
text, code, a key or a token is dropped. An operation run in Edit Mode also
carries the Edit Mode selection the recorder last observed.

**Exact geometry for replay** (preference **Store exact geometry for replay**,
on by default). Whenever a mesh under the vertex limit is added or changes, the
recorder also writes its exact vertex positions, edges and faces to
`geometry/<fingerprint>.json` in the session folder (one file per distinct mesh
state). This is what lets a replay restore changes it cannot re-run, such as
sculpting or a script that moves vertices directly. It also means **a recording
holds your actual models**, not only counts: anyone with the session folder can
rebuild those meshes. Switch the preference off if that is not acceptable; the
session then keeps only counts and fingerprints, and mesh changes that cannot
be re-run are reported as divergences on replay.

**Text that is recorded** (after redaction): object, mesh, material and scene
names, operation labels, short text parameters such as `GLOBAL`, notes you or
an agent add, agent labels and the optional owner label. Names can say a lot
about a project, so read a recording before you share it.

**Not recorded:** screenshots, video, audio, keystrokes, mouse movement, the
contents of text fields that are not operation parameters, the contents of
your .blend file (other than the mesh geometry above), other applications, and
changes Blender does not report as the object-level changes above: the
evaluated (modifier-applied) geometry, modifier settings that are not plain
values (images, node groups, data other than objects), material and shader
node settings, custom properties, animation data, and anything that changes no
transform, mesh count, fingerprint, modifier, material slot, name, parent,
selection or mode.

Scene changes are seen by comparing the scene every half second (adjustable).
A change that keeps moving, such as a drag, is written once when it settles.
Mesh edits made in Edit Mode are written when you leave Edit Mode; the
individual Edit Mode operations are recorded as `operator` events as you go.

**Pause is not a privacy boundary.** Pause pauses observation: while paused, the
recorder does not watch the scene and writes no new events (events that were
already waiting to be written are still retried). It does not hide what you did: anything you
create or change while paused is part of the scene afterwards, so it shows up
in later snapshots (including the one taken at stop) and as the "before" side
of later changes. Stop recording, or delete the session, if something must not
be recorded at all.

## Privacy

- The add-on makes no network connections. Recordings stay in the folder you
  chose; whether they leave your computer depends on that folder (for example
  a cloud-synced or network folder copies them).
- Every string is redacted before it is written, dictionary keys included.
  Replaced by `[REDACTED]`:
  - file paths: every absolute path (`D:\...`, `/...`), network paths
    (`\\server\share\...`), paths that start with an environment variable
    (`%USERPROFILE%\...`, `$HOME/...`) and `~/...` paths, plus your real home
    folder wherever it appears. A `.blend` file keeps only its file name;
  - your user name and computer name as whole words (very generic names such as
    `user` or `admin` are left alone), e-mail addresses, and assignments such
    as `USERNAME=...` or `COMPUTERNAME=...`;
  - credentials: `name=value` or `name: value` where the name is a credential
    word (password, token, secret, api key, auth...), bearer headers of any
    length, well-known key prefixes, JSON web tokens, private key blocks, long
    random strings and base64-encoded text; percent-encoded text is decoded once
    and checked with the same rules;
  - any value stored under a dictionary key that names a credential
    (`password`, `token`, `api_key`, `AWS_SECRET_ACCESS_KEY`...), whatever it
    looks like.
- Redaction is a heuristic. Text in other encodings, unusual spellings and
  personal details that are not on the list above can still get through, and
  names you give objects are kept. Inspect a recording before you share it;
  `python -m tessera_recorder validate` flags file paths as errors and other
  look-alikes as warnings.
- `session.json` stores the .blend file's name and a SHA-256 hash of it, never
  its folder. The optional **Owner label** preference is empty by default.
- Agent code is stored only as a hash and a length unless you switch on
  **Store agent code**; even then it is redacted before it is written.
- Mesh geometry is stored for replay unless you switch off **Store exact
  geometry for replay** (see What gets recorded). Geometry is numbers, not text,
  so redaction does not apply to it.

## If writing fails

If the recordings folder stops accepting writes (disk full, drive removed,
permissions changed), the recorder:

- shows "Recording cannot write to its folder" with the reason in the panel
  and "Recording: cannot write" in the status bar, and prints the reason to
  Blender's console once;
- keeps every event it had already observed in memory, in order, and retries
  them on every check; while they wait it does not read new changes, so memory
  use stays small and nothing is duplicated. Changes you make meanwhile are
  picked up, combined, on the first check after writing works again;
- once writing works again, writes the waiting events first and then a
  `recorder_error` event (`where: "write"`) recording how many attempts failed;
  a failed update of `session.json` is retried the same way, before any later
  event, so a reader never misses a part of the recording;
- holds at most 10,000 waiting events. When that many are waiting, calls from
  scripts and agents (notes, custom events, agent steps, snapshots) raise
  `RecordingBackpressureError` instead of queueing more, and changes Blender
  reports by itself (undo, redo, saves) are counted as refused; the count is
  written to the `recorder_error` event and to `session.json`
  (`refused_events`).

Pausing while writing fails keeps retrying the waiting events.

**Stop** cannot finish a session while events are still waiting. The session
then shows **Finishing** in the panel and status bar: nothing new is observed,
the waiting events are retried, and the session finishes by itself as soon as
writing works again (or press Stop again). **Stop and Discard Waiting Events**
finishes at once; the number of lost events
is written to `session.json` (`unwritten_events`) if that is still possible,
and `validate` then reports the session as damaged. When Blender closes, a new
file is opened or the add-on is disabled while writing is failing, the session
is finished the same way and the loss is printed to the console.

## Replay

A recording can be replayed: the session is rebuilt from its first snapshot and
every recorded step is run again in order. Operations are re-run with their
recorded parameters, after restoring the mode, active object, selection and
Edit Mode selection they were recorded with; every scene event is then checked
against the replayed scene (and applied when the replay did not produce it, for
example a property an agent set from a script); at every snapshot the replayed
scene's fingerprint is compared with the recorded one. Who made each step,
person or agent, is carried into the report.

- **In Blender:** sidebar > Recorder > **Replay** > **Replay Last Session**
  (the session you just recorded, or the newest one in your recordings
  folder), or the folder button next to it to pick any session folder. The
  session is rebuilt in a new scene called `Replay <session>` (your own scenes
  are not changed; replaying the same session again rebuilds that scene). The
  panel shows the result and a step player: **First**, **Previous**, the
  **Step** slider (its range is the session's own steps), **Next** and
  **Last**. The card under it names the step shown, for example
  `Step 12 / 48 — Extrude Region and Move`, who made it (a person or which
  agent) and whether the replay reproduced it; **Details** holds the counts and
  the report path. Each move replays the session again from its start up to
  that step. **Go to Step** does the same from a script. Replay is not
  available while recording.
- **From the command line** (source folder only, see Command line):

  ```
  python -m tessera_recorder replay "<session folder>" --blender "<path to blender>" [--out replayed.blend] [--until-step N]
  ```

  This runs ONE background Blender (`-b --factory-startup`, a temporary
  profile, so your add-ons, startup file and preferences are not loaded or
  changed). It refuses to start when the computer's memory is more than 85%
  used, and a watchdog stops that Blender, and only that one, above 4 GB of
  memory or after 300 seconds (`--max-system-ram-percent`, `--max-memory-mb`,
  `--timeout`). `--start-blend` starts from the recorded .blend instead of the
  first snapshot (its SHA-256 must match the recording). Exit codes: 0 every
  snapshot matched, 1 diverged, 2 refused, 3 time limit, 4 memory limit, 5
  Blender error. `--dry-run` classifies every step without Blender.

The report is a JSON Lines file (one row per step, then a summary; format in
FORMAT.md), written next to `--out` or in the current folder, and never inside
the session folder. Each row is `ok`, `diverged` (with the reason, for example
"transform in the replay was ..., recorded before ..., after ...") or `skipped`
(with the reason). The summary gives the steps replayed, the snapshots matched
and the first divergence. A replay is `matched` only when nothing diverged and
every snapshot matched.

Steps that are never re-run, by class:

| Class | Examples | Why |
|-------|----------|-----|
| `history` | `ed.undo`, `ed.redo` | their effect is replayed from the scene events recorded after them |
| `file_or_dialog` | `wm.*`, `file.*`, imports, exports, preferences, renders | a recording is data; the replay never runs these |
| `view_or_ui` | `view3d.*`, `screen.*`, tool switches | change nothing the recording tracks |
| `mouse_selection` | `view3d.select`, box, circle and lasso select, `loop_select` | need the mouse position; the recorded selection is applied instead |
| `brush_stroke` | sculpt and paint strokes | strokes are not recorded; the result is restored from the recorded geometry |
| `unsafe` | bakes, quick effects, anything with export/import/file/save/script in its name | may write files or run long simulations |
| `not_allowlisted` | any operator that is not on the reviewed list (`replay.REVIEWED_OPERATORS`: built-in modelling operators such as primitives, extrude, inset, bevel, subdivide, transforms, modifiers, materials and UV projections), including every operator another add-on registers and `object.add_named` | the recording only names an operator; the replay runs nothing it has not reviewed |
| `invalid` | malformed ids | not a Blender operator name |
| `parameter_limit` | growth parameters above their limit (`number_cuts` 16, `segments` and `ring_count` 64, `subdivisions` 6, `levels` 4, `count` 64...), any other whole number above 1000, linked duplicates, modifier types that are not reviewed, or a step whose estimated growth passes the vertex limit | checked before the operator runs |

Guards checked before anything is built or run: the start snapshot and every
geometry file must fit the vertex limit (250,000); modifiers are rebuilt only
for reviewed types (Subdivision, Mirror, Bevel, Solidify, Array, Boolean...)
and never with settings that name files, caches, scripts, node groups,
textures or images; geometry files with illegal faces or edges are refused.
After every replayed operator the replay checks that no object in the replay
scene shares its data with an object outside it, and stops if one does, so a
recording cannot reach your own objects. A session that does not validate is
refused. Skipped operations do not make a replay diverge when the scene events
after them bring the scene to the recorded state.

Blender may number the new vertices, edges and faces of an operation (an
extrusion, for example) differently from one run to the next. The replay then
compares the shape itself (every vertex at the same place, the same edges and
faces with the same winding) and, when only the numbering differs, restores the
recorded numbering so later recorded selections still point at the same
elements. Any other difference is a divergence, and its reason names the first
part that differs (vertex positions, edges or faces).

The panel replay runs inside your Blender, without the command line's
separate process and watchdog: replay sessions from people you trust there,
and use the command line for anything else.

## Agents and scripts

Changes made inside an agent step are recorded with `actor: "agent"` and the
agent's label. That includes operations that land in Blender's operation
history while the step is open. The simplest way is the add-on's operators,
which need no import. **Always close the step in a `finally` block**: a step
that is left open (for example because the agent's code raised an error) tags
every later change, a person's included, as the agent's.

```python
import bpy
bpy.ops.tessera_recorder.start()
bpy.ops.tessera_recorder.agent_begin(label="my-agent", note="block out the base")
try:
    bpy.ops.mesh.primitive_cube_add()
    bpy.context.active_object.scale = (2.0, 1.0, 0.5)
    bpy.ops.tessera_recorder.flush()    # optional: write the step's changes so far, mid-step
finally:
    bpy.ops.tessera_recorder.agent_end()   # also writes the step's remaining changes
bpy.ops.tessera_recorder.stop()
```

From Python you can also use the add-on module directly, which gives you the
`agent_step()` context manager (it closes the step even when the block raises).
Blender loads extensions under a generated module name (for example
`bl_ext.user_default.tessera_session_recorder`), so look it up by its last part:

```python
import sys, bpy
rec = next(m for n, m in sys.modules.items()
           if n.split(".")[-1] == "tessera_session_recorder")
rec.start()
with rec.agent_step("my-agent", note="block out the base"):
    bpy.ops.mesh.primitive_cube_add()
    bpy.context.active_object.scale = (2.0, 1.0, 0.5)
rec.stop()
```

`rec.poll()` does the same as the `flush` operator: write pending changes
straight away instead of waiting for the next half-second check.

Call these from Blender's main thread, as Blender requires for any access to
its data. An agent or tool server that works on another thread must hand the
call to the main thread (for example through a `bpy.app.timers` callback): the
module functions refuse a call from another thread with `WrongThreadError`
before they read anything, and the add-on's own handlers ignore one.

If a step is left open, the panel shows **Agent step open: <label>** in red,
the status bar shows "Agent step open", and **Close Open Agent Steps** (also
`bpy.ops.tessera_recorder.agent_end_all()` or `rec.end_all_agents()`) closes
it; the closing event says `closed_by: "user"`.

A tool bridge that lets an agent run code in a shared Blender session (for
example an MCP server's "run code" tool) should wrap each call in
`agent_step()` (or `agent_begin` / `agent_end` in `try/finally`), so every
call is credited to the agent and nothing else is.

Who gets the credit outside an agent step:

1. `TESSERA_RECORDER_ACTOR`, if it was set when recording **started**:
   `human`, `agent` or `agent:<label>` (explicit). It applies to the whole
   session; changing the variable while recording has no effect until the next
   session. The panel shows the value in force;
2. otherwise, Blender running in background mode (`blender -b`): `agent`,
   labelled `background-script` (inferred);
3. otherwise `human` (inferred).

Operations from Blender's interface outside agent steps are `human` unless
`TESSERA_RECORDER_ACTOR` says otherwise. Blender keeps an operation history of
operations run with undo enabled, which is what menus, shortcuts and buttons
do; a plain `bpy.ops` call from a script is not added to it. That is why agent
work normally shows up as object and mesh changes rather than `operator`
events. A script that passes the undo flag, for example
`bpy.ops.mesh.primitive_cube_add('EXEC_DEFAULT', True)`, does land in the
history: inside an agent step it is credited to that agent; outside one it is
recorded as `human` (or as `TESSERA_RECORDER_ACTOR` says).

## Command line

The `tessera_recorder` package needs only Python 3.10 or newer, and no Blender.
Run it from a folder that contains the `tessera_recorder` folder:

- **With only the zip:** unzip it anywhere, then
  `cd tessera_session_recorder` (the folder inside the zip).
- **From this source folder:** run it here.
- **From the installed add-on:** Blender 4.2 and newer keep it in
  `<Blender user folder>/<version>/extensions/user_default/tessera_session_recorder`,
  where the Blender user folder is
  `%USERPROFILE%\AppData\Roaming\Blender Foundation\Blender` on Windows,
  `~/Library/Application Support/Blender` on macOS and `~/.config/blender` on
  Linux. To be sure, type this in Blender's Python console:
  `bpy.utils.user_resource('EXTENSIONS', path='user_default')`.

Then:

```
python -m tessera_recorder validate "<session folder>"     # exit code 0 when valid
python -m tessera_recorder summarize "<session folder>"    # counts by type, actor, operation
python -m tessera_recorder list ["<recordings folder>"]
python -m tessera_recorder where
python -m tessera_recorder replay "<session folder>" --dry-run      # plan only, no Blender
```

`replay` without `--dry-run` starts Blender, so it is only in the source
folder: the add-on zip does not contain the launcher (`launch.py`,
`blender_runner.py`). In the zip, use the Replay panel in Blender.

Add `--json` for machine-readable output.

`VALID` means the folder passed the structural, privacy and checksum checks in
FORMAT.md: it is well formed, consistent, and (for a finished session) every
file still matches the hash written at stop with nothing added. Those hashes
are stored inside the session, so they catch accidental damage, not deliberate
edits: someone who edits a file can recompute them. `VALID` therefore does not
prove who made a recording or that it is complete; `validate` says so in a
warning every time.

`summarize` is not a check: it counts what it can read, skips lines it cannot,
and lists those under "Warning:". Run `validate` before trusting a summary.

## Limits

- Interactive operation capture reads Blender's operation history, which keeps
  only recent entries. If Blender reuses a freed history entry for an identical
  operation with identical parameters between two checks, that repeat is missed.
- Meshes above the vertex limit get counts only, so a vertex move that keeps
  the counts the same is not detected on them.
- Durability: each event is handed to the operating system as soon as it is
  written, so if Blender itself crashes, every event written up to that moment
  is kept. If the whole computer loses power, events can also be lost from the
  operating system's cache; the recorder asks it to put events on disk at
  least every 5 seconds while recording, and at pause and stop, which narrows
  that window but cannot rule it out on every disk.
- A session that was not stopped (for example Blender crashed) keeps status
  `recording` or `paused` in `session.json` and has no file hashes. `validate`
  reports that as a warning, not an error.
- Untested so far: real mouse-and-keyboard use of the panel and the half-second
  timer running on its own in an interactive Blender, and recording overhead
  on large scenes (background-mode Blender and a stand-in for Blender were
  used instead).
- Replay re-runs operations in a different Blender process, so an operation
  whose result depends on something the recording does not hold (the view,
  the mouse, random seeds, add-ons that are not installed) can diverge. The
  recorded scene events and geometry then bring the replay back to the
  recorded state, and the report says where it diverged. Objects other than
  meshes, empties, cameras and lights are rebuilt from the first snapshot as
  empties.

## Development

See CONTRIBUTING.md for how to report problems and send changes.

```
python -m pytest                      # core, config order, the add-on against a stand-in bpy, build checks
python build_zip.py                   # dist/tessera_session_recorder-<version>.zip + .sha256
python tests/run_blender_e2e.py --blender <path to blender>   # real Blender, background mode, throwaway profile
python tests/e2e_replay_check.py --blender <path to blender>  # real Blender: record, replay, scrub; prints JSON
```

`tests/e2e_replay_check.py` checks memory first (refuses above 85% used), then
runs ONE background Blender with a temporary profile under a 4 GB / 300 s
watchdog that stops only that process. Inside it, it records a session (add a
cube, move it, an agent step, extrude a face in Edit Mode, add a modifier),
replays it, checks every snapshot and the final fingerprint, scrubs to earlier
steps, replays through the panel operator into a new scene, and times the
recorder's checks.

`tests/run_blender_e2e.py` starts Blender in background mode with a temporary
user config, scripts, data-files and extensions folder, so your own add-ons and
preferences are not touched. It installs the zip, records a scripted session
and checks the result.

`tests/test_adversarial_codex_r1.py` holds adversarial tests written by an
independent reviewer; see the note at its top.

## Licence

Licensed under the GNU General Public License v3.0 or later (`GPL-3.0-or-later`);
see [LICENSE](LICENSE). Third-party components are listed in
[THIRD_PARTY.md](THIRD_PARTY.md).
