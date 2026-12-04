"""Zero-dependency Chrome DevTools Protocol (CDP) CLI, persistent daemon & MCP server for Chrome 144+.

Supports cross-origin iframes (both Out-of-Process OOPIFs and same-process isolated origins like
Power Apps Studio EmbeddedStudio), trusted mouse/keyboard input, clipboard permissions, and raw CDP calls.
"""

import argparse
import base64
import json
import os
import secrets
import socket
import socketserver
import struct
import subprocess
import sys
import threading
import time
from typing import Any, Callable


def get_session_files() -> list[str]:
    files = [os.path.join(os.path.dirname(os.path.abspath(__file__)), ".session.json")]
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        files.append(os.path.join(local_app_data, "cdp-helper", "session.json"))
    return files


def write_session_files(session_info: dict[str, Any]) -> None:
    for sfile in get_session_files():
        try:
            os.makedirs(os.path.dirname(sfile), exist_ok=True)
            tmp_file = sfile + f".{os.getpid()}.tmp"
            with open(tmp_file, "w", encoding="utf-8") as f:
                json.dump(session_info, f)
            os.replace(tmp_file, sfile)
        except OSError:
            pass


def read_devtools_active_port() -> tuple[int, str]:
    local_app_data = os.environ.get("LOCALAPPDATA", "")
    dt_file = os.path.join(local_app_data, "Google", "Chrome", "User Data", "DevToolsActivePort")
    if not os.path.exists(dt_file):
        raise FileNotFoundError(
            f"DevToolsActivePort not found at {dt_file}. "
            "Enable remote debugging at chrome://inspect/#remote-debugging."
        )
    with open(dt_file, "r", encoding="utf-8") as f:
        lines = [line.strip() for line in f if line.strip()]
    if len(lines) < 2:
        raise ValueError(f"Invalid DevToolsActivePort file at {dt_file}")
    return int(lines[0]), lines[1]


class CDPClient:
    """Thread-safe WebSocket CDP client with background frame reader, event listeners, and Ping/Pong."""

    def __init__(self, host: str, port: int, path: str, handshake_timeout: float = 90.0):
        self.sock = socket.create_connection((host, port), timeout=handshake_timeout)
        self.sock.settimeout(handshake_timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(req.encode("ascii"))
        self.buf = b""
        while b"\r\n\r\n" not in self.buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                self.sock.close()
                raise ConnectionError("Connection closed during WebSocket handshake (permission denied or timed out)")
            self.buf += chunk
        header_end = self.buf.index(b"\r\n\r\n") + 4
        headers = self.buf[:header_end].decode("utf-8", errors="replace")
        self.buf = self.buf[header_end:]
        if "101" not in headers.splitlines()[0]:
            self.sock.close()
            raise ConnectionError(f"WebSocket handshake failed: {headers.splitlines()[0]}")

        self.sock.settimeout(None)
        self.write_lock = threading.Lock()
        self.pending_lock = threading.Lock()
        self.listeners_lock = threading.Lock()
        self.pending: dict[int, tuple[threading.Event, dict[str, Any]]] = {}
        self.event_listeners: list[Callable[[dict[str, Any]], None]] = []
        self.msg_id = 0
        self.closed = False
        self.close_reason = ""
        self.on_close_callbacks: list[Any] = []

        self._reader_thread = threading.Thread(target=self._reader_loop, daemon=True)
        self._reader_thread.start()
        self._keepalive_thread = threading.Thread(target=self._keepalive_loop, daemon=True)
        self._keepalive_thread.start()

    def add_event_listener(self, fn: Callable[[dict[str, Any]], None]) -> None:
        with self.listeners_lock:
            self.event_listeners.append(fn)

    def remove_event_listener(self, fn: Callable[[dict[str, Any]], None]) -> None:
        with self.listeners_lock:
            if fn in self.event_listeners:
                self.event_listeners.remove(fn)

    def _recv_exact(self, n: int) -> bytes:
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("Chrome closed the WebSocket connection")
            self.buf += chunk
        data = self.buf[:n]
        self.buf = self.buf[n:]
        return data

    def _send_frame(self, payload: bytes, opcode: int = 0x1) -> None:
        mask = os.urandom(4)
        length = len(payload)
        header = bytearray([0x80 | opcode])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        with self.write_lock:
            if self.closed:
                raise ConnectionError(self.close_reason or "WebSocket is closed")
            self.sock.sendall(bytes(header) + masked)

    def _read_next_message(self) -> str | None:
        chunks: list[bytes] = []
        while True:
            b1, b2 = self._recv_exact(2)
            fin = (b1 & 0x80) != 0
            opcode = b1 & 0x0F
            masked = (b2 & 0x80) != 0
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            mask = self._recv_exact(4) if masked else None
            data = self._recv_exact(length)
            if mask:
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
            if opcode == 0x8:
                raise ConnectionError("WebSocket closed by Chrome")
            if opcode == 0x9:
                self._send_frame(data, opcode=0xA)
                continue
            if opcode == 0xA:
                continue
            chunks.append(data)
            if fin:
                return b"".join(chunks).decode("utf-8", errors="replace")

    def _reader_loop(self) -> None:
        try:
            while not self.closed:
                raw = self._read_next_message()
                if raw is None:
                    continue
                try:
                    data = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                cid = data.get("id")
                if cid is not None:
                    with self.pending_lock:
                        entry = self.pending.pop(cid, None)
                    if entry is not None:
                        ev, box = entry
                        box["response"] = data
                        ev.set()
                elif "method" in data:
                    with self.listeners_lock:
                        listeners = list(self.event_listeners)
                    for fn in listeners:
                        try:
                            fn(data)
                        except Exception:
                            pass
        except Exception as exc:
            self._mark_closed(str(exc))

    def _keepalive_loop(self) -> None:
        while not self.closed:
            time.sleep(25.0)
            if self.closed:
                break
            try:
                self._send_frame(b"keepalive", opcode=0x9)
            except Exception as exc:
                self._mark_closed(str(exc))
                break

    def _mark_closed(self, reason: str) -> None:
        if self.closed:
            return
        self.closed = True
        self.close_reason = reason
        try:
            self.sock.close()
        except Exception:
            pass
        with self.pending_lock:
            items = list(self.pending.values())
            self.pending.clear()
        for ev, box in items:
            box["connection_error"] = reason
            ev.set()
        for cb in list(self.on_close_callbacks):
            try:
                cb()
            except Exception:
                pass

    def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        session_id: str | None = None,
        timeout: float = 60.0,
    ) -> dict[str, Any]:
        if self.closed:
            raise ConnectionError(self.close_reason or "WebSocket is closed")
        ev = threading.Event()
        box: dict[str, Any] = {}
        with self.pending_lock:
            self.msg_id += 1
            cid = self.msg_id
            self.pending[cid] = (ev, box)

        msg: dict[str, Any] = {"id": cid, "method": method, "params": params or {}}
        if session_id:
            msg["sessionId"] = session_id

        try:
            self._send_frame(json.dumps(msg).encode("utf-8"))
        except Exception:
            with self.pending_lock:
                self.pending.pop(cid, None)
            raise

        if not ev.wait(timeout):
            with self.pending_lock:
                self.pending.pop(cid, None)
            raise TimeoutError(f"Timed out waiting for CDP response to {method}")

        if "connection_error" in box:
            raise ConnectionError(box["connection_error"])

        data = box["response"]
        if "error" in data:
            raise RuntimeError(f"CDP error for {method}: {data['error']}")
        return data.get("result", {})

    def close(self) -> None:
        if not self.closed:
            try:
                self._send_frame(b"", opcode=0x8)
            except Exception:
                pass
        self._mark_closed("Closed by client")


