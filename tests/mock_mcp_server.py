"""Local mock MCP server (Streamable HTTP, JSON-RPC 2.0) for offline tests. Stdlib only.

The URL path selects behavior: /mcp (healthy), /sse (healthy, event-stream replies),
/slow (adds a delay), /http500, /tool-error, /rpc-error, /redirect (307 to /mcp),
/missing (tools/list without 'echo'). /hook records webhook posts.
"""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOOLS = [
    {"name": "echo", "description": "Return the input text.",
     "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}}},
    {"name": "ping", "description": "Health ping.", "inputSchema": {"type": "object"}},
]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _send(self, code, obj=None, ctype="application/json", extra=None, raw=None):
        body = raw if raw is not None else (b"" if obj is None else json.dumps(obj).encode())
        self.send_response(code)
        if body:
            self.send_header("Content-Type", ctype)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _reply(self, mode, obj):
        if mode == "sse":
            raw = ("event: message" + chr(10) + "data: " + json.dumps(obj) + chr(10) + chr(10)).encode()
            return self._send(200, ctype="text/event-stream", raw=raw)
        return self._send(200, obj)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        mode = self.path.strip("/").split("?")[0]
        self.server.requests.append({"path": self.path, "body": body, "headers": dict(self.headers)})
        if mode == "hook":
            self.server.hooks.append(body)
            return self._send(200, {"ok": True})
        if mode == "http500":
            return self._send(500, {"error": "boom"})
        if mode == "redirect":
            return self._send(307, extra={"Location": "/mcp"})
        if "id" not in body:
            return self._send(202)
        rid, method = body.get("id"), body.get("method")
        if mode == "slow":
            time.sleep(0.4)
        if method == "initialize":
            return self._reply(mode, {"jsonrpc": "2.0", "id": rid, "result": {
                "protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                "serverInfo": {"name": "mock-mcp", "version": "1.0"}}})
        if method == "tools/list":
            tools = [t for t in TOOLS if t["name"] != "echo"] if mode == "missing" else TOOLS
            return self._reply(mode, {"jsonrpc": "2.0", "id": rid, "result": {"tools": tools}})
        if method == "tools/call":
            params = body.get("params") or {}
            if mode == "rpc-error" or params.get("name") not in [t["name"] for t in TOOLS]:
                return self._reply(mode, {"jsonrpc": "2.0", "id": rid,
                                          "error": {"code": -32602, "message": "Unknown tool"}})
            if mode == "tool-error":
                return self._reply(mode, {"jsonrpc": "2.0", "id": rid, "result": {
                    "content": [{"type": "text", "text": "upstream unavailable"}], "isError": True}})
            text = (params.get("arguments") or {}).get("text", "pong")
            return self._reply(mode, {"jsonrpc": "2.0", "id": rid, "result": {
                "content": [{"type": "text", "text": text}], "isError": False,
                "structuredContent": {"echoed": text}}})
        return self._reply(mode, {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "no method"}})


def start():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.requests, srv.hooks = [], []
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"
