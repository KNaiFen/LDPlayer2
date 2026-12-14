from __future__ import annotations

import json
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

from ldplayer2_core import config as config_module
from tests.backend_isolation import TEST_CONFIG_FIXTURE, render_test_config


ROOT = Path(__file__).resolve().parents[1]
CONFIG_EXAMPLE = ROOT / "config.example.json"
REQUIREMENTS_INPUT = ROOT / "requirements.in"
REQUIREMENTS_LOCK = ROOT / "requirements.txt"
FRONTEND_PACKAGE = ROOT / "frontend" / "package.json"
FRONTEND_PACKAGE_LOCK = ROOT / "frontend" / "package-lock.json"
FRONTEND_NPM_CONFIG = ROOT / "frontend" / ".npmrc"
FRONTEND_TSCONFIG_NODE = ROOT / "frontend" / "tsconfig.node.json"
WINDOWS_WORKFLOW = ROOT / ".github" / "workflows" / "windows-validation.yml"
WINDOWS_VALIDATOR = ROOT / "scripts" / "validate_windows_scripts.ps1"


def _logical_requirement_lines(content: str) -> list[str]:
    logical_lines: list[str] = []
    pending = ""
    for physical_line in content.splitlines():
        stripped = physical_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        pending = f"{pending} {stripped}".strip()
        if pending.endswith("\\"):
            pending = pending[:-1].rstrip()
            continue
        logical_lines.append(pending)
        pending = ""
    if pending:
        logical_lines.append(pending)
    return logical_lines


def _normalized_requirement_name(line: str) -> str:
    match = re.match(r"([A-Za-z0-9_.-]+)", line)
    if match is None:
        raise AssertionError(f"cannot parse requirement name: {line}")
    return re.sub(r"[-_.]+", "-", match.group(1)).lower()


class ConfigTemplateContractTests(unittest.TestCase):
    def test_example_fails_closed_and_test_fixture_is_parseable(self) -> None:
        self.assertTrue(CONFIG_EXAMPLE.is_file(), "sanitized config.example.json is missing")
        self.assertTrue(TEST_CONFIG_FIXTURE.is_file(), "isolated test config fixture is missing")

        example = json.loads(CONFIG_EXAMPLE.read_text(encoding="utf-8"))
        fixture_template = json.loads(TEST_CONFIG_FIXTURE.read_text(encoding="utf-8"))
        self.assertEqual(example["console"]["auth_password"], "")
        self.assertEqual(example["cores"][0]["token"], "")
        self.assertTrue(fixture_template["console"]["auth_password"].startswith("test-only-"))
        self.assertTrue(fixture_template["cores"][0]["token"].startswith("test_only_"))
        self.assertIn("${TEST_ROOT}", TEST_CONFIG_FIXTURE.read_text(encoding="utf-8"))

        with tempfile.TemporaryDirectory() as temp_dir:
            test_root = Path(temp_dir).resolve()
            fixture = render_test_config(test_root)
            with patch.object(config_module, "PROJECT_ROOT", test_root):
                with self.assertRaisesRegex(ValueError, "console.auth_password"):
                    config_module.parse_config(json.loads(json.dumps(example)))
                configured_example = json.loads(json.dumps(example))
                configured_example["console"]["auth_password"] = "test-only-example-password"
                with self.assertRaisesRegex(ValueError, "core Core_1 token"):
                    config_module.parse_config(configured_example)
                complete_example = json.loads(json.dumps(example))
                complete_example["console"]["auth_password"] = "test-only-example-password"
                complete_example["cores"][0]["token"] = (
                    "test_only_example_token_000000000000000000000000000000000000000000000000"
                )
                parsed_example = config_module.parse_config(complete_example)
                parsed_fixture = config_module.parse_config(fixture)
        self.assertTrue(all(not node.automation_enabled for node in parsed_example.nodes))
        self.assertEqual(parsed_fixture.console.auth_username, "test-only-admin")
        self.assertFalse(parsed_fixture.console.task_center_auto_run_on_backend_startup)
        self.assertTrue(all(not node.automation_enabled for node in parsed_fixture.nodes))


class PythonDependencyLockContractTests(unittest.TestCase):
    def test_lock_pins_and_hashes_every_dependency(self) -> None:
        self.assertTrue(REQUIREMENTS_INPUT.is_file(), "requirements.in is missing")
        lock_lines = _logical_requirement_lines(REQUIREMENTS_LOCK.read_text(encoding="utf-8"))
        self.assertIn("--require-hashes", lock_lines)
        self.assertIn("--only-binary=:all:", lock_lines)

        entries = [line for line in lock_lines if not line.startswith("--")]
        self.assertGreater(len(entries), 9, "transitive dependencies are not locked")
        for entry in entries:
            with self.subTest(entry=entry):
                self.assertRegex(entry, r"^[A-Za-z0-9_.-]+==[^ ;\\]+")
                self.assertIn("--hash=sha256:", entry)
                hashes = re.findall(r"--hash=sha256:([0-9a-f]{64})(?:\s|$)", entry)
                self.assertGreaterEqual(len(hashes), 1)
                self.assertEqual(entry.count("--hash=sha256:"), len(hashes))

        source_names = {
            _normalized_requirement_name(line)
            for line in _logical_requirement_lines(REQUIREMENTS_INPUT.read_text(encoding="utf-8"))
        }
        locked_names = {_normalized_requirement_name(line) for line in entries}
        self.assertLessEqual(source_names, locked_names)
        self.assertLessEqual({"colorama", "win32-setctime"}, locked_names)
        self.assertTrue({"aiopath", "aiofile", "caio"}.isdisjoint(locked_names))
        self.assertGreaterEqual(sum(line.startswith("anyio==") for line in entries), 2)


