# Security Policy

## Supported Versions

| Version | Supported |
| ------- | --------- |
| 0.1.x   | Yes       |

## Security Model

Tessera Session Recorder runs **100% locally**. The shipped Blender add-on makes
no network connections, starts no subprocesses, and enforces static capability
checks at build time (`python build_zip.py --check`). Replaying untrusted
sessions is guarded by closed-world operator/modifier allowlists, pre-call
geometry budgets, and strict session-directory path containment.

## Reporting a Vulnerability

Please report security issues privately through GitHub's **Security Advisories**
tab ("Report a vulnerability") rather than opening a public issue. Include the
add-on version, Blender version, and a minimal reproduction session or script.
