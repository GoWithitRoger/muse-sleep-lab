# Results viewer

The results viewer is a read-only web app (PWA) for looking at analyzed nights
in a phone-sized layout. It shows each night's hypnogram, stage totals,
coverage, and caveats, plus trends across nights. It cannot record, analyze, or
change anything; the Lab Center on the Mac does that.

## Use it on the Mac (works today)

1. Analyze the night in the Lab Center (select it in Results and run analysis).
2. Open `http://127.0.0.1:8765/viewer.html` while the Lab Center is running
   and tap **Sync** to load analyzed nights, or tap **Import** to load a
   snapshot file.

**Remove all nights from this device** (on the Trends tab) deletes the nights
imported into this browser after a confirmation dialog. It does not touch
recordings or reports on the Lab Center, so you can sync or import them again.

To create a snapshot file of every analyzed night:

```sh
uv run python scripts/export_results_snapshot.py --output ~/Desktop/muse-sleep-results.json
```

Nights without whole-night staging are skipped and listed by id; re-run night
analysis for them. The command scans the default recordings directory unless
`--recordings-dir` is given.

## Phone use (not available yet)

The viewer is built to install on an iPhone (Share → Add to Home Screen) and
to import a snapshot moved over with AirDrop or Files. That needs the viewer's
static files, which contain no sleep data, served from an HTTPS address the
phone can reach. The Lab Center is loopback-only by design, and no such hosting
is set up yet; choosing one is a separate decision (see Design decisions).

## What a night shows

The viewer reads the `sleep_results_summary` contract (schema version 2),
built by `muse_sleep_lab/results_summary.py` from a night's
`night_analysis.json`. It never re-runs scorers.

- **Hypnogram:** a 30-second grid on wall-clock time from the start of the
  night. Each slot is a stage (W, N1, N2, N3, REM), `?` for recorded time that
  was not staged (artifact or unscored), or `-` for time with no capture. Gaps
  are drawn as gaps, never compressed away.
- **Totals:** time in bed, recorded and not-recorded time, total sleep, stage
  minutes, wake after sleep onset, and the share of staged time spent asleep.
  Classic sleep efficiency is not shown because unrecorded time would have to
  be counted as wake or sleep. Sleep-onset latency is shown only when every
  slot before sleep onset was recorded and staged.
- **Scoring input:** the EEG derivation used (for example AF8−TP9) and whether
  an eye-movement proxy was available.
- **Trust badge and caveats:** derived from unscored time, low-confidence
  epochs, unrecorded time, and whether the night was scored as one recording.
  There is no composite "sleep score": a confident single number would look the
  same whether the scorer was right or wrong.

Synthetic nights also show the scenario's generated stage totals next to the
scorer output.

## Privacy

The Lab Center stays loopback-only; the phone never connects to the Mac. A
snapshot contains night ids, start and stop times, stage estimates, and
confidence values. It contains no raw EEG, recordings, or file paths. Treat it
like a report and see `../PRIVACY.md`.

The viewer's service worker only controls viewer pages and never caches
`/api`, `/ws`, or `/recordings` responses; imported nights live in IndexedDB.

## Design decisions

| Option for reaching the phone | Decision |
| --- | --- |
| Serve the Lab Center on the local network | Rejected: breaks the loopback-only rule, and plain `http` on a LAN address cannot install as a PWA on iOS. |
| Private overlay network with HTTPS (for example Tailscale) | Possible later, opt-in, behind its own architecture decision: it needs real authentication. |
| Exported snapshot file | Chosen: leaves the privacy and threat model unchanged. |
| Hosted sync service | Rejected: contradicts the local-first scope. |
| Native app writing to Apple Health | Out of scope: needs signing and distribution. |

iOS limits that shape the design: install is manual (no install prompt),
storage for sites that are not installed can be evicted (the viewer requests
persistent storage and the snapshot file stays the source of truth), and Safari
has no Web Bluetooth or HealthKit access, so recording stays on the Mac.

## Limits and next steps

- Not yet hosted for or tested on a physical iPhone.
- Results are research estimates from Muse EEG. YASA was trained on clinical
  montages, and REM is likely underestimated.
- Possible follow-ups: bedtime consistency across nights, on-device notes and
  tags, a redaction option that rounds timestamps in exported snapshots, and an
  architecture decision for opt-in live access over a private network.
