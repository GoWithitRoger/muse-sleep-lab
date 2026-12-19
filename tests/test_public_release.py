from __future__ import annotations

import io
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
import subprocess
from unittest import mock

import scripts.install_web_build as web_installer
from scripts.build_release_artifacts import validate_sdist, validate_wheel
from scripts.install_web_build import install_web_build
from scripts.public_smoke import run_public_smoke
from scripts.public_release import export_public_tree, scan_history, scan_tree
from scripts.synthetic_full_night import SyntheticFullNightResult


class PublicReleaseScannerTests(unittest.TestCase):
    def test_release_archives_require_versions_entry_points_and_web_assets(self) -> None:
        version = "1.2.3a1"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wheel = root / "muse_sleep_lab-1.2.3a1-py3-none-any.whl"
            with zipfile.ZipFile(wheel, "w") as archive:
                files = {
                    "muse_sleep_lab/__init__.py": f'__version__ = "{version}"\n',
                    "muse_sleep_lab/static/index.html": '<script src="/assets/app.js"></script>',
                    "muse_sleep_lab/static/assets/app.js": "console.log('ok')",
                    "scripts/run_lab_center.py": "",
                    "scripts/record_muse_sleep.py": "",
                    "scripts/export_session.py": "",
                    "scripts/public_smoke.py": "",
                    "scripts/verify_installed_release.py": "",
                    "muse_sleep_lab-1.2.3a1.dist-info/METADATA": f"Version: {version}\n",
                    "muse_sleep_lab-1.2.3a1.dist-info/entry_points.txt": (
                        "[console_scripts]\n"
                        "muse-sleep-lab = scripts.run_lab_center:main\n"
                        "muse-sleep-lab-export = scripts.export_session:main\n"
                        "muse-sleep-lab-record = scripts.record_muse_sleep:main\n"
                        "muse-sleep-lab-smoke = scripts.public_smoke:main\n"
                    ),
                }
                for name, payload in files.items():
                    archive.writestr(name, payload)

            sdist = root / "muse_sleep_lab-1.2.3a1.tar.gz"
            with tarfile.open(sdist, "w:gz") as archive:
                files = {
                    "README.md": "readme",
                    "PRIVACY.md": "privacy",
                    "LICENSE": "license",
                    "pyproject.toml": "[project]",
                    "PKG-INFO": f"Version: {version}\n",
                    "muse_sleep_lab/__init__.py": f'__version__ = "{version}"\n',
                    "muse_sleep_lab/static/index.html": "<main></main>",
                    "scripts/verify_installed_release.py": "",
                    "docs/distribution.md": "distribution",
                }
                for name, payload in files.items():
                    data = payload.encode("utf-8")
                    info = tarfile.TarInfo(f"muse_sleep_lab-{version}/{name}")
                    info.size = len(data)
                    archive.addfile(info, io.BytesIO(data))

            wheel_result = validate_wheel(wheel, version)
            sdist_result = validate_sdist(sdist, version)

        self.assertEqual(wheel_result["kind"], "wheel")
        self.assertEqual(wheel_result["static_assets"], 1)
        self.assertEqual(sdist_result["kind"], "sdist")

    def test_release_archives_reject_traversal_and_links(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wheel = root / "unsafe.whl"
            with zipfile.ZipFile(wheel, "w") as archive:
                archive.writestr("../private.txt", "private")
            with self.assertRaisesRegex(ValueError, "unsafe archive member"):
                validate_wheel(wheel, "1.0")

            sdist = root / "unsafe.tar.gz"
            with tarfile.open(sdist, "w:gz") as archive:
                link = tarfile.TarInfo("muse_sleep_lab-1.0/muse_sleep_lab/private")
                link.type = tarfile.SYMTYPE
                link.linkname = "/private/recording.csv"
                archive.addfile(link)
            with self.assertRaisesRegex(ValueError, "source archive contains an unsupported member"):
                validate_sdist(sdist, "1.0")

    def test_web_install_preserves_fallback_and_removes_stale_assets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dist = root / "dist"
            static = root / "static"
            (dist / "assets").mkdir(parents=True)
            (static / "assets").mkdir(parents=True)
            (dist / "index.html").write_text('<script src="/assets/new.js"></script>', encoding="utf-8")
            (dist / "assets" / "new.js").write_text("new", encoding="utf-8")
            (static / "index.html").write_text("old index", encoding="utf-8")
            (static / "assets" / "old.js").write_text("old", encoding="utf-8")

            install_web_build(dist, static)

            self.assertEqual((static / "index.html").read_text(encoding="utf-8"), '<script src="/assets/new.js"></script>')
            self.assertEqual((static / "assets" / "new.js").read_text(encoding="utf-8"), "new")
            self.assertFalse((static / "assets" / "old.js").exists())

    def test_interrupted_web_install_keeps_previous_index_and_assets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dist = root / "dist"
            static = root / "static"
            (dist / "assets").mkdir(parents=True)
            (static / "assets").mkdir(parents=True)
            (dist / "index.html").write_text("new index", encoding="utf-8")
            (dist / "assets" / "new.js").write_text("new", encoding="utf-8")
            (static / "index.html").write_text("old index", encoding="utf-8")
            (static / "assets" / "old.js").write_text("old", encoding="utf-8")

            real_copy = web_installer._copy_file_atomically

            def interrupt_on_index(source: Path, target: Path) -> None:
                if source.name == "index.html":
                    raise RuntimeError("interrupted")
                real_copy(source, target)

            with mock.patch("scripts.install_web_build._copy_file_atomically", side_effect=interrupt_on_index):
                with self.assertRaises(RuntimeError):
                    install_web_build(dist, static)

            self.assertEqual((static / "index.html").read_text(encoding="utf-8"), "old index")
            self.assertEqual((static / "assets" / "old.js").read_text(encoding="utf-8"), "old")

    def test_scan_history_checks_reachable_prior_snapshots(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repository = Path(tmp)
            subprocess.run(["git", "init", "-q", str(repository)], check=True)
            subprocess.run(["git", "-C", str(repository), "config", "user.email", "test@example.com"], check=True)
            subprocess.run(["git", "-C", str(repository), "config", "user.name", "Test"], check=True)
            readme = repository / "README.md"
            readme.write_text("MuseS-" + "ABCD\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repository), "add", "README.md"], check=True)
            subprocess.run(["git", "-C", str(repository), "commit", "-qm", "private"], check=True)
            readme.write_text("MuseS-1234\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repository), "add", "README.md"], check=True)
            subprocess.run(["git", "-C", str(repository), "commit", "-qm", "scrubbed"], check=True)

            violations = scan_history(repository, "HEAD")

        self.assertTrue(any(item.rule == "real-muse-identifier" for item in violations))

    def test_scan_rejects_private_paths_and_content_without_echoing_values(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "docs" / "history" / "hardware-reports").mkdir(parents=True)
            (root / "docs" / "history" / "HANDOFF-private.md").write_text("private", encoding="utf-8")
            (root / "docs" / "history" / "hardware-reports" / "report.md").write_text(
                "private", encoding="utf-8"
            )
            user_path = "/" + "Users/example/project"
            device_name = "MuseS-" + "ABCD"
            (root / "README.md").write_text(
                f"path={user_path}\nserial={device_name}\n", encoding="utf-8"
            )

            violations = scan_tree(root)

        rules = {(violation.path, violation.rule) for violation in violations}
        self.assertIn(("docs/history/HANDOFF-private.md", "denied-path"), rules)
        self.assertIn(("docs/history/hardware-reports/report.md", "denied-path"), rules)
        self.assertIn(("README.md", "absolute-user-path"), rules)
        self.assertIn(("README.md", "real-muse-identifier"), rules)

    def test_scan_allows_generic_public_placeholders(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "README.md").write_text(
                "Use MuseS-1234 as a placeholder and write scratch data under /private/tmp.\n",
                encoding="utf-8",
            )

            self.assertEqual(scan_tree(root), [])

    def test_export_uses_allowlist_and_excludes_private_material(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source"
            destination = Path(tmp) / "public"
            source.mkdir()
            for relative in (
                ".github",
                "macos",
                "muse_sleep_lab",
                "scripts",
                "tests",
                "web",
                "docs/adr",
            ):
                (source / relative).mkdir(parents=True)
            required_files = (
                ".gitignore",
                ".python-version",
                "CHANGELOG.md",
                "CODE_OF_CONDUCT.md",
                "CONTRIBUTING.md",
                "LICENSE",
                "PRIVACY.md",
                "README.md",
                "SECURITY.md",
                "SUPPORT.md",
                "THIRD_PARTY_NOTICES.md",
                "pyproject.toml",
                "uv.lock",
                "docs/adr/0001-bounded-durable-recording-pipeline.md",
                "docs/architecture.md",
                "docs/capture-integrity.md",
                "docs/dependency-policy.md",
                "docs/distribution.md",
                "docs/hardware-compatibility.md",
                "docs/index.md",
                "docs/project-scope.md",
                "docs/public-release-contract.md",
                "docs/public-release-manifest.md",
                "docs/public-roadmap.md",
                "docs/results-viewer.md",
                "docs/scorer-result-schema.md",
                "docs/synthetic-fixtures.md",
                "docs/synthetic-showcase.md",
                "docs/troubleshooting.md",
            )
            for relative in required_files:
                path = source / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("public\n", encoding="utf-8")
            (source / "private.txt").write_text("must not copy", encoding="utf-8")
            ignored_target = Path(tmp) / "ignored-tool"
            ignored_target.write_text("dependency shim", encoding="utf-8")
            ignored_link = source / "web" / "node_modules" / ".bin" / "tool"
            ignored_link.parent.mkdir(parents=True)
            ignored_link.symlink_to(ignored_target)

            self.assertEqual(export_public_tree(source, destination), [])
            self.assertTrue((destination / "README.md").exists())
            self.assertFalse((destination / "private.txt").exists())
            self.assertFalse((destination / "web" / "node_modules").exists())

            private_file = Path(tmp) / "private-eeg.txt"
            private_file.write_text("sensitive recording evidence", encoding="utf-8")
            nested_link = source / "muse_sleep_lab" / "nested-private-eeg.txt"
            nested_link.symlink_to(private_file)
            escaped_destination = Path(tmp) / "escaped-public"

            with self.assertRaisesRegex(ValueError, "public export source contains a symlink"):
                export_public_tree(source, escaped_destination)

            self.assertFalse((escaped_destination / "muse_sleep_lab" / "nested-private-eeg.txt").exists())

    def test_public_smoke_requires_capture_analysis_and_report(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "synthetic-public-smoke-1"
            session_dir.mkdir()
            (session_dir / "night_report.html").write_text("synthetic report", encoding="utf-8")
            capture = SyntheticFullNightResult(
                session_dir=session_dir,
                status="finished",
                error=None,
                files={"brainflow_eeg_csv": "brainflow_eeg.csv.gz"},
                capture_summary={},
                validation={},
            )
            with (
                mock.patch("scripts.public_smoke.run_synthetic_full_night", return_value=capture),
                mock.patch(
                    "scripts.public_smoke.run_synthetic_analysis_report_summary",
                    return_value={"status": "done"},
                ),
            ):
                result = run_public_smoke(output_dir=Path(tmp), seed=1)

        self.assertEqual(result["status"], "done")


if __name__ == "__main__":
    unittest.main()
