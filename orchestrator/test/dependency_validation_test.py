import json
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class DependencyValidationTest(unittest.TestCase):
    def test_npm_projects_require_strict_dependency_resolution(self):
        node_version = (
            (PROJECT_ROOT / ".node-version").read_text(encoding="utf-8").strip()
        )
        for project in ("frontend", "launcher"):
            with self.subTest(project=project):
                root = PROJECT_ROOT / project
                config = dict(
                    line.split("=", 1)
                    for line in (root / ".npmrc")
                    .read_text(encoding="utf-8")
                    .splitlines()
                    if "=" in line
                )
                self.assertEqual(config.get("strict-peer-deps"), "true")
                self.assertEqual(config.get("engine-strict"), "true")
                self.assertNotEqual(config.get("legacy-peer-deps"), "true")
                self.assertNotEqual(config.get("force"), "true")

                package = json.loads(
                    (root / "package.json").read_text(encoding="utf-8")
                )
                self.assertEqual(package["engines"]["node"], node_version)
                self.assertEqual(
                    package["packageManager"], f"npm@{package['engines']['npm']}"
                )

    def test_docker_uses_the_pinned_dashboard_toolchain(self):
        node_version = (
            (PROJECT_ROOT / ".node-version").read_text(encoding="utf-8").strip()
        )
        package = json.loads(
            (PROJECT_ROOT / "frontend" / "package.json").read_text(encoding="utf-8")
        )
        dockerfile = (PROJECT_ROOT / "Dockerfile").read_text(encoding="utf-8")

        self.assertIn(f"FROM node:{node_version}-slim AS dashboard-build", dockerfile)
        self.assertIn(
            f"npm install --global npm@{package['engines']['npm']}", dockerfile
        )


if __name__ == "__main__":
    unittest.main()
