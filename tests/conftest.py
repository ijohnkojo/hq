from __future__ import annotations

import shutil
import socket
import subprocess
import time
from pathlib import Path

import pytest
import requests

REPO_ROOT = Path(__file__).resolve().parents[1]
# short, so tests don't wait 30s for the server to notice a dead worker
WORKER_TIMEOUT_MS = 3000


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_until(ready, what: str, timeout: float = 15.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if ready():
            return
        time.sleep(0.1)
    raise TimeoutError(f"{what} did not come up within {timeout}s")


def _accepts_connections(port: int) -> bool:
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) == 0


@pytest.fixture(scope="session")
def hq_port(tmp_path_factory):
    """A real HQ server on its own Redis, both on free ports (never your :6379)."""
    for tool in ("redis-server", "bun"):
        if shutil.which(tool) is None:
            pytest.skip(f"{tool} is not installed")

    logs = tmp_path_factory.mktemp("hq-server")
    redis_port, port = _free_port(), _free_port()
    procs = []
    try:
        with open(logs / "redis.log", "w") as log:
            procs.append(
                subprocess.Popen(
                    ["redis-server", "--port", str(redis_port), "--save", ""],
                    cwd=logs,
                    stdout=log,
                    stderr=log,
                )
            )
        _wait_until(lambda: _accepts_connections(redis_port), "redis")

        with open(logs / "server.log", "w") as log:
            procs.append(
                subprocess.Popen(
                    ["bun", "run", str(REPO_ROOT / "typescript" / "server.ts")],
                    cwd=logs,
                    env={
                        "PATH": f"{Path(shutil.which('bun')).parent}:/usr/bin:/bin",
                        "HQ_SERVER_PORT": str(port),
                        "HQ_REDIS_URL": f"redis://127.0.0.1:{redis_port}",
                        "HQ_WORKER_TIMEOUT": str(WORKER_TIMEOUT_MS),
                    },
                    stdout=log,
                    stderr=log,
                )
            )
        _wait_until(lambda: _accepts_connections(port), f"HQ server (see {logs})")
        assert requests.get(f"http://localhost:{port}/status").ok
        yield port
    finally:
        for proc in reversed(procs):
            proc.terminate()
        for proc in procs:
            proc.wait(timeout=10)


@pytest.fixture(autouse=True, scope="session")
def result_dir(tmp_path_factory):
    # Once per session: Python 3.14 starts workers from a fork server, which keeps
    # the environment it saw first, so a per-test directory wouldn't reach them.
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setenv("HQ_RESULT_DIR", str(tmp_path_factory.mktemp("results")))
        yield
