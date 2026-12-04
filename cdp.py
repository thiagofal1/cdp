"""Zero-dependency Chrome DevTools Protocol (CDP) CLI helper for Chrome 144+ DevToolsActivePort.

Features:
- Persistent local daemon (`cdp.py daemon start`) so Chrome only asks for debugging approval once.
- Trusted-Types-safe visual agent mouse pointer overlay (`cursor`, `click`, `type`).
- Automatic Chrome Tab Groups via the bundled MV3 extension (`group`, `ungroup`, `groups`, `open --group`).
"""

import argparse
import base64
import json
import os
import socket
import socketserver
import struct
import subprocess
import sys
import threading
import time
from typing import Any

import overlay

DEFAULT_DAEMON_HOST = "127.0.0.1"
DEFAULT_DAEMON_PORT = int(os.environ.get("CDP_DAEMON_PORT", "9229"))
VALID_GROUP_COLORS = ("grey", "blue", "red", "yellow", "green", "pink", "purple", "cyan", "orange")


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
    return int(lines[0]), lines[1]


class CDPClient:
    """Thread-safe pure-Python WebSocket client for Chrome DevTools Protocol."""

    def __init__(self, host: str, port: int, path: str, timeout: float = 60.0):
        self.host = host
        self.port = port
        self.path = path
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(timeout)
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
                raise ConnectionError("Connection closed during WebSocket handshake")
            self.buf += chunk
        header_end = self.buf.index(b"\r\n\r\n") + 4
        headers = self.buf[:header_end].decode("utf-8", errors="replace")
        self.buf = self.buf[header_end:]
        if "101" not in headers.splitlines()[0]:
            raise ConnectionError(f"WebSocket handshake failed: {headers}")
        self.msg_id = 0
        self._send_lock = threading.Lock()
        self.is_daemon = False

    def _recv_exact(self, n: int) -> bytes:
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("Connection closed")
            self.buf += chunk
        data = self.buf[:n]
        self.buf = self.buf[n:]
        return data

    def _send_frame(self, payload: bytes, opcode: int = 0x1):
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
        with self._send_lock:
            self.sock.sendall(bytes(header) + masked)

    def send_ping(self, payload: bytes = b"cdp-keepalive"):
        self._send_frame(payload, opcode=0x9)

    def _recv_message(self) -> str:
        chunks = []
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
                raise ConnectionError("WebSocket closed by remote")
            if opcode == 0x9:
                self._send_frame(data, opcode=0xA)
                continue
            if opcode == 0xA:
                continue
            chunks.append(data)
            if fin:
                return b"".join(chunks).decode("utf-8", errors="replace")

    def next_id(self) -> int:
        with self._send_lock:
            self.msg_id += 1
            return self.msg_id

    def send_raw_call(self, cid: int, method: str, params: dict | None = None, session_id: str | None = None):
        msg: dict[str, Any] = {"id": cid, "method": method, "params": params or {}}
        if session_id:
            msg["sessionId"] = session_id
        self._send_frame(json.dumps(msg).encode("utf-8"))

    def call(self, method: str, params: dict | None = None, session_id: str | None = None) -> dict:
        cid = self.next_id()
        self.send_raw_call(cid, method, params, session_id)
        while True:
            data = json.loads(self._recv_message())
            if data.get("id") == cid:
                if "error" in data:
                    raise RuntimeError(f"CDP error for {method}: {data['error']}")
                return data.get("result", {})

    def close(self):
        try:
            self._send_frame(b"", opcode=0x8)
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass


