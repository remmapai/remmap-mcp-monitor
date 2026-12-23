"""MCP Streamable HTTP synthetic probe: initialize, tools/list, optional tools/call."""
from __future__ import annotations

import json
import time

from . import __version__
from .net import BlockedTarget, ConfigError, TransportError, request

PROTOCOL_VERSION = "2025-06-18"
_MISSING = object()


def _parse_messages(resp) -> list:
    """Return JSON-RPC messages from a JSON or text/event-stream response body."""
    text = resp.body.decode("utf-8", errors="replace").strip()
    if not text:
        return []
    ctype = (resp.header("content-type") or "").lower()
    if "text/event-stream" in ctype or text.startswith(("event:", "data:", ":")):
        msgs = []
        data_lines = []

        def flush():
            if data_lines:
                try:
                    msgs.append(json.loads("\n".join(data_lines)))
                except ValueError:
                    pass
                data_lines.clear()

        for line in text.splitlines() + [""]:
            if line == "":
                flush()
            elif line.startswith("data:"):
                data_lines.append(line[5:].lstrip(" "))
        out = []
        for m in msgs:
            out.extend(m if isinstance(m, list) else [m])
        return out
    try:
        obj = json.loads(text)
    except ValueError:
        return []
    return obj if isinstance(obj, list) else [obj]


def _find_response(msgs: list, req_id):
    for m in msgs:
        if isinstance(m, dict) and m.get("id") == req_id and ("result" in m or "error" in m):
            return m
    return None


def _tokenize_path(path: str) -> list:
    """Split a JSON path into keys and indexes (no regex)."""
    p = path.strip()
    if p.startswith("$"):
        p = p[1:]
    quotes = (chr(39), chr(34))
    tokens, buf, i = [], "", 0
    while i < len(p):
        ch = p[i]
        if ch == ".":
            if buf:
                tokens.append(buf)
                buf = ""
        elif ch == "[":
            if buf:
                tokens.append(buf)
                buf = ""
            j = p.find("]", i)
            if j < 0:
                raise ConfigError("invalid JSON path: " + path)
            inner = p[i + 1:j].strip()
            if len(inner) >= 2 and inner[0] in quotes and inner[-1] == inner[0]:
                tokens.append(inner[1:-1])
            elif inner.lstrip("-").isdigit():
                tokens.append(int(inner))
            elif inner:
                tokens.append(inner)
            else:
                raise ConfigError("invalid JSON path: " + path)
            i = j
        else:
            buf += ch
        i += 1
    if buf:
        tokens.append(buf)
    if not tokens:
        raise ConfigError("empty JSON path")
    return tokens


def json_path_get(doc, path: str):
    """Resolve dotted paths like result.content[0].text or $.result.isError."""
    if not isinstance(path, str) or not path.strip():
        raise ConfigError("empty JSON path")
    cur = doc
    for t in _tokenize_path(path):
        if isinstance(t, int):
            if isinstance(cur, list) and -len(cur) <= t < len(cur):
                cur = cur[t]
            else:
                return _MISSING
        elif isinstance(cur, dict) and t in cur:
            cur = cur[t]
        elif isinstance(cur, list) and t.lstrip("-").isdigit() and -len(cur) <= int(t) < len(cur):
            cur = cur[int(t)]
        else:
            return _MISSING
    return cur


def _as_text(value) -> str:
    return value if isinstance(value, str) else json.dumps(value, sort_keys=True)


class _Session:
    def __init__(self, url, headers, timeout, allow_localhost):
        self.url = url
        self.headers = dict(headers or {})
        self.timeout = timeout
        self.allow_localhost = allow_localhost
        self.session_id = None
        self.protocol = None
        self._id = 0

    def _headers(self):
        h = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        h.update(self.headers)
        if self.session_id:
            h["Mcp-Session-Id"] = self.session_id
        if self.protocol:
            h["MCP-Protocol-Version"] = self.protocol
        return h

    def call(self, method, params=None):
        self._id += 1
        rid = self._id
        payload = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            payload["params"] = params
        resp = request("POST", self.url, self._headers(), json.dumps(payload).encode(),
                       timeout=self.timeout, allow_localhost=self.allow_localhost)
        if getattr(resp, "url", None):
            self.url = resp.url
        if method == "initialize" and resp.header("mcp-session-id"):
            self.session_id = resp.header("mcp-session-id")
        return resp, _find_response(_parse_messages(resp), rid)

    def notify(self, method):
        payload = {"jsonrpc": "2.0", "method": method}
        return request("POST", self.url, self._headers(), json.dumps(payload).encode(),
                       timeout=self.timeout, allow_localhost=self.allow_localhost)


