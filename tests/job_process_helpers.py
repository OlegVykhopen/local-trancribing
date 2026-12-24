"""Handler factories for test_job_process.py.

They live in their own importable module (not in the test file) because
JobProcess runs the factory in a spawned child, which has to import it by
name. Keep this module free of heavy imports: every spawn re-imports it.
"""

import os
import time


def make_handler(greeting):
    calls = {"count": 0}

    def handler(params, ctx):
        action = params.get("action")
        if action == "raise":
            raise ValueError("boom")
        if action == "hang":
            # Deliberately never checks ctx.cancel_event: stands in for a job
            # stuck inside native code, which only a kill can stop.
            ctx.log("hanging")
            time.sleep(600)
        if action == "die":
            os._exit(3)
        calls["count"] += 1
        ctx.log(f"{greeting} {params.get('name')}")
        ctx.progress(50, "working", "halfway")
        return {"pid": os.getpid(), "calls": calls["count"]}

    return handler
