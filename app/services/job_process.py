"""Run a job handler in a killable child process.

The worker's cancellation is cooperative: a handler only stops when it
checks its cancel event. Transcription spends minutes at a time inside
native code (a single Whisper batch, alignment, diarization) where no check
can run, and a Python thread can't be interrupted there. The only way to
stop such a job at an arbitrary moment is to kill the process it runs in —
so the handler runs in a child, and the parent turns the cancel event into
a kill.

The child is long-lived: it builds its handler once (via `factory`) and
serves one job after another, so state the handler keeps (the warm model
cache) survives across jobs. It is only replaced after a cancel or a crash;
the next job then pays the start-up cost again.

This module must stay cheap to import and must not import `transcribe` at
module level: the spawned child imports it before anything else, and
`transcribe` pulls in torch/whisperx.
"""

import multiprocessing
import os
import threading
import traceback

# How often the parent looks at the cancel event while waiting on the child.
POLL_INTERVAL = 0.2


class JobProcessError(RuntimeError):
    """The child reported a handler error, or died without reporting anything."""


class _ChildContext:
    """Child-side stand-in for the worker's JobContext: relays to the parent."""

    def __init__(self, conn) -> None:
        self._conn = conn
        # Never set — cancellation arrives as a kill, not as a flag. Present
        # because handlers pass ctx.cancel_event along.
        self.cancel_event = threading.Event()

    def log(self, line: str) -> None:
        self._conn.send(("log", line))

    def progress(self, percent: float, stage: str, detail: str = "") -> None:
        self._conn.send(("progress", percent, stage, detail))

    def check_cancelled(self) -> None:
        pass


def _exit_when_parent_dies() -> None:
    # If the server is killed outright (SIGKILL, crash) nothing tells the
    # child, and it would keep transcribing — and holding gigabytes — with
    # nobody listening.
    multiprocessing.parent_process().join()
    os._exit(1)


def _child_main(conn, factory, factory_args) -> None:
    threading.Thread(target=_exit_when_parent_dies, daemon=True).start()
    handler = None
    while True:
        try:
            params = conn.recv()
        except EOFError:
            return
        try:
            if handler is None:
                # Built on the first job rather than at start-up so a failing
                # factory (e.g. an import error) is reported as that job's
                # error instead of an unexplained dead child.
                handler = factory(*factory_args)
            result = handler(params, _ChildContext(conn))
        except Exception as exc:  # noqa: BLE001 - handler errors become job errors
            conn.send(("error", str(exc) or type(exc).__name__, traceback.format_exc()))
        else:
            conn.send(("result", result))


class JobProcess:
    """Owns the child process; `run()` executes one job in it.

    `factory(*factory_args)` is called in the child and must return a
    `handler(params, ctx) -> dict`. Both have to be picklable by reference
    (module-level callables, plain-data args), as does everything the handler
    returns.

    Not thread-safe: meant to be driven by the single worker thread.
    """

    def __init__(self, factory, factory_args=()) -> None:
        self._factory = factory
        self._factory_args = factory_args
        # spawn, not fork: forking a process that has torch loaded and threads
        # running is unsafe. It is also the macOS default.
        self._mp = multiprocessing.get_context("spawn")
        self._proc = None
        self._conn = None

    @property
    def pid(self) -> int | None:
        return self._proc.pid if self._proc is not None else None

    def run(self, params: dict, ctx) -> dict:
        """Run one job in the child, relaying its log/progress to `ctx`.

        Raises JobCancelled (after killing the child) once ctx.cancel_event
        is set, and JobProcessError if the handler raised or the child died.
        """
        # Imported here, not at module level — see the module docstring.
        from transcribe import JobCancelled

        if ctx.cancel_event.is_set():
            raise JobCancelled()
        self._ensure_started()
        try:
            self._conn.send(params)
        except OSError:
            raise self._died() from None

        while True:
            if ctx.cancel_event.is_set():
                self.close()
                raise JobCancelled()
            try:
                if not self._conn.poll(POLL_INTERVAL):
                    continue
                message = self._conn.recv()
            except (EOFError, OSError):
                raise self._died() from None

            kind = message[0]
            if kind == "log":
                ctx.log(message[1])
            elif kind == "progress":
                ctx.progress(message[1], message[2], message[3])
            elif kind == "result":
                return message[1]
            elif kind == "error":
                ctx.log(message[2])
                raise JobProcessError(message[1])

    def close(self) -> None:
        """Kill the child, if any. The next run() starts a fresh one."""
        proc, conn = self._proc, self._conn
        self._proc = None
        self._conn = None
        if conn is not None:
            conn.close()
        if proc is not None:
            # SIGKILL rather than SIGTERM: this has to work on a child that
            # is wedged in native code or thrashing swap.
            proc.kill()
            proc.join()
            proc.close()

    def _ensure_started(self) -> None:
        if self._proc is not None and self._proc.is_alive():
            return
        self.close()
        parent_conn, child_conn = self._mp.Pipe()
        proc = self._mp.Process(
            target=_child_main,
            args=(child_conn, self._factory, self._factory_args),
            # Terminated automatically when the server exits normally.
            daemon=True,
        )
        proc.start()
        # Drop the parent's copy of the child's end, or a dead child would
        # never show up as EOF on parent_conn.
        child_conn.close()
        self._proc = proc
        self._conn = parent_conn

    def _died(self) -> JobProcessError:
        proc = self._proc
        exit_code = None
        if proc is not None:
            proc.join(timeout=2)
            exit_code = proc.exitcode
        self.close()
        hint = " — killed by the system, possibly out of memory" if exit_code == -9 else ""
        return JobProcessError(f"job process exited unexpectedly (exit code {exit_code}){hint}")
