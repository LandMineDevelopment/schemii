"""Shared stock Codex clients for the synthetic native-browser verification scripts."""

import base64
from contextlib import contextmanager, suppress
import json
import os
from pathlib import Path
import re
import select
import stat
import struct
import subprocess
import sys
import time


SERVER = "schemii_browser"
PACKAGE = "@playwright/mcp@0.0.83"
TEST_ONLY_TOOLS = {"browser_evaluate", "browser_run_code_unsafe"}
REQUIRED_TOOLS = {
    "browser_close", "browser_navigate", "browser_resize", "browser_tabs",
    "browser_snapshot", "browser_type", "browser_click", "browser_handle_dialog",
    "browser_file_upload", "browser_take_screenshot", *TEST_ONLY_TOOLS,
}
# No inference turns, login or configuration writes.
RPC_METHODS = {
    "initialize", "config/read", "thread/start", "thread/unsubscribe",
    "mcpServerStatus/list", "mcpServer/tool/call",
}
DEAD = {"Z", "X", "x"}


class ProbeError(RuntimeError):
    """A diagnostic that contains no server response or ambient secret."""


def require(condition, message):
    if not condition:
        raise ProbeError(message)


def single(items, message):
    require(len(items) == 1, message)
    return items[0]


@contextmanager
def recording(summary, finalize, kind=""):
    """Report only controlled diagnostics. Always run the resource checks, even on interruption."""
    try:
        yield
    except ProbeError as error:
        summary["reason"] = str(error)
    except KeyboardInterrupt:
        name = {"": "Mechanical", "cleanup": "Mechanical cleanup", "terminal": "Terminal cleanup"}
        summary["reason"] = f"{name[kind]} probe interrupted"
    except (OSError, ValueError, KeyError, TypeError) as error:
        prefix = f"{kind} " if kind else ""
        summary["reason"] = f"Unexpected {prefix}probe failure ({type(error).__name__})"
    else:
        summary["result"] = "passed"
    finally:
        finalize()


def wait_for(condition, message, timeout=15, interval=0.1):
    start = time.monotonic()
    while not condition():
        require(time.monotonic() - start < timeout, message)
        time.sleep(interval)
    return round(time.monotonic() - start, 3)


def identity(record, prefix=""):
    return record[prefix + "pid"], record[prefix + "birth_tick"]


def process_snapshot():
    """Read birth identity and RSS, never command lines or environment variables."""
    records = {}
    page_size = os.sysconf("SC_PAGE_SIZE")
    for directory in Path("/proc").iterdir():
        if not directory.name.isdecimal():
            continue
        # Processes can exit mid-read and their names may contain parentheses.
        with suppress(OSError, ValueError, IndexError):
            pid, rest = (directory / "stat").read_text().split(" (", 1)
            fields = rest.rsplit(") ", 1)[1].split()
            records[int(pid)] = dict(
                pid=int(pid), state=fields[0], ppid=int(fields[1]),
                birth_tick=int(fields[19]), rss=int(fields[21]) * page_size,
            )
    return records


def descendants(records, owner):
    root = records.get(owner[0])
    if root is None or identity(root) != owner:
        return {}
    owned = {owner[0]: root}
    while True:
        added = {pid: r for pid, r in records.items() if pid not in owned and r["ppid"] in owned}
        if not added:
            return owned
        owned.update(added)


def remaining(identities, sessions):
    entries = [r for r in process_snapshot().values() if identity(r) in identities]
    return {
        "live_owned_processes": sum(r["state"] not in DEAD for r in entries),
        "remaining_owned_process_entries": len(entries),
        "remaining_owned_directories": sum(p.exists() or p.is_symlink() for p in sessions),
    }


def cleanup_counts(owned, sessions, timeout=15):
    """Poll the captured identities and paths, including zombies and broken links."""
    start = time.monotonic()
    while True:
        counts = remaining(owned, sessions)
        elapsed = time.monotonic() - start
        if not any(counts.values()) or elapsed >= timeout:
            return counts, round(elapsed, 3)
        time.sleep(0.1)


