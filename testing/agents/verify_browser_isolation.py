#!/usr/bin/env python3
"""Verify native Codex thread-owned browser MCP clients without starting AI turns.

Uses the installed app-server JSON-RPC API, the project's pinned stdio launcher,
and the already-running canonical HTTPS app. Synthetic fixture actions are
mechanical readiness evidence, never Schemii application acceptance. No server,
account, provider turn, credential export, or persistent proof directory is made.
"""

import hashlib
import json
import os
from pathlib import Path
import re
import uuid

import verification as probe
from verification import ProbeError, Transport, require
from verify_browser_cleanup import arguments, close_reopen


ORIGIN = "https://localhost:8001"
URL = f"{ORIGIN}/account"
LOGIN_URL = f"{ORIGIN}/login?next=%2Faccount"
DOWNLOAD = "probe-download.txt"


def fixture_code(marker: str, key: str) -> str:
    """Only context-local markers and synthetic DOM; no app/API writes."""
    return (
        """async (page) => {
      const marker = MARKER, key = KEY;
      // The existing anonymous redirect preserves /account as its return URL.
      if (![ACCOUNT_DESTINATION,LOGIN_DESTINATION].includes(page.url()))
        throw new Error('Unexpected anonymous canonical destination');
      await page.context().addCookies([{name:key, value:marker, url:ORIGIN,
        httpOnly:true, secure:true, sameSite:'Lax'}]);
      await page.evaluate(({marker,key}) => {
        localStorage.setItem(key, marker);
        document.title = marker;
        document.body.innerHTML = '<main><h1>Mechanical browser probe</h1>' +
          '<p id="marker"></p><label>Probe text <input id="text"></label>' +
          '<button id="dialog">Probe dialog</button><output id="answer"></output>' +
          '<button id="upload">Probe upload</button><input id="file" type="file" hidden>' +
          '<a id="download" download="probe-download.txt">Probe download</a></main>';
        document.body.dataset.probe = marker;
        document.body.style.cssText = 'font:18px sans-serif;background:white;color:black;padding:24px';
        document.getElementById('marker').textContent = marker;
        document.getElementById('dialog').onclick = () => {
          document.getElementById('answer').textContent = prompt('Mechanical probe prompt') || '';
        };
        document.getElementById('upload').onclick = () => document.getElementById('file').click();
        document.getElementById('download').href = 'data:text/plain;charset=utf-8,' + encodeURIComponent(marker);
      }, {marker,key});
      return {ready:true,document_url:page.url()};
    }""".replace("MARKER", json.dumps(marker))
        .replace("KEY", json.dumps(key))
        .replace("ACCOUNT_DESTINATION", json.dumps(URL))
        .replace("LOGIN_DESTINATION", json.dumps(LOGIN_URL))
        .replace("ORIGIN", json.dumps(ORIGIN))
    )


def state_code(key: str) -> str:
    return """async (page) => {
      const key = KEY;
      const cookies = (await page.context().cookies(ORIGIN)).filter(c => c.name === key);
      const state = await page.evaluate(key => ({
        local:localStorage.getItem(key), marker:document.body.dataset.probe || null,
        scriptCookieVisible:document.cookie.split(';').some(c => c.trim().startsWith(key+'='))
      }), key);
      return {...state, cookie:cookies[0]?.value || null,
        httpOnly:cookies.length === 1 && cookies[0].httpOnly,
        title:await page.title(), url:page.url(),
        titles:await Promise.all(page.context().pages().map(p => p.title()))};
    }""".replace("KEY", json.dumps(key)).replace("ORIGIN", json.dumps(ORIGIN))


def assert_state(client, key, *, tab=False):
    state = client.run(state_code(key))
    marker = client.marker
    title = marker + ("-tab" if tab else "")
    expected = {
        "cookie": marker,
        "local": marker,
        "httpOnly": True,
        "scriptCookieVisible": False,
        "marker": title,
        "title": title,
        "titles": [marker, title] if tab else [marker],
        "url": client.document_url + ("#probe-tab" if tab else ""),
    }
    for name, value in expected.items():
        actual = state.get(name)
        matches = actual is value if isinstance(value, bool) else actual == value
        require(matches, f"Thread browser isolation failed for {name}")


