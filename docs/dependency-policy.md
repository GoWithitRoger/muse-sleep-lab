# Dependency Policy

Muse Sleep Lab is a local-first research tool. Dependencies are part of the
public trust boundary because they process raw EEG and control a local server.

## Canonical inputs

- Python dependencies are declared in `pyproject.toml` and resolved in `uv.lock`.
- Package metadata and console entry points are built with `uv build`; package
  smoke checks use a clean Python 3.12 environment.
- Web dependencies are declared in `web/package.json` and resolved in
  `web/package-lock.json`.
- Pull requests and `main` must use `uv sync --locked` and `npm ci`; checks must
  not silently rewrite either lockfile.

## Required checks

`scripts/check_all.sh` is the pre-merge gate in the private working repository. It and
the CI workflow (`.github/workflows/ci.yml`, which GitHub skips while the repo
is private) run Python tests, syntax checks, `ty`, `ruff`, `pip-audit --strict`,
Svelte checks, the production web build, `npm audit --audit-level=moderate`, and
a scrub of the allowlisted public export. The private archive's intentionally private history
is not passed to the public-history scanner; selected history and ref checks run
only inside a separately created shareable repository. A dependency update is
not complete until the relevant lockfile, tests, and audit result are all
consistent.

The Python audit exports locked third-party requirements with
`--no-emit-project`; the unpublished local project is tested and built
separately rather than incorrectly looked up on PyPI.

## Updates and exceptions

Dependabot opens weekly updates for Python, npm, and GitHub Actions. Keep major
framework upgrades separate from publication-critical security patches. A
temporary exception must name the affected package, advisory or reason, impact,
owner, mitigation, and an expiry/review date in the pull request or release
notes. Do not suppress an audit finding merely to make CI green.

The web baseline currently pins Vite to the patched `6.4.3` line. Revisit major
framework changes separately from this public-alpha baseline.

## Isolated research environments

AISleep and other experimental scorers are not main-environment dependencies.
They run in an explicitly isolated checkout and environment, and their imported
outputs must carry source-recording and scorer-version provenance before being
marked complete. Their audit status belongs to that research environment and
does not weaken the main repository's gates.
