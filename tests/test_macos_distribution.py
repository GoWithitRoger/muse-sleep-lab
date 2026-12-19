from __future__ import annotations

import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from scripts.macos_distribution import (
    _forbidden_path_hits,
    _materialize_symlinks,
    _remove_build_location_metadata,
    _scrub_binary_build_paths,
    _write_license_inventory,
    run_launcher_self_test,
    validate_archive,
    write_release_metadata,
)


class MacOSDistributionTests(unittest.TestCase):
    def test_launcher_self_test_rejects_nonpositive_timeout_before_launch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp) / "Muse Sleep Lab.app"
            executable = app / "Contents/MacOS/MuseSleepLabCenter"
            executable.parent.mkdir(parents=True)
            executable.write_text("launcher", encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "timeout must be positive"):
                run_launcher_self_test(app, timeout_s=0)

    def test_materialize_symlinks_removes_external_runtime_reference(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "bundle"
            root.mkdir()
            external = Path(tmp) / "external-python"
            external.write_bytes(b"runtime")
            external.chmod(0o755)
            link = root / "python3"
            link.symlink_to(external)

            _materialize_symlinks(root)

            self.assertFalse(link.is_symlink())
            self.assertEqual(link.read_bytes(), b"runtime")
            self.assertEqual(link.stat().st_mode & 0o777, 0o755)

    def test_license_inventory_copies_dependency_notice(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp) / "Muse Sleep Lab.app"
            site_packages = app / "Contents/Resources/MuseSleepLab/.venv/lib/python3.12/site-packages"
            dist_info = site_packages / "example-1.2.3.dist-info"
            licenses = dist_info / "licenses"
            licenses.mkdir(parents=True)
            (dist_info / "METADATA").write_text(
                "Metadata-Version: 2.4\nName: Example\nVersion: 1.2.3\nLicense-Expression: Apache-2.0\n",
                encoding="utf-8",
            )
            (licenses / "LICENSE.txt").write_text("Example license\n", encoding="utf-8")

            inventory = _write_license_inventory(app)

            self.assertEqual(inventory["package_count"], 1)
            copied = app / "Contents/Resources/ThirdPartyLicenses/example/LICENSE.txt"
            self.assertEqual(copied.read_text(encoding="utf-8"), "Example license\n")

    def test_forbidden_path_scan_checks_binary_payloads_without_echoing_content(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "app"
            root.mkdir()
            forbidden = Path(tmp) / "private-source"
            (root / "payload.bin").write_bytes(b"prefix\x00" + str(forbidden).encode() + b"\x00suffix")

            hits = _forbidden_path_hits(root, [forbidden])

            self.assertEqual(hits, ["payload.bin (explicit build path)"])

    def test_path_scan_detects_unlisted_user_home_in_binary_payload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "app"
            root.mkdir()
            (root / "runtime.bin").write_bytes(
                b"prefix /" + b"Users/release-runner/.local/share/uv/python suffix"
            )

            hits = _forbidden_path_hits(root, [])

            self.assertEqual(hits, ["runtime.bin (macOS user home)"])

    def test_path_scan_distinguishes_compiler_temp_from_product_temp_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "app"
            root.mkdir()
            (root / "compiler.bin").write_bytes(
                b"prefix /private/" + b"tmp/gcc-build-123/object.o suffix"
            )
            (root / "defaults.py").write_text(
                'DEFAULT = "/private/' + 'tmp/muse-sleep-lab-public-smoke"\n',
                encoding="utf-8",
            )

            hits = _forbidden_path_hits(root, [])

            self.assertEqual(hits, ["compiler.bin (compiler or package-build temp)"])

    def test_runtime_cache_cleanup_covers_numba_and_python_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache = root / "package/__pycache__"
            cache.mkdir(parents=True)
            for name in ("module.pyc", "kernel.nbi", "kernel.nbc"):
                (cache / name).write_bytes(b"cache")

            _remove_build_location_metadata(root)

            self.assertFalse(cache.exists())

    def test_binary_path_scrub_preserves_native_payload_length(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            private = root / "private-build"
            payload = (
                b"native-prefix\x00"
                + str(private).encode()
                + b"/object.c\x00/"
                + b"ho"
                + b"me/first/ho"
                + b"me/second/object.c\x00native-suffix"
            )
            binary = root / "module.so"
            binary.write_bytes(payload)

            _scrub_binary_build_paths(root, [private])

            scrubbed = binary.read_bytes()
            self.assertEqual(len(scrubbed), len(payload))
            self.assertNotIn(str(private).encode(), scrubbed)
            self.assertEqual(_forbidden_path_hits(root, []), [])

    def test_archive_validation_rejects_traversal_member(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "app.zip"
            with zipfile.ZipFile(archive, "w") as bundle_zip:
                bundle_zip.writestr(
                    "Muse Sleep Lab.app/Contents/Resources/distribution-manifest.json",
                    "{}",
                )
                bundle_zip.writestr("Muse Sleep Lab.app/../private.txt", "secret")

            with self.assertRaisesRegex(RuntimeError, "unsafe member name"):
                validate_archive(archive, forbidden_paths=[])

    def test_archive_validation_scans_content_for_private_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "app.zip"
            with zipfile.ZipFile(archive, "w") as bundle_zip:
                bundle_zip.writestr(
                    "Muse Sleep Lab.app/Contents/Resources/distribution-manifest.json",
                    "/" + "Users/release-runner/.local/share/uv/python",
                )

            with self.assertRaisesRegex(RuntimeError, "macOS user home"):
                validate_archive(archive, forbidden_paths=[])

    def test_notarization_alone_does_not_claim_public_installer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = root / "Muse Sleep Lab.app"
            resources = app / "Contents/Resources"
            resources.mkdir(parents=True)
            (resources / "distribution-manifest.json").write_text(
                json.dumps(
                    {
                        "product": "Muse Sleep Lab",
                        "package_version": "0.1.0a6",
                        "architecture": "arm64",
                        "minimum_macos": "14.0",
                        "source": {"commit": "abc", "dirty": False},
                        "build": {"signing_mode": "developer-id", "notarization_requested": True},
                        "claims": {"public_installer": False},
                    }
                ),
                encoding="utf-8",
            )
            archive = root / "app.zip"
            with zipfile.ZipFile(archive, "w") as bundle_zip:
                bundle_zip.write(
                    resources / "distribution-manifest.json",
                    "Muse Sleep Lab.app/Contents/Resources/distribution-manifest.json",
                )
            output = root / "release.json"

            with patch("scripts.macos_distribution._run") as run:
                metadata = write_release_metadata(app, archive, output, notarized=True)

            self.assertTrue(metadata["notarized"])
            self.assertFalse(metadata["claims"]["public_installer"])
            self.assertEqual(run.call_count, 2)

    def test_notarized_metadata_rejects_unrequested_ad_hoc_build(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = root / "Muse Sleep Lab.app"
            resources = app / "Contents/Resources"
            resources.mkdir(parents=True)
            (resources / "distribution-manifest.json").write_text(
                json.dumps(
                    {
                        "build": {"signing_mode": "ad-hoc", "notarization_requested": False},
                        "claims": {},
                    }
                ),
                encoding="utf-8",
            )
            archive = root / "app.zip"
            with zipfile.ZipFile(archive, "w") as bundle_zip:
                bundle_zip.write(
                    resources / "distribution-manifest.json",
                    "Muse Sleep Lab.app/Contents/Resources/distribution-manifest.json",
                )

            with self.assertRaisesRegex(ValueError, "requires a Developer ID"):
                write_release_metadata(app, archive, root / "release.json", notarized=True)

    def test_release_metadata_rejects_archive_for_a_different_app(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = root / "Muse Sleep Lab.app"
            resources = app / "Contents/Resources"
            resources.mkdir(parents=True)
            manifest = {
                "product": "Muse Sleep Lab",
                "package_version": "0.1.0a6",
                "architecture": "arm64",
                "minimum_macos": "14.0",
                "source": {"commit": "abc", "dirty": False},
                "build": {"signing_mode": "ad-hoc", "notarization_requested": False},
                "claims": {},
            }
            (resources / "distribution-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            archive = root / "app.zip"
            with zipfile.ZipFile(archive, "w") as bundle_zip:
                bundle_zip.writestr(
                    "Muse Sleep Lab.app/Contents/Resources/distribution-manifest.json",
                    json.dumps({**manifest, "package_version": "different"}),
                )

            with self.assertRaisesRegex(ValueError, "does not match"):
                write_release_metadata(app, archive, root / "release.json", notarized=False)


if __name__ == "__main__":
    unittest.main()