def interact(client, role, label, **arguments):
    snapshot = probe.text_content(client.call("browser_snapshot"))
    matches = re.findall(
        rf'\b{re.escape(role)} "{re.escape(label)}"[^\n]*?\[ref=([^\]\s]+)\]',
        snapshot,
    )
    require(len(matches) == 1, f"Synthetic fixture lacks one {role} reference")
    tool = "browser_type" if role == "textbox" else "browser_click"
    client.call(tool, target=matches[0], **arguments)


def exercise_primitives(client):
    interact(client, "textbox", "Probe text", text=client.marker)
    interact(client, "button", "Probe dialog")
    client.call("browser_handle_dialog", accept=True, promptText=client.marker)
    upload = client.output / "probe-upload.txt"
    with upload.open("x", encoding="utf-8") as handle:
        handle.write(client.marker)
    interact(client, "button", "Probe upload")
    client.call("browser_file_upload", paths=[str(upload)])
    response = client.call(
        "browser_evaluate",
        function="""async () => ({
      typed:document.getElementById('text').value,
      dialog:document.getElementById('answer').textContent,
      uploaded:await document.getElementById('file').files[0].text()
    })""",
    )
    result = probe.result_json(response)
    require(
        all(result.get(name) == client.marker for name in ("typed", "dialog", "uploaded")),
        "Synthetic type/dialog/upload primitives did not preserve their input",
    )


def exercise_tabs(clients, key):
    first = clients[0]
    first.call("browser_tabs", action="new", url=first.document_url + "#probe-tab")
    function = """() => {
        const marker = MARKER;
        document.title = marker;
        document.body.textContent = marker;
        document.body.dataset.probe = marker;
        return {ready:true};
    }"""
    first.call(
        "browser_evaluate", function=function.replace("MARKER", json.dumps(first.marker + "-tab"))
    )
    for client in clients:
        assert_state(client, key, tab=client is first)
    first.call("browser_tabs", action="select", index=0)
    first.call("browser_tabs", action="close", index=1)
    assert_state(first, key)


def check_artifacts(clients, summary):
    image_hashes = set()
    downloads = []
    for client in clients:
        data = client.png()
        image_hashes.add(hashlib.sha256(data).digest())
        summary["screenshot_image_png_responses"] += 1
        client.owned_image(data, recursive=True)
        interact(client, "link", "Probe download")
        message = "Thread's standard download did not reach its private output"
        probe.wait_for(
            lambda: any(client.output.rglob(DOWNLOAD)), message, client.server.timeout, 0.05
        )
        files = list(client.output.rglob(DOWNLOAD))
        require(
            len(files) == 1 and not files[0].is_symlink() and files[0].read_text() == client.marker,
            message,
        )
        downloads.append((files[0], client.marker))
    require(len(image_hashes) == len(clients), "Synthetic screenshots crossed browser ownership")
    require(
        len({path.resolve() for path, _ in downloads}) == len(clients)
        and all(path.read_text() == marker for path, marker in downloads),
        "Same-filename downloads overwrote another thread's artifact",
    )
    summary["artifact_isolation"] = True


def process_report(server) -> dict:
    owned = server.capture_owned()
    browser_pids = set()
    for client in server.clients:
        child = probe.identity(client.metadata, "child_")
        transport = probe.descendants(owned, probe.identity(client.metadata))
        require(
            child[0] in transport and probe.identity(transport[child[0]]) == child,
            "Launcher child process identity differs from metadata",
        )
        tree = probe.descendants(transport, child)
        browsers = {}
        for pid, record in tree.items():
            try:
                executable = Path(os.readlink(f"/proc/{pid}/exe")).name
            except OSError:
                continue
            if executable == "chromium" and record["state"] != "Z":
                browsers[pid] = record
        roots = [record for record in browsers.values() if record["ppid"] not in browsers]
        require(len(roots) == 1, "Thread does not own one separate live Chromium tree")
        require(
            browser_pids.isdisjoint(browsers), "Chromium trees overlap between thread transports"
        )
        browser_pids.update(browsers)
    return {
        "browser_trees": len(server.clients),
        "browser_processes": len(browser_pids),
        "browser_rss_mib": round(sum(owned[pid]["rss"] for pid in browser_pids) / 1048576, 1),
        "owned_processes": len(owned),
    }


