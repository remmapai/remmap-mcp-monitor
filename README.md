> **Archived — Consolidated into Flagship [remmapai/remmap](https://github.com/remmapai/remmap) (`v0.12.0+`)**
>
> Full rule parity (MMON001-MMON006) now ships directly inside flagship **RemMap** under the modular `ai-security` module via `remmap mcp-monitor` (plus unified `remmap scan` and MCP server tools).
>
> Install flagship RemMap instead:
> ```bash
> pip install remmap
> remmap mcp-monitor .
> ```

---

# RemMap MCP Monitor

[![CI](https://github.com/remmapai/remmap-mcp-monitor/actions/workflows/ci.yml/badge.svg)](https://github.com/remmapai/remmap-mcp-monitor/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![RemMap](https://img.shields.io/badge/RemMap-remmap.com%2Ftools-0b7285.svg)](https://remmap.com/tools)

**More from RemMap:** [Tools](https://remmap.com/tools) · [Threat feed](https://remmap.com/threats) · [Crosswalk drift report](https://remmap.com/reports/crosswalk-drift) · [remmap.com](https://remmap.com)
Synthetic monitoring and uptime checks for [Model Context Protocol](https://modelcontextprotocol.io) servers that use Streamable HTTP (JSON-RPC 2.0). Run it from the command line, from cron, or on a schedule in GitHub Actions. It is a zero-dependency Python 3.10+ tool, and every check runs on your own machine or runner, so no hosted monitoring service is needed.

Each check:

1. Sends the MCP `initialize` handshake and the `initialized` notification.
2. Calls `tools/list` and confirms any tools you expect are present.
3. Optionally calls one read-only tool with `tools/call`.
4. Measures total latency and compares it with a limit.
5. Runs JSON assertions on the response.
6. Exits `0` when everything is healthy, `1` when a server is degraded or failed, and `2` on a configuration or usage error.

## Install

```bash
pip install "git+https://github.com/remmapai/remmap-mcp-monitor@v0.1.0"
remmap-mcp-monitor --version
```

Or run it straight from a checkout:

```bash
git clone https://github.com/remmapai/remmap-mcp-monitor.git
cd remmap-mcp-monitor
PYTHONPATH=src python3 -m remmap_mcp_monitor --help
```

## Usage

```bash
# Handshake + tools/list
remmap-mcp-monitor https://mcp.example.com/mcp

# Require tools, call a read-only tool, and assert on the answer
remmap-mcp-monitor https://mcp.example.com/mcp \
  --expect-tool search --expect-tool ping \
  --call-tool ping --assert-not-error \
  --assert-json-path 'result.content[0].text' --assert-contains pong \
  --max-latency-ms 3000

# Several servers from a config file, Markdown report
remmap-mcp-monitor --config mcp-monitor.json --format markdown --output mcp-monitor-report.md

# Alert a Slack or Discord webhook when something is not healthy
remmap-mcp-monitor --config mcp-monitor.json --webhook-url "$MCP_MONITOR_WEBHOOK"

# Local development server
remmap-mcp-monitor http://localhost:8000/mcp --allow-localhost
```

### Options

| Option | Description |
|---|---|
| `URL` | MCP server endpoint (`http://` or `https://`). |
| `--config, -c FILE` | Check every server listed in a config file. Can be combined with a URL. |
| `--expect-tool NAME` | Fail if `tools/list` does not include this tool. Repeatable. |
| `--call-tool NAME` | Call this tool after `tools/list`. Use read-only tools only. |
| `--call-args JSON` | JSON object of arguments for `--call-tool`. |
| `--assert-json-path PATH` | Require a JSON path in the checked response, for example `result.content[0].text` or `$.result.tools[0].name`. |
| `--assert-equals VALUE` | Require the value at the path (or the whole response) to equal `VALUE`. |
| `--assert-contains TEXT` | Require `TEXT` inside the value at the path (or the whole response). |
| `--assert-not-error` | Fail if the checked response is a JSON-RPC error or has `isError: true`. |
| `--max-latency-ms MS` | Mark the server **degraded** when the whole probe takes longer than `MS`. |
| `--timeout-ms MS` | Per-request timeout (default `10000`). |
| `--header, -H 'Name: value'` | Extra request header. Repeatable. A value of `env:NAME` is read from environment variable `NAME`. |
| `--webhook-url URL` | Send an alert when any server is not healthy. |
| `--allow-localhost` | Allow loopback targets and webhooks, for local testing only. |
| `--format, -f` | `text` (default), `json` or `markdown`. |
| `--output, -o FILE` | Also write the report to a file. |

Assertions apply to the `tools/call` response when `--call-tool` is set, otherwise to the `tools/list` response. Both plain JSON and `text/event-stream` responses are understood, and `Mcp-Session-Id` sessions are kept for the duration of a check.

### Status and exit codes

| Status | Meaning | Exit code |
|---|---|---|
| `healthy` | All steps and checks passed within the latency limit. | `0` |
| `degraded` | All functional checks passed, but latency exceeded `--max-latency-ms`. | `1` |
| `failed` | A step, expected tool or assertion failed, the server returned an HTTP error, or the target was blocked. | `1` |
| configuration error | Bad arguments, invalid URL or unreadable config file. | `2` |

When several servers are checked, the overall status is the worst individual status.

## Config file

`mcp-monitor.json`:

```json
{
  "defaults": {
    "timeout_ms": 10000,
    "max_latency_ms": 3000
  },
  "servers": [
    {
      "name": "docs-mcp",
      "url": "https://mcp.example.com/mcp",
      "expect_tools": ["search", "ping"],
      "call_tool": "ping",
      "assert_not_error": true
    },
    {
      "name": "data-mcp",
      "url": "https://data.example.org/mcp",
      "headers": { "Authorization": "env:MCP_TOKEN" },
      "call_tool": "echo",
      "call_args": { "text": "healthcheck" },
      "assert_json_path": "result.content[0].text",
      "assert_contains": "healthcheck",
      "max_latency_ms": 1500
    }
  ]
}
```

Server keys: `name`, `url`, `headers`, `expect_tools`, `call_tool`, `call_args`, `assert_json_path`, `assert_equals`, `assert_contains`, `assert_not_error`, `max_latency_ms`, `timeout_ms`. A top-level `webhook_url` is also accepted. Keep tokens out of the file by writing header values as `env:NAME`.

## Network safety

By default the monitor only connects to public addresses. It refuses loopback, private, link-local, shared-address, unique-local and other non-public ranges, plus `localhost`, `.local` and similar internal host names. The host is resolved first, every resolved address is checked, and the connection goes to the address that was checked. Redirects are validated the same way, and redirects from `https` to `http` are refused. Webhook URLs get the same checks. Use `--allow-localhost` only when testing a server on the same machine.

Only monitor servers you operate or are authorized to check, and only call tools that are safe to run repeatedly.

## Webhook alerts

When `--webhook-url` is set and any server is degraded or failed, the monitor sends one `POST` with a JSON body. It includes `text` (read by Slack incoming webhooks), `content` (read by Discord webhooks) and structured fields (`status`, `summary`, `results`) for generic receivers. Nothing is sent when every server is healthy. A webhook problem is reported in the output but does not change the exit code.

## GitHub Action

```yaml
name: MCP uptime monitor
on:
  schedule:
    - cron: "*/5 * * * *"   # every 5 minutes; use "0 * * * *" for hourly
  workflow_dispatch:

permissions:
  contents: read

jobs:
  monitor:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: remmapai/remmap-mcp-monitor@v0.1.0
        with:
          config: mcp-monitor.json
          webhook-url: ${{ secrets.MCP_MONITOR_WEBHOOK }}
        env:
          MCP_TOKEN: ${{ secrets.MCP_TOKEN }}
```

A ready-to-copy workflow is in [`examples/scheduled-monitor.yml`](examples/scheduled-monitor.yml). Scheduled workflows only run on the default branch, and GitHub may delay or skip schedules during periods of high load.

### Action inputs

| Input | Default | Description |
|---|---|---|
| `url` | `""` | MCP server endpoint. Use this or `config`. |
| `config` | `""` | Config file listing several servers. |
| `expect-tool` | `""` | Comma-separated tool names that must be listed. |
| `call-tool` | `""` | Read-only tool to call. |
| `call-args` | `""` | JSON object of arguments for `call-tool`. |
| `assert-json-path` | `""` | JSON path that must exist. |
| `assert-equals` | `""` | Expected value at the path. |
| `assert-contains` | `""` | Text that must appear. |
| `assert-not-error` | `false` | Fail on JSON-RPC errors or `isError: true`. |
| `max-latency-ms` | `""` | Latency limit in milliseconds. |
| `timeout-ms` | `10000` | Per-request timeout. |
| `headers` | `""` | Extra headers, one `Name: value` per line. |
| `auth-token` | `""` | Bearer token sent as `Authorization`. Pass it from a secret. |
| `webhook-url` | `""` | Alert webhook. Pass it from a secret. |
| `allow-localhost` | `false` | Allow a server started inside the same workflow. |
| `format` | `markdown` | `text`, `json` or `markdown`. |
| `report-file` | `mcp-monitor-report.md` | Report path. Markdown reports are added to the job summary. |
| `fail-on-unhealthy` | `true` | Fail the job when a server is degraded or failed. |

### Action outputs

| Output | Description |
|---|---|
| `status` | `healthy`, `degraded`, `failed` or `error`. |
| `report-file` | Path of the report written by the run. |

## Cron

```cron
*/5 * * * * cd /opt/mcp-monitor && /usr/bin/python3 -m remmap_mcp_monitor --config mcp-monitor.json --webhook-url "$MCP_MONITOR_WEBHOOK" >> monitor.log 2>&1
```

## Limitations

- Streamable HTTP servers only. The legacy HTTP+SSE transport (a separate GET stream endpoint) and stdio servers are not supported.
- Servers that require OAuth sign-in flows are supported only if you can supply a static header such as a bearer token.

## Development

```bash
python3 -m unittest discover -s tests -p 'test_*.py' -v
```

The tests start a real local mock MCP server over HTTP and cover a healthy handshake and tool call, event-stream responses, redirects, missing tools, assertion passes and failures, tool errors, latency breaches, HTTP errors, loopback and private-address blocking, config files, webhooks and usage errors.

## Links

- RemMap: https://remmap.com
- Source: https://github.com/remmapai/remmap-mcp-monitor
- X: [@remmapai](https://x.com/remmapai)
- Contact: contact@remmap.com

## License

MIT. See [LICENSE](LICENSE).
