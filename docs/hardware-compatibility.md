# Hardware Compatibility

Muse Sleep Lab currently has one tested real-hardware path and several
diagnostic or unsupported paths. This page is public-facing; keep it concise and
avoid adding raw session logs, precise sleep timelines, MAC addresses, or
unredacted device identifiers.

## Compatibility Matrix

| Device/path | Board | Preset | Status | Evidence boundary |
| --- | --- | --- | --- | --- |
| Muse S native macOS BLE | `muse-s` | `p61` | Tested primary path | App-launched short and nap recordings have produced live EEG and saved artifacts on one tested headset. New reconnect hardening still needs a fresh long-nap or overnight run. |
| Muse S Athena diagnostic | `muse-s-athena` | `p1041` | Diagnostic only | Has produced connection evidence but zero EEG samples on the observed headset. Use only for controlled comparison after the primary path materially changes or fails. |
| Muse S BLED dongle path | `muse-s-bled` | `p61` | Unsupported without dongle wiring | BrainFlow treats this as the BLED112/bglib dongle path and requires a dongle serial port. Do not use it as native macOS BLE. |
| Synthetic headband/session | `synthetic` | synthetic | No-hardware fixture | Useful for pipeline, UI, scorer, and report regression. It is not hardware acceptance evidence. |

## Current Acceptance Gate

The next hardware gate is a real app-launched long-nap or overnight run through
`dist/Muse Sleep Lab Center.app`. The run should verify reconnect timing,
failed-part preservation, restart lineage, and UI/API sample-flow evidence as
described in internal notes not included here.

## Public Reporting Guidance

When sharing hardware results publicly, include:

- Muse model and selected board/preset.
- Launch path: app launcher, backend dev server, or CLI diagnostic.
- Final status and artifact names.
- Whether live EEG traces or rising sample counts appeared.
- Short redacted error snippets.

Do not include raw recordings, EDF/CSV files, full reports, MAC addresses,
device serials, absolute local paths, or precise personal sleep timelines.
