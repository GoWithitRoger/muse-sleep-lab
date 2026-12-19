# Security

Muse Sleep Lab runs a local web service for recording control, live telemetry,
session history, reports, and artifact access. Treat it as local-only software
for trusted machines.

## Support posture

This is a personal project published as a portfolio piece, not a supported
product. The default branch is the only supported line; external scorer
environments and unreviewed forks are outside this support promise.

## Reporting security issues

Use GitHub's private vulnerability reporting form from the repository Security
tab. If it is unavailable, open an issue that says only that you have a
security concern and give no details; the maintainer will arrange a private
channel.

Do not disclose recordings, device identifiers, raw logs, exploit details, or
unpatched vulnerabilities in an issue.

When reporting a concern, include:

- A concise description of the issue.
- The affected command, endpoint, or UI path.
- Expected and observed behavior.
- Minimal reproduction steps using synthetic data when possible.
- Redacted environment details.

## Local API boundary

The backend validates local Host and Origin headers, restricts CORS to trusted
local origins, and protects API, report, and recording-file paths with a
per-launch token. The token is not user authentication.

The default service is loopback-only. Anyone who can run code as the local user,
read the recording directory, inspect the process, or access unencrypted
backups may be able to access recordings and control the service. Do not bind
the server to a shared network interface.

Optional external research scorers may execute code from a separately
configured environment. Treat that environment and its outputs as an
additional trust boundary.

Use `scripts/create_support_bundle.py` for redacted hardware/debug bundles
instead of sharing raw recordings or unredacted logs.