# ---------------------------------------------------------------------------
# Target & Cross-Origin Frame Resolution
# ---------------------------------------------------------------------------

def flatten_frame_tree(tree: dict[str, Any], depth: int = 0) -> list[dict[str, Any]]:
    frame = tree.get("frame", {})
    out = [
        {
            "frameId": frame.get("id", ""),
            "parentId": frame.get("parentId", ""),
            "name": frame.get("name", ""),
            "url": frame.get("url", ""),
            "securityOrigin": frame.get("securityOrigin", ""),
            "depth": depth,
        }
    ]
    for child in tree.get("childFrames") or []:
        out.extend(flatten_frame_tree(child, depth + 1))
    return out


def find_target(cdp: CDPClient, query: str, include_iframes: bool = True) -> dict[str, Any]:
    targets = cdp.call("Target.getTargets").get("targetInfos", [])
    allowed_types = {"page", "iframe", "webview"} if include_iframes else {"page"}
    candidates = [t for t in targets if t.get("type") in allowed_types]

    # 1. Exact targetId match across any target type
    for t in targets:
        if t.get("targetId") == query:
            return t

    q = query.lower()
    # 2. Prefer top-level pages first, then iframes/webviews
    pages = [t for t in candidates if t.get("type") == "page"]
    others = [t for t in candidates if t.get("type") != "page"]
    for group in (pages, others):
        for t in group:
            if q in t.get("url", "").lower() or q in t.get("title", "").lower():
                return t

    raise LookupError(f"No open target matching '{query}'")


def list_all_frames_for_target(cdp: CDPClient, target_query: str) -> dict[str, Any]:
    t = find_target(cdp, target_query)
    all_targets = cdp.call("Target.getTargets").get("targetInfos", [])
    oopifs = [
        {
            "targetId": x["targetId"],
            "type": x.get("type", ""),
            "title": x.get("title", ""),
            "url": x.get("url", ""),
            "openerId": x.get("openerId", ""),
        }
        for x in all_targets
        if x.get("type") == "iframe"
    ]
    sid = cdp.call("Target.attachToTarget", {"targetId": t["targetId"], "flatten": True})["sessionId"]
    try:
        cdp.call("Page.enable", session_id=sid)
        ft = cdp.call("Page.getFrameTree", session_id=sid).get("frameTree", {})
        frames = flatten_frame_tree(ft)
        return {"pageTarget": t, "frameTree": frames, "oopifTargets": oopifs}
    finally:
        try:
            cdp.call("Target.detachFromTarget", {"sessionId": sid}, timeout=5.0)
        except Exception:
            pass


