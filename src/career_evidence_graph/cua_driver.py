"""Bounded CuaDriver MCP execution. The application worker owns authorization."""

from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import selectors
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from ._vendor import job_apply_store as helper
from .career_portal_data import PortalDataError
from .worker_measurement import current_measurements

# Reviewed release build of the cua-driver the App bundles, signed with the pinned
# private identity. A version string alone cannot admit it.
_OWNED_DRIVER_SHA256 = "f1cfda64a180cdd4363c1b00a01d19bc2195419ad19504f542f2c005aaaba6a4"


def _name(value: str) -> str:
    return " ".join(re.sub(r"[✱*]", "", value).split())


class CuaMcpClient:
    """One stdio transport. Pump Playwright on the owner thread during native calls."""

    def __init__(self, command: list[str], log, *, env=None, timeout: float = 15):
        self.process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=log,
            text=True,
            encoding="utf-8",
            env=env,
        )
        self.timeout, self.sequence, self.failed = timeout, 0, False
        self.reply_sequence = 0
        self.measurements = current_measurements()
        self.session = "tomorrowstar-" + uuid4().hex
        self.replies = queue.Queue()
        self._reader_stopped = threading.Event()

        def read():
            try:
                pending = bytearray()
                with selectors.DefaultSelector() as selector:
                    selector.register(self.process.stdout, selectors.EVENT_READ)
                    while not self._reader_stopped.is_set():
                        if not selector.select(0.1):
                            continue
                        chunk = os.read(self.process.stdout.fileno(), 65536)
                        if not chunk:
                            if pending:
                                self.replies.put(pending.decode("utf-8"))
                            break
                        pending.extend(chunk)
                        while (newline := pending.find(b"\n")) >= 0:
                            frame = bytes(pending[: newline + 1])
                            del pending[: newline + 1]
                            self.replies.put(frame.decode("utf-8"))
            except (OSError, UnicodeError):
                pass
            finally:
                self.replies.put(None)

        self._reader = threading.Thread(target=read)
        self._reader.start()
        try:
            initialized = self._rpc(
                "initialize",
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "tomorrowstar-worker", "version": "1"},
                },
            )
            info = initialized.get("serverInfo")
            version = info.get("version") if isinstance(info, dict) else None
            self.driver_version = version if isinstance(version, str) else None
            self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            listed = self._rpc("tools/list", {})
            self.tools = {t["name"] for t in listed["tools"]}
            if (
                not {
                    "browser_prepare",
                    "get_browser_state",
                    "browser_click",
                    "list_windows",
                    "end_session",
                    "check_permissions",
                }
                <= self.tools
            ):
                raise PortalDataError("cua_unavailable", "Cua 工具能力不完整。", 409)
        except BaseException:
            self.failed = True
            self.close()
            raise

    def _send(self, message: dict):
        self.process.stdin.write(json.dumps(message) + "\n")
        self.process.stdin.flush()

    def _rpc(self, method: str, params: dict, pump=None) -> dict:
        if self.failed:
            raise PortalDataError("cua_result_unknown", "Cua 结果未知；不会重复操作。", 409)
        self.sequence += 1
        try:
            self._send({"jsonrpc": "2.0", "id": self.sequence, "method": method, "params": params})
            until = time.monotonic() + self.timeout
            while time.monotonic() < until:
                try:
                    line = self.replies.get(timeout=0.025)
                except queue.Empty:
                    if pump is not None:
                        pump()
                    continue
                if line is None:
                    raise ValueError("MCP disconnected")
                reply = json.loads(line)
                if reply.get("id") == self.sequence:
                    self.reply_sequence = self.sequence
                    if "error" in reply or not isinstance(reply.get("result"), dict):
                        raise ValueError("MCP error")
                    return reply["result"]
            raise TimeoutError("MCP response deadline")
        except (Exception, KeyboardInterrupt) as error:
            self.failed = True
            if isinstance(error, KeyboardInterrupt):
                raise
            raise PortalDataError(
                "cua_result_unknown", "Cua 结果未知；不会重复操作。", 409
            ) from error

    def call(self, name: str, arguments: dict, *, pump=None, owner=False) -> dict:
        measurements = current_measurements() or self.measurements
        if measurements is None:
            return self._call(name, arguments, pump=pump, owner=owner)
        before = self.sequence
        with measurements.stage("cua", tool=name) as measured:
            try:
                return self._call(name, arguments, pump=pump, owner=owner)
            finally:
                measured["dispatch"] = (
                    "acknowledged"
                    if self.reply_sequence > before
                    else "unknown"
                    if self.sequence > before
                    else "not_sent"
                )

    def _call(self, name: str, arguments: dict, *, pump=None, owner=False) -> dict:
        args = dict(arguments)
        if name != "list_windows" and not owner:
            args["session"] = self.session
        result = self._rpc("tools/call", {"name": name, "arguments": args}, pump)
        data = result.get("structuredContent", {})
        if not isinstance(data, dict):
            self.failed = True
            raise PortalDataError("cua_result_unknown", "Cua 回执不能核验；不会重复操作。", 409)
        if (
            result.get("isError")
            or data.get("refusal")
            or data.get("status") in {"refused", "error"}
        ):
            raise PortalDataError(
                "cua_refused", data.get("refusal", {}).get("message", "Cua 拒绝该操作。"), 409
            ) from ValueError(f"{name}: {data.get('refusal') or data.get('status')}"[:200])
        return data

    def close(self):
        try:
            if self.process.poll() is None:
                if not self.failed:
                    with suppress(PortalDataError, OSError):
                        self.call("end_session", {})
                with suppress(OSError):
                    self.process.stdin.close()
                try:
                    self.process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self.process.terminate()
                    try:
                        self.process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        self.process.kill()
                        self.process.wait(timeout=3)
        finally:
            self._reader_stopped.set()
            self._reader.join()
            self.process.stdout.close()
            with suppress(OSError):
                self.process.stdin.close()


