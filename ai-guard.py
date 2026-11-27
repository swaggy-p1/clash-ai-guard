#!/usr/bin/env python3
"""Fail-closed guard for AI proxy traffic in Clash Verge Rev.

The guard watches the selected node of the ``🛡️ AI 守护`` selector group.
If that node fails repeatedly it switches the group to REJECT and closes the
group's live connections.  When the same node is healthy again for several
consecutive checks it restores the previous selection.

Only the Clash controller (Unix socket or 127.0.0.1:9097) is contacted, so the
guard itself does not depend on the proxy being healthy.
"""

from __future__ import annotations

import argparse
import fcntl
import http.client
import json
import logging
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import quote

GROUP = os.environ.get("AI_GUARD_GROUP", "🛡️ AI 守护")
REJECT = "REJECT"
CHECK_INTERVAL = int(os.environ.get("AI_GUARD_INTERVAL", "10"))
FAIL_THRESHOLD = int(os.environ.get("AI_GUARD_FAIL_THRESHOLD", "2"))
RECOVER_THRESHOLD = int(os.environ.get("AI_GUARD_RECOVER_THRESHOLD", "3"))
_delay_override = os.environ.get("AI_GUARD_DELAY_URL")
if _delay_override:
    DELAY_URLS = [_delay_override]
else:
    DELAY_URLS = [
        url.strip()
        for url in os.environ.get(
            "AI_GUARD_DELAY_URLS",
            "https://www.gstatic.com/generate_204,"
            "https://www.google.com/generate_204",
        ).split(",")
        if url.strip()
    ]
DELAY_TIMEOUT_MS = int(os.environ.get("AI_GUARD_DELAY_TIMEOUT_MS", "15000"))
STATE_DIR = Path(
    os.environ.get("AI_GUARD_STATE_DIR", str(Path.home() / ".local/state/ai-guard"))
)
STATE_FILE = STATE_DIR / "state.json"
LOG_FILE = STATE_DIR / "guard.log"

DEFAULT_STATE = {
    "last_good": None,
    "guard_active": False,
    "fail_count": 0,
    "recover_success": 0,
}

logger = logging.getLogger("ai-guard")
_last_error_log = 0.0


class ClashError(RuntimeError):
    pass


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, unix_path: str, timeout: float = 10.0) -> None:
        super().__init__("localhost", timeout=timeout)
        self.unix_path = unix_path

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.unix_path)


class ClashClient:
    def __init__(self, kind: str, target, secret: str | None = None) -> None:
        self.kind = kind
        self.target = target
        self.secret = secret

    def _new_connection(self):
        if self.kind == "unix":
            return UnixHTTPConnection(self.target, timeout=10.0)
        host, port = self.target
        return http.client.HTTPConnection(host, port, timeout=10.0)

    def request(self, method: str, path: str, body=None):
        conn = self._new_connection()
        try:
            headers = {"Connection": "close", "Accept": "application/json"}
            if self.secret:
                headers["Authorization"] = f"Bearer {self.secret}"
            data = None
            if body is not None:
                data = json.dumps(body).encode("utf-8")
                headers["Content-Type"] = "application/json"
            conn.request(method, path, body=data, headers=headers)
            response = conn.getresponse()
            raw = response.read()
            if response.status >= 400:
                raise ClashError(
                    f"{method} {path} -> HTTP {response.status}: {raw[:300]!r}"
                )
            if not raw:
                return None
            return json.loads(raw)
        finally:
            conn.close()

    def group(self):
        return self.request("GET", f"/proxies/{quote(GROUP, safe='')}")

    def select(self, name: str) -> None:
        self.request(
            "PUT",
            f"/proxies/{quote(GROUP, safe='')}",
            {"name": name},
        )

    def node_delay(self, node: str) -> bool:
        for url in DELAY_URLS:
            path = (
                f"/proxies/{quote(node, safe='')}/delay"
                f"?url={quote(url, safe='')}&timeout={DELAY_TIMEOUT_MS}"
            )
            try:
                data = self.request("GET", path)
                if data and data.get("delay", 0) > 0:
                    return True
            except Exception as exc:
                logger.debug("delay test failed for %s via %s: %s", node, url, exc)
        return False

    def close_group_connections(self, node: str | None = None) -> int:
        data = self.request("GET", "/connections")
        closed = 0
        for conn in (data or {}).get("connections") or []:
            chains = conn.get("chains") or []
            if GROUP in chains or (node and node in chains):
                conn_id = conn.get("id")
                if not conn_id:
                    continue
                try:
                    self.request(
                        "DELETE", f"/connections/{quote(conn_id, safe='')}"
                    )
                    closed += 1
                except Exception as exc:
                    logger.warning("failed to close connection %s: %s", conn_id, exc)
        return closed