def eval_in_target_or_frame(
    cdp: CDPClient,
    target_query: str,
    expression: str,
    frame_query: str | None = None,
) -> dict[str, Any]:
    """Evaluate JS inside a page OR inside any cross-origin iframe (OOPIF or in-process subframe)."""
    all_targets = cdp.call("Target.getTargets").get("targetInfos", [])

    # If frame_query is given, first see if an OOPIF target matches directly by targetId/URL/title
    if frame_query:
        fq = frame_query.lower()
        # First inspect parent page's frameTree to map frame name (e.g. 'EmbeddedStudio') -> frameId / url
        parent = find_target(cdp, target_query)
        parent_sid = cdp.call("Target.attachToTarget", {"targetId": parent["targetId"], "flatten": True})["sessionId"]
        try:
            cdp.call("Page.enable", session_id=parent_sid)
            ft = cdp.call("Page.getFrameTree", session_id=parent_sid).get("frameTree", {})
            frames = flatten_frame_tree(ft)

            matched_frame = None
            for fr in frames:
                if (
                    fr["frameId"] == frame_query
                    or (fr["name"] and fq == fr["name"].lower())
                    or (fr["name"] and fq in fr["name"].lower())
                    or fq in fr["url"].lower()
                ):
                    matched_frame = fr
                    break

            # Check if Chrome created a dedicated OOPIF target for this frameId or URL
            oopif_target = None
            for x in all_targets:
                if x.get("type") == "iframe":
                    if x["targetId"] == frame_query:
                        oopif_target = x
                        break
                    if matched_frame and (
                        x["targetId"] == matched_frame["frameId"]
                        or (matched_frame["url"] and matched_frame["url"] == x.get("url"))
                    ):
                        oopif_target = x
                        break
                    if fq in x.get("url", "").lower() or fq in x.get("title", "").lower():
                        oopif_target = x
                        break

            if oopif_target is not None:
                # Detach parent and evaluate directly inside the OOPIF target session!
                iframe_sid = cdp.call(
                    "Target.attachToTarget", {"targetId": oopif_target["targetId"], "flatten": True}
                )["sessionId"]
                try:
                    return cdp.call(
                        "Runtime.evaluate",
                        {"expression": expression, "returnByValue": True, "awaitPromise": True},
                        session_id=iframe_sid,
                    )
                finally:
                    try:
                        cdp.call("Target.detachFromTarget", {"sessionId": iframe_sid}, timeout=5.0)
                    except Exception:
                        pass

            # Otherwise, the subframe is in the same renderer process as parent_sid!
            if matched_frame is None:
                raise LookupError(
                    f"No frame matching '{frame_query}' found in page '{parent.get('title')}'. "
                    f"Available frames: {[{'name': f['name'], 'url': f['url'][:80], 'frameId': f['frameId']} for f in frames]}"
                )

            contexts: list[dict[str, Any]] = []

            def on_evt(evt: dict[str, Any]) -> None:
                if evt.get("sessionId") == parent_sid and evt.get("method") == "Runtime.executionContextCreated":
                    ctx = (evt.get("params") or {}).get("context")
                    if ctx:
                        contexts.append(ctx)

            cdp.add_event_listener(on_evt)
            try:
                cdp.call("Runtime.enable", session_id=parent_sid)
            finally:
                cdp.remove_event_listener(on_evt)

            target_ctx_id = None
            for ctx in contexts:
                aux = ctx.get("auxData") or {}
                if aux.get("frameId") == matched_frame["frameId"] and aux.get("isDefault") is True:
                    target_ctx_id = ctx["id"]
                    break

            if target_ctx_id is None:
                # Fallback: createIsolatedWorld if main world wasn't reported
                iw = cdp.call(
                    "Page.createIsolatedWorld",
                    {"frameId": matched_frame["frameId"], "grantUniveralAccess": True},
                    session_id=parent_sid,
                )
                target_ctx_id = iw["executionContextId"]

            return cdp.call(
                "Runtime.evaluate",
                {
                    "expression": expression,
                    "contextId": target_ctx_id,
                    "returnByValue": True,
                    "awaitPromise": True,
                },
                session_id=parent_sid,
            )
        finally:
            try:
                cdp.call("Target.detachFromTarget", {"sessionId": parent_sid}, timeout=5.0)
            except Exception:
                pass

    # Standard evaluation on a page or directly matched OOPIF target
    t = find_target(cdp, target_query, include_iframes=True)
    sid = cdp.call("Target.attachToTarget", {"targetId": t["targetId"], "flatten": True})["sessionId"]
    try:
        return cdp.call(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": True},
            session_id=sid,
        )
    finally:
        try:
            cdp.call("Target.detachFromTarget", {"sessionId": sid}, timeout=5.0)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Trusted Mouse, Keyboard & Clipboard Helpers (for React/Monaco/Power Apps)
# ---------------------------------------------------------------------------

KEY_DEFS: dict[str, tuple[str, str, int]] = {
    "Enter": ("Enter", "Enter", 13),
    "Tab": ("Tab", "Tab", 9),
    "Escape": ("Escape", "Escape", 27),
    "Backspace": ("Backspace", "Backspace", 8),
    "Delete": ("Delete", "Delete", 46),
    "ArrowUp": ("ArrowUp", "ArrowUp", 38),
    "ArrowDown": ("ArrowDown", "ArrowDown", 40),
    "ArrowLeft": ("ArrowLeft", "ArrowLeft", 37),
    "ArrowRight": ("ArrowRight", "ArrowRight", 39),
    "Home": ("Home", "Home", 36),
    "End": ("End", "End", 35),
    "Space": (" ", "Space", 32),
}


