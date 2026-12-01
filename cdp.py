"""Zero-dependency Chrome DevTools Protocol (CDP) CLI helper for Chrome 144+ DevToolsActivePort."""

import argparse
import base64
import json
import os
import socket
import struct
import sys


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
    def __init__(self, host: str, port: int, path: str, timeout: float = 60.0):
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
        self.sock.sendall(bytes(header) + masked)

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

    def call(self, method: str, params: dict | None = None, session_id: str | None = None) -> dict:
        self.msg_id += 1
        cid = self.msg_id
        msg: dict = {"id": cid, "method": method, "params": params or {}}
        if session_id:
            msg["sessionId"] = session_id
        self._send_frame(json.dumps(msg).encode("utf-8"))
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
        self.sock.close()


def find_target(cdp: CDPClient, query: str) -> dict:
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


def main():
    parser = argparse.ArgumentParser(description="Chrome CDP helper (pure Python)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list", help="List open page tabs")

    p_open = sub.add_parser("open", help="Open URL or activate matching tab")
    p_open.add_argument("url")

    p_nav = sub.add_parser("navigate", help="Navigate an existing tab to a URL")
    p_nav.add_argument("target", help="targetId or substring of URL/title")
    p_nav.add_argument("url")

    p_eval = sub.add_parser("eval", help="Evaluate JS expression on a tab")
    p_eval.add_argument("target", help="targetId or substring of URL/title")
    p_eval.add_argument("expression")

    p_shot = sub.add_parser("screenshot", help="Save PNG screenshot of a tab")
    p_shot.add_argument("target", help="targetId or substring of URL/title")
    p_shot.add_argument("output", help="Output PNG file path")

    args = parser.parse_args()
    port, path = read_devtools_active_port()
    cdp = CDPClient("127.0.0.1", port, path)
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
                cdp.call("Target.activateTarget", {"targetId": existing["targetId"]})
                print(f"Activated: [{existing['targetId']}] {existing.get('url')}")
            else:
                res = cdp.call("Target.createTarget", {"url": args.url})
                cdp.call("Target.activateTarget", {"targetId": res["targetId"]})
                print(f"Opened: [{res['targetId']}] {args.url}")

        elif args.cmd == "navigate":
            t = find_target(cdp, args.target)
            sid = cdp.call("Target.attachToTarget", {"targetId": t["targetId"], "flatten": True})["sessionId"]
            cdp.call("Page.enable", session_id=sid)
            res = cdp.call("Page.navigate", {"url": args.url}, session_id=sid)
            print(json.dumps(res, ensure_ascii=False))

        elif args.cmd == "eval":
            t = find_target(cdp, args.target)
            sid = cdp.call("Target.attachToTarget", {"targetId": t["targetId"], "flatten": True})["sessionId"]
            res = cdp.call(
                "Runtime.evaluate",
                {"expression": args.expression, "returnByValue": True, "awaitPromise": True},
                session_id=sid,
            )
            print(json.dumps(res, indent=2, ensure_ascii=False))

        elif args.cmd == "screenshot":
            t = find_target(cdp, args.target)
            cdp.call("Target.activateTarget", {"targetId": t["targetId"]})
            sid = cdp.call("Target.attachToTarget", {"targetId": t["targetId"], "flatten": True})["sessionId"]
            res = cdp.call("Page.captureScreenshot", {"format": "png"}, session_id=sid)
            with open(args.output, "wb") as f:
                f.write(base64.b64decode(res["data"]))
            print(f"Saved screenshot to {args.output}")
    finally:
        cdp.close()


if __name__ == "__main__":
    main()
