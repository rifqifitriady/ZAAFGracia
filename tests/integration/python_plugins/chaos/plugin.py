"""Test-only plugin for the end-to-end suite: its behaviour comes from a control file.

`config.control` is a JSON file the test rewrites between calls; `config.events` is a file
this plugin appends one JSON line per call to (and one when a call is cancelled). Control keys:
  mode      ok | slow | hang | raise | block | exit      (default ok)
  ms        milliseconds for slow and block
  mutations list of {"op", "name", "values"} answered as Continue (default none)
  reject    {"status", "body", "headers"} answered as Reject
Never shipped: it lives under tests/integration/python_plugins.
"""

import asyncio
import json
import os
import time

from gateway_plugin_sdk import Continue, Mutation, Reject, Request, before_upstream


def emit(target: str, **event: object) -> None:
    with open(target, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(event) + "\n")


@before_upstream
async def handle(request: Request):
    control, events = request.config["control"], request.config["events"]
    with open(control, encoding="utf-8") as handle_file:
        state = json.load(handle_file)
    emit(
        events,
        event="execute",
        route_id=request.route_id,
        method=request.method,
        path=request.path,
        headers={name: list(values) for name, values in request.headers.items()},
        pid=os.getpid(),
    )
    mode = state.get("mode", "ok")
    try:
        if mode == "slow":
            await asyncio.sleep(state["ms"] / 1000)
        elif mode == "hang":
            await asyncio.sleep(3600)
        elif mode == "block":
            time.sleep(state["ms"] / 1000)  # blocks the event loop on purpose
        elif mode == "raise":
            raise RuntimeError("canary-in-exception")
        elif mode == "exit":
            os._exit(1)
    except asyncio.CancelledError:
        emit(events, event="cancelled")
        raise
    if state.get("reject"):
        reject = state["reject"]
        return Reject(reject["status"], reject.get("body", ""), [tuple(h) for h in reject.get("headers", [])])
    return Continue([Mutation(m["op"], m["name"], tuple(m.get("values", []))) for m in state.get("mutations", [])])
