# Third-Party Notices

Muse Sleep Lab does not copy GPL code into this repository. Runtime and build
dependencies are obtained separately through the locked Python and npm
dependency manifests.

The project license applies to this repository's original source and does not
replace the licenses of dependencies. `uv.lock` and `web/package-lock.json`
are the authoritative dependency inputs for a release. The macOS distribution
candidate embeds the locked CPython 3.12 runtime and application environment;
its builder
copies available dependency license/notice files into
`Contents/Resources/ThirdPartyLicenses/` and writes the corresponding
`inventory.json`. Keep that inventory with the app archive and metadata.

When adding a dependency or copying third-party material, contributors must:

1. record the dependency in the appropriate manifest and lockfile;
2. verify that its license is compatible with this project's Apache-2.0
   distribution plan;
3. preserve required copyright and attribution notices; and
4. update this file when source, generated assets, or license obligations are
   materially added.

No third-party source code is intentionally vendored in the current source
alpha. Research projects referenced in `docs/` are prior art or optional
external environments unless their source is explicitly included and noticed.
Compiled web assets remain covered by their npm dependency notices and lockfile;
the generated app inventory describes the embedded Python runtime.