def dispatch_shortcut_or_key(cdp: CDPClient, sid: str, combo: str) -> None:
    """Send trusted key press / shortcut such as 'Ctrl+A', 'Ctrl+V', 'Ctrl+S', 'Enter', 'Escape'."""
    parts = [p.strip() for p in combo.split("+") if p.strip()]
    modifiers = 0
    main_key = parts[-1]
    for mod in parts[:-1]:
        m = mod.lower()
        if m in ("alt",):
            modifiers |= 1
        elif m in ("ctrl", "control"):
            modifiers |= 2
        elif m in ("meta", "cmd", "win"):
            modifiers |= 4
        elif m in ("shift",):
            modifiers |= 8

    if main_key in KEY_DEFS:
        key, code, vk = KEY_DEFS[main_key]
    elif len(main_key) == 1 and main_key.isalpha():
        key = main_key.upper() if (modifiers & 8) else main_key.lower()
        code = f"Key{main_key.upper()}"
        vk = ord(main_key.upper())
    elif len(main_key) == 1 and main_key.isdigit():
        key = main_key
        code = f"Digit{main_key}"
        vk = ord(main_key)
    else:
        key = main_key
        code = main_key
        vk = 0

    down_params: dict[str, Any] = {
        "type": "rawKeyDown" if modifiers else "keyDown",
        "modifiers": modifiers,
        "key": key,
        "code": code,
        "windowsVirtualKeyCode": vk,
        "nativeVirtualKeyCode": vk,
    }
    if not modifiers and len(key) == 1:
        down_params["text"] = key

    up_params: dict[str, Any] = {
        "type": "keyUp",
        "modifiers": modifiers,
        "key": key,
        "code": code,
        "windowsVirtualKeyCode": vk,
        "nativeVirtualKeyCode": vk,
    }
    cdp.call("Input.dispatchKeyEvent", down_params, session_id=sid)
    cdp.call("Input.dispatchKeyEvent", up_params, session_id=sid)


# ---------------------------------------------------------------------------
# High-level CDP Actions (shared by direct mode, daemon RPC, and MCP server)
# ---------------------------------------------------------------------------

def execute_action(cdp: CDPClient, action: str, params: dict[str, Any]) -> Any:
    if action == "ping":
        ver = cdp.call("Browser.getVersion", timeout=5.0)
        return {"ok": True, "product": ver.get("product", "")}

    if action == "list":
        include_all = bool(params.get("all", False))
        targets = cdp.call("Target.getTargets").get("targetInfos", [])
        allowed = {"page", "iframe", "webview"} if include_all else {"page"}
        return [
            {
                "targetId": t["targetId"],
                "type": t.get("type", ""),
                "title": t.get("title", ""),
                "url": t.get("url", ""),
            }
            for t in targets
            if t.get("type") in allowed
        ]

    if action == "frames":
        return list_all_frames_for_target(cdp, params["target"])

    if action == "open":
        url = params["url"]
        targets = cdp.call("Target.getTargets").get("targetInfos", [])
        pages = [t for t in targets if t.get("type") == "page"]
        existing = next((p for p in pages if url.lower() in p.get("url", "").lower()), None)
        if existing:
            cdp.call("Target.activateTarget", {"targetId": existing["targetId"]})
            return {"status": "activated", "targetId": existing["targetId"], "url": existing.get("url", "")}
        res = cdp.call("Target.createTarget", {"url": url})
        cdp.call("Target.activateTarget", {"targetId": res["targetId"]})
        return {"status": "opened", "targetId": res["targetId"], "url": url}

    if action == "navigate":
        t = find_target(cdp, params["target"], include_iframes=False)
        sid = cdp.call("Target.attachToTarget", {"targetId": t["targetId"], "flatten": True})["sessionId"]
        try:
            cdp.call("Page.enable", session_id=sid)
            return cdp.call("Page.navigate", {"url": params["url"]}, session_id=sid)
        finally:
            try:
                cdp.call("Target.detachFromTarget", {"sessionId": sid}, timeout=5.0)
            except Exception:
                pass

    if action == "eval":
        return eval_in_target_or_frame(
            cdp,
            target_query=params["target"],
            expression=params["expression"],
            frame_query=params.get("frame"),
        )

    if action == "click":
        t = find_target(cdp, params["target"], include_iframes=False)
        x = float(params["x"])
        y = float(params["y"])
        button = params.get("button", "left")
        click_count = int(params.get("clickCount", 1))
        cdp.call("Target.activateTarget", {"targetId": t["targetId"]})
        sid = cdp.call("Target.attachToTarget", {"targetId": t["targetId"], "flatten": True})["sessionId"]
        try:
            cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y}, session_id=sid)
            for c in range(1, click_count + 1):
                cdp.call(
                    "Input.dispatchMouseEvent",
                    {"type": "mousePressed", "x": x, "y": y, "button": button, "clickCount": c},
                    session_id=sid,
                )
                cdp.call(
                    "Input.dispatchMouseEvent",
                    {"type": "mouseReleased", "x": x, "y": y, "button": button, "clickCount": c},
                    session_id=sid,
                )
            return {"clicked": True, "x": x, "y": y, "button": button, "clickCount": click_count}
        finally:
            try:
                cdp.call("Target.detachFromTarget", {"sessionId": sid}, timeout=5.0)
            except Exception:
                pass

    if action == "type":
        t = find_target(cdp, params["target"], include_iframes=True)
        sid = cdp.call("Target.attachToTarget", {"targetId": t["targetId"], "flatten": True})["sessionId"]
        try:
            if params.get("key"):
                dispatch_shortcut_or_key(cdp, sid, params["key"])
            if params.get("text"):
                cdp.call("Input.insertText", {"text": params["text"]}, session_id=sid)
            return {"typed": True, "key": params.get("key"), "text_len": len(params.get("text") or "")}
        finally:
            try:
                cdp.call("Target.detachFromTarget", {"sessionId": sid}, timeout=5.0)
            except Exception:
                pass

    if action == "grant_clipboard":
        origin = params["origin"]
        cdp.call(
            "Browser.grantPermissions",
            {
                "origin": origin,
                "permissions": ["clipboardReadWrite", "clipboardSanitizedWrite"],
            },
        )
        return {"granted": True, "origin": origin}

    if action == "raw":
        method = params["method"]
        cdp_params = params.get("params") or {}
        target_q = params.get("target")
        if target_q:
            t = find_target(cdp, target_q, include_iframes=True)
            sid = cdp.call("Target.attachToTarget", {"targetId": t["targetId"], "flatten": True})["sessionId"]
            try:
                return cdp.call(method, cdp_params, session_id=sid)
            finally:
                try:
                    cdp.call("Target.detachFromTarget", {"sessionId": sid}, timeout=5.0)
                except Exception:
                    pass
        return cdp.call(method, cdp_params)

    if action == "screenshot":
        t = find_target(cdp, params["target"], include_iframes=False)
        output = os.path.abspath(params["output"])
        cdp.call("Target.activateTarget", {"targetId": t["targetId"]})
        sid = cdp.call("Target.attachToTarget", {"targetId": t["targetId"], "flatten": True})["sessionId"]
        try:
            res = cdp.call("Page.captureScreenshot", {"format": "png"}, session_id=sid)
        finally:
            try:
                cdp.call("Target.detachFromTarget", {"sessionId": sid}, timeout=5.0)
            except Exception:
                pass
        os.makedirs(os.path.dirname(output) or ".", exist_ok=True)
        with open(output, "wb") as f:
            f.write(base64.b64decode(res["data"]))
        return {"saved": output, "targetId": t["targetId"]}

    raise ValueError(f"Unknown action: {action}")