def setup_logging() -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    logger.setLevel(logging.INFO)
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    handler = RotatingFileHandler(
        LOG_FILE, maxBytes=1_000_000, backupCount=3, encoding="utf-8"
    )
    handler.setFormatter(formatter)
    logger.addHandler(handler)
    if sys.stderr.isatty():
        stream = logging.StreamHandler()
        stream.setFormatter(formatter)
        logger.addHandler(stream)


def load_state() -> dict:
    state = dict(DEFAULT_STATE)
    try:
        loaded = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            state.update(loaded)
    except FileNotFoundError:
        pass
    except Exception as exc:
        logger.warning("could not read state file: %s", exc)
    return state


def save_state(state: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    os.replace(tmp, STATE_FILE)


def read_secret() -> str | None:
    config = Path(
        os.environ.get(
            "AI_GUARD_SECRET_FILE",
            str(
                Path.home()
                / ".local/share/io.github.clash-verge-rev.clash-verge-rev/config.yaml"
            ),
        )
    )
    try:
        for line in config.read_text(encoding="utf-8").splitlines():
            if line.startswith("secret:"):
                value = line.split(":", 1)[1].strip().strip("'\"")
                return value or None
    except Exception:
        pass
    return None


def candidate_endpoints():
    override = os.environ.get("AI_GUARD_CONTROLLER")
    if override:
        if override.startswith("unix:"):
            yield "unix", override[5:]
        else:
            host, _, port = override.rpartition(":")
            yield "tcp", (host or "127.0.0.1", int(port))
        return
    uid = os.getuid()
    yield "unix", f"/run/clash-verge-service/users/{uid}/verge-mihomo.sock"
    yield (
        "unix",
        str(
            Path.home()
            / ".local/share/io.github.clash-verge-rev.clash-verge-rev/verge-mihomo.sock"
        ),
    )
    yield "tcp", ("127.0.0.1", 9097)


def connect_controller() -> ClashClient:
    secret = read_secret()
    errors = []
    for kind, target in candidate_endpoints():
        client = ClashClient(kind, target, secret)
        try:
            client.request("GET", "/version")
            logger.debug("connected to Clash controller at %s", target)
            return client
        except Exception as exc:
            errors.append(f"{target}: {exc}")
    raise ClashError("no Clash controller available (" + "; ".join(errors) + ")")


def notify(title: str, message: str, urgency: str = "critical") -> None:
    if not shutil.which("notify-send"):
        logger.info("notify-send unavailable: %s - %s", title, message)
        return
    try:
        subprocess.run(
            [
                "notify-send",
                "-a",
                "Clash AI 防护",
                "-u",
                urgency,
                title,
                message,
            ],
            check=False,
            timeout=5,
        )
    except Exception as exc:
        logger.warning("notify-send failed: %s", exc)


@contextmanager
def state_lock():
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    lock_path = STATE_DIR / "guard.lock"
    with open(lock_path, "w") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file, fcntl.LOCK_UN)


def run_once(dry_run: bool = False) -> dict:
    with state_lock():
        return _run_once_locked(dry_run)