def mac_chrome_state(
    pid: int, *, launch_date=None, action="read", windows=False, timeout=3
) -> dict:
    """Control one launch generation through AppKit. Never target a bundle-wide instance."""
    script = """ObjC.import('AppKit');
function run(args) {
 const pid=Number(args[0]), expected=Number(args[1]), action=args[2];
 const app=$.NSRunningApplication.runningApplicationWithProcessIdentifier(pid);
 if (Number(app.processIdentifier)!==pid || ObjC.unwrap(app.bundleIdentifier)!=='com.google.Chrome')
   throw Error('Owned Chrome unavailable');
 const date=Number(app.launchDate.timeIntervalSince1970);
 if (!date || (expected && expected!==date)) throw Error('Chrome launch identity changed');
 if(action==='hide' && !app.hidden) app.hide;
 if(action==='show' && app.hidden) app.unhide;
 const until=Date.now()+1500;
 while(action!=='read' && Boolean(app.hidden)!==(action==='hide') && Date.now()<until)
   $.NSRunLoop.currentRunLoop.runUntilDate($.NSDate.dateWithTimeIntervalSinceNow(0.025));
 if(action!=='read' && Boolean(app.hidden)!==(action==='hide')) throw Error('Visibility unknown');
 const result={pid,launch_date:date,hidden:Boolean(app.hidden),active:Boolean(app.active)};
 if(args[3]==='windows') {
   ObjC.import('CoreGraphics');
   const rows=ObjC.deepUnwrap(ObjC.castRefToObject($.CGWindowListCopyWindowInfo(0,0)));
   result.windows=rows.filter(w=>Number(w.kCGWindowOwnerPID)===pid && Number(w.kCGWindowLayer)===0)
     .map(w=>({pid,window_id:Number(w.kCGWindowNumber),title:w.kCGWindowName||'',
               is_on_screen:Boolean(w.kCGWindowIsOnscreen)}));
 }
 return JSON.stringify(result);
}"""
    try:
        return json.loads(
            subprocess.check_output(
                [
                    "/usr/bin/osascript",
                    "-l",
                    "JavaScript",
                    "-e",
                    script,
                    str(pid),
                    str(launch_date or 0),
                    action,
                    "windows" if windows else "",
                ],
                text=True,
                stderr=subprocess.PIPE,
                timeout=timeout,
            )
        )
    except (subprocess.SubprocessError, ValueError) as error:
        raise PortalDataError(
            "cua_visibility_unknown", "受管浏览器身份或显示状态不能核验。", 409
        ) from error


@contextmanager
def managed_cua_client(driver, socket, manifest, log, env, *, embedded=False):
    """One private bounded daemon. An exact generated scope contains no global profile grant."""
    path = Path(socket).with_suffix(".json")
    manifest.setdefault("expires_after", "24h")
    manifest.setdefault("idle_timeout", "24h")
    helper.atomic_write_json(path, manifest)
    client, launched, backend = None, False, None
    try:
        serve_args = [
            "serve",
            "--socket",
            socket,
            "--permission-mode",
            "bounded",
            "--capability-manifest",
            str(path),
            "--approve-capability-manifest",
            "--no-overlay",
            "--no-permissions-gate",
        ]
        if embedded:
            backend = subprocess.Popen(
                [
                    str(driver),
                    *serve_args,
                    "--embedded",
                    "--pid-file",
                    str(Path(socket).with_suffix(".pid")),
                ],
                env=env,
                stdout=log,
                stderr=log,
            )
        else:
            subprocess.run(
                [
                    "open",
                    "-n",
                    "-g",
                    "-j",
                    "-a",
                    "/Applications/CuaDriver.app",
                    "--args",
                    *serve_args,
                ],
                env=env,
                stdout=log,
                stderr=log,
                check=True,
                timeout=10,
            )
        launched = True
        until = time.monotonic() + 10
        while not Path(socket).exists() and time.monotonic() < until:
            if backend is not None and backend.poll() is not None:
                break
            time.sleep(0.05)
        if not Path(socket).exists():
            raise PortalDataError("cua_unavailable", "Cua 独立服务未启动。", 409)
        client = CuaMcpClient(
            [str(driver), "mcp", *(["--embedded"] if embedded else []), "--socket", socket],
            log,
            env=env,
        )
        permissions = client.call("check_permissions", {})
        if not permissions.get("accessibility") or not permissions.get("screen_recording"):
            raise PortalDataError(
                "cua_permissions_required", "CuaDriver 缺少辅助功能或录屏权限。", 409
            )
        if backend is not None and permissions.get("source", {}).get("pid") != backend.pid:
            raise PortalDataError("cua_binding_ambiguous", "Cua 服务身份不能核验。", 409)
        yield client, permissions
    finally:
        try:
            if client is not None:
                client.close()
        finally:
            try:
                if launched:
                    stopped = subprocess.run(
                        [str(driver), "stop", "--socket", socket],
                        env=env,
                        stdout=log,
                        stderr=log,
                        timeout=10,
                    )
                    if stopped.returncode and Path(socket).exists():
                        raise PortalDataError(
                            "cua_cleanup_unknown", "本次 Cua 服务未确认停止。", 409
                        )
            finally:
                if backend is not None:
                    try:
                        backend.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        backend.terminate()
                        try:
                            backend.wait(timeout=3)
                        except subprocess.TimeoutExpired:
                            backend.kill()
                            backend.wait(timeout=3)