class FrontendToolchainContractTests(unittest.TestCase):
    def test_node_minimum_matches_vite_seven(self) -> None:
        package = json.loads(FRONTEND_PACKAGE.read_text(encoding="utf-8"))
        package_lock = json.loads(FRONTEND_PACKAGE_LOCK.read_text(encoding="utf-8"))

        expected_range = "^20.19.0 || >=22.12.0"
        self.assertEqual(package["engines"]["node"], expected_range)
        self.assertEqual(package_lock["packages"][""]["engines"]["node"], expected_range)
        self.assertEqual(FRONTEND_NPM_CONFIG.read_text(encoding="utf-8"), "engine-strict=true\n")

    def test_vite_commands_cannot_be_shadowed_by_generated_javascript(self) -> None:
        package = json.loads(FRONTEND_PACKAGE.read_text(encoding="utf-8"))
        node_config = json.loads(FRONTEND_TSCONFIG_NODE.read_text(encoding="utf-8"))

        self.assertIs(node_config["compilerOptions"]["noEmit"], True)
        self.assertTrue(
            node_config["compilerOptions"]["tsBuildInfoFile"].startswith("./node_modules/"),
        )
        for script_name in ("dev", "build", "preview"):
            with self.subTest(script=script_name):
                self.assertIn("--config vite.config.ts", package["scripts"][script_name])


class WindowsValidationWorkflowContractTests(unittest.TestCase):
    def test_windows_ci_installs_locks_builds_and_runs_script_validation(self) -> None:
        self.assertTrue(WINDOWS_WORKFLOW.is_file(), "Windows validation workflow is missing")
        workflow = WINDOWS_WORKFLOW.read_text(encoding="utf-8")

        jobs = dict(re.findall(r"(?ms)^  ([\w-]+):\n(.*?)(?=^  [\w-]+:\n|\Z)", workflow.split("\njobs:\n", 1)[1]))
        self.assertEqual(set(jobs), {"frontend-and-scripts", "python-suite"})
        frontend = jobs["frontend-and-scripts"]
        python = jobs["python-suite"]
        for job in (frontend, python):
            self.assertIn("runs-on: windows-latest", job)
            self.assertNotIn("matrix:", job)

        for required in (
            "node-version: 20.19.0", "cache: npm", "frontend/package-lock.json",
            "working-directory: frontend", "npm ci", "npm run check:a11y",
            "npm run check:no-native-confirm", "npm test", "npm run build", "scripts/validate_windows_scripts.ps1",
            "fetch-depth: 0", "Check protected files unchanged", "github.event.pull_request.base.sha",
            "github.event.before", 'git diff --quiet "$base..$env:GITHUB_SHA" --',
            "git diff --quiet --", "git diff --cached --quiet --", "LDPlayer2.py", "ldplayer2_core/command_api.py",
        ):
            with self.subTest(frontend=required):
                self.assertIn(required, frontend)

        self.assertIn('python-version: "3.11"', python)
        self.assertIn("cache: pip", python)
        self.assertIn("pip install --require-hashes -r requirements.txt", python)
        self.assertEqual(python.count("python -m tests.run_isolated_suite"), 1)
        self.assertNotIn("setup-node", python)
        self.assertNotIn("npm ", python)
        self.assertNotIn("python -m unittest", python)
        self.assertNotIn("tests.run_isolated_suite", frontend)

        action_uses = re.findall(r"(?m)^\s+uses:\s+(\S+)", workflow)
        for action in action_uses:
            with self.subTest(action=action):
                self.assertRegex(action, r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$")
        self.assertEqual(
            {action.split("@")[0] for action in action_uses},
            {"actions/checkout", "actions/setup-node", "actions/setup-python"},
        )

    def test_windows_validator_parses_powershell_and_stubs_robocopy(self) -> None:
        self.assertTrue(WINDOWS_VALIDATOR.is_file(), "Windows script validator is missing")
        validator = WINDOWS_VALIDATOR.read_text(encoding="utf-8")

        self.assertIn("[System.Management.Automation.Language.Parser]::ParseFile", validator)
        self.assertIn("robocopy.cmd", validator)
        self.assertIn("LDP_ROBOCOPY_CAPTURE", validator)
        self.assertIn("cmd.exe", validator)
        self.assertIn("--dry-run", validator)
        self.assertIn("--no-build", validator)
        self.assertIn("vite.config.js", validator)
        self.assertIn("vite.config.d.ts", validator)


if __name__ == "__main__":
    unittest.main()
