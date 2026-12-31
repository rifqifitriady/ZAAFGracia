#!/usr/bin/env python3
"""Fake Python plugin server for the plugin tests (stdlib + grpcio, no protobuf).

CLI:  plugin_servers.py --socket PATH [--plugin NAME[=SCHEMA_JSON]]...
                        [--chmod OCTAL] [--max-concurrent N]
Stdout: one JSON object per line: {"event": "listening"}, {"event": "describe"},
        {"event": "execute", request_id, route_id, plugin_id, method, path,
         headers, config, remaining_timeout_ms, time_remaining_ms},
        {"event": "cancelled"}.
Stdin (one command per line):
  mode ok | slow MS | hang | crash | garbage | oversize N | exhausted
       | status CODE | empty | raw HEX
  mutate JSON      list of {"op": set|append|remove, "name": str, "values": [str]}
  reject JSON      {"status": int, "body": str, "headers": [[name, value]]}
  describe_protocol TEXT      describe_fail      quit
Every command except `quit` is answered by {"event": "ok", "command": VERB}
once it has taken effect, so a test can send a command and then a request.
"""

import argparse
import asyncio
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time

import grpc

SERVICE = "gateway.plugin.v1.PluginService"


# ---- protobuf by hand ------------------------------------------------------
def varint(n):
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def ld(field, payload):
    if isinstance(payload, str):
        payload = payload.encode()
    return varint(field << 3 | 2) + varint(len(payload)) + payload


def vi(field, n):
    return varint(field << 3 | 0) + varint(n)


def read_varint(buf, i):
    shift = result = 0
    while True:
        b = buf[i]
        i += 1
        result |= (b & 0x7F) << shift
        if not b & 0x80:
            return result, i
        shift += 7


def fields(buf):
    i = 0
    while i < len(buf):
        key, i = read_varint(buf, i)
        field, wire = key >> 3, key & 7
        if wire == 0:
            value, i = read_varint(buf, i)
        elif wire == 2:
            n, i = read_varint(buf, i)
            value, i = buf[i:i + n], i + n
        else:
            raise ValueError("unsupported wire type")
        yield field, value


def decode_execute(buf):
    out = {"headers": {}, "request_id": "", "route_id": "", "plugin_id": "",
           "method": "", "path": "", "config": None, "remaining_timeout_ms": 0}
    names = {2: "request_id", 3: "route_id", 4: "plugin_id", 6: "method", 7: "path"}
    for field, value in fields(buf):
        if field in names:
            out[names[field]] = value.decode()
        elif field == 8:
            name, values = "", []
            for f, v in fields(value):
                if f == 1:
                    name = v.decode()
                elif f == 2:
                    values.append(v.decode())
            out["headers"].setdefault(name, []).extend(values)
        elif field == 9:
            out["config"] = json.loads(value) if value else None
        elif field == 10:
            out["remaining_timeout_ms"] = value
    return out


OPS = {"set": 1, "remove": 2, "append": 3}


def encode_mutation(m):
    body = vi(1, OPS[m["op"]]) + ld(2, m["name"])
    for v in m.get("values", []):
        body += ld(3, v)
    return ld(1, body)  # one entry of ContinueAction.request_header_mutations


def encode_continue(mutations):
    return ld(1, b"".join(encode_mutation(m) for m in mutations))


def encode_header(name, value):
    return ld(3, ld(1, name) + ld(2, value))  # RejectAction.headers entry


def encode_reject(r):
    body = vi(1, r["status"]) + ld(2, r.get("body", ""))
    for name, value in r.get("headers", []):
        body += encode_header(name, value)
    return ld(2, body)


def encode_describe(protocol, plugins):
    out = ld(1, protocol) + ld(2, "fake-1")
    for name, schema in plugins:
        info = ld(1, name) + ld(2, "1") + ld(3, "gateway.python/v1")
        info += ld(4, json.dumps(schema)) + ld(5, varint(1))  # packed [BEFORE_UPSTREAM]
        out += ld(3, info)
    return out


# ---- the server --------------------------------------------------------------
STATE = {
    "mode": ["ok"],
    "mutations": [],
    "reject": None,
    "protocol": "gateway.plugin/v1",
    "describe_fail": False,
}


def emit(**event):
    print(json.dumps(event), flush=True)


def make_handlers(plugins):
    async def execute(request, context):
        info = decode_execute(request)
        remaining = context.time_remaining()
        emit(event="execute", time_remaining_ms=None if remaining is None else int(remaining * 1000), **info)
        mode = STATE["mode"]
        try:
            if mode[0] == "slow":
                await asyncio.sleep(int(mode[1]) / 1000)
            elif mode[0] == "hang":
                await asyncio.sleep(3600)
            elif mode[0] == "crash":
                os._exit(1)
            elif mode[0] == "garbage":
                return b"\xff\xff\xff"
            elif mode[0] == "oversize":
                return encode_continue([{"op": "set", "name": "x-big", "values": ["a" * int(mode[1])]}])
            elif mode[0] == "exhausted":
                await context.abort(grpc.StatusCode.RESOURCE_EXHAUSTED, "full")
            elif mode[0] == "status":
                await context.abort(getattr(grpc.StatusCode, mode[1]), "boom")
            elif mode[0] == "empty":
                return b""
            elif mode[0] == "raw":
                return bytes.fromhex(mode[1])
        except asyncio.CancelledError:
            emit(event="cancelled")
            raise
        if STATE["reject"]:
            return encode_reject(STATE["reject"])
        return encode_continue(STATE["mutations"])

    async def describe(request, context):
        emit(event="describe")
        if STATE["describe_fail"]:
            await context.abort(grpc.StatusCode.UNAVAILABLE, "no")
        return encode_describe(STATE["protocol"], plugins)

    return grpc.method_handlers_generic_handler(SERVICE, {
        "Execute": grpc.unary_unary_rpc_method_handler(execute),
        "Describe": grpc.unary_unary_rpc_method_handler(describe),
    })


