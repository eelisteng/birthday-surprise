#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
极简 Chrome DevTools Protocol 客户端（仅标准库），用于验证页面在真实浏览器里的
异步行为：音频解码、逐帧动画、点击流程、JS 异常。

用法：
  python3 tools/cdp_eval.py <url> "<js-expression-or-path-to-js-file>"

表达式可以是一个 async IIFE；awaitPromise 会等它完成，并把 returnByValue 的
结果连同期间捕获到的 JS 异常 / console error 一起以 JSON 打印。
"""

import base64
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.request

CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"


def http_json(url, method="GET"):
    req = urllib.request.Request(url, method=method)
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read().decode())


class WS:
    def __init__(self, url):
        rest = url.split("://", 1)[1]
        hostport, path = rest.split("/", 1)
        host, port = hostport.split(":")
        self.sock = socket.create_connection((host, int(port)), timeout=40)
        self.buf = b""
        key = base64.b64encode(os.urandom(16)).decode()
        req = ("GET /%s HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\n"
               "Connection: Upgrade\r\nSec-WebSocket-Key: %s\r\n"
               "Sec-WebSocket-Version: 13\r\n\r\n" % (path, hostport, key))
        self.sock.sendall(req.encode())
        while b"\r\n\r\n" not in self.buf:
            self.buf += self.sock.recv(4096)
        head, self.buf = self.buf.split(b"\r\n\r\n", 1)
        if b"101" not in head.split(b"\r\n", 1)[0]:
            raise RuntimeError("WebSocket handshake failed: " + head[:200].decode(errors="replace"))

    def _read(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise EOFError("WebSocket closed")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def send(self, obj):
        data = json.dumps(obj).encode()
        mask = os.urandom(4)
        n = len(data)
        h = bytearray([0x81])
        if n < 126:
            h.append(0x80 | n)
        elif n < 65536:
            h.append(0x80 | 126)
            h += struct.pack(">H", n)
        else:
            h.append(0x80 | 127)
            h += struct.pack(">Q", n)
        h += mask
        self.sock.sendall(bytes(h) + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def recv(self):
        while True:
            head = self._read(2)
            fin, op = head[0] & 0x80, head[0] & 0x0F
            ln = head[1] & 0x7F
            if ln == 126:
                ln = struct.unpack(">H", self._read(2))[0]
            elif ln == 127:
                ln = struct.unpack(">Q", self._read(8))[0]
            payload = self._read(ln)
            if op == 0x8:
                raise EOFError("WebSocket closed by peer")
            if op in (0x1, 0x2):
                while not fin:
                    h2 = self._read(2)
                    fin, l2 = h2[0] & 0x80, h2[1] & 0x7F
                    if l2 == 126:
                        l2 = struct.unpack(">H", self._read(2))[0]
                    elif l2 == 127:
                        l2 = struct.unpack(">Q", self._read(8))[0]
                    payload += self._read(l2)
                return json.loads(payload.decode(errors="replace"))
            # ping / pong / close 之外的事件帧一律跳过


def main():
    if len(sys.argv) < 3:
        print(__doc__)
        sys.exit(2)
    url, expr_arg = sys.argv[1], sys.argv[2]
    expr = open(expr_arg, encoding="utf-8").read() if os.path.isfile(expr_arg) else expr_arg

    tmp = tempfile.mkdtemp(prefix="cdp-chrome-")
    proc = subprocess.Popen(
        [CHROME, "--headless=new", "--disable-gpu", "--no-sandbox",
         "--allow-file-access-from-files", "--autoplay-policy=no-user-gesture-required",
         "--no-first-run", "--disable-extensions", "--mute-audio",
         # 无头模式下页面可能被判为后台而暂停 rAF / 定时器，导致烟花粒子不推进
         "--disable-background-timer-throttling", "--disable-renderer-backgrounding",
         "--disable-backgrounding-occluded-windows", "--window-size=430,760",
         "--user-data-dir=" + tmp, "--remote-debugging-port=0", "about:blank"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        port_file = os.path.join(tmp, "DevToolsActivePort")
        for _ in range(100):
            if os.path.exists(port_file):
                break
            time.sleep(0.1)
        else:
            raise RuntimeError("Chrome did not start")
        port = int(open(port_file).readline().strip())

        targets = []
        for _ in range(50):
            targets = http_json("http://127.0.0.1:%d/json/list" % port)
            if any(t.get("type") == "page" for t in targets):
                break
            time.sleep(0.1)
        ws_url = next(t["webSocketDebuggerUrl"] for t in targets if t.get("type") == "page")
        ws = WS(ws_url)

        for i, method in enumerate(("Runtime.enable", "Log.enable", "Page.enable"), 1):
            ws.send({"id": i, "method": method})
        ws.send({"id": 10, "method": "Page.navigate", "params": {"url": url}})

        errors = []
        loaded = False
        deadline = time.time() + 25
        while time.time() < deadline and not loaded:
            msg = ws.recv()
            if msg.get("method") == "Page.loadEventFired":
                loaded = True
            collect_error(msg, errors)

        time.sleep(0.4)  # 让页面初始化脚本跑完
        ws.send({"id": 100, "method": "Runtime.evaluate", "params": {
            "expression": expr, "awaitPromise": True, "returnByValue": True}})

        result = None
        deadline = time.time() + 90
        while time.time() < deadline:
            msg = ws.recv()
            collect_error(msg, errors)
            if msg.get("id") == 100:
                r = msg.get("result", {})
                if "exceptionDetails" in r:
                    errors.append("EVAL: " + json.dumps(r["exceptionDetails"])[:400])
                result = r.get("result", {}).get("value")
                break
        print(json.dumps({"result": result, "errors": errors}, ensure_ascii=False, indent=2))
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        shutil.rmtree(tmp, ignore_errors=True)


def collect_error(msg, errors):
    m = msg.get("method")
    if m == "Runtime.exceptionThrown":
        d = msg["params"]["exceptionDetails"]
        errors.append("JS: " + str(d.get("text", "")) + " " +
                      str(d.get("exception", {}).get("description", ""))[:300])
    elif m == "Log.entryAdded":
        e = msg["params"]["entry"]
        if e.get("level") in ("error", "warning"):
            errors.append("LOG[%s]: %s" % (e.get("level"), e.get("text", "")[:300]))
    elif m == "Runtime.consoleAPICalled" and msg["params"].get("type") == "error":
        errors.append("CONSOLE: " + " ".join(str(a.get("value", "")) for a in msg["params"]["args"])[:300])


if __name__ == "__main__":
    main()
