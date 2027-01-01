# Copyright (c) 2026-2027 The Nimbus Project.
# SPDX-License-Identifier: AGPL-3.0-only
"""A small MCP client for one stdio server: one JSON-RPC message per line, one request at a time."""
import json
import os
import queue
import signal
import subprocess
import threading
import time

PROTOCOL = "2024-11-05"


class DriverError(Exception):
    """The driver cannot be used any more: it did not start, it ended, or it stopped answering."""


class Refused(Exception):
    """The driver answered a request with a JSON-RPC error; it is still usable."""


class Driver:
    def __init__(self, command, env=None, tool_timeout=900, start_timeout=60):
        self.tool_timeout, self.start_timeout = tool_timeout, start_timeout
        self.abandoned = False   # a request was left unanswered: the driver may still be in the middle of it
        self.closed = False
        self.last_id = 0
        self.inbox = queue.Queue()
        # Its own process group: Ctrl+C in the terminal reaches the runner only, which then ends the driver in order.
        group = {"start_new_session": True} if os.name == "posix" else {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
        try:
            self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env, **group)
        except OSError as exc:
            raise DriverError(f"could not start the driver: {exc}") from None
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self):
        try:
            for line in self.process.stdout:
                try:
                    message = json.loads(line)
                except ValueError:
                    continue   # not protocol (a login banner, a stray print)
                if isinstance(message, dict):
                    self.inbox.put(message)
        finally:
            self.inbox.put(None)

    def _ended(self):
        try:
            return f"the driver ended (exit status {self.process.wait(2)})"
        except subprocess.TimeoutExpired:
            return "the driver closed its output"

    def _send(self, message):
        try:
            self.process.stdin.write((json.dumps(message) + "\n").encode())
            self.process.stdin.flush()
        except (OSError, ValueError):
            raise DriverError(self._ended()) from None

    def request(self, method, params, timeout):
        self.last_id += 1
        number = self.last_id
        answered = False
        try:
            self._send({"jsonrpc": "2.0", "id": number, "method": method, "params": params})
            deadline = time.monotonic() + timeout
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise DriverError(f"the driver did not answer {method} within {timeout:g} s")
                try:
                    message = self.inbox.get(timeout=min(left, 0.2))
                except queue.Empty:
                    continue
                if message is None:
                    raise DriverError(self._ended())
                if "method" in message:   # the server's own notification or request
                    if "id" in message:
                        answer = {"result": {}} if message["method"] == "ping" else {"error": {"code": -32601, "message": "not supported"}}
                        self._send({"jsonrpc": "2.0", "id": message["id"], **answer})
                    continue
                if message.get("id") != number:
                    continue
                answered = True
                if "error" in message:
                    raise Refused(str((message["error"] or {}).get("message", message["error"])))
                return message.get("result") or {}
        finally:
            if not answered:
                self.abandoned = True

    def start(self, version):
        """initialize; returns the server's own name and version."""
        result = self.request("initialize", {"protocolVersion": PROTOCOL, "capabilities": {},
                                             "clientInfo": {"name": "aetherion-runner", "version": version}}, self.start_timeout)
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return result.get("serverInfo") or {}

    def list_tools(self):
        tools, cursor = [], None
        while True:
            result = self.request("tools/list", {"cursor": cursor} if cursor else {}, self.start_timeout)
            tools.extend(result.get("tools") or [])
            cursor = result.get("nextCursor")
            if not cursor:
                return tools

    def call_tool(self, name, arguments, timeout=None):
        return self.request("tools/call", {"name": name, "arguments": arguments}, timeout or self.tool_timeout)

    def _signal(self, name):
        try:
            if os.name == "posix":
                os.killpg(self.process.pid, getattr(signal, name))
            elif name != "SIGINT" and self.process.poll() is None:
                self.process.kill()
        except (ProcessLookupError, PermissionError):
            pass

    def close(self, grace=3.0):
        """End of input first, so the driver runs its own cleanup; signals only if it does not leave."""
        if self.closed:
            return
        self.closed = True
        if self.abandoned:
            self._signal("SIGINT")   # stop what it is in the middle of
        try:
            self.process.stdin.close()
        except OSError:
            pass
        for stronger in ("SIGTERM", "SIGKILL"):
            try:
                self.process.wait(grace)
                break
            except subprocess.TimeoutExpired:
                self._signal(stronger)
        self.process.wait()
        self._signal("SIGTERM")   # helpers the driver left in its process group
        self.reader.join(grace)
        if not self.reader.is_alive():
            self.process.stdout.close()
