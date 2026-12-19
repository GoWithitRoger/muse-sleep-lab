# Documentation Index

## Project docs

- ../README.md: setup and the main local workflows.
- ../PRIVACY.md: local data handling and redaction guidance.
- ../SECURITY.md: local security posture and reporting boundary.
- ../CONTRIBUTING.md: contribution and data-sharing rules.
- project-scope.md: product limits.
- distribution.md: source/package installation, relocatable app candidates,
  data paths, upgrades, and public-release gates.
- public-roadmap.md: current project milestones.
- hardware-compatibility.md: tested, diagnostic, and unsupported paths.
- synthetic-fixtures.md: no-hardware fixture manifest and regeneration steps.
- capture-integrity.md: durable segment and partial-state contract.
- architecture.md: local process, catalog, artifact, and analysis boundaries.
- scorer-result-schema.md: scorer result shape and non-clinical boundary.
- results-viewer.md: read-only phone results viewer and snapshot export.
- dependency-policy.md: lockfile, audit, update, and research rules.
- synthetic-showcase.md: no-hardware example output.
- troubleshooting.md: installation, launcher, capture, and analysis recovery.

## Private material

Detailed hardware evidence, dated handoffs, agent playbooks, orchestration
notes, and internal readiness reviews are not part of this repository. They
are not needed to run the project from a clean source checkout.

## What this repository contains

See public-release-contract.md and public-release-manifest.md. A locally built
macOS app is a developer candidate until the release gates in distribution.md
pass.
