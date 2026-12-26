"""A task that dies hard must fail that task only, never hang the run."""

from __future__ import annotations

import json
import multiprocessing
import os
import signal
import sys
import time

import pytest

from hq.client import HQClient
from hq.executor import HQExecutor
from hq.util import generate_queue_name
from hq.worker import HQWorker
from hq.worker import worker as worker_module
from hq.worker.worker import _crash_info, _parse_exe_ipc

# HQ runs tasks in a fresh interpreter that can't import this test module, so
# every task is a closure: cloudpickle ships those by value.


def _die_by(sig: int):
    return lambda: __import__("os").kill(__import__("os").getpid(), sig)


def _wait(ex: HQExecutor, *task_ids: int, timeout: float = 30.0):
    """ex.wait() has no timeout, a regression would hang the test suite."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        statuses = ex.check(*task_ids)
        if all(s["status"] in ("success", "error", "lost") for s in statuses):
            return statuses
        time.sleep(0.2)
    pytest.fail(f"tasks not finished after {timeout}s: {ex.check(*task_ids)}")


# --- parsing what exe.py left behind -----------------------------------------


def test_parse_ipc_takes_last_line():
    ipc = {"taskStatus": "success", "taskInfo": {}, "taskResult": "x"}
    assert _parse_exe_ipc(f"RuntimeWarning: foo\n{json.dumps(ipc)}\n\n") == ipc


@pytest.mark.parametrize(
    "err", ["", "\n", "Segmentation fault", "42", "[]", '{"foo": 1}', '{"taskStatus": "lost"}']
)
def test_parse_ipc_rejects_everything_else(err):
    assert _parse_exe_ipc(err) is None


def test_crash_info_names_the_signal():
    info = _crash_info("", returncode=-signal.SIGSEGV, runtime=1.0)["taskInfo"]
    assert info["errorType"] == "TaskCrashed"
    assert info["exitCode"] == -signal.SIGSEGV
    assert "SIGSEGV" in info["errorMessage"]


def test_crash_info_keeps_only_the_end_of_stderr():
    err = "x" * 1_000_000 + "the reason"
    info = _crash_info(err, returncode=1, runtime=1.0)["taskInfo"]
    assert "exited with code 1" in info["errorMessage"]
    assert info["errorMessage"].endswith("the reason")
    assert len(info["errorMessage"]) < 3000


# --- through a real server and worker ----------------------------------------


@pytest.mark.parametrize("sig", [signal.SIGSEGV, signal.SIGKILL, signal.SIGABRT])
def test_killed_task_is_an_error_and_worker_continues(hq_port, sig):
    # one worker: it has to survive the crash to get to the second task.
    # fetch_n_tasks=2: also covers tasks claimed together with the crashing one.
    with HQExecutor(port=hq_port, n_workers=1, fetch_n_tasks=2) as ex:
        crash = ex.submit(_die_by(sig))
        ok = ex.submit(lambda: "still here")
        crashed, succeeded = _wait(ex, crash, ok)

        assert crashed["status"] == "error"
        assert crashed["info"]["errorType"] == "TaskCrashed"
        assert signal.Signals(sig).name in crashed["info"]["errorMessage"]
        assert succeeded["status"] == "success"
        assert ex.gather(ok) == ("still here",)
        with pytest.raises(RuntimeError, match="TaskCrashed"):
            ex.gather(crash)


def test_exit_without_report_is_an_error(hq_port):
    def leave():
        import os
        import sys

        sys.stderr.buffer.write(b"last words \xff\n")
        sys.stderr.flush()
        os._exit(3)

    with HQExecutor(port=hq_port, n_workers=1) as ex:
        (status,) = _wait(ex, ex.submit(leave))

    assert status["status"] == "error"
    assert status["info"]["exitCode"] == 3
    assert "last words" in status["info"]["errorMessage"]


def _run_broken_worker(port: int, queue: str) -> None:
    os.setsid()

    def broken_process_loop(worker: HQWorker) -> None:
        worker._fetch_tasks()  # claim the task, then die
        time.sleep(1.5)  # long enough for a heartbeat to register the worker
        sys.exit(1)

    worker_module.services["process"] = broken_process_loop
    worker_module.run(HQWorker(host="http://localhost", port=port, queue=queue))


def test_worker_stops_heartbeating_when_its_process_loop_dies(hq_port):
    queue = generate_queue_name()
    client = HQClient(host="http://localhost", port=hq_port, queue=queue)
    task_id = client.submit(lambda: 1)

    # fork: the patched service is a local function and can't be pickled
    ctx = multiprocessing.get_context("fork")
    default_method = multiprocessing.get_start_method()
    multiprocessing.set_start_method("fork", force=True)
    proc = ctx.Process(target=_run_broken_worker, args=(hq_port, queue))
    try:
        proc.start()
        proc.join(timeout=10)
        assert not proc.is_alive(), "worker outlived its process loop"
        assert proc.exitcode != 0
    finally:
        multiprocessing.set_start_method(default_method, force=True)
        if proc.is_alive():
            os.killpg(proc.pid, signal.SIGKILL)

    # no more heartbeats, so the server gives up on the task and wait() returns
    deadline = time.time() + 15
    while time.time() < deadline:
        (status,) = client.check(task_id)
        if status["status"] == "lost":
            return
        time.sleep(0.2)
    pytest.fail(f"task never became lost: {status}")
