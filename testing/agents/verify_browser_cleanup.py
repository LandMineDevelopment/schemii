#!/usr/bin/env python3
"""Exercise real browser cleanup without AI turns, app writes or manual deletion.

Use stock ephemeral Codex clients and synthetic pages. The oversized PNG also
requires a direct connection to the same launcher. Only signal captured birth
identities. The optional ten-minute TTL check belongs outside ordinary feedback.
"""

import argparse
import hashlib
import os
from pathlib import Path
import signal
import time

import verification as probe
from verification import ProbeError, Transport, require


BUDGET = 20 * 1024 * 1024
PAGE = "data:text/html,<title>Native cleanup probe</title><h1>Native cleanup probe</h1>"


def generation(client):
    """Capture roles by ancestry and birth identity, never process names."""
    records = client.server.capture_owned()
    endpoint = probe.identity(client.metadata)
    child = probe.identity(client.metadata, "child_")
    guardian = probe.identity(client.metadata, "guardian_")
    transport = probe.descendants(records, endpoint)
    backend = probe.descendants(transport, child)
    require(
        backend
        and guardian[0] in transport
        and probe.identity(transport[guardian[0]]) == guardian
        and all(transport[pid]["state"] not in probe.DEAD for pid, _ in (endpoint, child, guardian))
        and set(transport) == set(backend) | {endpoint[0], guardian[0]},
        "Browser generation process ownership is incomplete",
    )
    require(os.getpgid(child[0]) == child[0], "Backend process group is not owned")
    released = set(map(probe.identity, backend.values())) | {guardian}
    require(endpoint not in released, "Browser endpoint overlaps its generation")
    return {
        "endpoint": endpoint,
        "released": released,
        "leaders": {child, guardian},
        "session": client.session,
        "roles": {
            "backend_processes": len(backend),
            "backend_rss_bytes": sum(r["rss"] for r in backend.values()),
            "guardian_processes": 1,
            "guardian_rss_bytes": transport[guardian[0]]["rss"],
            "endpoint_processes": 1,
            "endpoint_rss_bytes": transport[endpoint[0]]["rss"],
        },
    }


def close_generation(client, before, report=None):
    started = time.monotonic()
    client.call("browser_close")
    if report is not None:
        report["close_response_seconds"] = round(time.monotonic() - started, 3)
    endpoint = before["endpoint"]
    after = dict.fromkeys(before["roles"], 0)

    def released():
        records = client.server.capture_owned()
        tree = probe.descendants(records, endpoint)
        require(
            tree and tree[endpoint[0]]["state"] not in probe.DEAD,
            "browser_close ended or replaced the native endpoint",
        )
        if any(probe.remaining(before["released"], [before["session"]]).values()):
            return False
        require(len(tree) == 1, "Closed native endpoint retained or recreated backend processes")
        after.update(endpoint_processes=1, endpoint_rss_bytes=tree[endpoint[0]]["rss"])
        return True

    seconds = probe.wait_for(
        released,
        "browser_close retained generation resources",
        min(client.server.timeout, 15),
        0.05,
    )
    return {
        "release_seconds": seconds,
        "released_processes": len(before["released"]),
        "remaining_generation_process_entries": 0,
        "session_and_output_removed": True,
        "before": before["roles"],
        "after": after,
        "native_transport_shutdown": False,
    }


def close_reopen(client, url, report, roles_key):
    before = generation(client)
    report["close_release"] = close_generation(client, before, report)
    report["repeated_close_release"] = close_generation(client, before)
    started = time.monotonic()
    client.call("browser_navigate", url=url)
    client.track()
    client.inventory()
    report[roles_key] = generation(client)["roles"]
    report["reopen_seconds"] = round(time.monotonic() - started, 3)


def check_close_reopen(client, *, used):
    if used:
        client.run("""async (page) => {
          await page.context().addCookies([{name:'cleanup_probe',
            value:'owned',url:'https://native-probe.invalid'}]);
          await page.evaluate(() => document.body.dataset.probe='owned');
          return {ready:true};
        }""")
    report = {"used_before_close": used, "native_transport_shutdown": False}
    close_reopen(client, PAGE, report, "reopened_generation")
    state = client.run("""async (page) => ({
      cookies:(await page.context().cookies('https://native-probe.invalid')).length,
      marker:await page.evaluate(() => document.body.dataset.probe || null),
      pages:page.context().pages().length,title:await page.title()
    })""")
    require(
        state.get("cookies") == 0
        and state.get("marker") is None
        and state.get("pages") == 1
        and state.get("title") == "Native cleanup probe",
        "Reopened same-thread browser retained prior context state",
    )
    report["fresh_context"] = True
    return report


