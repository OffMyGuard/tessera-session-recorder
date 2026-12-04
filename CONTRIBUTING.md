# Contributing

Thanks for helping with Tessera Session Recorder. Bug reports, recordings that
replay wrongly and small focused pull requests are all welcome.

## Before you start

- **Licence:** Tessera Session Recorder is licensed under the GNU General
  Public License v3.0 or later (`GPL-3.0-or-later`; see `LICENSE`).
- **Contributions:** Pull requests submitted to this repository are accepted
  under the same `GPL-3.0-or-later` licence. Only submit work that you have
  the right to license under `GPL-3.0-or-later`.

## Reporting a problem

Please include:

1. Blender version and operating system.
2. The add-on version (Edit > Preferences > Get Extensions, or `CHANGELOG.md`).
3. What you did, what you expected and what happened.
4. For replay problems: the replay report (`.jsonl`, the panel's Details show
   its path) and, if you can share it, the session folder. **Check a recording
   before you share it**: redaction is automatic but heuristic (README,
   Privacy).

## Development

Everything except the Blender end-to-end check runs with plain Python 3.10+
and pytest, without Blender:

```
python -m pytest -q          # the whole suite
python build_zip.py --check  # build checks only (versions, no network/subprocess/dynamic code in shipped files)
python build_zip.py          # dist/tessera_session_recorder-<version>.zip, reproducible byte for byte
```

The real-Blender check starts ONE background Blender with a factory profile
and a memory and time watchdog:

```
python tests/e2e_replay_check.py --blender "<path to blender>"
```

Rules for changes:

- Shipped code (the add-on and `tessera_recorder/`, except the source-only
  launcher) must not import network, subprocess or dynamic-code modules; the
  build refuses them.
- Every `bpy` access stays on Blender's main thread; the add-on starts no
  threads.
- The replay only runs operators on `replay.REVIEWED_OPERATORS`. Adding one
  means reviewing what it can touch (files, other data blocks, scripts) and its
  growth parameters, and adding a test.
- A change to the session format updates `FORMAT.md` and the validator, and
  keeps older sessions readable.
- Add a test for every fix, and a `CHANGELOG.md` entry.