def _step(name, ok, started, detail):
    return {"name": name, "ok": ok, "latency_ms": round((time.monotonic() - started) * 1000, 1), "detail": detail}


def _http_problem(resp):
    if resp.status in (401, 403):
        return f"HTTP {resp.status} (authentication required or denied)"
    return f"HTTP {resp.status}"


def probe(target: dict) -> dict:
    """Run one synthetic check. target keys: name, url, headers, timeout_ms, max_latency_ms,
    expect_tools, call_tool, call_args, assert_json_path, assert_equals, assert_contains,
    assert_not_error, allow_localhost."""
    url = target["url"]
    result = {
        "name": target.get("name") or url,
        "url": url,
        "status": "failed",
        "latency_ms": None,
        "max_latency_ms": target.get("max_latency_ms"),
        "steps": [],
        "checks": [],
        "tools": [],
        "errors": [],
    }
    timeout = float(target.get("timeout_ms") or 10000) / 1000.0
    sess = _Session(url, target.get("headers"), timeout, bool(target.get("allow_localhost")))
    t0 = time.monotonic()
    functional_ok = True

    def fail(msg):
        nonlocal functional_ok
        functional_ok = False
        result["errors"].append(msg)

    try:
        # 1. initialize
        s = time.monotonic()
        resp, msg = sess.call("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "remmap-mcp-monitor", "version": __version__},
        })
        if resp.status >= 400:
            result["steps"].append(_step("initialize", False, s, _http_problem(resp)))
            fail(f"initialize: {_http_problem(resp)}")
            return _finish(result, t0, functional_ok, target)
        if msg is None:
            result["steps"].append(_step("initialize", False, s, "no JSON-RPC response"))
            fail("initialize: no JSON-RPC response (not an MCP Streamable HTTP endpoint?)")
            return _finish(result, t0, functional_ok, target)
        if "error" in msg:
            detail = f"JSON-RPC error {msg['error'].get('code')}"
            result["steps"].append(_step("initialize", False, s, detail))
            fail(f"initialize: {detail}")
            return _finish(result, t0, functional_ok, target)
        init_result = msg.get("result") if isinstance(msg.get("result"), dict) else {}
        sess.protocol = init_result.get("protocolVersion") or PROTOCOL_VERSION
        server = init_result.get("serverInfo") or {}
        result["server"] = {k: server.get(k) for k in ("name", "version") if k in server}
        result["protocol_version"] = sess.protocol
        result["steps"].append(_step("initialize", True, s, f"protocol {sess.protocol}"))

        # 2. notifications/initialized (best effort)
        s = time.monotonic()
        try:
            nresp = sess.notify("notifications/initialized")
            ok = nresp.status < 400
            result["steps"].append(_step("notifications/initialized", ok, s,
                                         f"HTTP {nresp.status}" + ("" if ok else " (ignored)")))
        except TransportError as exc:
            result["steps"].append(_step("notifications/initialized", False, s, f"{exc} (ignored)"))

        # 3. tools/list
        s = time.monotonic()
        resp, msg = sess.call("tools/list", {})
        if resp.status >= 400:
            result["steps"].append(_step("tools/list", False, s, _http_problem(resp)))
            fail(f"tools/list: {_http_problem(resp)}")
            return _finish(result, t0, functional_ok, target)
        if msg is None or "error" in msg:
            detail = "no JSON-RPC response" if msg is None else f"JSON-RPC error {msg['error'].get('code')}"
            result["steps"].append(_step("tools/list", False, s, detail))
            fail(f"tools/list: {detail}")
            return _finish(result, t0, functional_ok, target)
        tools = (msg.get("result") or {}).get("tools")
        if not isinstance(tools, list):
            result["steps"].append(_step("tools/list", False, s, "result.tools missing"))
            fail("tools/list: result.tools missing")
            return _finish(result, t0, functional_ok, target)
        names = [t.get("name") for t in tools if isinstance(t, dict)]
        result["tools"] = names
        result["steps"].append(_step("tools/list", True, s, f"{len(names)} tool(s)"))
        for want in target.get("expect_tools") or []:
            ok = want in names
            result["checks"].append({"name": f"expect-tool {want}", "ok": ok,
                                     "detail": "present" if ok else "missing"})
            if not ok:
                fail(f"expected tool missing: {want}")

        # 4. optional tools/call
        call_msg = None
        if target.get("call_tool"):
            s = time.monotonic()
            args = target.get("call_args") or {}
            resp, call_msg = sess.call("tools/call", {"name": target["call_tool"], "arguments": args})
            if resp.status >= 400:
                result["steps"].append(_step("tools/call", False, s, _http_problem(resp)))
                fail(f"tools/call: {_http_problem(resp)}")
                call_msg = None
            elif call_msg is None:
                result["steps"].append(_step("tools/call", False, s, "no JSON-RPC response"))
                fail("tools/call: no JSON-RPC response")
            else:
                is_err = "error" in call_msg or bool((call_msg.get("result") or {}).get("isError"))
                result["steps"].append(_step("tools/call", True, s,
                                             "returned error" if is_err else "ok"))

        # 5. assertions (on tools/call response if a call was made, else tools/list response)
        subject = call_msg if target.get("call_tool") else msg
        if target.get("assert_not_error"):
            if subject is None:
                ok, detail = False, "no response to check"
            elif "error" in subject:
                ok, detail = False, f"JSON-RPC error {subject['error'].get('code')}"
            elif (subject.get("result") or {}).get("isError"):
                ok, detail = False, "tool result has isError=true"
            else:
                ok, detail = True, "no error"
            result["checks"].append({"name": "assert-not-error", "ok": ok, "detail": detail})
            if not ok:
                fail(f"assert-not-error: {detail}")
        elif target.get("call_tool") and subject is not None and "error" in subject:
            fail(f"tools/call: JSON-RPC error {subject['error'].get('code')}")

        path = target.get("assert_json_path")
        value = _MISSING
        if path:
            value = json_path_get(subject, path) if subject is not None else _MISSING
            ok = value is not _MISSING
            result["checks"].append({"name": f"assert-json-path {path}", "ok": ok,
                                     "detail": "found" if ok else "path not found"})
            if not ok:
                fail(f"assert-json-path: {path} not found")
        if target.get("assert_equals") is not None:
            want = target["assert_equals"]
            if subject is None or (path and value is _MISSING):
                ok = False
            else:
                got = value if path else subject
                ok = _as_text(got) == want or (not isinstance(got, str) and json.dumps(got) == want)
                try:
                    ok = ok or got == json.loads(want)
                except (ValueError, TypeError):
                    pass
            result["checks"].append({"name": "assert-equals", "ok": ok,
                                     "detail": "matched" if ok else "value differs"})
            if not ok:
                fail("assert-equals: value differs from expected")
        if target.get("assert_contains") is not None:
            needle = target["assert_contains"]
            if subject is None or (path and value is _MISSING):
                ok = False
            else:
                hay = _as_text(value) if path else json.dumps(subject)
                ok = needle in hay
            result["checks"].append({"name": "assert-contains", "ok": ok,
                                     "detail": "found" if ok else "substring not found"})
            if not ok:
                fail("assert-contains: substring not found")
    except BlockedTarget as exc:
        result["steps"].append({"name": "target-check", "ok": False, "latency_ms": 0.0, "detail": str(exc)})
        fail(f"blocked target: {exc}")
    except ConfigError as exc:
        fail(f"configuration: {exc}")
    except TransportError as exc:
        fail(str(exc))
    return _finish(result, t0, functional_ok, target)


def _finish(result, t0, functional_ok, target):
    latency = round((time.monotonic() - t0) * 1000, 1)
    result["latency_ms"] = latency
    limit = target.get("max_latency_ms")
    breach = limit is not None and latency > float(limit)
    if limit is not None:
        result["checks"].append({"name": f"max-latency-ms {limit}", "ok": not breach,
                                 "detail": f"{latency} ms"})
    if not functional_ok:
        result["status"] = "failed"
    elif breach:
        result["status"] = "degraded"
        result["errors"].append(f"latency {latency} ms exceeds {limit} ms")
    else:
        result["status"] = "healthy"
    return result