def ephemeral_overrides(config):
    """Enable setup JS only in disposable threads. Never edit project configuration."""
    servers = config.get("mcp_servers") or {}
    browser = servers.get(SERVER)
    configured = isinstance(browser, dict) and browser.get("command")
    require(configured, "Project stdio browser MCP is not configured")
    require(not browser.get("url"), "Browser probe requires the project stdio launcher")
    allowed = browser.get("enabled_tools")
    valid = isinstance(allowed, list) and all(isinstance(t, str) for t in allowed)
    require(valid, "Project browser tool allowlist is missing")
    missing = REQUIRED_TOOLS - TEST_ONLY_TOOLS - set(allowed)
    require(not missing, "Project browser allowlist lacks a required primitive")
    # Override whole tables to preserve dotted names. config/read may emit null
    # timeouts, which aren't valid TOML values on the thread/start round trip.
    scoped = {}
    for name, entry in servers.items():
        scoped[name] = {k: v for k, v in entry.items() if v is not None}
        scoped[name]["enabled"] = name == SERVER
    scoped[SERVER].update(
        required=True,
        enabled_tools=sorted(set(allowed) | TEST_ONLY_TOOLS),
        disabled_tools=[t for t in browser.get("disabled_tools", []) if t not in TEST_ONLY_TOOLS],
    )
    overrides = {"mcp_servers": scoped, "features.apps": False}
    if plugins := config.get("plugins"):
        overrides["plugins"] = {name: dict(p, enabled=False) for name, p in plugins.items()}
    return overrides


def text_content(response):
    texts = (b.get("text") for b in response.get("content", []) if b.get("type") == "text")
    return "\n".join(text for text in texts if isinstance(text, str))


