import os
import threading
import time

import pytest

from app.services.job_process import JobProcess, JobProcessError
from tests.job_process_helpers import make_handler
from transcribe import JobCancelled


class FakeCtx:
    def __init__(self):
        self.cancel_event = threading.Event()
        self.logs: list[str] = []
        self.progress_calls: list[tuple] = []

    def log(self, line):
        self.logs.append(line)

    def progress(self, percent, stage, detail=""):
        self.progress_calls.append((percent, stage, detail))


@pytest.fixture
def proc():
    job_process = JobProcess(make_handler, ("hello",))
    yield job_process
    job_process.close()


def pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def wait_until(predicate, timeout=5.0, interval=0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def test_run_returns_result_and_relays_log_and_progress(proc):
    ctx = FakeCtx()

    result = proc.run({"name": "world"}, ctx)

    assert result["calls"] == 1
    assert result["pid"] != os.getpid()
    assert ctx.logs == ["hello world"]
    assert ctx.progress_calls == [(50, "working", "halfway")]


def test_child_is_not_started_until_first_run(proc):
    assert proc.pid is None


def test_child_is_reused_across_jobs_so_handler_state_stays_warm(proc):
    first = proc.run({"name": "a"}, FakeCtx())
    second = proc.run({"name": "b"}, FakeCtx())

    assert second["pid"] == first["pid"]
    assert second["calls"] == 2


def test_handler_exception_becomes_job_process_error_and_child_survives(proc):
    first = proc.run({"name": "a"}, FakeCtx())
    ctx = FakeCtx()

    with pytest.raises(JobProcessError, match="boom"):
        proc.run({"action": "raise"}, ctx)

    # The child's traceback lands in the job log, since the parent-side
    # traceback only shows the relay loop.
    assert any("ValueError" in line for line in ctx.logs)
    after = proc.run({"name": "b"}, FakeCtx())
    assert after["pid"] == first["pid"]


def test_cancel_kills_a_job_that_never_checks_for_cancellation(proc):
    ctx = FakeCtx()
    outcome = {}

    def run():
        try:
            proc.run({"action": "hang"}, ctx)
        except BaseException as exc:  # noqa: BLE001 - recorded for the assertion
            outcome["exc"] = exc

    thread = threading.Thread(target=run)
    thread.start()
    assert wait_until(lambda: ctx.logs == ["hanging"])
    hung_pid = proc.pid

    started = time.monotonic()
    ctx.cancel_event.set()
    thread.join(timeout=5)

    assert not thread.is_alive()
    assert isinstance(outcome["exc"], JobCancelled)
    assert time.monotonic() - started < 2
    assert wait_until(lambda: not pid_alive(hung_pid))


def test_next_job_after_cancel_runs_in_a_fresh_child(proc):
    ctx = FakeCtx()
    thread = threading.Thread(target=lambda: _swallow(lambda: proc.run({"action": "hang"}, ctx)))
    thread.start()
    assert wait_until(lambda: ctx.logs == ["hanging"])
    hung_pid = proc.pid
    ctx.cancel_event.set()
    thread.join(timeout=5)

    result = proc.run({"name": "again"}, FakeCtx())

    assert result["pid"] != hung_pid
    assert result["calls"] == 1


def test_child_death_mid_job_is_reported_with_exit_code_then_recovers(proc):
    with pytest.raises(JobProcessError, match="exit code 3"):
        proc.run({"action": "die"}, FakeCtx())

    result = proc.run({"name": "again"}, FakeCtx())
    assert result["calls"] == 1


def test_cancel_set_before_run_does_not_start_the_job(proc):
    ctx = FakeCtx()
    ctx.cancel_event.set()

    with pytest.raises(JobCancelled):
        proc.run({"name": "never"}, ctx)

    assert ctx.logs == []


def test_close_kills_the_child(proc):
    pid = proc.run({"name": "a"}, FakeCtx())["pid"]

    proc.close()

    assert wait_until(lambda: not pid_alive(pid))
    assert proc.pid is None


def _swallow(fn):
    try:
        fn()
    except BaseException:  # noqa: BLE001 - the test asserts on side effects instead
        pass