# ---------------------------------------------------------------------------
# Local Persistent Daemon (127.0.0.1 TCP JSON-lines with per-user token auth)
# ---------------------------------------------------------------------------

class DaemonTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = False
    daemon_threads = True

    def __init__(self, server_address: tuple[str, int], handler_cls: Any, cdp: CDPClient, token: str):
        super().__init__(server_address, handler_cls)
        self.cdp = cdp
        self.token = token


class DaemonRequestHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        server: DaemonTCPServer = self.server  # type: ignore[assignment]
        raw = self.rfile.readline(25 * 1024 * 1024)
        if not raw:
            return
        try:
            req = json.loads(raw.decode("utf-8"))
            if not secrets.compare_digest(str(req.get("token", "")), server.token):
                resp = {"ok": False, "error": "Unauthorized"}
            elif req.get("action") == "stop":
                resp = {"ok": True, "stopped": True}
                self.wfile.write((json.dumps(resp) + "\n").encode("utf-8"))
                self.wfile.flush()
                threading.Thread(target=server.shutdown, daemon=True).start()
                server.cdp.close()
                return
            else:
                result = execute_action(server.cdp, req["action"], req.get("params") or {})
                resp = {"ok": True, "result": result}
        except Exception as exc:
            resp = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

        self.wfile.write((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))
        self.wfile.flush()


