"""Static container and Compose security checks; no Docker/network required."""

from __future__ import annotations

import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
DOCKERFILE = (ROOT / "deploy/mipod-core/Dockerfile").read_text(encoding="utf-8")
COMPOSE = (ROOT / "deploy/mipod-core/compose.yaml").read_text(encoding="utf-8")
REQUIREMENTS = (ROOT / "mipod_core/login-requirements.txt").read_text(
    encoding="utf-8"
)
HTTP_SERVER = (ROOT / "mipod_core/http_server.py").read_text(encoding="utf-8")


class ContainerImageConfigTests(unittest.TestCase):
    def test_image_uses_a_pinned_python_runtime_and_pinned_dependencies(self) -> None:
        self.assertRegex(
            DOCKERFILE,
            r"(?m)^FROM python:\d+\.\d+\.\d+-slim-bookworm$",
        )
        self.assertIn(
            "COPY mipod_core/login-requirements.txt /tmp/login-requirements.txt",
            DOCKERFILE,
        )
        self.assertIn("python -B -m pip install", DOCKERFILE)
        self.assertIn("--no-compile", DOCKERFILE)

        requirements = [
            line.strip()
            for line in REQUIREMENTS.splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]
        self.assertTrue(requirements)
        self.assertTrue(
            all(
                re.fullmatch(r"[A-Za-z0-9_.-]+==[^\s]+", line)
                for line in requirements
            )
        )

    def test_image_runs_backend_as_nonroot_without_python_bytecode(self) -> None:
        self.assertRegex(DOCKERFILE, r"(?m)^ENV .*PYTHONDONTWRITEBYTECODE=1")
        self.assertIn(
            "COPY --chown=10001:10001 mipod_core/ /app/mipod_core/",
            DOCKERFILE,
        )
        self.assertIn(
            'ENTRYPOINT ["python", "-B", "-m", "mipod_core.http_server"]',
            DOCKERFILE,
        )
        self.assertRegex(DOCKERFILE, r"(?m)^USER 10001:10001$")
        self.assertRegex(DOCKERFILE, r"(?m)^EXPOSE 18765$")


class ComposeSecurityTests(unittest.TestCase):
    def test_uses_staged_local_image_without_build_context(self) -> None:
        self.assertRegex(COMPOSE, r"(?m)^    image: mipod-core:local$")
        self.assertNotRegex(COMPOSE, r"(?m)^\s*build:")
        self.assertNotRegex(COMPOSE, r"(?m)^\s*context:")

    def test_only_loopback_host_port_is_published(self) -> None:
        mappings = re.findall(r'(?m)^\s+- "([^"\n]*:[0-9]+:[0-9]+)"\s*$', COMPOSE)
        self.assertEqual(mappings, ["127.0.0.1:18765:18765"])
        self.assertNotIn("network_mode:", COMPOSE)
        self.assertNotIn("::", COMPOSE)

    def test_container_is_confined_with_only_data_and_tmp_writable(self) -> None:
        self.assertRegex(COMPOSE, r"(?m)^\s+user: \"10001:10001\"$")
        self.assertRegex(COMPOSE, r"(?m)^\s+read_only: true$")
        self.assertRegex(COMPOSE, r"(?m)^\s+- ALL$")
        self.assertRegex(COMPOSE, r"(?m)^\s+- no-new-privileges:true$")
        self.assertRegex(COMPOSE, r"(?m)^\s+- /tmp:rw,noexec,nosuid,nodev,size=16m$")
        self.assertRegex(COMPOSE, r"(?m)^\s+- mipod_core_data:/var/lib/mipod-core$")
        self.assertRegex(COMPOSE, r"(?m)^\s+mipod_core_data:$")
        self.assertNotIn("/var/run/docker.sock", COMPOSE)

    def test_server_receives_explicit_mode_origin_host_and_persistent_database(self) -> None:
        for argument in (
            "--database",
            "/var/lib/mipod-core/core.sqlite3",
            "--bind-host",
            "0.0.0.0",
            "--port",
            '"18765"',
            "--allowed-host",
            "MIPOD_CORE_ALLOWED_HOST:?",
            "--allowed-origin",
            "MIPOD_CORE_ALLOWED_ORIGIN:?",
            "--mode",
            "MIPOD_CORE_MODE:?",
        ):
            self.assertIn(argument, COMPOSE)

        self.assertIn('parser.add_argument("--allowed-host", required=True', HTTP_SERVER)
        self.assertIn('parser.add_argument("--allowed-origin", required=True', HTTP_SERVER)
        self.assertIn(
            'parser.add_argument("--mode", required=True, choices=("local", "tls"))',
            HTTP_SERVER,
        )


if __name__ == "__main__":
    unittest.main()