def check_failed_call(client):
    before = generation(client)
    try:
        client.call(
            "browser_evaluate", function="() => { throw new Error('Synthetic probe failure'); }"
        )
    except ProbeError as error:
        require(
            str(error) == "Browser primitive failed: browser_evaluate",
            "Synthetic failed call did not preserve its tool error",
        )
    else:
        raise ProbeError("Synthetic failed browser call unexpectedly succeeded")
    after = generation(client)
    require(
        all(before[k] == after[k] for k in ("endpoint", "leaders")) and before["session"].exists(),
        "Failed browser call released or replaced its active generation",
    )
    return {"explicit_failure_preserved": True, "calls": 1, "generation_retained": True}


def assert_released(owned, sessions, timeout=15):
    report = {}

    def cleared():
        report.update(probe.remaining(owned, sessions))
        return not any(report.values())

    message = "Owned transports left process entries or disposable directories"
    seconds = probe.wait_for(cleared, message, timeout)
    return dict(report, cleanup_seconds=seconds, owned_process_identities=len(owned))


def check_budget(client):
    output = client.output
    old = output / "budget-owned-old.bin"
    with old.open("xb") as handle:
        handle.truncate(BUDGET + 1)

    def size():
        return sum(p.stat().st_size for p in output.rglob("*") if p.is_file())

    before = size()
    client.call("browser_snapshot")
    require(not old.exists(), "MCP did not evict old output above its budget")
    client.call(
        "browser_evaluate",
        function="""() => {
      document.body.style.margin = '0'; document.body.innerHTML = '';
      const canvas = document.createElement('canvas');
      canvas.width = canvas.height = 3000; document.body.append(canvas);
      const context = canvas.getContext('2d');
      const image = context.createImageData(3000, 3000);
      for (let i=0;i<image.data.length;i+=65536)
        crypto.getRandomValues(image.data.subarray(i, Math.min(i+65536,image.data.length)));
      for (let i=3;i<image.data.length;i+=4) image.data[i]=255;
      context.putImageData(image, 0, 0); return {ready:true};
    }""",
    )
    data = client.png(fullPage=True)
    current = [p for p in output.glob("*.png") if p.stat().st_size > BUDGET]
    require(len(current) == 1, "Oversized current response was not retained")
    require(
        len(data) > BUDGET and current[0].read_bytes() == data, "Oversized image transport differs"
    )
    client.call("browser_navigate", url=PAGE)
    after = size()
    require(not current[0].exists() and after <= BUDGET, "Budget did not recover")
    return {
        "budget_bytes": BUDGET,
        "before_eviction_bytes": before,
        "older_output_evicted": True,
        "current_response_exempt_bytes": len(data),
        "after_next_response_bytes": after,
    }


def budget_control(native):
    # Codex 0.176 caps MCP messages at 16 MiB. Prove a stock PNG round trip
    # and send the >20 MiB case through the same unmodified launcher over stdio.
    data = native.png()
    native.owned_image(data)
    launcher = Transport(Path(native.server.cwd), native.server.timeout, launcher=True)
    try:
        launcher.initialize("schemii_budget")
        client = probe.Client(launcher, None)
        client.track()
        require(
            probe.identity(client.metadata) == launcher.owner, "Unexpected direct launcher owner"
        )
        client.call("browser_navigate", url=PAGE)
        launcher.capture_owned()
        report = check_budget(client)
        launcher.capture_owned()
        client.call("browser_close")
    finally:
        launcher.shutdown()
        released = assert_released(launcher.known_processes, launcher.sessions)
    return dict(report, native_png_bytes=len(data), launcher_shutdown=released)


