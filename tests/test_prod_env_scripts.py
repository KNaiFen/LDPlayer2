from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
PROD_ENV_DIR = ROOT / "scripts" / "prod_env"
INSTALL_SCRIPT = PROD_ENV_DIR / "install_prod_env.ps1"
CHECK_SCRIPT = PROD_ENV_DIR / "check_prod_env.ps1"
BUILD_KIT_SCRIPT = ROOT / "scripts" / "build_prod_env_kit.ps1"
DEPLOY_SCRIPT = ROOT / "scripts" / "deploy_to_prod.ps1"
PS51 = Path(r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe")


def _run_ps(exe: str, script: Path, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    return subprocess.run(
        [exe, "-NoLogo", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        env=merged_env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _make_synthetic_kit(kit_root: Path) -> Path:
    """Create a minimal valid offline prod_deploy_kit fixture for sandbox testing."""
    bt_dir = kit_root / "payload" / "android-sdk" / "build-tools" / "35.0.0" / "lib"
    bt_dir.mkdir(parents=True, exist_ok=True)
    (bt_dir.parent / "aapt2.exe").write_bytes(b"FAKE_AAPT2")
    (bt_dir.parent / "apksigner.bat").write_text("@echo off\r\nexit /b 0\r\n", encoding="ascii")
    (bt_dir / "apksigner.jar").write_bytes(b"FAKE_JAR")

    jre_bin = kit_root / "payload" / "jre" / "bin"
    jre_bin.mkdir(parents=True, exist_ok=True)
    (jre_bin / "java.exe").write_bytes(b"FAKE_JAVA")

    bundle = kit_root / "payload" / "ld5_kit_bundle"
    (bundle / "scripts").mkdir(parents=True, exist_ok=True)
    sample_file = bundle / "scripts" / "kit_common.ps1"
    sample_bytes = b"# synthetic bundle fixture\n"
    sample_file.write_bytes(sample_bytes)
    manifest = {
        "schema_version": 1,
        "protocol_version": 1,
        "disk_tx_protocol_version": 2,
        "bundle_version": "2026.12.5",
        "min_python_version": "3.12",
        "files": {
            "scripts/kit_common.ps1": {
                "size": len(sample_bytes),
                "sha256": hashlib.sha256(sample_bytes).hexdigest(),
            }
        },
    }
    (bundle / "bundle-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    (kit_root / "installers").mkdir(parents=True, exist_ok=True)
    (kit_root / "kit-manifest.json").write_text(json.dumps({"schema_version": 1}), encoding="utf-8")
    return kit_root


class ProdEnvScriptsTests(unittest.TestCase):
    def test_ps51_scripts_have_utf8_bom_for_chinese_safety(self):
        for path in (INSTALL_SCRIPT, CHECK_SCRIPT, BUILD_KIT_SCRIPT, DEPLOY_SCRIPT):
            raw = path.read_bytes()
            self.assertTrue(
                raw.startswith(b"\xef\xbb\xbf"),
                f"{path.name} must keep UTF-8 BOM so Windows PowerShell 5.1 never garbles Chinese strings",
            )

    @unittest.skipUnless(os.name == "nt" and PS51.is_file(), "Windows PowerShell 5.1 required")
    def test_windows_powershell_51_syntax_parse_all_prod_scripts(self):
        for script in (INSTALL_SCRIPT, CHECK_SCRIPT, BUILD_KIT_SCRIPT, DEPLOY_SCRIPT):
            cmd = (
                "$t=$null; $e=$null; "
                f"[System.Management.Automation.Language.Parser]::ParseFile('{script}', [ref]$t, [ref]$e) | Out-Null; "
                "if ($e.Count -gt 0) { ($e | ForEach-Object { $_.Message }) -join '; '; exit 1 }"
            )
            proc = subprocess.run(
                [str(PS51), "-NoLogo", "-NoProfile", "-Command", cmd],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            self.assertEqual(proc.returncode, 0, f"PS 5.1 syntax error in {script.name}: {proc.stdout} {proc.stderr}")

    @unittest.skipUnless(os.name == "nt" and PS51.is_file(), "Windows PowerShell 5.1 required")
    def test_install_and_check_in_sandbox_under_powershell_51(self):
        with tempfile.TemporaryDirectory(prefix="ldp-prodenv-test-") as tmp:
            base = Path(tmp)
            kit_dir = _make_synthetic_kit(base / "kit")
            install_root = base / "installed_env"
            fake_ld = base / "fake_ld"
            fake_ld.mkdir()

            # Dry-run must not create InstallRoot
            dry = _run_ps(
                str(PS51),
                INSTALL_SCRIPT,
                "-KitDir", str(kit_dir),
                "-InstallRoot", str(install_root),
                "-AppDir", str(ROOT),
                "-LdPlayerDir", str(fake_ld),
                "-EnvScope", "None",
                "-SkipPwsh",
                "-SkipPython",
                "-SkipPip",
                "-SkipArtifacts",
                "-DryRun",
                "-NonInteractive",
            )
            self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
            self.assertFalse(install_root.exists())

            # Real sandbox install inside a spaced Program Files-like path with EnvScope=None
            # Also omits -SkipPwsh to verify pwsh auto-install is off by default.
            spaced_install_root = base / "Program Files" / "LD5_Prod_Env"
            real = _run_ps(
                str(PS51),
                INSTALL_SCRIPT,
                "-KitDir", str(kit_dir),
                "-InstallRoot", str(spaced_install_root),
                "-AppDir", str(ROOT),
                "-LdPlayerDir", str(fake_ld),
                "-EnvScope", "None",
                "-SkipPython",
                "-SkipPip",
                "-SkipArtifacts",
                "-NonInteractive",
            )
            # check_prod_env may return 0 or 1 depending on host pwsh/python, so verify installed files & check JSON directly
            self.assertTrue((spaced_install_root / "android-sdk" / "build-tools" / "35.0.0" / "aapt2.exe").is_file(), real.stdout + real.stderr)
            self.assertTrue((spaced_install_root / "jre" / "bin" / "java.exe").is_file(), real.stdout + real.stderr)
            self.assertTrue((spaced_install_root / "ld5_kit_bundle" / "bundle-manifest.json").is_file(), real.stdout + real.stderr)

            # Run check_prod_env.ps1 -Json under PS 5.1 against sandbox
            check = _run_ps(
                str(PS51),
                CHECK_SCRIPT,
                "-EnvRoot", str(spaced_install_root),
                "-AppDir", str(ROOT),
                "-LdPlayerDir", str(fake_ld),
                "-Json",
                env={
                    "LDPLAYER2_ANDROID_SDK_ROOT": str(spaced_install_root / "android-sdk"),
                    "JAVA_HOME": str(spaced_install_root / "jre"),
                    "ADB_SERVER_SOCKET": "",
                },
            )
            payload = json.loads(check.stdout)
            by_id = {c["id"]: c for c in payload["checks"]}
            self.assertEqual(by_id["ops_kit_bundle"]["status"], "PASS", by_id["ops_kit_bundle"])
            self.assertIn(by_id["android_sdk"]["status"], ("PASS", "WARN"), by_id["android_sdk"])
            self.assertEqual(by_id["adb_socket_guard"]["status"], "PASS", by_id["adb_socket_guard"])
            if "ld5_com_baseline" in by_id:
                self.assertEqual(by_id["ld5_com_baseline"]["status"], "PASS", by_id["ld5_com_baseline"])

            # Tampering with a bundle file must be detected as FAIL
            (spaced_install_root / "ld5_kit_bundle" / "scripts" / "kit_common.ps1").write_bytes(b"corrupted")
            tampered = _run_ps(
                str(PS51),
                CHECK_SCRIPT,
                "-EnvRoot", str(spaced_install_root),
                "-AppDir", str(ROOT),
                "-LdPlayerDir", str(fake_ld),
                "-Json",
            )
            self.assertEqual(tampered.returncode, 1)
            tampered_by_id = {c["id"]: c for c in json.loads(tampered.stdout)["checks"]}
            self.assertEqual(tampered_by_id["ops_kit_bundle"]["status"], "FAIL")

    @unittest.skipUnless(os.name == "nt" and PS51.is_file(), "Windows PowerShell 5.1 required")
    def test_install_rejects_unc_and_drive_root(self):
        with tempfile.TemporaryDirectory(prefix="ldp-prodenv-guard-") as tmp:
            kit_dir = _make_synthetic_kit(Path(tmp) / "kit")
            for bad_root in (r"\\server\share\env", "C:\\"):
                proc = _run_ps(
                    str(PS51),
                    INSTALL_SCRIPT,
                    "-KitDir", str(kit_dir),
                    "-InstallRoot", bad_root,
                    "-EnvScope", "None",
                    "-SkipPwsh",
                    "-SkipPython",
                    "-SkipPip",
                    "-DryRun",
                )
                self.assertNotEqual(proc.returncode, 0, f"expected rejection for InstallRoot={bad_root}")

    @unittest.skipUnless(os.name == "nt" and PS51.is_file(), "Windows PowerShell 5.1 required")
    def test_invoke_native_streaming_returns_scalar_exit_code_not_stdout(self):
        """Regression: native stdout/stderr must never leak into Invoke-NativeStreaming return value."""
        ps_code = f"""
$src = Get-Content -Raw -LiteralPath '{INSTALL_SCRIPT}' -Encoding UTF8
$ast = [System.Management.Automation.Language.Parser]::ParseInput($src, [ref]$null, [ref]$null)
$fn = $ast.FindAll({{ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'Invoke-NativeStreaming' }}, $true) | Select-Object -First 1
if (-not $fn) {{ throw 'Invoke-NativeStreaming not found' }}
Invoke-Expression $fn.Extent.Text
$rc0 = Invoke-NativeStreaming -FilePath 'cmd.exe' -Arguments @('/c', 'echo line1 & echo err1 1>&2 & exit /b 0')
if (-not ($rc0 -is [int]) -or $rc0 -ne 0) {{ throw ("expected scalar int 0, got: " + $rc0.GetType().FullName + " = " + ($rc0 -join '|')) }}
$rc2 = Invoke-NativeStreaming -FilePath 'cmd.exe' -Arguments @('/c', 'echo fail1 & exit /b 2')
if (-not ($rc2 -is [int]) -or $rc2 -ne 2) {{ throw ("expected scalar int 2, got: " + $rc2.GetType().FullName + " = " + ($rc2 -join '|')) }}
Write-Output 'STREAMING_OK'
"""
        proc = subprocess.run(
            [str(PS51), "-NoLogo", "-NoProfile", "-Command", ps_code],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("STREAMING_OK", proc.stdout)

    @unittest.skipUnless(os.name == "nt" and shutil.which("pwsh") is not None, "pwsh required")
    def test_deploy_to_prod_defaults_to_dry_run_without_writing_target(self):
        with tempfile.TemporaryDirectory(prefix="ldp-deploy-dryrun-") as tmp:
            base = Path(tmp)
            kit_dir = _make_synthetic_kit(base / "kit")
            target_dir = base / "target_env_kit"
            proc = _run_ps(
                shutil.which("pwsh"),
                DEPLOY_SCRIPT,
                "-EnvKitSource", str(kit_dir),
                "-TargetEnvKitDir", str(target_dir),
                "-SyncEnvKit",
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertFalse(target_dir.exists(), "deploy_to_prod.ps1 without -Execute must not create target")


if __name__ == "__main__":
    unittest.main()