class DaemonCDPClient:
    """Client that talks to a running local cdp.py daemon over 127.0.0.1."""

    def __init__(self, host: str = DEFAULT_DAEMON_HOST, port: int = DEFAULT_DAEMON_PORT, timeout: float = 60.0):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.is_daemon = True

    def call(self, method: str, params: dict | None = None, session_id: str | None = None) -> dict:
        payload: dict[str, Any] = {"method": method, "params": params or {}}
        if session_id:
            payload["sessionId"] = session_id
        with socket.create_connection((self.host, self.port), timeout=self.timeout) as sock:
            sock.settimeout(self.timeout)
            sock.sendall((json.dumps(payload) + "\n").encode("utf-8"))
            buf = b""
            while b"\n" not in buf:
                chunk = sock.recv(65536)
                if not chunk:
                    raise ConnectionError("Daemon closed connection")
                buf += chunk
            line = buf.split(b"\n", 1)[0].decode("utf-8", errors="replace")
        resp = json.loads(line)
        if "error" in resp:
            raise RuntimeError(resp["error"])
        return resp.get("result", {})

    def close(self):
        pass


class CDPDaemon:
    """Holds one persistent WebSocket to Chrome and multiplexes local CLI requests."""

    def __init__(self, host: str, port: int):
        self.host = host
        self.port = port
        chrome_port, chrome_path = read_devtools_active_port()
        self.chrome_port = chrome_port
        # Initial handshake triggers the single Chrome "Allow remote debugging?" dialog.
        self.cdp = CDPClient("127.0.0.1", chrome_port, chrome_path, timeout=None)  # type: ignore[arg-type]
        self._pending_lock = threading.Lock()
        self._pending: dict[int, tuple[threading.Event, dict[str, Any]]] = {}
        self._sessions_lock = threading.Lock()
        self._sessions: dict[str, str] = {}  # targetId -> sessionId
        self._stop_event = threading.Event()
        self._server: socketserver.ThreadingTCPServer | None = None

        self._reader_thread = threading.Thread(target=self._reader_loop, daemon=True)
        self._reader_thread.start()
        self._keepalive_thread = threading.Thread(target=self._keepalive_loop, daemon=True)
        self._keepalive_thread.start()

        # Verify the connection works right after handshake (ensures user clicked Allow).
        self.call_cdp("Browser.getVersion")

    def _reader_loop(self):
        try:
            while not self._stop_event.is_set():
                raw = self.cdp._recv_message()
                data = json.loads(raw)
                if "id" in data:
                    cid = data["id"]
                    with self._pending_lock:
                        waiter = self._pending.pop(cid, None)
                    if waiter:
                        ev, holder = waiter
                        holder["data"] = data
                        ev.set()
                else:
                    method = data.get("method")
                    if method == "Target.detachedFromTarget":
                        sid = data.get("params", {}).get("sessionId")
                        if sid:
                            with self._sessions_lock:
                                dead = [tid for tid, s in self._sessions.items() if s == sid]
                                for tid in dead:
                                    self._sessions.pop(tid, None)
        except Exception as exc:
            self._stop_event.set()
            with self._pending_lock:
                for ev, holder in self._pending.values():
                    holder["error"] = f"Chrome WebSocket disconnected: {exc}"
                    ev.set()
                self._pending.clear()
            if self._server:
                threading.Thread(target=self._server.shutdown, daemon=True).start()

    def _keepalive_loop(self):
        while not self._stop_event.wait(25.0):
            try:
                self.cdp.send_ping()
            except Exception:
                self._stop_event.set()
                break

    def call_cdp(self, method: str, params: dict | None = None, session_id: str | None = None, timeout: float = 60.0) -> dict:
        if self._stop_event.is_set():
            raise RuntimeError("Daemon is not connected to Chrome")
        cid = self.cdp.next_id()
        ev = threading.Event()
        holder: dict[str, Any] = {}
        with self._pending_lock:
            self._pending[cid] = (ev, holder)
        self.cdp.send_raw_call(cid, method, params, session_id)
        if not ev.wait(timeout=timeout):
            with self._pending_lock:
                self._pending.pop(cid, None)
            raise TimeoutError(f"CDP call timed out: {method}")
        if "error" in holder:
            raise RuntimeError(holder["error"])
        data = holder["data"]
        if "error" in data:
            raise RuntimeError(f"CDP error for {method}: {data['error']}")
        return data.get("result", {})

    def ensure_session(self, target_id: str) -> str:
        with self._sessions_lock:
            existing = self._sessions.get(target_id)
        if existing:
            return existing
        res = self.call_cdp("Target.attachToTarget", {"targetId": target_id, "flatten": True})
        sid = res["sessionId"]
        with self._sessions_lock:
            self._sessions[target_id] = sid
        return sid

    def invalidate_session(self, target_id: str):
        with self._sessions_lock:
            self._sessions.pop(target_id, None)

    def handle_request(self, req: dict[str, Any]) -> dict[str, Any]:
        method = req.get("method", "")
        params = req.get("params") or {}
        session_id = req.get("sessionId")

        if method == "__ping":
            with self._sessions_lock:
                cached = len(self._sessions)
            return {
                "result": {
                    "ok": True,
                    "pid": os.getpid(),
                    "chromePort": self.chrome_port,
                    "cachedSessions": cached,
                }
            }

        if method == "__shutdown":
            self._stop_event.set()
            if self._server:
                threading.Thread(target=self._server.shutdown, daemon=True).start()
            return {"result": {"ok": True, "stopping": True}}

        if method == "__ensure_session":
            tid = params["targetId"]
            return {"result": {"sessionId": self.ensure_session(tid)}}

        if method == "__invalidate_session":
            tid = params["targetId"]
            self.invalidate_session(tid)
            return {"result": {"ok": True}}

        result = self.call_cdp(method, params, session_id=session_id)
        return {"result": result}

    def serve_forever(self):
        daemon_ref = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                line = self.rfile.readline()
                if not line:
                    return
                try:
                    req = json.loads(line.decode("utf-8"))
                    resp = daemon_ref.handle_request(req)
                except Exception as exc:
                    resp = {"error": str(exc)}
                self.wfile.write((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))
                self.wfile.flush()

        class ReusableTCPServer(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        self._server = ReusableTCPServer((self.host, self.port), Handler)
        try:
            self._server.serve_forever()
        finally:
            self._stop_event.set()
            self._server.server_close()
            self.cdp.close()


def probe_daemon(port: int = DEFAULT_DAEMON_PORT, timeout: float = 0.5) -> dict | None:
    try:
        client = DaemonCDPClient(DEFAULT_DAEMON_HOST, port, timeout=timeout)
        return client.call("__ping")
    except Exception:
        return None


def connect_cdp(daemon_port: int = DEFAULT_DAEMON_PORT, direct: bool = False) -> CDPClient | DaemonCDPClient:
    if not direct and probe_daemon(daemon_port) is not None:
        return DaemonCDPClient(DEFAULT_DAEMON_HOST, daemon_port)
    port, path = read_devtools_active_port()
    return CDPClient("127.0.0.1", port, path)


def ensure_session(cdp: CDPClient | DaemonCDPClient, target_id: str) -> str:
    if cdp.is_daemon:
        return cdp.call("__ensure_session", {"targetId": target_id})["sessionId"]
    return cdp.call("Target.attachToTarget", {"targetId": target_id, "flatten": True})["sessionId"]


def call_on_target(
    cdp: CDPClient | DaemonCDPClient,
    target_id: str,
    method: str,
    params: dict | None = None,
) -> dict:
    sid = ensure_session(cdp, target_id)
    try:
        return cdp.call(method, params, session_id=sid)
    except RuntimeError as exc:
        if cdp.is_daemon and ("Session with given id not found" in str(exc) or "Target closed" in str(exc)):
            cdp.call("__invalidate_session", {"targetId": target_id})
            sid = ensure_session(cdp, target_id)
            return cdp.call(method, params, session_id=sid)
        raise


def find_target(cdp: CDPClient | DaemonCDPClient, query: str) -> dict:
    targets = cdp.call("Target.getTargets").get("targetInfos", [])
    pages = [t for t in targets if t.get("type") == "page"]
    for p in pages:
        if p["targetId"] == query:
            return p
    q = query.lower()
    for p in pages:
        if q in p.get("url", "").lower() or q in p.get("title", "").lower():
            return p
    raise LookupError(f"No open page matching '{query}'")


def run_cursor_action(
    cdp: CDPClient | DaemonCDPClient,
    target_id: str,
    action: str,
    label: str | None = None,
    x: float | None = None,
    y: float | None = None,
    persist: bool = False,
) -> dict:
    if persist and action != "hide":
        call_on_target(cdp, target_id, "Page.enable")
        call_on_target(
            cdp,
            target_id,
            "Page.addScriptToEvaluateOnNewDocument",
            {"source": overlay.build_persist_script(label or "Agente operando", x if x is not None else 120, y if y is not None else 120)},
        )
    expr = overlay.build_action_script(action, label=label, x=x, y=y)
    return call_on_target(
        cdp,
        target_id,
        "Runtime.evaluate",
        {"expression": expr, "returnByValue": True},
    )


def resolve_selector_center(cdp: CDPClient | DaemonCDPClient, target_id: str, selector: str) -> tuple[float, float]:
    expr = f"""
(() => {{
  const el = document.querySelector({json.dumps(selector)});
  if (!el) return {{ found: false }};
  el.scrollIntoView({{ block: "center", inline: "center", behavior: "instant" }});
  const r = el.getBoundingClientRect();
  return {{ found: true, x: r.left + r.width / 2, y: r.top + r.height / 2 }};
}})()
"""
    res = call_on_target(
        cdp,
        target_id,
        "Runtime.evaluate",
        {"expression": expr, "returnByValue": True},
    )
    val = res.get("result", {}).get("value") or {}
    if not val.get("found"):
        raise LookupError(f"Selector not found on page: {selector}")
    return float(val["x"]), float(val["y"])


def dispatch_real_click(cdp: CDPClient | DaemonCDPClient, target_id: str, x: float, y: float):
    call_on_target(
        cdp,
        target_id,
        "Input.dispatchMouseEvent",
        {"type": "mouseMoved", "x": x, "y": y, "button": "none", "buttons": 0},
    )
    call_on_target(
        cdp,
        target_id,
        "Input.dispatchMouseEvent",
        {"type": "mousePressed", "x": x, "y": y, "button": "left", "buttons": 1, "clickCount": 1},
    )
    call_on_target(
        cdp,
        target_id,
        "Input.dispatchMouseEvent",
        {"type": "mouseReleased", "x": x, "y": y, "button": "left", "buttons": 0, "clickCount": 1},
    )


def find_extension_service_worker(
    cdp: CDPClient | DaemonCDPClient,
    wake_target_id: str | None = None,
) -> str:
    """Locate the bundled MV3 extension Service Worker targetId, waking it if needed."""

    def scan() -> str | None:
        targets = cdp.call("Target.getTargets").get("targetInfos", [])
        candidates = [
            t
            for t in targets
            if t.get("type") == "service_worker"
            and t.get("url", "").startswith("chrome-extension://")
            and t.get("url", "").endswith("/background.js")
        ]
        for cand in candidates:
            try:
                res = call_on_target(
                    cdp,
                    cand["targetId"],
                    "Runtime.evaluate",
                    {"expression": "Boolean(globalThis.__cdpTabGroups)", "returnByValue": True},
                )
                if res.get("result", {}).get("value") is True:
                    return cand["targetId"]
            except Exception:
                continue
        return None

    sw_id = scan()
    if sw_id:
        return sw_id

    # Activate a tab to trigger chrome.tabs.onActivated and wake the MV3 Service Worker.
    target_to_wake = wake_target_id
    if not target_to_wake:
        pages = [t for t in cdp.call("Target.getTargets").get("targetInfos", []) if t.get("type") == "page"]
        if pages:
            target_to_wake = pages[0]["targetId"]

    if target_to_wake:
        try:
            cdp.call("Target.activateTarget", {"targetId": target_to_wake})
        except Exception:
            pass
        for _ in range(8):
            time.sleep(0.25)
            sw_id = scan()
            if sw_id:
                return sw_id

    ext_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "extension")
    raise RuntimeError(
        "Extensão 'CDP Agent Tab Groups' não encontrada no Chrome.\n"
        f"Carregue a pasta '{ext_dir}' em chrome://extensions "
        "(ative o 'Modo do desenvolvedor' -> 'Carregar sem compactação') e tente novamente."
    )