def check_expiry(client, peer_marker):
    data = client.png()
    screenshot = client.owned_image(data)
    created = screenshot.stat().st_mtime
    refreshed = time.monotonic()

    def expired():
        nonlocal refreshed
        if time.monotonic() - refreshed >= 30:
            os.utime(peer_marker)
            refreshed = time.monotonic()
        return not screenshot.exists()

    probe.wait_for(expired, "Real ten-minute output expiry failed", 650)
    age = round(time.time() - created, 3)
    require(600 <= age <= 635, "Output did not expire within its documented interval")
    require((client.session / "session.json").exists(), "TTL removed metadata")
    return {"screenshot_sha256": hashlib.sha256(data).hexdigest(), "observed_age_seconds": age}


def check_terminal_release(client, dormant):
    server = client.server
    client.inventory(terminal=True)
    before = generation(client)
    close = close_generation(client, before) if dormant else None
    started = time.monotonic()
    response = client.call("browser_release")
    expected = "Browser connection released. Future browser use requires a fresh thread."
    require(probe.text_content(response) == expected, "Unexpected terminal release acknowledgement")
    seconds = round(time.monotonic() - started, 3)
    owned = before["released"] | {before["endpoint"]}
    report = assert_released(owned, [before["session"]], min(server.timeout, 15))
    del report["live_owned_processes"]
    try:
        client.call("browser_snapshot")  # Exactly one deliberately rejected follow-up.
    except ProbeError:
        pass
    else:
        raise ProbeError("Released same-thread browser unexpectedly reopened")
    require(
        not any(probe.remaining(owned, [before["session"]]).values()) and not server.new_sessions(),
        "Rejected follow-up recreated browser resources",
    )
    server.read_config()
    return dict(
        report,
        state="dormant" if dormant else "active",
        success_acknowledged=True,
        ack_seconds=seconds,
        post_release_rejected_calls=1,
        parent_app_server_usable=True,
        browser_close=close,
    )


def signal_owned(owner, signum, *, group=False):
    pid, _ = owner
    record = probe.process_snapshot().get(pid)
    require(
        record and probe.identity(record) == owner,
        "Disposable process identity changed before signal",
    )
    if group:
        require(os.getpgid(pid) == pid, "Disposable process group is not owned")
        os.killpg(pid, signum)
    else:
        os.kill(pid, signum)


def shutdown_cases(start, check_peer, marker, summary, expiry):
    cases = {
        "normal_shutdown": None,
        "never_used_shutdown": None,
        "signaled_launcher_shutdown": signal.SIGTERM,
        "forced_launcher_shutdown": signal.SIGKILL,
        "forced_app_server_shutdown": signal.SIGKILL,
        "orphan_recovery": signal.SIGKILL,
    }
    for case, signum in cases.items():
        client = start(navigate=case != "never_used_shutdown")
        server = client.server
        if case == "normal_shutdown":
            summary["budget"] = budget_control(client)
            check_peer()
            summary["failed_call"] = check_failed_call(client)
            summary["close_reopen"] = check_close_reopen(client, used=True)
            summary["browser_close_retains_transport"] = True
            check_peer()
            if expiry:
                summary["real_ten_minute_expiry"] = check_expiry(client, marker)
        elif case == "never_used_shutdown":
            summary["never_used_close_reopen"] = check_close_reopen(client, used=False)
        server.capture_owned()
        owned = server.known_processes.copy()
        report = {}
        if signum is None:
            shutdown = server.shutdown()
            if case == "normal_shutdown":
                report.update(shutdown)
        else:
            if case == "orphan_recovery":
                signal_owned(probe.identity(client.metadata, "guardian_"), signum)
            if case == "forced_app_server_shutdown":
                signal_owned(server.owner, signum)
            else:
                signal_owned(
                    probe.identity(client.metadata), signum, group=signum == signal.SIGKILL
                )
            server.close()
        if case == "orphan_recovery":
            probe.wait_for(
                lambda: not probe.remaining(owned, [])["live_owned_processes"],
                "Orphan processes did not exit",
            )
            require(client.session.exists(), "Orphan test did not create recovery precondition")
            start()  # Only launcher startup may sweep the orphan.
        summary[case] = report | assert_released(owned, server.sessions)
        check_peer()