def cleanup_session_file(expected_pid: int | None = None) -> None:
    for sfile in get_session_files():
        try:
            if not os.path.exists(sfile):
                continue
            if expected_pid is not None:
                with open(sfile, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if data.get("pid") != expected_pid:
                    continue
            os.remove(sfile)
        except Exception:
            pass


def start_inprocess_daemon_server() -> dict[str, Any]:
    """Connect to Chrome once and start the local authenticated RPC server in background threads."""
    chrome_port, chrome_path = read_devtools_active_port()
    cdp = CDPClient("127.0.0.1", chrome_port, chrome_path, handshake_timeout=90.0)
    token = secrets.token_hex(32)
    srv = DaemonTCPServer(("127.0.0.1", 0), DaemonRequestHandler, cdp, token)
    daemon_port = srv.server_address[1]

    session_info = {
        "pid": os.getpid(),
        "port": daemon_port,
        "token": token,
        "chrome_port": chrome_port,
        "chrome_path": chrome_path,
        "started_at": time.time(),
    }
    write_session_files(session_info)

    def on_chrome_closed() -> None:
        cleanup_session_file(expected_pid=os.getpid())
        threading.Thread(target=srv.shutdown, daemon=True).start()

    cdp.on_close_callbacks.append(on_chrome_closed)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    session_info["_server"] = srv
    session_info["_cdp"] = cdp
    return session_info


def run_daemon(ready_port: int | None = None, verbose: bool = False) -> None:
    def notify_parent(payload: dict[str, Any]) -> None:
        if not ready_port:
            return
        try:
            with socket.create_connection(("127.0.0.1", ready_port), timeout=5.0) as s:
                s.sendall((json.dumps(payload) + "\n").encode("utf-8"))
        except Exception:
            pass

    existing = get_active_session()
    if existing is not None:
        if verbose:
            print(f"Daemon already running (PID {existing['pid']}, port {existing['port']})", flush=True)
        notify_parent({"ok": True, "port": existing["port"]})
        return

    try:
        if verbose:
            print(
                "Conectando ao Chrome (clique em 'Permitir / Allow' no Chrome uma unica vez)...",
                flush=True,
            )
        info = start_inprocess_daemon_server()
        srv: DaemonTCPServer = info["_server"]
        cdp: CDPClient = info["_cdp"]
        daemon_port = info["port"]
        if verbose:
            print(f"Sessao persistente ativa na porta local 127.0.0.1:{daemon_port} (PID {os.getpid()})", flush=True)
        notify_parent({"ok": True, "port": daemon_port})

        try:
            while not cdp.closed:
                time.sleep(1.0)
        finally:
            srv.shutdown()
            srv.server_close()
            cdp.close()
            cleanup_session_file(expected_pid=os.getpid())
    except Exception as exc:
        if verbose:
            print(f"Erro ao iniciar daemon: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        notify_parent({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
        sys.exit(1)


def call_daemon_once(session: dict[str, Any], action: str, params: dict[str, Any] | None = None, timeout: float = 65.0) -> Any:
    with socket.create_connection(("127.0.0.1", int(session["port"])), timeout=5.0) as sock:
        sock.settimeout(timeout)
        payload = {"token": session["token"], "action": action, "params": params or {}}
        sock.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
        buf = b""
        while b"\n" not in buf:
            chunk = sock.recv(65536)
            if not chunk:
                raise ConnectionError("Daemon closed connection unexpectedly")
            buf += chunk
        line = buf.split(b"\n", 1)[0]
        resp = json.loads(line.decode("utf-8"))
        if not resp.get("ok"):
            raise RuntimeError(resp.get("error", "Unknown daemon error"))
        return resp.get("result")


def get_active_session() -> dict[str, Any] | None:
    for sfile in get_session_files():
        try:
            if not os.path.exists(sfile):
                continue
            with open(sfile, "r", encoding="utf-8") as f:
                session = json.load(f)
            call_daemon_once(session, "ping", timeout=5.0)
            return session
        except OSError:
            continue
        except Exception:
            pass
    cleanup_session_file()
    return None


def ensure_daemon() -> dict[str, Any]:
    session = get_active_session()
    if session is not None:
        return session

    read_devtools_active_port()

    notify_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    notify_sock.bind(("127.0.0.1", 0))
    notify_sock.listen(1)
    notify_sock.settimeout(95.0)
    ready_port = notify_sock.getsockname()[1]

    creationflags = 0
    if sys.platform == "win32":
        creationflags = (
            subprocess.DETACHED_PROCESS
            | subprocess.CREATE_NEW_PROCESS_GROUP
            | subprocess.CREATE_NO_WINDOW
        )

    print(
        "Iniciando sessao persistente com o Chrome (clique em 'Permitir / Allow' no Chrome se solicitado)...",
        file=sys.stderr,
    )
    subprocess.Popen(
        [sys.executable, os.path.abspath(__file__), "_daemon", "--ready-port", str(ready_port)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        creationflags=creationflags,
    )

    try:
        conn, _ = notify_sock.accept()
        with conn:
            conn.settimeout(10.0)
            data = b""
            while b"\n" not in data:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                data += chunk
        msg = json.loads(data.decode("utf-8").strip())
        if not msg.get("ok"):
            raise RuntimeError(f"Failed to start CDP daemon: {msg.get('error')}")
    finally:
        notify_sock.close()

    session = get_active_session()
    if session is None:
        raise RuntimeError("Daemon started but session could not be verified")
    return session


def run_client_action(action: str, params: dict[str, Any] | None = None, direct: bool = False) -> Any:
    if direct:
        port, path = read_devtools_active_port()
        cdp = CDPClient("127.0.0.1", port, path)
        try:
            return execute_action(cdp, action, params or {})
        finally:
            cdp.close()

    session = ensure_daemon()
    return call_daemon_once(session, action, params or {})


# ---------------------------------------------------------------------------
# Built-in MCP Server over Stdio (NDJSON, zero external dependencies)
# ---------------------------------------------------------------------------

MCP_TOOLS = [
    {
        "name": "cdp_list_tabs",
        "description": "List open tabs (and optionally cross-origin iframes) in the user's main Google Chrome window.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "all": {
                    "type": "boolean",
                    "description": "If true, also include Out-of-Process iframe/webview targets (e.g. Power Apps EmbeddedStudio).",
                }
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "cdp_list_frames",
        "description": "List all iframes/subframes (both in-process and cross-origin OOPIFs) inside a Chrome tab, e.g. Power Apps Studio EmbeddedStudio.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "targetId or substring of the tab's URL or title"}
            },
            "required": ["target"],
            "additionalProperties": False,
        },
    },
    {
        "name": "cdp_open_url",
        "description": "Open a URL in the user's main Chrome window, or activate an existing tab matching the URL.",
        "inputSchema": {
            "type": "object",
            "properties": {"url": {"type": "string", "description": "URL to open or activate"}},
            "required": ["url"],
            "additionalProperties": False,
        },
    },
    {
        "name": "cdp_navigate",
        "description": "Navigate an existing Chrome tab to a new URL.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "targetId or substring of the tab's URL or title"},
                "url": {"type": "string", "description": "Destination URL"},
            },
            "required": ["target", "url"],
            "additionalProperties": False,
        },
    },
    {
        "name": "cdp_eval",
        "description": "Evaluate JavaScript (supports async/Promises) in a Chrome tab OR inside an isolated cross-origin iframe (pass `frame`, e.g. 'EmbeddedStudio' for Power Apps Studio).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "targetId or substring of the tab/iframe URL or title"},
                "expression": {"type": "string", "description": "JavaScript expression to evaluate"},
                "frame": {
                    "type": "string",
                    "description": "Optional iframe name (e.g. 'EmbeddedStudio'), frameId, or iframe URL substring to execute directly inside a cross-origin iframe.",
                },
            },
            "required": ["target", "expression"],
            "additionalProperties": False,
        },
    },
    {
        "name": "cdp_click",
        "description": "Dispatch a native trusted mouse click (left/right, single/double) at viewport coordinates (x, y) on a tab (works across iframes, React, FluentUI, Monaco).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "targetId or substring of the parent tab's URL or title"},
                "x": {"type": "number", "description": "Viewport X coordinate in CSS pixels"},
                "y": {"type": "number", "description": "Viewport Y coordinate in CSS pixels"},
                "button": {"type": "string", "enum": ["left", "right", "middle"], "description": "Mouse button (default: left)"},
                "clickCount": {"type": "integer", "description": "1 for single click, 2 for double click (default: 1)"},
            },
            "required": ["target", "x", "y"],
            "additionalProperties": False,
        },
    },
    {
        "name": "cdp_type",
        "description": "Send native trusted keyboard shortcuts (`key`, e.g. 'Ctrl+A', 'Ctrl+V', 'Ctrl+S', 'Enter', 'Escape') and/or insert Unicode text (`text`) into the focused control/Monaco editor.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "targetId or substring of the tab/iframe URL or title"},
                "key": {"type": "string", "description": "Optional key or combo such as 'Ctrl+A', 'Ctrl+V', 'Ctrl+C', 'Enter', 'Backspace'"},
                "text": {"type": "string", "description": "Optional text to insert natively via Input.insertText"},
            },
            "required": ["target"],
            "additionalProperties": False,
        },
    },
    {
        "name": "cdp_grant_clipboard",
        "description": "Grant clipboardReadWrite permission to an origin (e.g. 'https://make.powerapps.com' or the authoring iframe origin) for seamless YAML Copy/Paste code.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "origin": {"type": "string", "description": "Origin URL, e.g. 'https://make.powerapps.com'"}
            },
            "required": ["origin"],
            "additionalProperties": False,
        },
    },
    {
        "name": "cdp_raw",
        "description": "Invoke any raw Chrome DevTools Protocol (CDP) method on the browser or on a specific page/iframe target.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "method": {"type": "string", "description": "CDP method name, e.g. 'Target.getTargets' or 'DOM.getDocument'"},
                "params": {"type": "object", "description": "Optional CDP method parameters"},
                "target": {"type": "string", "description": "Optional targetId or URL/title substring to run in a target session"},
            },
            "required": ["method"],
            "additionalProperties": False,
        },
    },
    {
        "name": "cdp_screenshot",
        "description": "Capture a PNG screenshot of an open Chrome tab and save it to disk.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "targetId or substring of the tab's URL or title"},
                "output": {"type": "string", "description": "Absolute file path where the PNG will be saved"},
            },
            "required": ["target", "output"],
            "additionalProperties": False,
        },
    },
]


