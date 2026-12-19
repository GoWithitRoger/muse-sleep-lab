# Contributing

Muse Sleep Lab is a local-first personal research tool for Muse S recording and
analysis. It is not a clinical device, diagnostic aid, or treatment system.

## Before opening an issue

Do not attach raw sleep recordings, EDF files, CSV exports, SQLite databases,
full reports, or unredacted logs. These files can contain sensitive personal
data.

Prefer synthetic reproduction steps. If real Muse evidence is necessary, redact
device names, MAC addresses, exact sleep dates and times, absolute paths, and
raw signal data.

## Development setup

Start with README.md, then read docs/architecture.md for architecture
context.

Useful checks:

    uv run python -m unittest discover -s tests
    uv run python -m py_compile muse_sleep_lab/*.py scripts/*.py tests/*.py
    uv run ty check

For the web app:

    cd web
    npm run check
    npm run build

Use scripts/build_macos_launcher.sh to build the source-local launcher for real
Muse hardware.

## Change guidelines

- Keep medical and scientific claims conservative.
- Preserve non-clinical disclaimers where sleep stages or sleep quality appear.
- Keep acquisition, analysis, UI, launcher, and docs changes scoped to one lane.
- Do not commit recordings, raw sleep data, logs, generated app bundles,
  virtual environments, or local support bundles.
- Treat GPL projects as prior art unless the license strategy changes.
- Use synthetic sessions for tests and examples whenever possible.
- Use the private security route in SECURITY.md for vulnerabilities.