def verify(cwd: Path, count: int, timeout: float) -> dict:
    summary = {
        "result": "failed",
        "requested_clients": count,
        "proven_clients": 0,
        "ai_turns_started": 0,
        "screenshot_image_png_responses": 0,
        "artifact_isolation": False,
        "idle_followup_retained": False,
        "close_reset_isolated": False,
        "limits": [
            "Ephemeral native Codex threads; no AI agents, inference concurrency, or application acceptance tested.",
            "Retention covers idle followups during this run, not an unlimited lifetime.",
            "thread/unsubscribe has an inactivity grace period; owned app-server shutdown releases transports.",
            "Temporary synthetic artifacts must disappear automatically; no screenshots are retained.",
        ],
    }
    server = Transport(cwd, timeout)
    try:
        server.initialize("schemii_browser_probe")
        key = "schemii_probe_" + uuid.uuid4().hex
        for number in range(count):
            client = server.start(URL)
            client.marker = f"{key}-{number + 1}"
            client.call("browser_resize", width=640, height=480)
            result = client.run(fixture_code(client.marker, key))
            require(
                result.get("ready") is True and result.get("document_url") in (URL, LOGIN_URL),
                "Synthetic probe fixture did not initialize",
            )
            client.document_url = result["document_url"]
        clients = server.clients
        require(
            len({c.thread for c in clients}) == count and len(server.sessions) == count,
            "Thread or stdio artifact ownership was reused",
        )
        for client in reversed(clients):
            assert_state(client, key)
        summary["idle_followup_retained"] = True
        summary["processes"] = process_report(server)
        first = clients[0]
        exercise_primitives(first)
        exercise_tabs(clients, key)
        check_artifacts(clients, summary)
        close_reopen(first, URL, summary, "reopened_processes")
        reset = first.run(state_code(key))
        require(
            all(reset.get(k) is None for k in ("cookie", "local", "marker")),
            "browser_close did not reset the isolated context",
        )
        require(
            reset.get("url") == first.document_url and len(reset.get("titles", [])) == 1,
            "Reopened browser did not own a fresh canonical page",
        )
        for client in clients[1:]:
            assert_state(client, key)
        summary.update(close_reset_isolated=True, proven_clients=count, result="passed")
    except ProbeError as error:
        summary["reason"] = str(error)
    except KeyboardInterrupt:
        summary["reason"] = "Mechanical probe interrupted"
    except (OSError, ValueError, KeyError, TypeError) as error:
        # Never include arbitrary upstream/config/page/environment values.
        summary["reason"] = f"Unexpected probe failure ({type(error).__name__})"
    finally:
        released = summary["cleanup"] = server.shutdown()
        if not (
            released["app_server_stopped"]
            and released["session_directories_removed"]
            and released["live_owned_processes"] == 0
            and released["remaining_owned_process_entries"] == 0
        ):
            summary["result"] = "failed"
            summary.setdefault(
                "reason", "Temporary browser resources did not clean up automatically"
            )
    return summary


def main():
    args = arguments(__doc__, isolation=True)
    try:
        summary = verify(args.cwd.resolve(strict=True), args.clients, args.timeout)
    except (OSError, ProbeError) as error:
        summary = {
            "result": "failed",
            "proven_clients": 0,
            "ai_turns_started": 0,
            "reason": str(error)
            if isinstance(error, ProbeError)
            else "Could not start the temporary native Codex probe",
        }
    return probe.finish(summary)


if __name__ == "__main__":
    raise SystemExit(main())