def _run_once_locked(dry_run: bool = False) -> dict:
    client = connect_controller()
    group = client.group()
    now = group.get("now")
    all_nodes = group.get("all") or []
    state = load_state()

    if not now:
        raise ClashError(f"group {GROUP!r} has no selected node")

    if now == REJECT:
        if not state.get("guard_active"):
            logger.debug("group is REJECT by manual selection; nothing to do")
            return state
        node = state.get("last_good")
        if not node or node not in all_nodes:
            logger.warning(
                "guard is active but last good node %r is not in the group; "
                "keeping REJECT",
                node,
            )
            return state
        if client.node_delay(node):
            state["recover_success"] = int(state.get("recover_success", 0)) + 1
            logger.info(
                "recovery check for %s passed (%d/%d)",
                node,
                state["recover_success"],
                RECOVER_THRESHOLD,
            )
            if state["recover_success"] >= RECOVER_THRESHOLD:
                if not dry_run:
                    client.select(node)
                    notify("AI 节点已恢复", f"恢复使用 {node}", urgency="normal")
                state["guard_active"] = False
                state["recover_success"] = 0
                state["fail_count"] = 0
                logger.warning("restored AI group to %s", node)
        else:
            state["recover_success"] = 0
            logger.info("recovery check for %s still failing", node)
        save_state(state)
        return state

    if state.get("guard_active"):
        logger.info("manual node selection %r; clearing guard state", now)
        state["guard_active"] = False
        state["recover_success"] = 0
        state["fail_count"] = 0

    if state.get("last_good") != now:
        state["last_good"] = now
        logger.info("tracking AI node %s", now)

    if client.node_delay(now):
        if int(state.get("fail_count", 0)):
            logger.info("AI node %s recovered before cutoff", now)
        state["fail_count"] = 0
    else:
        state["fail_count"] = int(state.get("fail_count", 0)) + 1
        logger.warning(
            "AI node %s failed (%d/%d)",
            now,
            state["fail_count"],
            FAIL_THRESHOLD,
        )
        if state["fail_count"] == 1 and not dry_run:
            notify(
                "AI 节点测速失败",
                f"{now} 第 1 次测速失败（1/{FAIL_THRESHOLD}），"
                f"连续 {FAIL_THRESHOLD} 次将切断 AI 流量",
                urgency="normal",
            )
        if state["fail_count"] >= FAIL_THRESHOLD:
            if not dry_run:
                client.select(REJECT)
                closed = client.close_group_connections(now)
                notify(
                    "AI 节点连续失败，已切断 AI 流量",
                    f"{now} 连续 {state['fail_count']} 次不可用，已关闭 {closed} 条连接",
                )
                logger.error(
                    "cut AI traffic: node %s failed; closed %d connections",
                    now,
                    closed,
                )
            state["guard_active"] = True
            state["fail_count"] = 0
            state["recover_success"] = 0

    save_state(state)
    return state


def status() -> int:
    client = connect_controller()
    group = client.group()
    now = group.get("now")
    all_nodes = group.get("all") or []
    state = load_state()
    print(f"controller: {client.kind} {client.target}")
    print(f"group: {GROUP}")
    print(f"now: {now}")
    print(f"nodes: {len(all_nodes)}")
    print(f"guard_active: {state.get('guard_active')}")
    print(f"last_good: {state.get('last_good')}")
    print(f"fail_count: {state.get('fail_count')}")
    print(f"recover_success: {state.get('recover_success')}")
    if now and now != REJECT:
        print(f"healthy: {client.node_delay(now)}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Clash AI fail-closed guard")
    parser.add_argument("--once", action="store_true", help="run one check and exit")
    parser.add_argument(
        "--dry-run", action="store_true", help="log actions without changing Clash"
    )
    parser.add_argument("--status", action="store_true", help="print current state")
    args = parser.parse_args()

    setup_logging()
    if args.status:
        try:
            return status()
        except Exception as exc:
            logger.error("status failed: %s", exc)
            return 1

    if args.once:
        try:
            state = run_once(dry_run=args.dry_run)
            print(json.dumps(state, ensure_ascii=False, indent=2))
            return 0
        except Exception as exc:
            logger.error("single check failed: %s", exc)
            return 1

    def stop(_signum, _frame):
        logger.info("guard stopping")
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    global _last_error_log
    while True:
        try:
            run_once(dry_run=args.dry_run)
        except Exception as exc:
            now = time.time()
            if now - _last_error_log > 60:
                logger.warning("guard check failed: %s", exc)
                _last_error_log = now
        time.sleep(CHECK_INTERVAL)


if __name__ == "__main__":
    raise SystemExit(main())
