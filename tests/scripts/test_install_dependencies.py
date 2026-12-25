from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from scripts.install_dependencies import install_environment


class PrivateDependencyAuthTest(unittest.TestCase):
    def test_public_install_is_unchanged(self) -> None:
        env = {"PATH": "/usr/bin", "GIT_CONFIG_COUNT": "0"}
        self.assertEqual(install_environment(env), env)

    def test_existing_git_config_is_preserved(self) -> None:
        env = {
            "GUARDMYTEEN_REPO_TOKEN": "fake-test-token",
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "user.name",
            "GIT_CONFIG_VALUE_0": "test",
        }
        result = install_environment(env)
        self.assertEqual(result["GIT_CONFIG_COUNT"], "4")
        self.assertEqual(result["GIT_CONFIG_KEY_0"], "user.name")
        self.assertEqual(result["GIT_CONFIG_VALUE_0"], "test")
        self.assertEqual(env["GIT_CONFIG_COUNT"], "1")
        self.assertNotIn("fake-test-token", result["GIT_CONFIG_VALUE_3"])

    def test_git_credential_is_scoped_to_exact_repository(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = install_environment(
                {
                    "PATH": os.environ["PATH"],
                    "HOME": tmp,
                    "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_CONFIG_GLOBAL": str(Path(tmp) / "gitconfig"),
                    "GUARDMYTEEN_REPO_TOKEN": "fake-test-token",
                }
            )

            def fill(url: str) -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    ["git", "credential", "fill"],
                    input=f"url={url}\n\n",
                    env=env,
                    text=True,
                    capture_output=True,
                    check=False,
                    cwd=tmp,
                )

            target = fill("https://github.com/gaddyh/guardmyteen_ai.git")
            self.assertEqual(target.returncode, 0, target.stderr)
            self.assertIn("password=fake-test-token", target.stdout)
            for url in (
                "https://github.com/gaddyh/echo-v2.git",
                "https://github.com/gaddyh/guardmyteen_ai.git/other",
                "https://example.com/gaddyh/guardmyteen_ai.git",
                "http://github.com/gaddyh/guardmyteen_ai.git",
            ):
                with self.subTest(url=url):
                    other = fill(url)
                    self.assertNotEqual(other.returncode, 0)
                    self.assertNotIn("fake-test-token", other.stdout + other.stderr)


if __name__ == "__main__":
    unittest.main()
