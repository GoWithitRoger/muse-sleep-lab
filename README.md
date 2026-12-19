# Muse Sleep Lab

A local Mac app that records EEG from a consumer headband (Muse S) during naps and nights and shows the data afterward, without sending anything off the machine.

![Report generated from the built-in transport-chaos synthetic session](docs/assets/synthetic-report.png)

The screenshot shows a report generated from the built-in `transport-chaos` synthetic scenario (50 minutes of generated signal with an injected capture gap and multi-stage sleep). It is not a real recording. A second screenshot of the local web interface's Results page is in `docs/assets/lab-center-synthetic.png`.

I set the product architecture around three constraints: designing for Bluetooth gaps instead of a continuous stream, keeping all data on the machine, and refusing to call unvalidated sleep staging clinical. AI coding agents wrote the code.

## The problem

A consumer headband streams EEG over Bluetooth, and a night is eight hours. Over a Mac Bluetooth stack the stream drops, and an app that assumes one continuous recording loses the night when it does. I wanted to record sleep locally, keep the data on my own machine, and see honestly how much of the night was actually captured.

## What it does

- Records Muse S EEG and sensor data through BrainFlow.
- Writes data to disk in small, ordered segments while recording, so memory use does not grow with the length of a night.
- Shows live traces and a session history in a local web interface.
- Treats a night as one recording made of parts. Parts are verified and combined, and the night is staged once as a whole, never part by part. Missing time stays visible as gaps in every timeline.
- Builds signal-quality summaries and a night report. Sleep stages come from the open-source YASA model, with an optional experimental AISleep model run in a separate environment and shown on its own tab, not merged.
- Steps through a night in 30-second epochs on one EEG channel, jumps to flagged epochs, and saves personal notes with revision history without overwriting raw data or scorer labels.
- Compares capture duration and coverage across up to three nights, and includes a dim quiet view for nighttime use.
- Serves a read-only, phone-sized results viewer from the Mac (remote phone hosting is not set up).
- Exports one finished session as a private snapshot with a checksum manifest, and builds Python release candidates and a local macOS app candidate with integrity checks.
- Includes deterministic synthetic sessions so the full pipeline runs without a headset.

## What I decided and what the evidence showed

- **Design for gaps, not a continuous stream.** The first overnight capture on a real Mac broke into 22 parts (14 usable EEG, 8 short failed starts; a later 50-part night motivated ADR 0002). Part-by-part logs traced the failure to Bluetooth dropping below the app rather than poor electrode contact. The app now stitches parts around explicit gaps, preserves partial captures, and reports coverage honestly (95.79% wall-clock sample coverage on a later night; engineering reliability figures only — no real recordings or personal reports are in this repo).
- **Segments first, compressed derived files.** [ADR 0001](docs/adr/0001-bounded-durable-recording-pipeline.md) fixes BrainFlow's buffer to recovery needs rather than session length and writes atomic segments before assembling EDFs. [ADR 0002](docs/adr/0002-compressed-derived-capture-artifacts.md) addresses storage after an 8-hour night took 4.1 GB, keeping raw segments uncompressed as source of truth while compressing derived CSVs. Smaller decisions live in `CHANGELOG.md`, and `docs/public-release-contract.md` defines what stays out of any public copy.
- **Local only.** Recordings, reports, and the catalog stay on the Mac. The server binds to loopback with a per-launch token (see `PRIVACY.md` and `SECURITY.md`).
- **Stage the whole night, never the fragments.** YASA relies on time-of-night and night-normalized features that break down on short fragments. The pipeline scores the stitched night once, leaves capture gaps blank, and marks saturated or flat epochs as unscored artifact rather than Wake. Every report names the electrode pair used. An experimental AISleep run on one night produced numerically suspect output, so it stays isolated on an experimental tab. No composite sleep score was added because a single confident number hides scorer uncertainty.
- **Treat staging as an unvalidated research estimate.** I have never compared the sleep-stage output against clinical polysomnography, and YASA was trained mainly on clinical montages rather than a forehead band. Every report carries a non-clinical notice, and models remain on separate tabs.

## What it does not do

- Upload recordings to a hosted service.
- Promise reliable overnight recording or Bluetooth reconnect recovery. Short and nap sessions work on the one headset I tested; overnight capture is experimental.
- Provide a downloadable installer. You run it from a source checkout. The code can build a local macOS app candidate, but I have not signed, notarized, or published one, and it has not been tested on a second Mac.
- Replace a clinical sleep study. Hardware support is documented in `docs/hardware-compatibility.md`.

## Set up

Requires macOS, Python 3.12, and [uv](https://docs.astral.sh/uv/).

    uv sync --locked
    uv run python scripts/check_muse_setup.py

The analysis stack may also need `libomp` for LightGBM and YASA:

    brew install python@3.12 libomp

## Try it without hardware

Run the deterministic synthetic smoke test. It simulates a capture, assembles segments, writes an EDF file, and produces a report.

    uv run python scripts/public_smoke.py \
      --duration-s 90 \
      --seed 20260711 \
      --output-dir "$TMPDIR/muse-sleep-lab-smoke"

To view it in the web interface, start the local server on that folder and open the address it prints:

    uv run python scripts/run_lab_center.py \
      --recordings-dir "$TMPDIR/muse-sleep-lab-smoke"

Run the tests with `uv run python -m unittest discover -s tests`.

## Use it with a Muse S

For real hardware, build the source-local launcher. It provides the macOS Bluetooth permission context and starts the local web interface. This path needs a headset and was not re-run for this public copy.

    cd web
    npm ci
    npm run check
    npm run build
    cd ..
    uv run python scripts/install_web_build.py
    scripts/build_macos_launcher.sh
    open "dist/Muse Sleep Lab Center.app"

The tested hardware path is Muse S with BrainFlow `muse-s` / `p61` for short or nap sessions.

## Keep your data private

`recordings/` can contain raw EEG, device details, timestamps, reports, and sleep-stage estimates. Keep it out of shared folders and do not attach raw recordings or unredacted logs to issues. See `PRIVACY.md`.

## Limits

This is a personal research tool, not a medical device and not a diagnostic tool. Do not use it to make health decisions. It is not a supported product, and it has one tested headset and one tested Bluetooth path.

## More documentation

- `docs/architecture.md`: how the local processes and files fit together.
- `docs/capture-integrity.md`: how gaps, overlaps, and failed parts are recorded.
- `docs/results-viewer.md`: the read-only phone-sized results viewer.
- `docs/adr/0001-bounded-durable-recording-pipeline.md`: the recording pipeline decision record.
- `docs/adr/0002-compressed-derived-capture-artifacts.md`: the storage decision record.
- `docs/public-release-contract.md`: what was left out of this public copy.
- `docs/hardware-compatibility.md`: what has and has not been tested.
- `docs/synthetic-showcase.md`: expected output of the synthetic smoke test.
- `docs/troubleshooting.md`: setup and recovery help.

## License

Apache-2.0. See `LICENSE` and `THIRD_PARTY_NOTICES.md`.