class Transport:
    """An owned app-server, or the pinned stdio launcher for oversized images."""

    def __init__(self, cwd: Path, timeout: float, *, launcher=False):
        self.launcher = launcher
        self.owner = None
        self.cwd = str(cwd)
        self.timeout = timeout
        self.root = cwd / "artifacts" / "native-browsers"
        self.baseline = self.session_paths()
        self.sessions = set()
        self.clients = []
        self.closed = False
        self.known_processes = set()
        self.buffer = bytearray()
        self.next_id = 0
        env = dict(os.environ)
        env.pop("T3_MCP_BEARER_TOKEN", None)
        command = ["codex", "app-server", "--strict-config"]
        if launcher:
            command = [sys.executable, "testing/agents/browser.py"]
        self.process = subprocess.Popen(
            command, cwd=cwd, env=env, bufsize=0,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )

    def initialize(self, name):
        record = process_snapshot().get(self.process.pid)
        require(record is not None, "Temporary Codex app-server exited")
        self.owner = identity(record)
        self.capture_owned()
        info = {"name": name, "version": "1.0.0"}
        if self.launcher:
            self.request(
                "initialize", clientInfo=info, capabilities={}, protocolVersion="2025-11-25"
            )
            self.send(method="notifications/initialized", params={})
            return
        self.request("initialize", clientInfo=info, capabilities={"experimentalApi": True})
        self.send(method="initialized", params={})
        self.overrides = ephemeral_overrides(self.read_config()["config"])

    def read_config(self):
        return self.request("config/read", cwd=self.cwd, includeLayers=False)

    def capture_owned(self):
        owned = descendants(process_snapshot(), self.owner) if self.owner else {}
        self.known_processes.update(map(identity, owned.values()))
        return owned

    def send(self, **payload):
        self.process.stdin.write((json.dumps(dict(jsonrpc="2.0", **payload)) + "\n").encode())

    def request(self, method, *, timeout=None, **params):
        allowed = {"initialize", "tools/call"} if self.launcher else RPC_METHODS
        require(method in allowed, "Probe attempted a prohibited RPC method")
        self.next_id += 1
        self.send(id=self.next_id, method=method, params=params)
        deadline = time.monotonic() + (self.timeout if timeout is None else timeout)
        while True:
            offset = 0
            while self.buffer.find(b"\n", offset) < 0:
                offset = len(self.buffer)
                left = deadline - time.monotonic()
                pipe = self.process.stdout
                ready = left > 0 and select.select([pipe], [], [], left)[0]
                require(ready, f"Codex timed out responding to {method}")
                chunk = os.read(pipe.fileno(), 65536)
                require(chunk, "Temporary Codex app-server closed its transport")
                self.buffer.extend(chunk)
            line, _, self.buffer = self.buffer.partition(b"\n")
            response = json.loads(line)
            if "method" in response and "id" in response:
                error = {"code": -32601, "message": "Mechanical probe handles no server requests"}
                self.send(id=response["id"], error=error)
            elif "method" not in response and response.get("id") == self.next_id:
                require("error" not in response, f"Rejected {method}; inspect the installed protocol")
                require(isinstance(response.get("result"), dict), "Unexpected Codex response")
                return response["result"]

    def start(self, url=None):
        reply = self.request("thread/start", cwd=self.cwd, ephemeral=True, config=self.overrides)
        thread = reply["thread"]
        client = Client(self, thread["id"])
        self.clients.append(client)  # Register before checks so failures still unsubscribe.
        require(thread.get("ephemeral") is True, "Codex created a persistent probe thread")
        client.inventory()
        client.track()
        if url:
            client.call("browser_navigate", url=url)
        return client

    def session_paths(self):
        return set(self.root.iterdir()) if self.root.exists() else set()

    def new_sessions(self):
        owned = self.capture_owned()
        fresh = {}
        for path in self.session_paths() - self.baseline - self.sessions:
            metadata = path / "session.json"
            named = re.fullmatch(r"session-[0-9a-f]{32}", path.name)
            if not named or path.is_symlink() or metadata.is_symlink():
                continue
            with suppress(OSError, ValueError, KeyError, TypeError):
                data = json.loads(metadata.read_text())
                owner = tuple(map(int, identity(data)))
                if identity(owned[owner[0]]) == owner:
                    fresh[path] = data
        return fresh

    def close(self):
        self.process.stdin.close()
        for action in (self.process.terminate, self.process.kill):
            try:
                self.process.wait(timeout=5)
                break
            except subprocess.TimeoutExpired:
                action()  # Only the child this probe started.
        self.process.wait(timeout=5)
        self.process.stdout.close()
        self.closed = True

    def shutdown(self):
        if self.closed:
            return
        report = {"browser_close_ok": 0, "unsubscribed": 0}
        with suppress(OSError, ProbeError):
            self.sessions.update(self.new_sessions())
        timeout = min(self.timeout, 5)
        for client in self.clients:
            with suppress(OSError, ProbeError, ValueError):
                client.call("browser_close", timeout=timeout)
                report["browser_close_ok"] += 1
            with suppress(OSError, ProbeError, ValueError):
                result = self.request("thread/unsubscribe", threadId=client.thread, timeout=timeout)
                report["unsubscribed"] += result.get("status") == "unsubscribed"
        with suppress(OSError, ProbeError, subprocess.TimeoutExpired):
            self.capture_owned()
            self.close()
        if not self.closed:
            self.close()
        report["app_server_stopped"] = self.process.poll() is not None
        counts, _ = cleanup_counts(self.known_processes, self.sessions)
        report["session_directories_removed"] = not counts.pop("remaining_owned_directories")
        return report | counts


