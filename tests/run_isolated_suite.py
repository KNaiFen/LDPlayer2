from __future__ import annotations

from pathlib import Path
import sys
import unittest

from tests import BACKEND_TEST_ISOLATION


ROOT = Path(__file__).resolve().parents[1]


def _test_modules(suite: unittest.TestSuite) -> set[str]:
    modules: set[str] = set()
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            modules.update(_test_modules(item))
        else:
            modules.add(item.__class__.__module__)
    return modules


def main() -> int:
    expected_modules = {f"tests.{path.stem}" for path in (ROOT / "tests").glob("test_*.py")}
    suite = unittest.defaultTestLoader.discover(
        start_dir=str(ROOT / "tests"),
        pattern="test_*.py",
        top_level_dir=str(ROOT),
    )
    discovered_modules = _test_modules(suite)
    missing_modules = sorted(expected_modules - discovered_modules)
    if missing_modules:
        print(f"isolated test discovery missed modules: {', '.join(missing_modules)}", file=sys.stderr)
        return 2

    root = BACKEND_TEST_ISOLATION.root
    print(f"isolated backend root: {root}")
    print(f"discovered test modules: {len(discovered_modules)}; test cases: {suite.countTestCases()}")
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