def run_mcp_stdio() -> None:
    def send_jsonrpc(obj: dict[str, Any]) -> None:
        sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
        sys.stdout.flush()

    action_map = {
        "cdp_list_tabs": "list",
        "cdp_list_frames": "frames",
        "cdp_open_url": "open",
        "cdp_navigate": "navigate",
        "cdp_eval": "eval",
        "cdp_click": "click",
        "cdp_type": "type",
        "cdp_grant_clipboard": "grant_clipboard",
        "cdp_raw": "raw",
        "cdp_screenshot": "screenshot",
    }

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue

        req_id = msg.get("id")
        method = msg.get("method", "")
        params = msg.get("params") or {}

        if req_id is None:
            continue

        if method == "initialize":
            client_proto = params.get("protocolVersion", "2024-11-05")
            send_jsonrpc(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": client_proto,
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "cdp-python", "version": "3.0.0"},
                    },
                }
            )
        elif method == "ping":
            send_jsonrpc({"jsonrpc": "2.0", "id": req_id, "result": {}})
        elif method == "tools/list":
            send_jsonrpc({"jsonrpc": "2.0", "id": req_id, "result": {"tools": MCP_TOOLS}})
        elif method == "tools/call":
            tool_name = params.get("name", "")
            args = params.get("arguments") or {}
            if tool_name not in action_map:
                send_jsonrpc(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32601, "message": f"Unknown tool: {tool_name}"},
                    }
                )
                continue
            try:
                session = get_active_session()
                if session is None:
                    info = start_inprocess_daemon_server()
                    session = {"port": info["port"], "token": info["token"]}
                res = call_daemon_once(session, action_map[tool_name], args)
                send_jsonrpc(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": json.dumps(res, indent=2, ensure_ascii=False)}],
                            "isError": False,
                        },
                    }
                )
            except Exception as exc:
                send_jsonrpc(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": f"Error: {exc}"}],
                            "isError": True,
                        },
                    }
                )
        else:
            send_jsonrpc(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Method not found: {method}"},
                }
            )


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------