def verify(cwd, timeout, expiry=False, *, terminal=False):
    summary = {
        "result": "failed",
        "ai_turns_started": 0,
        "session_directories_manually_removed": 0,
        "limits": [
            "Mechanical native transports and synthetic pages; no Schemii application acceptance.",
            "Forced tests target only recorded disposable identities, never the attached T3 session.",
            "Native turn interruption is a coordinator test; this utility does not request inference turns.",
            "Stock thread/unsubscribe has a grace period; owned app-server exit ends these transports.",
            "browser_close releases backend generations; its lightweight native endpoint remains alive.",
        ],
    }
    if terminal:
        summary["limits"] = [
            "Disposable fresh stock provider; existing parent allowlists do not reload.",
            "Synthetic mechanical lifecycle proof; no Schemii application acceptance.",
            "Unchanged expiry, budget, forced/orphan boundaries reuse prior evidence.",
        ]
        summary["sources"] = {
            name: hashlib.sha256((cwd / name).read_bytes()).hexdigest()
            for name in (
                "testing/agents/browser.py",
                "testing/agents/verify_browser_cleanup.py",
                "testing/agents/verification.py",
                ".codex/config.toml",
            )
        }
    servers = []

    def start(*, navigate=True):
        server = Transport(cwd, timeout)
        servers.append(server)  # Capture before initialization, including interruptions.
        server.initialize("schemii_cleanup_probe")
        return server.start(PAGE if navigate else None)

    try:
        peer = start()
        marker = peer.output / ("terminal-peer.dat" if terminal else "cleanup-peer.dat")
        marker.write_bytes(b"live peer")

        def check_page(client, message):
            snapshot = probe.text_content(client.call("browser_snapshot"))
            require("Native cleanup probe" in snapshot, message)

        def check_peer():
            require(marker.read_bytes() == b"live peer", "Live peer output changed")
            check_page(peer, "Live peer failed")

        if terminal:
            results = []
            for dormant in (False, True):
                results.append(check_terminal_release(peer.server.start(PAGE), dormant))
                check_peer()
                check_page(peer.server.start(PAGE), "Fresh browser thread failed after release")
            summary.update(terminal_release=results, fresh_thread_browser_usable=True)
        else:
            shutdown_cases(start, check_peer, marker, summary, expiry)
        summary.update(live_peer_preserved=True, result="passed")
    except ProbeError as error:
        summary["reason"] = str(error)
    except KeyboardInterrupt:
        kind = "Terminal" if terminal else "Mechanical"
        summary["reason"] = f"{kind} cleanup probe interrupted"
    except (OSError, ValueError, KeyError, TypeError) as error:
        kind = "terminal" if terminal else "cleanup"
        summary["reason"] = f"Unexpected {kind} probe failure ({type(error).__name__})"
    finally:
        summaries = []
        for server in reversed(servers):
            try:
                if not server.closed:
                    server.capture_owned()
                owned = server.known_processes.copy()
                server.shutdown()
                summaries.append(assert_released(owned, server.sessions))
            except (OSError, ProbeError, ValueError):
                summary["result"] = "failed"
                kind = "terminal probe " if terminal else ""
                summary.setdefault("reason", f"Owned {kind}cleanup did not complete automatically")
        if summaries or not terminal:
            summary["final_cleanup"] = summaries[0] if terminal else summaries
    return summary


def arguments(description, *, isolation=False):
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--cwd", type=Path, default=Path.cwd(), help="Trusted project checkout")
    parser.add_argument("--timeout", type=float, default=45, help="RPC timeout in seconds (1..300)")
    if isolation:
        parser.add_argument("--clients", type=int, default=12, help="Ephemeral threads (1..12)")
    else:
        modes = parser.add_mutually_exclusive_group()
        modes.add_argument("--include-expiry", action="store_true", help="Wait ten real minutes")
        modes.add_argument("--terminal-only", action="store_true", help="Only test release")
    args = parser.parse_args()
    if isolation and not 1 <= args.clients <= 12:
        parser.error("--clients must be between 1 and 12")
    if not 1 <= args.timeout <= 300:
        parser.error("--timeout must be between 1 and 300 seconds")
    os.umask(0o077)
    return args


if __name__ == "__main__":
    args = arguments(__doc__)
    cwd = args.cwd.resolve(strict=True)
    report = verify(cwd, args.timeout, args.include_expiry, terminal=args.terminal_only)
    raise SystemExit(probe.finish(report))
