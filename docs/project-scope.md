# Project Scope

Muse Sleep Lab is a local-first macOS project for experimenting with
Muse S recordings and research-oriented sleep analysis.

It provides a synthetic no-hardware path, a local web interface, a local
recording catalog, experimental BrainFlow acquisition, and cautious reports.
It is non-clinical: it does not provide medical advice, clinical sleep
staging, a hosted service, or a public downloadable app.

Versioned Python wheel and source archives may be built as technical release
candidates. A relocatable arm64 macOS 14+ app candidate may also be built with
an embedded locked CPython 3.12 runtime and application environment. These artifacts are
for technical verification, not a public installer, and do not widen the
hardware or clinical claims below.

The distribution candidate stores data under
`~/Library/Application Support/Muse Sleep Lab/recordings` by default. The
source-local launcher remains the hardware-development and physical Muse
acceptance path; its checkout-local data behavior is separate from the
distribution candidate.

The current tested hardware path is Muse S through BrainFlow muse-s / p61 for
short or nap sessions launched from the source-local launcher. Overnight
recording and reconnect recovery are still experimental.

Recordings and reports can contain sensitive personal information. Keep them
local, use synthetic data for examples, and redact carefully before sharing
anything outside your own machine.

This public repository was cut from a larger private working repository with the
checked-in export and scrub tools. Real recordings, hardware logs and
maintainer notes were left out. See `public-release-contract.md`.