@contextmanager
def managed_hidden_chrome(playwright, temporary, driver, log, env):
    """LaunchServices hides a fresh windowless Chrome before any target can be created."""
    profile = Path(temporary) / "chrome-profile"
    pid, identity = None, None
    started = time.monotonic_ns()

    def trace(stage, **facts):
        now = time.monotonic_ns()
        log.write(
            json.dumps(
                {
                    "event": "cua_startup",
                    "stage": stage,
                    "utc_ns": time.time_ns(),
                    "monotonic_ns": now,
                    "elapsed_ns": now - started,
                    "pid": pid,
                    **facts,
                }
            )
            + "\n"
        )
        log.flush()

    port_seen = False
    try:
        trace("launch_requested")
        subprocess.run(
            [
                "open",
                "-n",
                "-g",
                "-j",
                "-a",
                "/Applications/Google Chrome.app",
                "--args",
                f"--user-data-dir={profile}",
                "--remote-debugging-port=0",
                "--no-startup-window",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-background-networking",
                "--disable-component-update",
                "--disable-extensions",
            ],
            env=env,
            stdout=log,
            stderr=log,
            check=True,
            timeout=10,
        )
        trace("launch_returned")
        until = time.monotonic() + 10
        while time.monotonic() < until:
            if pid is None and (profile / "SingletonLock").is_symlink():
                pid = int((profile / "SingletonLock").readlink().name.rsplit("-", 1)[1])
                trace("singleton_lock")
            if pid is not None and identity is None:
                # LaunchServices may register the process after Chrome writes its lock.
                trace("hide_requested")
                try:
                    identity = mac_chrome_state(pid, action="hide")
                except PortalDataError as error:
                    trace("hide_unconfirmed", code=error.code)
                else:
                    trace("hide_confirmed", application=identity)
            if not port_seen and (profile / "DevToolsActivePort").exists():
                port_seen = True
                trace("devtools_port_ready")
            if identity is not None and port_seen:
                break
            time.sleep(0.05)
        if identity is None or not (profile / "DevToolsActivePort").exists():
            raise PortalDataError("cua_unavailable", "受管浏览器未确认启动。", 409)
        port = int((profile / "DevToolsActivePort").read_text().splitlines()[0])
        listeners = subprocess.check_output(
            ["lsof", "-nP", "-a", "-p", str(pid), "-iTCP", "-sTCP:LISTEN", "-Fn"],
            text=True,
            timeout=5,
        )
        if set(re.findall(r"^n127\.0\.0\.1:([0-9]+)$", listeners, re.MULTILINE)) != {str(port)}:
            raise PortalDataError("cua_binding_ambiguous", "受管端点与新 profile 不符。", 409)
        trace("endpoint_confirmed", port=port)
        read_manifest = {
            "version": 3,
            "allow": {"tools": ["check_permissions", "list_windows", "end_session"]},
            "resources": {"desktop": {"applications": [pid]}},
        }
        trace("discovery_requested")
        with managed_cua_client(
            driver, str(Path(temporary) / "discovery.sock"), read_manifest, log, env
        ) as (client, permissions):
            daemon_pid = permissions["source"]["pid"]
            trace("discovery_ready", discovery_daemon_pid=daemon_pid)
            trace("windowless_read_requested")
            before = client.call("list_windows", {"pid": pid})["windows"]
            trace("windowless_read_complete", windowless_before=before, application=identity)
            if any(w["is_on_screen"] for w in before):
                trace("windowless_rejected", discovery_daemon_pid=daemon_pid)
                # These reads preserve the rejection. Never hide again or retry startup.
                # A failed diagnostic read must not replace the original guard error.
                for stage, key, read in (
                    (
                        "failure_appkit",
                        "application",
                        lambda: mac_chrome_state(pid, launch_date=identity["launch_date"]),
                    ),
                    (
                        "failure_windows",
                        "windows",
                        lambda: client.call("list_windows", {"pid": pid})["windows"],
                    ),
                ):
                    trace(stage + "_requested")
                    try:
                        value = read()
                    except Exception as error:
                        trace(
                            stage + "_failed",
                            error_type=type(error).__name__,
                            code=getattr(error, "code", None),
                        )
                    else:
                        trace(stage + "_complete", **{key: value})
                raise PortalDataError("cua_visibility_unknown", "无窗口启动出现了意外窗口。", 409)
            trace("windowless_accepted")
            browser = playwright.chromium.connect_over_cdp(
                f"http://127.0.0.1:{port}", timeout=10000
            )
            startup_targets = sum(len(c.pages) for c in browser.contexts)
            if startup_targets:
                raise PortalDataError("cua_visibility_unknown", "无窗口启动出现了意外页面。", 409)
            context = browser.new_context(service_workers="block", accept_downloads=False)
            anchor = CuaDriver(None, pid).new_page(context)
            anchor_title = "TS-" + uuid4().hex[:12]
            anchor.set_content("<title>" + anchor_title + "</title>")
            until = time.monotonic() + 2
            while True:
                raw_windows = client.call("list_windows", {"pid": pid})["windows"]
                log.write(
                    json.dumps(
                        {
                            "hidden_window_discovery": raw_windows,
                            "application": mac_chrome_state(pid),
                        }
                    )
                    + "\n"
                )
                log.flush()
                windows = [w for w in raw_windows if w["title"] == anchor_title]
                if windows or time.monotonic() >= until:
                    break
                anchor.wait_for_timeout(50)
            if len(windows) != 1 or windows[0]["is_on_screen"]:
                raise PortalDataError("cua_binding_ambiguous", "隐藏工作窗口不能唯一绑定。", 409)
            identity.update(
                window_id=windows[0]["window_id"],
                startup_windows=before,
                startup_target_count=startup_targets,
                profile=str(profile),
                discovery_daemon_pid=permissions["source"]["pid"],
            )
        mac_chrome_state(pid, launch_date=identity["launch_date"], action="hide")
        yield context, identity
    except BaseException as error:
        trace("startup_failed", error_type=type(error).__name__, code=getattr(error, "code", None))
        raise
    finally:
        if pid is not None and identity is not None:
            trace("cleanup_requested", launch_date=identity["launch_date"])
            stop_owned_chrome(pid, identity["launch_date"])
            trace("cleanup_complete", launch_date=identity["launch_date"])