def main() -> None:
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="Chrome CDP helper with cross-origin iframe, input & MCP support")
    parser.add_argument("--direct", action="store_true", help="Connect directly without using the persistent daemon")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list", help="List open page tabs (use --all to include cross-origin iframes)")
    p_list.add_argument("--all", action="store_true", help="Include iframe/webview targets")

    p_frames = sub.add_parser("frames", help="List all iframes/subframes inside a tab")
    p_frames.add_argument("target", help="targetId or substring of URL/title")

    p_open = sub.add_parser("open", help="Open URL or activate matching tab")
    p_open.add_argument("url")

    p_nav = sub.add_parser("navigate", help="Navigate an existing tab to a URL")
    p_nav.add_argument("target", help="targetId or substring of URL/title")
    p_nav.add_argument("url")

    p_eval = sub.add_parser("eval", help="Evaluate JS expression on a tab or cross-origin iframe")
    p_eval.add_argument("target", help="targetId or substring of URL/title")
    p_eval.add_argument("expression")
    p_eval.add_argument("--frame", default=None, help="Iframe name (e.g. EmbeddedStudio), frameId, or URL substring")

    p_click = sub.add_parser("click", help="Send trusted mouse click at (x, y)")
    p_click.add_argument("target")
    p_click.add_argument("x", type=float)
    p_click.add_argument("y", type=float)
    p_click.add_argument("--button", default="left", choices=["left", "right", "middle"])
    p_click.add_argument("--count", type=int, default=1)

    p_type = sub.add_parser("type", help="Send trusted key/shortcut and/or text")
    p_type.add_argument("target")
    p_type.add_argument("--key", default=None, help="Key or combo e.g. Ctrl+A, Ctrl+V, Enter")
    p_type.add_argument("--text", default=None, help="Text to insert")

    p_clip = sub.add_parser("grant-clipboard", help="Grant clipboard read/write permission to an origin")
    p_clip.add_argument("origin")

    p_raw = sub.add_parser("raw", help="Execute a raw CDP method")
    p_raw.add_argument("method")
    p_raw.add_argument("--params", default="{}", help="JSON object of CDP parameters")
    p_raw.add_argument("--target", default=None, help="Optional targetId or URL/title substring")

    p_shot = sub.add_parser("screenshot", help="Save PNG screenshot of a tab")
    p_shot.add_argument("target", help="targetId or substring of URL/title")
    p_shot.add_argument("output", help="Output PNG file path")

    sub.add_parser("daemon", help="Start and keep the persistent Chrome session running")
    sub.add_parser("status", help="Check persistent daemon connection status")
    sub.add_parser("stop", help="Stop the persistent background daemon")
    sub.add_parser("mcp", help="Run as a Model Context Protocol (MCP) stdio server")

    p_daemon = sub.add_parser("_daemon", help=argparse.SUPPRESS)
    p_daemon.add_argument("--ready-port", type=int, default=None)

    args = parser.parse_args()

    if args.cmd == "daemon":
        run_daemon(verbose=True)
        return

    if args.cmd == "_daemon":
        run_daemon(ready_port=args.ready_port)
        return

    if args.cmd == "mcp":
        run_mcp_stdio()
        return

    if args.cmd == "status":
        session = get_active_session()
        if session:
            info = call_daemon_once(session, "ping")
            print(f"Connected (PID {session['pid']}, local port {session['port']}, browser: {info.get('product', 'Chrome')})")
        else:
            print("Disconnected (daemon is not running)")
        return

    if args.cmd == "stop":
        session = get_active_session()
        if session:
            call_daemon_once(session, "stop")
            cleanup_session_file()
            print("Persistent daemon stopped.")
        else:
            print("Daemon was not running.")
        return

    if args.cmd == "list":
        pages = run_client_action("list", {"all": args.all}, direct=args.direct)
        for p in pages:
            prefix = f"({p['type']}) " if args.all else ""
            print(f"{prefix}[{p['targetId']}] {p['title']} -> {p['url']}")

    elif args.cmd == "frames":
        res = run_client_action("frames", {"target": args.target}, direct=args.direct)
        print(json.dumps(res, indent=2, ensure_ascii=False))

    elif args.cmd == "open":
        res = run_client_action("open", {"url": args.url}, direct=args.direct)
        label = "Activated" if res["status"] == "activated" else "Opened"
        print(f"{label}: [{res['targetId']}] {res['url']}")

    elif args.cmd == "navigate":
        res = run_client_action("navigate", {"target": args.target, "url": args.url}, direct=args.direct)
        print(json.dumps(res, ensure_ascii=False))

    elif args.cmd == "eval":
        res = run_client_action(
            "eval",
            {"target": args.target, "expression": args.expression, "frame": args.frame},
            direct=args.direct,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))

    elif args.cmd == "click":
        res = run_client_action(
            "click",
            {"target": args.target, "x": args.x, "y": args.y, "button": args.button, "clickCount": args.count},
            direct=args.direct,
        )
        print(json.dumps(res, ensure_ascii=False))

    elif args.cmd == "type":
        res = run_client_action(
            "type",
            {"target": args.target, "key": args.key, "text": args.text},
            direct=args.direct,
        )
        print(json.dumps(res, ensure_ascii=False))

    elif args.cmd == "grant-clipboard":
        res = run_client_action("grant_clipboard", {"origin": args.origin}, direct=args.direct)
        print(json.dumps(res, ensure_ascii=False))

    elif args.cmd == "raw":
        res = run_client_action(
            "raw",
            {"method": args.method, "params": json.loads(args.params), "target": args.target},
            direct=args.direct,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))

    elif args.cmd == "screenshot":
        res = run_client_action("screenshot", {"target": args.target, "output": args.output}, direct=args.direct)
        print(f"Saved screenshot to {res['saved']}")


if __name__ == "__main__":
    main()