def command(line, stop, loop):
    parts = line.strip().split(" ", 1)
    verb, rest = parts[0], parts[1] if len(parts) > 1 else ""
    if verb == "mode":
        STATE["mode"] = rest.split()
    elif verb == "mutate":
        STATE["mutations"], STATE["reject"] = json.loads(rest), None
    elif verb == "reject":
        STATE["reject"] = json.loads(rest)
    elif verb == "describe_protocol":
        STATE["protocol"] = rest
    elif verb == "describe_fail":
        STATE["describe_fail"] = True
    elif verb == "quit":
        loop.call_soon_threadsafe(stop.set)
        return
    emit(event="ok", command=verb)  # the command has taken effect


async def serve(args):
    os.umask(0o117)  # socket mode 0660
    try:
        os.unlink(args.socket)
    except FileNotFoundError:
        pass
    plugins = []
    for spec in args.plugin or ["enrich"]:
        name, _, schema = spec.partition("=")
        plugins.append((name, json.loads(schema) if schema else {}))
    server = grpc.aio.server(maximum_concurrent_rpcs=args.max_concurrent)
    server.add_generic_rpc_handlers((make_handlers(plugins),))
    server.add_insecure_port("unix:" + args.socket)
    await server.start()
    if args.chmod:
        os.chmod(args.socket, int(args.chmod, 8))
    emit(event="listening")
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()

    def read_stdin():
        for line in sys.stdin:
            command(line, stop, loop)
        loop.call_soon_threadsafe(stop.set)

    threading.Thread(target=read_stdin, daemon=True).start()
    await stop.wait()
    await server.stop(0)


# ---- pytest / Rust-test helper ------------------------------------------------
class FakePlugin:
    """Runs the fake in a subprocess; `events` collects its stdout lines."""

    def __init__(self, directory=None, name="enrich.sock", plugins=("enrich",),
                 max_concurrent=None, chmod=None):
        # Short, private (0700) directory: unix socket paths are limited to 104 bytes.
        self.directory = directory or tempfile.mkdtemp(prefix="zaaf-py-", dir="/tmp")
        self.socket = os.path.join(self.directory, name)
        argv = [sys.executable, os.path.abspath(__file__), "--socket", self.socket]
        for p in plugins:
            argv += ["--plugin", p]
        if max_concurrent:
            argv += ["--max-concurrent", str(max_concurrent)]
        if chmod:
            argv += ["--chmod", chmod]
        self.argv = argv
        self.queue = queue.Queue()
        self.acks = queue.Queue()
        self._spawn()

    def _spawn(self):
        self.proc = subprocess.Popen(self.argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        threading.Thread(target=self._read, args=(self.proc,), daemon=True).start()
        self.wait_event("listening", 10)

    def _read(self, proc):
        for line in proc.stdout:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            (self.acks if event["event"] == "ok" else self.queue).put(event)

    def kill(self):
        """Ends the server without a goodbye (a crash)."""
        self.proc.kill()
        self.proc.wait()

    def restart(self):
        """A new server process on the same socket path."""
        self.kill()
        self._spawn()

    def command(self, line):
        """Sends one stdin command and returns once the fake has applied it."""
        self.proc.stdin.write(line + "\n")
        self.proc.stdin.flush()
        if line.split(" ", 1)[0] != "quit":
            self.acks.get(timeout=5)

    def wait_event(self, kind, timeout=5.0):
        end = time.monotonic() + timeout
        while True:
            left = end - time.monotonic()
            if left <= 0:
                raise AssertionError(f"no {kind} event within {timeout}s")
            try:
                event = self.queue.get(timeout=left)
            except queue.Empty:
                continue
            if event["event"] == kind:
                return event

    def settled(self):
        """The events so far, once every event the fake printed before this call has been read.

        `drain()` only empties a queue that a reader thread fills from the fake's standard output, so an event the fake
        had printed but the reader had not yet queued is missed, which makes "the server was never called" an unreliable
        assertion. The acknowledgement of a no-op command comes through the same pipe, after those events: when it has
        arrived, everything printed before it is in the queue."""
        self.command("sync")
        return self.drain()

    def drain(self):
        out = []
        while True:
            try:
                out.append(self.queue.get_nowait())
            except queue.Empty:
                return out

    def alive(self):
        return self.proc.poll() is None

    def stop(self):
        if self.alive():
            try:
                self.command("quit")
                self.proc.wait(timeout=5)
            except Exception:
                self.proc.kill()
        try:
            os.unlink(self.socket)
        except FileNotFoundError:
            pass
        try:
            os.rmdir(self.directory)
        except OSError:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.stop()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--socket", required=True)
    ap.add_argument("--plugin", action="append")
    ap.add_argument("--chmod")
    ap.add_argument("--max-concurrent", type=int)
    asyncio.run(serve(ap.parse_args()))