def call_extension(
    cdp: CDPClient | DaemonCDPClient,
    fn_name: str,
    payload: dict[str, Any] | None = None,
    wake_target_id: str | None = None,
) -> Any:
    sw_id = find_extension_service_worker(cdp, wake_target_id=wake_target_id)
    arg_json = json.dumps(payload or {}, ensure_ascii=False)
    expr = f"globalThis.__cdpTabGroups.{fn_name}({arg_json})"
    res = call_on_target(
        cdp,
        sw_id,
        "Runtime.evaluate",
        {"expression": expr, "returnByValue": True, "awaitPromise": True},
    )
    if "exceptionDetails" in res:
        raise RuntimeError(f"Extension error in {fn_name}: {res['exceptionDetails']}")
    return res.get("result", {}).get("value")


def handle_daemon_command(args: argparse.Namespace):
    port = args.daemon_port
    if args.daemon_cmd == "status":
        info = probe_daemon(port)
        if info:
            print(json.dumps({"running": True, "port": port, **info}, ensure_ascii=False))
        else:
            print(json.dumps({"running": False, "port": port}, ensure_ascii=False))
            sys.exit(1)

    elif args.daemon_cmd == "stop":
        info = probe_daemon(port)
        if not info:
            print(f"Daemon não está rodando na porta {port}.")
            return
        client = DaemonCDPClient(DEFAULT_DAEMON_HOST, port, timeout=5.0)
        client.call("__shutdown")
        print(f"Daemon na porta {port} finalizado.")

    elif args.daemon_cmd == "run":
        daemon = CDPDaemon(DEFAULT_DAEMON_HOST, port)
        daemon.serve_forever()

    elif args.daemon_cmd == "start":
        existing = probe_daemon(port)
        if existing:
            print(f"Daemon já está ativo na porta {port} (PID {existing['pid']}).")
            return
        cmd = [sys.executable, os.path.abspath(__file__), "--daemon-port", str(port), "daemon", "run"]
        popen_kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        if os.name == "nt":
            creationflags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
            popen_kwargs["creationflags"] = creationflags
        else:
            popen_kwargs["start_new_session"] = True

        proc = subprocess.Popen(cmd, **popen_kwargs)
        print("Aguardando conexão com o Chrome (se aparecer o aviso, clique em Permitir/Allow uma única vez)...", flush=True)
        deadline = time.time() + 60.0
        while time.time() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(
                    "O daemon encerrou antes de conectar. Verifique se o Chrome 144+ está aberto "
                    "com depuração remota ativa em chrome://inspect/#remote-debugging."
                )
            info = probe_daemon(port, timeout=0.4)
            if info:
                print(
                    f"Daemon conectado na porta {port} (PID {info['pid']}, Chrome porta {info['chromePort']}). "
                    "Próximos comandos não pedirão aprovação novamente."
                )
                return
            time.sleep(0.4)
        raise TimeoutError("Tempo esgotado aguardando aprovação no Chrome (60s).")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Chrome CDP helper (pure Python)")
    parser.add_argument(
        "--daemon-port",
        type=int,
        default=DEFAULT_DAEMON_PORT,
        help=f"Porta local do daemon persistente (padrão: {DEFAULT_DAEMON_PORT})",
    )
    parser.add_argument(
        "--direct",
        action="store_true",
        help="Conectar diretamente ao Chrome ignorando o daemon local",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    # Daemon commands
    p_daemon = sub.add_parser("daemon", help="Gerenciar daemon persistente (aprovação única no Chrome)")
    dsub = p_daemon.add_subparsers(dest="daemon_cmd", required=True)
    dsub.add_parser("start", help="Iniciar daemon em segundo plano")
    dsub.add_parser("stop", help="Parar daemon em execução")
    dsub.add_parser("status", help="Verificar status do daemon")
    dsub.add_parser("run", help="Executar daemon em primeiro plano")

    # Tab listing & navigation
    sub.add_parser("list", help="Listar abas abertas")

    p_open = sub.add_parser("open", help="Abrir URL ou focar aba existente")
    p_open.add_argument("url")
    p_open.add_argument("--group", help="Agrupar a aba em um Tab Group com este nome (ex: 'PowerApps Dev')")
    p_open.add_argument("--color", choices=VALID_GROUP_COLORS, default="blue", help="Cor do Tab Group")
    p_open.add_argument("--cursor", action="store_true", help="Exibir ponteiro visual do agente na aba")
    p_open.add_argument("--label", help="Texto da etiqueta do ponteiro (padrão: nome do grupo ou 'Agente operando')")

    p_nav = sub.add_parser("navigate", help="Navegar uma aba existente para outra URL")
    p_nav.add_argument("target", help="targetId ou trecho da URL/título")
    p_nav.add_argument("url")
    p_nav.add_argument("--cursor", action="store_true", help="Manter ponteiro visual do agente após navegar")
    p_nav.add_argument("--label", help="Texto da etiqueta do ponteiro")

    p_eval = sub.add_parser("eval", help="Executar expressão JavaScript em uma aba")
    p_eval.add_argument("target", help="targetId ou trecho da URL/título")
    p_eval.add_argument("expression")

    p_shot = sub.add_parser("screenshot", help="Salvar screenshot PNG de uma aba")
    p_shot.add_argument("target", help="targetId ou trecho da URL/título")
    p_shot.add_argument("output", help="Caminho do arquivo PNG de saída")

    # Cursor overlay commands
    p_cursor = sub.add_parser("cursor", help="Controlar o ponteiro visual do agente na tela")
    csub = p_cursor.add_subparsers(dest="cursor_cmd", required=True)

    pc_show = csub.add_parser("show", help="Exibir ponteiro visual na aba")
    pc_show.add_argument("target")
    pc_show.add_argument("--label", default="Agente operando")
    pc_show.add_argument("--x", type=float, default=160.0)
    pc_show.add_argument("--y", type=float, default=160.0)
    pc_show.add_argument("--persist", action="store_true", help="Persistir ponteiro automaticamente em navegações")

    pc_move = csub.add_parser("move", help="Mover ponteiro visual para (x, y)")
    pc_move.add_argument("target")
    pc_move.add_argument("x", type=float)
    pc_move.add_argument("y", type=float)
    pc_move.add_argument("--label")

    pc_click = csub.add_parser("click", help="Animação visual de clique em (x, y)")
    pc_click.add_argument("target")
    pc_click.add_argument("x", type=float)
    pc_click.add_argument("y", type=float)
    pc_click.add_argument("--label")

    pc_hide = csub.add_parser("hide", help="Ocultar ponteiro visual da aba")
    pc_hide.add_argument("target")

    # Interaction commands (with visual cursor)
    p_click = sub.add_parser("click", help="Clicar em coordenadas ou seletor CSS (com ponteiro visual)")
    p_click.add_argument("target")
    p_click.add_argument("--x", type=float)
    p_click.add_argument("--y", type=float)
    p_click.add_argument("--selector", help="Seletor CSS do elemento a clicar")
    p_click.add_argument("--label", default="Agente operando")
    p_click.add_argument("--no-cursor", action="store_true", help="Não exibir ponteiro visual")

    p_type = sub.add_parser("type", help="Digitar texto na aba (opcionalmente clicando em um seletor antes)")
    p_type.add_argument("target")
    p_type.add_argument("text")
    p_type.add_argument("--selector", help="Seletor CSS do campo a focar antes de digitar")
    p_type.add_argument("--label", default="Agente operando")
    p_type.add_argument("--no-cursor", action="store_true", help="Não exibir ponteiro visual")

    # Tab group commands (via MV3 extension)
    p_group = sub.add_parser("group", help="Agrupar uma aba em um Tab Group nomeado (ex: 'PowerApps Dev')")
    p_group.add_argument("target", help="targetId ou trecho da URL/título")
    p_group.add_argument("group_title", help="Nome do grupo de abas")
    p_group.add_argument("--color", choices=VALID_GROUP_COLORS, default="blue")

    p_ungroup = sub.add_parser("ungroup", help="Remover uma aba do seu Tab Group")
    p_ungroup.add_argument("target", help="targetId ou trecho da URL/título")

    sub.add_parser("groups", help="Listar todos os Tab Groups abertos no Chrome")

    p_rename = sub.add_parser("rename-group", help="Renomear/recolorir um Tab Group existente")
    p_rename.add_argument("current_title")
    p_rename.add_argument("new_title")
    p_rename.add_argument("--color", choices=VALID_GROUP_COLORS)

    return parser


def main():
    parser = build_parser()
    args = parser.parse_args()

    if args.cmd == "daemon":
        handle_daemon_command(args)
        return

    cdp = connect_cdp(daemon_port=args.daemon_port, direct=args.direct)
    try:
        if args.cmd == "list":
            targets = cdp.call("Target.getTargets").get("targetInfos", [])
            pages = [t for t in targets if t.get("type") == "page"]
            for p in pages:
                print(f"[{p['targetId']}] {p.get('title', '')} -> {p.get('url', '')}")

        elif args.cmd == "open":
            targets = cdp.call("Target.getTargets").get("targetInfos", [])
            pages = [t for t in targets if t.get("type") == "page"]
            existing = next((p for p in pages if args.url.lower() in p.get("url", "").lower()), None)
            if existing:
                target_id = existing["targetId"]
                target_url = existing.get("url", args.url)
                cdp.call("Target.activateTarget", {"targetId": target_id})
                print(f"Activated: [{target_id}] {target_url}")
            else:
                res = cdp.call("Target.createTarget", {"url": args.url})
                target_id = res["targetId"]
                target_url = args.url
                cdp.call("Target.activateTarget", {"targetId": target_id})
                print(f"Opened: [{target_id}] {args.url}")

            if args.group:
                grp = call_extension(
                    cdp,
                    "groupTab",
                    {"url": target_url, "groupTitle": args.group, "color": args.color},
                    wake_target_id=target_id,
                )
                print(f"Grouped: {json.dumps(grp, ensure_ascii=False)}")

            if args.cursor:
                label = args.label or args.group or "Agente operando"
                run_cursor_action(cdp, target_id, "show", label=label, x=160, y=160, persist=True)
                print(f"Cursor active: '{label}'")

        elif args.cmd == "navigate":
            t = find_target(cdp, args.target)
            tid = t["targetId"]
            call_on_target(cdp, tid, "Page.enable")
            if args.cursor:
                run_cursor_action(cdp, tid, "show", label=args.label or "Agente operando", persist=True)
            res = call_on_target(cdp, tid, "Page.navigate", {"url": args.url})
            print(json.dumps(res, ensure_ascii=False))

        elif args.cmd == "eval":
            t = find_target(cdp, args.target)
            res = call_on_target(
                cdp,
                t["targetId"],
                "Runtime.evaluate",
                {"expression": args.expression, "returnByValue": True, "awaitPromise": True},
            )
            print(json.dumps(res, indent=2, ensure_ascii=False))

        elif args.cmd == "screenshot":
            t = find_target(cdp, args.target)
            cdp.call("Target.activateTarget", {"targetId": t["targetId"]})
            res = call_on_target(cdp, t["targetId"], "Page.captureScreenshot", {"format": "png"})
            with open(args.output, "wb") as f:
                f.write(base64.b64decode(res["data"]))
            print(f"Saved screenshot to {args.output}")

        elif args.cmd == "cursor":
            t = find_target(cdp, args.target)
            tid = t["targetId"]
            if args.cursor_cmd == "show":
                res = run_cursor_action(cdp, tid, "show", label=args.label, x=args.x, y=args.y, persist=args.persist)
            elif args.cursor_cmd == "move":
                res = run_cursor_action(cdp, tid, "move", label=args.label, x=args.x, y=args.y)
            elif args.cursor_cmd == "click":
                res = run_cursor_action(cdp, tid, "click", label=args.label, x=args.x, y=args.y)
            elif args.cursor_cmd == "hide":
                res = run_cursor_action(cdp, tid, "hide")
            else:
                raise ValueError(f"Unknown cursor command: {args.cursor_cmd}")
            print(json.dumps(res.get("result", {}).get("value", {}), ensure_ascii=False))

        elif args.cmd == "click":
            t = find_target(cdp, args.target)
            tid = t["targetId"]
            cdp.call("Target.activateTarget", {"targetId": tid})
            if args.selector:
                x, y = resolve_selector_center(cdp, tid, args.selector)
            elif args.x is not None and args.y is not None:
                x, y = args.x, args.y
            else:
                raise ValueError("Informe --selector ou ambos --x e --y.")
            if not args.no_cursor:
                run_cursor_action(cdp, tid, "click", label=args.label, x=x, y=y)
                time.sleep(0.18)
            dispatch_real_click(cdp, tid, x, y)
            print(json.dumps({"clicked": True, "x": x, "y": y}, ensure_ascii=False))

        elif args.cmd == "type":
            t = find_target(cdp, args.target)
            tid = t["targetId"]
            cdp.call("Target.activateTarget", {"targetId": tid})
            if args.selector:
                x, y = resolve_selector_center(cdp, tid, args.selector)
                if not args.no_cursor:
                    run_cursor_action(cdp, tid, "click", label=args.label, x=x, y=y)
                    time.sleep(0.18)
                dispatch_real_click(cdp, tid, x, y)
                time.sleep(0.08)
            call_on_target(cdp, tid, "Input.insertText", {"text": args.text})
            print(json.dumps({"typed": True, "length": len(args.text)}, ensure_ascii=False))

        elif args.cmd == "group":
            t = find_target(cdp, args.target)
            res = call_extension(
                cdp,
                "groupTab",
                {"url": t.get("url", ""), "title": t.get("title", ""), "groupTitle": args.group_title, "color": args.color},
                wake_target_id=t["targetId"],
            )
            print(json.dumps(res, indent=2, ensure_ascii=False))

        elif args.cmd == "ungroup":
            t = find_target(cdp, args.target)
            res = call_extension(
                cdp,
                "ungroupTab",
                {"url": t.get("url", ""), "title": t.get("title", "")},
                wake_target_id=t["targetId"],
            )
            print(json.dumps(res, indent=2, ensure_ascii=False))

        elif args.cmd == "groups":
            res = call_extension(cdp, "listGroups")
            print(json.dumps(res, indent=2, ensure_ascii=False))

        elif args.cmd == "rename-group":
            res = call_extension(
                cdp,
                "renameGroup",
                {"currentTitle": args.current_title, "newTitle": args.new_title, "color": args.color},
            )
            print(json.dumps(res, indent=2, ensure_ascii=False))
    finally:
        cdp.close()


if __name__ == "__main__":
    main()
