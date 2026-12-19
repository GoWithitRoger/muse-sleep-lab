# Project Roadmap

This roadmap describes the local project and the work that remains. It keeps
the focus on reliable recording, clear limits, and useful local analysis.

## Privacy and sharing

Keep personal data private.

- Scrub any refreshed copy of this repository before it is published.
- Keep examples synthetic and keep real hardware evidence private.
- Maintain privacy, security, contribution, license, and attribution guidance.

## Reliable acquisition

Make long Muse S captures trustworthy even when Bluetooth or BrainFlow fails.

- Preserve durable segment files and clear recording states.
- Keep restart lineage and partial artifacts visible.
- Exercise failure and recovery paths with synthetic sessions.
- Treat fresh real-hardware long-nap or overnight validation as separate work.

## Local reports and scorer comparison

Help users review their own data without overstating automatic staging.

- Keep YASA as the baseline with visible Muse and PSG caveats.
- Keep any comparison output (such as the AISleep experiment) as evidence, not truth.
- Keep research scorers isolated until their provenance and behavior are clear.

## Running the project

Muse Sleep Lab supports reproducible Python release candidates in addition to
the source workflow. A relocatable arm64 macOS 14+ developer app candidate now
embeds a locked Python runtime and can be validated locally. The source-local
launcher remains the real Muse Bluetooth acceptance path.

The app candidate is not yet a public installer. Publication still requires
Developer ID signing, notarization and stapling, a quarantined clean-machine
test on an external Mac, and a physical Muse acceptance pass.