class Client:
    def __init__(self, server, thread):
        self.server = server
        self.thread = thread
        self.metadata = None

    def inventory(self, *, terminal=False):
        # Both fields are needed to avoid opening an unrelated discovery transport.
        target = dict(threadId=self.thread, serverName=SERVER, detail="full", limit=100)
        result = self.server.request("mcpServerStatus/list", **target)
        require(not result.get("nextCursor"), "MCP inventory exceeded the probe's bounded page")
        entries = result.get("data", [])
        if not terminal:
            entries = [e for e in entries if e.get("runtimeStatus") not in {"disabled", None}]
        entry = single(entries, "Expected one thread-owned endpoint")
        connected = entry.get("name") == SERVER and entry.get("runtimeStatus") == "connected"
        require(connected and not entry.get("toolsError"), "Thread browser MCP did not connect")
        tools = entry.get("tools", {}).values()
        if terminal:
            releases = [tool for tool in tools if tool.get("name") == "browser_release"]
            release = single(releases, "Fresh provider did not advertise browser_release")
            schema = {"type": "object", "properties": {}, "additionalProperties": False}
            require(release.get("inputSchema") == schema, "Terminal release accepts targets")
        else:
            missing = REQUIRED_TOOLS - {t.get("name") for t in tools}
            require(not missing, "Pinned browser MCP did not expose the required test tools")

    def track(self):
        """Wait for both the running child and the guardian's birth metadata."""

        def ready():
            fresh = self.server.new_sessions()
            if not fresh or any(m.get("state") != "running" for m in fresh.values()):
                return False
            path, data = single(list(fresh.items()), "Expected one new browser transport per thread")
            roles = ("child_", "guardian_")
            fields = (data.get(role + field) for role in roles for field in ("pid", "birth_tick"))
            if not all(type(value) is int and value > 0 for value in fields):
                return False
            pinned = data.get("session_id") == path.name and data.get("package") == PACKAGE
            require(pinned, "Browser launcher metadata differs from the pinned contract")
            output = path / "output"
            require(not output.is_symlink() and output.is_dir(), "Missing private MCP output")
            private = all(stat.S_IMODE(p.stat().st_mode) == 0o700 for p in (path, output))
            require(private, "Browser session or MCP output directory is not private")
            if self.metadata is not None:
                endpoint = identity(self.metadata)
                require(identity(data) == endpoint, "Browser follow-up replaced the native endpoint")
                removed = not self.session.exists() and not self.session.is_symlink()
                require(removed, "Browser follow-up retained the previous generation directory")
                renewed = all(identity(data, r) != identity(self.metadata, r) for r in roles)
                require(renewed, "Browser follow-up reused a released generation identity")
            self.server.sessions.add(path)
            self.session, self.metadata, self.output = path, data, output
            return True

        wait_for(ready, "Thread browser metadata did not become ready", self.server.timeout, 0.05)

    def call(self, tool, *, timeout=None, **arguments):
        if tool == "browser_release" and not self.server.launcher:
            # Even an uncertain release must never be retried by generic cleanup.
            require(not arguments, "Terminal release cannot accept a target")
            self.server.clients.remove(self)
        else:
            require(tool in REQUIRED_TOOLS, "Probe attempted an unassigned browser tool")
        if self.server.launcher:
            result = self.server.request("tools/call", name=tool, arguments=arguments)
        else:
            params = dict(threadId=self.thread, server=SERVER, tool=tool, arguments=arguments)
            result = self.server.request("mcpServer/tool/call", timeout=timeout, **params)
        if tool == "browser_release":
            require(result.get("isError") is False, "Terminal release did not acknowledge success")
        else:
            require(not result.get("isError"), f"Browser primitive failed: {tool}")
        return result

    def run(self, code):
        return result_json(self.call("browser_run_code_unsafe", code=code))

    def png(self, **options):
        result = self.call("browser_take_screenshot", type="png", **options)
        images = [b for b in result.get("content", [])
                  if b.get("type") == "image" and b.get("mimeType") == "image/png"]
        image = single(images, "Screenshot did not use one MCP PNG image response")
        try:
            data = base64.b64decode(image["data"], validate=True)
        except (ValueError, KeyError):
            raise ProbeError("Screenshot image transport is invalid") from None
        valid = data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) > 24
        require(valid, "Screenshot transport is not PNG")
        sized = data[12:16] == b"IHDR" and all(struct.unpack(">II", data[16:24]))
        require(sized, "Screenshot PNG has no dimensions")
        return data

    def owned_image(self, data, *, recursive=False):
        files = self.output.rglob("*.png") if recursive else self.output.glob("*.png")
        matches = [p for p in files if not p.is_symlink() and p.read_bytes() == data]
        return single(matches, "Missing or ambiguous owned PNG")


def result_json(response):
    text = text_content(response)
    section = re.search(r"(?:\A|\n)### Result\n(.*?)(?=\n### |\Z)", text, re.S)
    try:
        result = json.loads(section.group(1).strip() if section else text)
    except (ValueError, AttributeError):
        raise ProbeError("Browser did not return the synthetic probe result") from None
    require(isinstance(result, dict), "Synthetic probe result is not an object")
    return result


def finish(summary):
    print(json.dumps(summary, separators=(",", ":")))
    return 0 if summary["result"] == "passed" else 2
