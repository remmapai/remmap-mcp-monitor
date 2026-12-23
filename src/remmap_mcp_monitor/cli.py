"""Command-line interface for remmap-mcp-monitor.

Exit codes: 0 healthy, 1 degraded or failed, 2 configuration/usage error.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone

from . import __version__
from .net import BlockedTarget, ConfigError, TransportError, request, validate_url
from .probe import probe

ENV_PREFIX = "env:"


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        print(f"{self.prog}: error: {message}", file=sys.stderr)
        raise SystemExit(2)


def _resolve_secret(value):
    """Values written as env:NAME are read from the environment (keeps secrets out of files)."""
    if isinstance(value, str) and value.startswith(ENV_PREFIX):
        name = value[len(ENV_PREFIX):]
        if name not in os.environ:
            raise ConfigError(f"environment variable {name} is not set")
        return os.environ[name]
    return value


def _num(value, label, integer=False):
    if value is None or value == "":
        return None
    try:
        n = int(value) if integer else float(value)
    except (TypeError, ValueError):
        raise ConfigError(f"{label} must be a number")
    if n < 0:
        raise ConfigError(f"{label} must be >= 0")
    return n


def _headers_from_list(items):
    out = {}
    for item in items or []:
        if ":" not in item:
            raise ConfigError("--header must be in 'Name: value' form")
        k, v = item.split(":", 1)
        out[k.strip()] = _resolve_secret(v.strip())
    return out


def _bool(value, default=False):
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    v = str(value).strip().lower()
    if v in ("1", "true", "yes", "on"):
        return True
    if v in ("0", "false", "no", "off"):
        return False
    raise ConfigError(f"expected true/false, got {value!r}")


def _parse_args_json(value, label):
    if value is None or value == "":
        return {}
    if isinstance(value, dict):
        return value
    try:
        obj = json.loads(value)
    except ValueError:
        raise ConfigError(f"{label} must be a JSON object")
    if not isinstance(obj, dict):
        raise ConfigError(f"{label} must be a JSON object")
    return obj


def load_config(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            cfg = json.load(fh)
    except FileNotFoundError:
        raise ConfigError(f"config file not found: {path}")
    except (OSError, ValueError) as exc:
        raise ConfigError(f"config file is not valid JSON: {type(exc).__name__}")
    if isinstance(cfg, list):
        cfg = {"servers": cfg}
    if not isinstance(cfg, dict) or not isinstance(cfg.get("servers"), list) or not cfg["servers"]:
        raise ConfigError("config must contain a non-empty 'servers' list")
    return cfg


def build_targets(args) -> tuple:
    """Return (targets, webhook_url)."""
    cli_headers = _headers_from_list(args.header)
    targets = []
    webhook = args.webhook_url
    if args.config:
        cfg = load_config(args.config)
        defaults = cfg.get("defaults") or {}
        if not isinstance(defaults, dict):
            raise ConfigError("'defaults' must be an object")
        webhook = webhook or cfg.get("webhook_url")
        for i, srv in enumerate(cfg["servers"]):
            if not isinstance(srv, dict) or not srv.get("url"):
                raise ConfigError(f"servers[{i}] needs a 'url'")
            merged = dict(defaults)
            merged.update(srv)
            targets.append(_target_from(merged, args, cli_headers))
    if args.url:
        merged = {
            "url": args.url,
            "expect_tools": args.expect_tool,
            "call_tool": args.call_tool,
            "call_args": args.call_args,
            "assert_json_path": args.assert_json_path,
            "assert_equals": args.assert_equals,
            "assert_contains": args.assert_contains,
            "assert_not_error": args.assert_not_error,
            "max_latency_ms": args.max_latency_ms,
            "timeout_ms": args.timeout_ms,
        }
        targets.append(_target_from(merged, args, cli_headers, cli=True))
    if not targets:
        raise ConfigError("give an MCP server URL or --config mcp-monitor.json")
    return targets, _resolve_secret(webhook) if webhook else None


def _target_from(src: dict, args, cli_headers: dict, cli: bool = False) -> dict:
    expect = src.get("expect_tools", src.get("expect_tool")) or []
    if isinstance(expect, str):
        expect = [e.strip() for e in expect.split(",") if e.strip()]
    if not isinstance(expect, list):
        raise ConfigError("expect_tools must be a list")
    if not cli and args.expect_tool:
        expect = list(expect) + list(args.expect_tool)
    headers = {}
    raw_headers = src.get("headers") or {}
    if not isinstance(raw_headers, dict):
        raise ConfigError("headers must be an object")
    for k, v in raw_headers.items():
        headers[str(k)] = _resolve_secret(str(v))
    headers.update(cli_headers)
    max_latency = src.get("max_latency_ms")
    if not cli and max_latency is None:
        max_latency = args.max_latency_ms
    timeout = src.get("timeout_ms")
    if timeout is None:
        timeout = args.timeout_ms
    not_error = src.get("assert_not_error", False)
    if not cli and args.assert_not_error:
        not_error = True
    url = str(src["url"])
    # Validate syntax early so bad URLs are usage errors (exit 2), not probe failures.
    from urllib.parse import urlsplit
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ConfigError(f"invalid MCP server URL: {url}")
    return {
        "name": src.get("name") or url,
        "url": url,
        "headers": headers,
        "expect_tools": [str(e) for e in expect],
        "call_tool": src.get("call_tool") or None,
        "call_args": _parse_args_json(src.get("call_args"), "call_args"),
        "assert_json_path": src.get("assert_json_path") or None,
        "assert_equals": None if src.get("assert_equals") is None else str(src["assert_equals"]),
        "assert_contains": None if src.get("assert_contains") is None else str(src["assert_contains"]),
        "assert_not_error": _bool(not_error),
        "max_latency_ms": _num(max_latency, "max_latency_ms"),
        "timeout_ms": _num(timeout, "timeout_ms") or 10000,
        "allow_localhost": bool(args.allow_localhost),
    }


def summarize(results: list) -> dict:
    counts = {"healthy": 0, "degraded": 0, "failed": 0}
    for r in results:
        counts[r["status"]] += 1
    if counts["failed"]:
        status = "failed"
    elif counts["degraded"]:
        status = "degraded"
    else:
        status = "healthy"
    return {"status": status, "total": len(results), **counts}


def render_text(report: dict) -> str:
    lines = []
    for r in report["results"]:
        mark = {"healthy": "OK", "degraded": "DEGRADED", "failed": "FAIL"}[r["status"]]
        lines.append(f"[{mark}] {r['name']} ({r['url']}) {r['latency_ms']} ms")
        for st in r["steps"]:
            lines.append(f"    {'ok ' if st['ok'] else 'ERR'} {st['name']}: {st['detail']} ({st['latency_ms']} ms)")
        for c in r["checks"]:
            lines.append(f"    {'ok ' if c['ok'] else 'ERR'} {c['name']}: {c['detail']}")
        for e in r["errors"]:
            lines.append(f"    -> {e}")
    s = report["summary"]
    lines.append(f"Summary: {s['status']} ({s['healthy']} healthy, {s['degraded']} degraded, {s['failed']} failed of {s['total']})")
    if report.get("webhook"):
        lines.append(f"Webhook: {report['webhook']}")
    return chr(10).join(lines) + chr(10)


def _md(text) -> str:
    return str(text).replace("|", "/").replace(chr(10), " ")


def render_markdown(report: dict) -> str:
    s = report["summary"]
    lines = ["# RemMap MCP Monitor", "",
             f"**Status:** {s['status']} ({s['healthy']} healthy, {s['degraded']} degraded, {s['failed']} failed of {s['total']})  ",
             f"**Checked:** {report['checked_at']}", "",
             "| Server | Status | Latency (ms) | Limit (ms) | Details |", "|---|---|---|---|---|"]
    for r in report["results"]:
        details = "; ".join(r["errors"]) or "all checks passed"
        lines.append(f"| {_md(r['name'])} | {r['status']} | {r['latency_ms']} | {r['max_latency_ms'] if r['max_latency_ms'] is not None else '-'} | {_md(details)} |")
    if report.get("webhook"):
        lines += ["", f"Webhook: {report['webhook']}"]
    return chr(10).join(lines) + chr(10)


def send_webhook(url: str, report: dict, allow_localhost: bool) -> str:
    bad = [r for r in report["results"] if r["status"] != "healthy"]
    lines = [f"RemMap MCP Monitor: {report['summary']['status']} ({len(bad)} of {len(report['results'])} server(s) not healthy)"]
    for r in bad:
        lines.append(f"- {r['name']}: {r['status']} ({'; '.join(r['errors']) or 'check failed'})")
    text = chr(10).join(lines)
    payload = {
        "text": text,       # Slack incoming webhooks
        "content": text,    # Discord webhooks
        "source": "remmap-mcp-monitor",
        "version": __version__,
        "status": report["summary"]["status"],
        "checked_at": report["checked_at"],
        "summary": report["summary"],
        "results": [{k: r.get(k) for k in ("name", "url", "status", "latency_ms", "max_latency_ms", "errors")} for r in bad],
    }
    try:
        resp = request("POST", url, {"Content-Type": "application/json"}, json.dumps(payload).encode(),
                       timeout=10.0, allow_localhost=allow_localhost)
    except BlockedTarget as exc:
        return f"not sent: blocked webhook URL ({exc})"
    except (TransportError, ConfigError) as exc:
        return f"not sent: {exc}"
    if 200 <= resp.status < 300:
        return f"sent (HTTP {resp.status})"
    return f"failed (HTTP {resp.status})"


def make_parser():
    p = _Parser(prog="remmap-mcp-monitor",
                description="Synthetic monitoring and uptime checks for MCP servers (Streamable HTTP, JSON-RPC 2.0).")
    p.add_argument("url", nargs="?", help="MCP server endpoint URL (http or https)")
    p.add_argument("--config", "-c", help="Config file listing several servers (default name: mcp-monitor.json)")
    p.add_argument("--expect-tool", action="append", default=[], metavar="NAME", help="Require a tool to be listed (repeatable)")
    p.add_argument("--call-tool", metavar="NAME", help="Call this read-only tool after tools/list")
    p.add_argument("--call-args", metavar="JSON", help="JSON object of arguments for --call-tool")
    p.add_argument("--assert-json-path", metavar="PATH", help="Require this JSON path in the checked response, e.g. result.content[0].text")
    p.add_argument("--assert-equals", metavar="VALUE", help="Require the value at --assert-json-path (or the whole response) to equal VALUE")
    p.add_argument("--assert-contains", metavar="TEXT", help="Require TEXT inside the value at --assert-json-path (or the whole response)")
    p.add_argument("--assert-not-error", action="store_true", help="Fail if the checked response is a JSON-RPC error or has isError=true")
    p.add_argument("--max-latency-ms", metavar="MS", help="Mark the server degraded when the whole probe takes longer than MS")
    p.add_argument("--timeout-ms", metavar="MS", default=None, help="Per-request timeout (default 10000)")
    p.add_argument("--header", "-H", action="append", default=[], metavar="'Name: value'",
                   help="Extra request header, e.g. 'Authorization: env:MCP_TOKEN' (repeatable)")
    p.add_argument("--webhook-url", help="Send an alert here (Slack, Discord or generic JSON) when any server is not healthy")
    p.add_argument("--allow-localhost", action="store_true", help="Allow loopback targets and webhooks (local testing only)")
    p.add_argument("--format", "-f", choices=("text", "json", "markdown"), default="text")
    p.add_argument("--output", "-o", metavar="FILE", help="Also write the report to FILE")
    p.add_argument("--version", action="version", version=f"remmap-mcp-monitor {__version__}")
    return p


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) == 2 and argv[0] == "--render":
        # Internal: re-render a JSON report (read from stdin) as text or markdown.
        report = json.load(sys.stdin)
        if argv[1] == "markdown":
            sys.stdout.write(render_markdown(report))
        elif argv[1] == "text":
            sys.stdout.write(render_text(report))
        else:
            sys.stdout.write(json.dumps(report, indent=2) + chr(10))
        return 0
    try:
        args = make_parser().parse_args(argv)
    except SystemExit as exc:
        return 0 if exc.code in (0, None) else 2
    try:
        targets, webhook = build_targets(args)
        if webhook:
            from urllib.parse import urlsplit
            if urlsplit(webhook).scheme not in ("http", "https"):
                raise ConfigError("webhook URL must start with http:// or https://")
    except ConfigError as exc:
        print(f"remmap-mcp-monitor: {exc}", file=sys.stderr)
        return 2
    results = [probe(t) for t in targets]
    report = {
        "tool": "remmap-mcp-monitor",
        "version": __version__,
        "checked_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "summary": summarize(results),
        "results": results,
    }
    if webhook and report["summary"]["status"] != "healthy":
        report["webhook"] = send_webhook(webhook, report, bool(args.allow_localhost))
    if args.format == "json":
        out = json.dumps(report, indent=2) + chr(10)
    elif args.format == "markdown":
        out = render_markdown(report)
    else:
        out = render_text(report)
    sys.stdout.write(out)
    if args.output:
        try:
            with open(args.output, "w", encoding="utf-8") as fh:
                fh.write(out)
        except OSError as exc:
            print(f"remmap-mcp-monitor: cannot write output: {exc.strerror}", file=sys.stderr)
            return 2
    return 0 if report["summary"]["status"] == "healthy" else 1


if __name__ == "__main__":
    raise SystemExit(main())