def stop_owned_chrome(pid, launch_date):
    """End one verified Chrome launch generation: SIGTERM, then SIGKILL after 3 s."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return
    for number in (15, 9):
        mac_chrome_state(pid, launch_date=launch_date)
        os.kill(pid, number)
        until = time.monotonic() + 3
        while time.monotonic() < until:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.05)
    raise PortalDataError("cua_cleanup_unknown", "受管浏览器未确认停止。", 409)


# Logins the user made in the worker's browser (decided 2026-10-31). Each run still
# opens a fresh context; it starts from these cookies. Only cookies are kept:
# reading site storage makes Playwright open and navigate pages to every origin.
LOGIN_STATE = "browser-login-state.json"


def load_login_state(root) -> dict | None:
    try:
        value = json.loads((Path(root) / LOGIN_STATE).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(value, dict) or not isinstance(value.get("cookies"), list):
        return None
    return {"cookies": value["cookies"], "origins": []}


def save_login_state(root, context) -> None:
    helper.atomic_write_json(
        Path(root) / LOGIN_STATE, {"cookies": context.cookies(), "origins": []}
    )


def sync_login_state(root, context, seen):
    """Adopt a login the sign-in window saved since ``seen``, then save this context."""
    path = Path(root) / LOGIN_STATE
    with suppress(OSError):
        if seen is not None and path.stat().st_mtime_ns != seen:
            saved = load_login_state(root)
            if saved:
                context.add_cookies(saved["cookies"])
    save_login_state(root, context)
    return path.stat().st_mtime_ns


@contextmanager
def managed_owned_cua_browser(playwright, root, driver, env, record, origins):
    """Keep the implicit owner and its immutable ceiling alive across named scopes."""
    profiles = root / "cua-profiles"
    if profiles.is_symlink():
        raise PortalDataError("cua_binding_ambiguous", "Cua profile 目录不能核验。", 409)
    profiles.mkdir(mode=0o700, exist_ok=True)
    if any(profiles.iterdir()):
        raise PortalDataError("cua_binding_ambiguous", "已有 Cua profile 必须先人工核验。", 409)
    env = {
        **env,
        "CUA_DRIVER_BROWSER_PROFILE_ROOT": str(profiles),
        "CUA_DRIVER_RS_HOME": str(root / "cua-home"),
    }
    allowed = sorted(
        {
            "about:blank",
            *(
                f"{u.scheme}://{u.netloc}"
                for value in origins
                if (u := urlsplit(value)).scheme in {"http", "https"} and u.netloc
            ),
        }
    )
    scope = {
        "version": 3,
        "allow": {
            "tools": [
                "check_permissions",
                "browser_prepare",
                "get_browser_state",
                "browser_click",
                "browser_type",
                "end_session",
            ]
        },
        "resources": {
            "browser": {
                "profiles": [{"kind": "isolated_new"}],
                "origins": allowed,
            }
        },
    }
    cleaned = False
    with tempfile.TemporaryDirectory(prefix="ts-cua-owned-", dir="/private/tmp") as temporary:
        socket = str(Path(temporary) / "driver.sock")
        record.update(
            socket=socket,
            profile_owner="driver",
            capability_manifest=scope,
            window_policy="hidden_until_review",
            session_refreshes=0,
        )
        descriptor = os.open(
            root / "cua.log", os.O_CREAT | os.O_APPEND | os.O_WRONLY | os.O_NOFOLLOW, 0o600
        )
        client = None
        try:
            with (
                os.fdopen(descriptor, "w") as log,
                managed_cua_client(
                    driver,
                    socket,
                    scope,
                    log,
                    env,
                    embedded=True,
                ) as (
                    client,
                    permissions,
                ),
            ):
                prepared = client.call(
                    "browser_prepare",
                    {"allow_launch": True, "profile": {"mode": "isolated_new", "windowless": True}},
                    owner=True,
                )
                pid = prepared.get("prepared_pid")
                if (
                    prepared.get("action") != "launched_isolated_browser"
                    or not isinstance(pid, int)
                    or any(
                        v
                        for k, v in prepared.get("side_effects", {}).items()
                        if k not in {"launched_browser", "created_profile"}
                    )
                ):
                    raise PortalDataError(
                        "cua_binding_ambiguous", "Cua 后台启动回执不能核验。", 409
                    )
                identity = mac_chrome_state(pid, windows=True)
                startup_windows = identity.pop("windows")
                record.update(identity, startup_windows=startup_windows)
                if (
                    not identity["hidden"]
                    or identity["active"]
                    or any(w["is_on_screen"] for w in startup_windows)
                ):
                    raise PortalDataError("cua_visibility_unknown", "Cua 后台状态不能核验。", 409)
                owned = [
                    p
                    for p in profiles.glob("isolated-*")
                    if p.is_dir()
                    and not p.is_symlink()
                    and (p / "SingletonLock").is_symlink()
                    and (p / "SingletonLock").readlink().name.rsplit("-", 1)[-1] == str(pid)
                ]
                if len(owned) != 1:
                    raise PortalDataError(
                        "cua_binding_ambiguous", "Cua profile 与 PID 不能唯一绑定。", 409
                    )
                profile = owned[0]
                port = int((profile / "DevToolsActivePort").read_text().splitlines()[0])
                listeners = subprocess.check_output(
                    ["lsof", "-nP", "-a", "-p", str(pid), "-iTCP", "-sTCP:LISTEN", "-Fn"],
                    text=True,
                    timeout=5,
                )
                if set(re.findall(r"^n127\.0\.0\.1:([0-9]+)$", listeners, re.MULTILINE)) != {
                    str(port)
                }:
                    raise PortalDataError(
                        "cua_binding_ambiguous", "Cua loopback 监听者不能核验。", 409
                    )
                browser = playwright.chromium.connect_over_cdp(
                    f"http://127.0.0.1:{port}", timeout=10000
                )
                if any(c.pages for c in browser.contexts):
                    raise PortalDataError(
                        "cua_visibility_unknown", "无窗口启动出现了意外页面。", 409
                    )
                context = browser.new_context(
                    service_workers="block",
                    accept_downloads=False,
                    **({"storage_state": saved} if (saved := load_login_state(root)) else {}),
                )
                anchor = CuaDriver(
                    None, pid, launch_date=identity["launch_date"], driver_owned=True
                ).new_page(context)
                title = "TS-" + uuid4().hex[:12]
                anchor.set_content("<title>" + title + "</title>")
                record.update(identity, profile=str(profile))
                until = time.monotonic() + 2
                while True:
                    remaining = until - time.monotonic()
                    if remaining <= 0:
                        raise PortalDataError(
                            "cua_binding_ambiguous", "Cua 隐藏窗口不能唯一绑定。", 409
                        )
                    windows = mac_chrome_state(
                        pid, launch_date=identity["launch_date"], windows=True, timeout=remaining
                    )["windows"]
                    log.write(
                        json.dumps(
                            {
                                "event": "cua_startup",
                                "stage": "owned_window_discovery",
                                "pid": pid,
                                "windows": windows,
                            }
                        )
                        + "\n"
                    )
                    log.flush()
                    matches = [w for w in windows if w["title"] == title]
                    if any(w["is_on_screen"] for w in windows) or len(matches) > 1:
                        raise PortalDataError(
                            "cua_visibility_unknown", "Cua 隐藏窗口状态不能核验。", 409
                        )
                    if time.monotonic() >= until:
                        raise PortalDataError(
                            "cua_binding_ambiguous", "Cua 隐藏窗口不能唯一绑定。", 409
                        )
                    if len(matches) == 1:
                        break
                    anchor.wait_for_timeout(min(50, max(0, (until - time.monotonic()) * 1000)))
                window_id = matches[0]["window_id"]
                idle = prepared.get("lifecycle", {}).get("idle_expires_in_seconds", 0)
                if type(idle) not in (int, float) or not 0 < idle <= 300:
                    raise PortalDataError("cua_unavailable", "Cua owner 期限不能核验。", 409)
                record.update(
                    identity,
                    window_id=window_id,
                    profile=str(profile),
                    startup_target_count=0,
                    startup_windows=startup_windows,
                    daemon_pid=permissions["source"]["pid"],
                    owner_idle_seconds=idle,
                )
                last_owner = time.monotonic()
                started = last_owner

                def maintain_owner(*, pump=None):
                    nonlocal last_owner
                    if client.failed:
                        return
                    now = time.monotonic()
                    if 0 <= now - last_owner < min(60, idle / 3):
                        return
                    if now < last_owner:
                        raise PortalDataError(
                            "cua_scope_expired", "Cua 时钟发生回退；请核验运行。", 409
                        )
                    client.call(
                        "get_browser_state",
                        {"pid": pid, "window_id": window_id},
                        owner=True,
                        pump=pump or (lambda: anchor.wait_for_timeout(0)),
                    )
                    last_owner = time.monotonic()

                def ensure_scope(url, *, force=False):
                    nonlocal started
                    if client.failed:
                        raise PortalDataError(
                            "cua_result_unknown", "Cua 结果未知；不会重建重试。", 409
                        )
                    parts = urlsplit(url or "about:blank")
                    origin = (
                        "about:blank"
                        if not url or url == "about:blank"
                        else f"{parts.scheme}://{parts.netloc}"
                    )
                    if origin not in allowed:
                        raise PortalDataError(
                            "cua_scope_unapproved", "页面来源未在本次 Cua 上限中批准。", 409
                        )
                    maintain_owner()
                    age = time.monotonic() - started
                    if age < 0:
                        raise PortalDataError(
                            "cua_scope_expired", "Cua 时钟发生回退；请核验运行。", 409
                        )
                    if force or age >= min(23 * 3600, idle * 2 / 3):
                        client.call("end_session", {}, pump=lambda: anchor.wait_for_timeout(0))
                        client.session = "tomorrowstar-" + uuid4().hex
                        record["session_refreshes"] += 1
                        record["session"] = client.session
                        started = time.monotonic()
                        helper.atomic_write_json(root / "cua-runtime.json", record)

                record.update(session=client.session, admission="reviewed_driver_owned")
                helper.atomic_write_json(root / "cua-runtime.json", record)
                cua = CuaDriver(
                    client,
                    pid,
                    click_route=record["click_route"],
                    window_id=window_id,
                    launch_date=identity["launch_date"],
                    driver_owned=True,
                    ensure_scope=ensure_scope,
                    keep_owner=maintain_owner,
                )
                yield context, cua
            cleaned = not profile.exists() and not Path(socket).exists()
            if not cleaned:
                raise PortalDataError("cua_cleanup_unknown", "Cua 自有资源未确认清理。", 409)
        finally:
            # A dead or failed driver cannot close the Chrome it launched.
            if isinstance(record.get("pid"), int) and record.get("launch_date"):
                with suppress(PortalDataError, OSError):
                    stop_owned_chrome(record["pid"], record["launch_date"])
            record.update(closed=cleaned, transport_failed=bool(client and client.failed))
            helper.atomic_write_json(root / "cua-runtime.json", record)


@contextmanager
def managed_cua_browser(
    playwright,
    root: Path,
    *,
    click_route: str = "trusted",
    origins=(),
    synthetic_keychain: bool = False,
):
    """Own a hidden worker profile and a bounded exact-window Cua attachment."""
    candidate = os.environ.get("TS_CUA_DRIVER_BINARY")
    resources = Path(__file__).resolve().parents[3]
    if (
        not candidate
        and resources.name == "Resources"
        and resources.parent.name == "Contents"
        and resources.parent.parent.suffix == ".app"
    ):
        candidate = str(resources / "cua-driver/cua-driver")
    driver = Path(candidate or "/Applications/CuaDriver.app/Contents/MacOS/cua-driver")
    if sys.platform != "darwin" or not driver.is_file():
        raise PortalDataError("cua_unavailable", "本机 CuaDriver.app 未安装。", 409)
    if click_route not in {"trusted", "dom_event"}:
        raise ValueError("Choose an explicit supported Cua click route.")
    binary_sha256 = hashlib.sha256(driver.read_bytes()).hexdigest()
    if candidate and (driver.is_symlink() or binary_sha256 != _OWNED_DRIVER_SHA256):
        helper.atomic_write_json(
            root / "cua-runtime.json",
            {
                "binary_sha256": binary_sha256,
                "admission": "candidate_unverified",
                "closed": True,
            },
        )
        raise PortalDataError("cua_candidate_unverified", "Cua 候选不是已复验的修复构建。", 409)
    env = {
        k: v
        for k, v in os.environ.items()
        if not any(word in k.upper() for word in ("TOKEN", "SECRET", "PASSWORD", "KEY"))
    }
    # The diagnostic opt-in must never be inherited by an ordinary worker.
    env.pop("CUA_E2E_USE_MOCK_KEYCHAIN", None)
    if synthetic_keychain is True:
        env["CUA_E2E_USE_MOCK_KEYCHAIN"] = "1"
    env["CUA_DRIVER_RS_TELEMETRY_ENABLED"] = "0"
    manifest = json.loads(subprocess.check_output([str(driver), "manifest"], env=env, timeout=10))
    record = {
        "version": manifest["binary_version"],
        "binary_sha256": binary_sha256,
        "permission_mode": "bounded",
        "existing_profile_grant": False,
        "click_route": click_route,
        "service_workers": "block",
        "closed": False,
        "profile_owner": "worker",
    }
    if candidate:
        with managed_owned_cua_browser(playwright, root, driver, env, record, origins) as owned:
            yield owned
        return
    # Audited 0.35.2 / 0.35.4 check foreground risk before endpoint discovery. A worker-owned
    # Chrome is still an existing profile to Cua; an open CDP port is no grant.
    # Keep the driver's refusal and stop before creating any browser resources.
    if record["version"] in {"0.35.2", "0.35.4"}:
        record.update(admission="background_unavailable", closed=True)
        helper.atomic_write_json(root / "cua-runtime.json", record)
        raise PortalDataError(
            "cua_background_unavailable",
            f"CuaDriver {record['version']} 不支持当前后台附着条件；已在浏览器启动前停止。",
            409,
        )
    with tempfile.TemporaryDirectory(prefix="ts-cua-", dir="/private/tmp") as temporary:
        socket = str(Path(temporary) / "driver.sock")
        record["socket"] = socket
        log_fd = os.open(
            root / "cua.log", os.O_CREAT | os.O_APPEND | os.O_WRONLY | os.O_NOFOLLOW, 0o600
        )
        cleaned = False
        try:
            with (
                os.fdopen(log_fd, "w") as log,
                managed_hidden_chrome(playwright, temporary, driver, log, env) as (
                    context,
                    identity,
                ),
                ExitStack() as sessions,
            ):
                pid, window_id = identity["pid"], identity["window_id"]
                allowed_origins = sorted(
                    {
                        "about:blank",
                        *(
                            f"{u.scheme}://{u.netloc}"
                            for value in origins
                            if (u := urlsplit(value)).scheme in {"http", "https"} and u.netloc
                        ),
                    }
                )
                scope = {
                    "version": 3,
                    "allow": {
                        "tools": [
                            "check_permissions",
                            "list_windows",
                            "browser_prepare",
                            "get_browser_state",
                            "browser_click",
                            "end_session",
                        ]
                    },
                    "resources": {
                        "browser": {
                            "existing_profiles": [{"pid": pid, "window_id": window_id}],
                            "origins": allowed_origins,
                        }
                    },
                }
                record.update(
                    identity,
                    capability_manifest=scope,
                    window_policy="hidden_until_review",
                    session_refreshes=0,
                )
                started = None

                def ensure_scope(url):
                    nonlocal started
                    if getattr(cua.client, "failed", False):
                        raise PortalDataError(
                            "cua_result_unknown", "Cua 结果未知；不会重建重试。", 409
                        )
                    origin = "about:blank"
                    if url and url != origin:
                        parts = urlsplit(url)
                        if parts.scheme not in {"http", "https"} or not parts.netloc:
                            raise PortalDataError("cua_refused", "Cua 不支持该页面来源。", 409)
                        origin = f"{parts.scheme}://{parts.netloc}"
                    if (
                        started is not None
                        and origin in allowed_origins
                        and time.monotonic() - started < 23 * 3600
                    ):
                        return
                    if origin not in allowed_origins:
                        allowed_origins.append(origin)
                        allowed_origins.sort()
                    sessions.close()
                    client, permissions = sessions.enter_context(
                        managed_cua_client(driver, socket, scope, log, env)
                    )
                    prepared = client.call(
                        "browser_prepare",
                        {
                            "pid": pid,
                            "window_id": window_id,
                            "strategy": {"kind": "existing_profile"},
                        },
                    )
                    if (
                        prepared.get("prepared_pid") != pid
                        or prepared.get("action") != "attached_existing_profile"
                        or any(prepared.get("side_effects", {}).values())
                    ):
                        raise PortalDataError(
                            "cua_binding_ambiguous", "Cua 未无副作用地绑定受管浏览器。", 409
                        )
                    cua.client = client
                    record.update(session=client.session, daemon_pid=permissions["source"]["pid"])
                    record["session_refreshes"] += int(started is not None)
                    started = time.monotonic()
                    helper.atomic_write_json(root / "cua-runtime.json", record)

                cua = CuaDriver(
                    None,
                    pid,
                    click_route=click_route,
                    window_id=window_id,
                    launch_date=identity["launch_date"],
                    ensure_scope=ensure_scope,
                )
                ensure_scope(None)
                yield context, cua
            cleaned = True
        finally:
            record["closed"] = cleaned and not Path(socket).exists()
            helper.atomic_write_json(root / "cua-runtime.json", record)


# Consecutive failed owner reads before a live driver's owner counts as lost.
OWNER_READ_RETRIES = 3


class CuaDriver:
    """Select one confirmed option. No arbitrary clicks, scripts or submit surface."""

    def __init__(
        self,
        client,
        pid: int,
        *,
        click_route: str = "trusted",
        window_id=None,
        launch_date=None,
        ensure_scope=None,
        driver_owned=False,
        keep_owner=None,
    ):
        if click_route not in {"trusted", "dom_event"}:
            raise ValueError("Choose an explicit supported Cua click route.")
        self.client, self.pid, self.click_route = client, pid, click_route
        self.window_id, self.launch_date = window_id, launch_date
        self.ensure_scope = ensure_scope
        self.driver_owned, self.keep_owner = driver_owned, keep_owner
        self._maintaining = False
        # Why the owner is gone for good (driver exited or client failed), or None.
        self.owner_lost = None
        self._owner_failures = 0

    def _owner_terminal(self):
        """The terminal cause, or None: an exited driver or failed client never recovers."""
        process = getattr(self.client, "process", None)
        if getattr(self.client, "failed", False):
            return "cua_client_failed"
        if process is not None and process.poll() is not None:
            return "cua_driver_exited"
        return None

    def _lose_owner(self, cause):
        # Logged once; maintenance stops and the page's reopen path takes over.
        self.owner_lost = cause
        print(f"cua_owner_lost: {cause}", flush=True)

    def maintain(self, *, pump):
        """Keep the owner alive; a terminal loss stops here, a transient one retries.

        A failed read is retried on later ticks up to ``OWNER_READ_RETRIES`` times in a
        row before it too counts as terminal (2026-11-02: 574 identical owner errors,
        two log lines per tick, after the driver had already exited).
        """
        if self._maintaining or self.owner_lost is not None:
            return
        self._maintaining = True
        try:
            cause = self._owner_terminal()
            if cause is not None:
                self._lose_owner(cause)
                return
            if self.keep_owner is not None:
                try:
                    self.keep_owner(pump=pump)
                except PortalDataError as error:
                    self._owner_failures += 1
                    cause = self._owner_terminal()
                    if cause is None and self._owner_failures >= OWNER_READ_RETRIES:
                        cause = error.code
                    if cause is not None:
                        self._lose_owner(cause)
                        return
                    # Retried on the next tick. Raising here let the caller turn one
                    # transient refusal into a shared fault that demoted a job waiting
                    # for the user's Submit (2026-11-03, 22:56).
                    print(
                        f"cua_owner_retry: {error.code} {self._owner_failures}/"
                        f"{OWNER_READ_RETRIES} {str(error)[:200]} cause={error.__cause__!r}"[:600],
                        flush=True,
                    )
                    return
                self._owner_failures = 0
        finally:
            self._maintaining = False

    def _owner_state(self, *, pump) -> dict:
        """Read the existing owner; the worker binds its retained CDP Page separately."""
        process = getattr(self.client, "process", None)
        if (
            type(self.pid) is not int
            or self.pid <= 0
            or type(self.window_id) is not int
            or self.window_id <= 0
            or getattr(self.client, "failed", True) is not False
            or process is None
            or process.poll() is not None
        ):
            raise PortalDataError("cua_owner_unknown", "Cua 原所属窗口不能核验。", 409)
        bound = self.client.call(
            "get_browser_state",
            {"pid": self.pid, "window_id": self.window_id},
            pump=pump,
            owner=True,
        )
        if (
            self.client.failed
            or process.poll() is not None
            or not isinstance(bound, dict)
            or bound.get("status") != "ok"
            or bound.get("refusal")
            or bound.get("binding_quality") != "exact"
            or bound.get("endpoint_access_class")
            != ("driver_owned" if self.driver_owned else "existing_profile_approved")
            or not isinstance(bound.get("target_id"), str)
            or not bound["target_id"].strip()
        ):
            raise PortalDataError("cua_owner_unknown", "Cua 原所属窗口不能核验。", 409)
        return bound

    def observe_owner(self, *, pump) -> dict:
        """Read the existing owner without selecting a browser tab."""
        for attempt in range(OWNER_READ_RETRIES):
            try:
                self._owner_state(pump=pump)
                break
            except PortalDataError as error:
                # A typed refusal leaves the session intact. The driver's host check
                # can race the App's own process lookup ("application process changed
                # during identity lookup", 2026-11-07, Harmattan): one refused read at
                # takeover start revoked it. Read again, as owner upkeep does.
                if error.code != "cua_refused" or attempt == OWNER_READ_RETRIES - 1:
                    raise
                print(f"cua_owner_read_retry: {attempt + 1} cause={error.__cause__!r}"[:400])
                time.sleep(0.5)
        return {
            "status": "accepted",
            "pid": self.pid,
            "window_id": self.window_id,
            "observed_at": time.time(),
            "driver_version": getattr(self.client, "driver_version", None),
        }

    def review(self, page, *, pump):
        self._bind(page.url, pump)
        self.window_state(page, state="normal")
        if self.launch_date is not None:
            mac_chrome_state(self.pid, launch_date=self.launch_date, action="show")

    def _check_background(self):
        state = mac_chrome_state(self.pid, launch_date=self.launch_date, windows=True)
        if (
            not state["hidden"]
            or state["active"]
            or any(w["is_on_screen"] for w in state["windows"])
        ):
            raise PortalDataError("cua_visibility_unknown", "Cua 后台状态不能核验。", 409)

    def new_page(self, context, *, keep_visible=False):
        """Open a background tab. Preserve an existing human review window."""
        if not keep_visible and self.launch_date is not None:
            if self.driver_owned:
                self._check_background()
            else:
                mac_chrome_state(self.pid, launch_date=self.launch_date, action="hide")
        session = context.browser.new_browser_cdp_session()
        try:
            identifiers = session.send("Target.getBrowserContexts")["browserContextIds"]
            if len(identifiers) != 1:
                raise PortalDataError("cua_binding_ambiguous", "工作 context 不能唯一绑定。", 409)
            new_window = not context.pages
            with context.expect_page(timeout=5000) as created:
                # Creation-time minimization can animate despite AppKit hidden=true.
                session.send(
                    "Target.createTarget",
                    {
                        "url": "about:blank",
                        "browserContextId": identifiers[0],
                        "background": True,
                        "focus": False,
                        "newWindow": new_window,
                    },
                )
            page = created.value
            if not keep_visible:
                if self.driver_owned:
                    # A new Chrome tab restores a minimized window and animates
                    # even while the app is hidden. Keep this owned window hidden
                    # without a minimize/restore cycle; retain the visibility guard.
                    self._check_background()
                else:
                    self.window_state(page, state="minimized")
            return page
        finally:
            session.detach()

    @staticmethod
    def window_state(page, *, state=None) -> dict:
        session = page.context.new_cdp_session(page)
        try:
            window = session.send("Browser.getWindowForTarget")
            if state is not None:
                session.send(
                    "Browser.setWindowBounds",
                    {
                        "windowId": window["windowId"],
                        "bounds": {"windowState": state},
                    },
                )
            expected = state
            until = time.monotonic() + 1.5
            while True:
                bounds = session.send("Browser.getWindowBounds", {"windowId": window["windowId"]})[
                    "bounds"
                ]
                if expected is None or bounds["windowState"] == expected:
                    return bounds
                if time.monotonic() >= until:
                    raise PortalDataError("cua_visibility_unknown", "浏览器显示状态不能核验。", 409)
                page.wait_for_timeout(25)
        finally:
            session.detach()

    def _bind(self, url: str, pump) -> dict:
        if self.ensure_scope is not None:
            self.ensure_scope(url)
        matches = []
        windows = (
            [{"pid": self.pid, "window_id": self.window_id}]
            if self.driver_owned
            else self.client.call("list_windows", {"pid": self.pid}, pump=pump)["windows"]
        )
        if len(windows) > 50:
            raise PortalDataError("cua_binding_ambiguous", "浏览器窗口不能唯一绑定。", 409)
        for window in windows:
            if (
                window["pid"] != self.pid
                or self.window_id is not None
                and window["window_id"] != self.window_id
            ):
                continue
            try:
                bound = self.client.call(
                    "get_browser_state",
                    {"pid": self.pid, "window_id": window["window_id"]},
                    pump=pump,
                )
            except PortalDataError as error:
                if error.code == "cua_refused":
                    continue
                raise
            if (
                bound.get("binding_quality") != "exact"
                or bound.get("endpoint_access_class")
                != (
                    "existing_profile_approved"
                    if self.window_id is not None and not self.driver_owned
                    else "driver_owned"
                )
                or bound.get("mutation_allowed") is not True
            ):
                continue
            for tab in bound.get("tabs", []):
                if tab["url"] == url:
                    matches.append({"target_id": bound["target_id"], "tab_id": tab["tab_id"]})
        if len(matches) != 1:
            raise PortalDataError("cua_binding_ambiguous", "当前页面不能唯一绑定。", 409)
        return matches[0]

    def fill(self, page, question: dict, value: str, *, check, pump) -> dict:
        url = page.url
        binding = self._bind(url, pump)
        for role, label in [("combobox", question["question"]), ("option", value)]:
            state = self.client.call(
                "get_browser_state",
                {**binding, "snapshot_format": "semantic_v2"},
                pump=pump,
            )
            if (
                state.get("page", {}).get("url") != url
                or page.url != url
                or state.get("target_id") != binding["target_id"]
                or state.get("tab_id") != binding["tab_id"]
                or state.get("snapshot", {}).get("complete") is not True
            ):
                raise PortalDataError("cua_snapshot_changed", "当前页面状态不能核验。", 409)
            refs = [
                ref
                for ref in state.get("refs", [])
                if ref.get("role") == role
                and _name(ref.get("name") or "") == _name(label)
                and ref.get("frame") == "main"
                and "click" in ref.get("actions", [])
            ]
            if len(refs) != 1:
                raise PortalDataError("cua_control_ambiguous", "当前控件或选项不唯一。", 409)
            check()
            self.client.call(
                "browser_click",
                {**binding, "ref": refs[0]["ref"], "input_route": self.click_route},
                pump=pump,
            )
        # The runner independently verifies the resulting field and remote contract.
        # Native completion can precede the worker's queued request-guard events.
        pump()
        return {"executor": "cua_driver", "input_route": self.click_route}
