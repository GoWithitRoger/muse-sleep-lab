from __future__ import annotations

import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class MacOSLauncherContractTests(unittest.TestCase):
    def test_launcher_uses_child_bound_url_and_authenticated_muse_preflight(self) -> None:
        source = (ROOT / "macos/MuseSleepLabCenterLauncher/main.swift").read_text(encoding="utf-8")

        self.assertIn('["-u", "scripts/run_lab_center.py", "--allow-port-fallback"]', source)
        self.assertIn('["-u", "-m", "scripts.run_lab_center", "--allow-port-fallback"]', source)
        self.assertIn('private let backendURLPrefix = "MUSE_SLEEP_LAB_URL="', source)
        self.assertIn("private var childOutputBuffer = Data()", source)
        self.assertIn("private func validatedBackendURL", source)
        self.assertIn('components.host == "127.0.0.1"', source)
        self.assertIn("components.user == nil, components.password == nil", source)
        self.assertIn('components.path = "/api/preflight"', source)
        self.assertIn("http.url == url", source)
        self.assertIn("willPerformHTTPRedirection", source)
        self.assertIn("completionHandler(nil)", source)
        self.assertIn('JSONSerialization.jsonObject', source)
        self.assertIn('defaults["board"] as? String == "muse-s"', source)
        self.assertIn('defaults["preset"] as? String == "p61"', source)
        self.assertIn('bluetooth["launcher_context"] as? String == "active"', source)
        self.assertIn('"muse-s"', source)
        self.assertIn("NSWorkspace.shared.open(backendURL)", source)
        self.assertIn("if let process = serverProcess, process.isRunning { process.terminate() }", source)
        self.assertIn('statusLabel.stringValue = "Backend reported invalid output"', source)
        self.assertIn("URLSession(configuration: .ephemeral, delegate: self, delegateQueue: nil)", source)
        self.assertIn("MUSE_SLEEP_LAB_HOME", source)
        self.assertIn("MUSE_SLEEP_LAB_PYTHON", source)
        self.assertIn('private let bundledRootMarker = "__BUNDLE_RESOURCE_ROOT__"', source)
        self.assertIn('environment["MUSE_SLEEP_LAB_RECORDINGS_DIR"]', source)
        self.assertIn('environment["MUSE_SLEEP_LAB_LAUNCHED_BY_APP"] = "1"', source)
        self.assertIn('MUSE_SLEEP_LAB_LAUNCHER_SELF_TEST', source)
        self.assertIn('MUSE_SLEEP_LAB_LAUNCHER_SELF_TEST=\\(result)', source)
        self.assertIn('self?.finishLauncherSelfTest(success: true', source)
        self.assertIn('if !isLauncherSelfTest', source)
        self.assertIn("return .terminateCancel", source)
        self.assertIn("process.terminationHandler", source)
        self.assertIn("Darwin.waitpid", source)
        self.assertIn("NSApp.terminate(nil)", source)
        self.assertIn("completeLauncherSelfTestAfterShutdown", source)
        self.assertNotIn("SIGKILL", source)
        self.assertIn('components.path = "/api/shutdown"', source)
        self.assertIn("Darwin.kill(process.processIdentifier, SIGTERM)", source)
        self.assertIn('"NUMBA_CACHE_DIR"', source)
        self.assertIn('"PYTHONPYCACHEPREFIX"', source)
        self.assertIn('"XDG_CACHE_HOME"', source)
        self.assertIn("resolvingSymlinksInPath", source)
        self.assertIn("cachePathIsSymlinked", source)

    def test_launcher_target_matches_info_plist_minimum(self) -> None:
        build_script = (ROOT / "scripts/build_macos_launcher.sh").read_text(encoding="utf-8")
        plist = (ROOT / "macos/MuseSleepLabCenterLauncher/Info.plist").read_text(encoding="utf-8")

        self.assertIn('"$ARCH-apple-macosx14.0"', build_script)
        self.assertIn("<string>14.0</string>", plist)
        self.assertIn('STAGING_ROOT="$(mktemp -d "$BUILD/staging.XXXXXX")"', build_script)
        self.assertIn('codesign --verify --deep --strict "$STAGING_APP"', build_script)
        self.assertIn('Unexpected file in launcher bundle', build_script)
        self.assertIn('mv "$STAGING_APP" "$APP"', build_script)
        self.assertIn('MUSE_SLEEP_LAB_APP_PATH', build_script)

    def test_distribution_builder_keeps_consumer_release_gates_explicit(self) -> None:
        build_script = (ROOT / "scripts/build_macos_distribution.sh").read_text(encoding="utf-8")
        shim = (ROOT / "scripts/bundled_python.sh").read_text(encoding="utf-8")

        self.assertIn("--no-editable", build_script)
        self.assertIn("--managed-python", build_script)
        self.assertIn("--link-mode copy", build_script)
        self.assertIn("macos_distribution.py\" verify", build_script)
        self.assertIn("scripts.verify_installed_release", build_script)
        self.assertIn("launcher-self-test", build_script)
        self.assertIn("xcrun notarytool submit", build_script)
        self.assertIn("xcrun stapler validate", build_script)
        self.assertIn("spctl --assess", build_script)
        self.assertIn("--require-clean", build_script)
        self.assertIn('export PYTHONPATH="$SITE_PACKAGES"', shim)
        self.assertIn("PYTHONNOUSERSITE=1", shim)
        self.assertIn("NUMBA_CACHE_DIR", shim)
        self.assertIn("PYTHONPYCACHEPREFIX", shim)
        self.assertIn("XDG_CACHE_HOME", shim)
        self.assertIn("CACHE_ANCESTOR_REAL", shim)
        self.assertIn("pwd -P", shim)
        self.assertIn("verify-archive", build_script)
        self.assertIn("trap '' INT TERM HUP", build_script)
        self.assertIn("PUBLISH_COMPLETE=1", build_script)
        self.assertNotIn('"${extra_flags[@]}"', build_script)


if __name__ == "__main__":
    unittest.main()
