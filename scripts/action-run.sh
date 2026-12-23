#!/usr/bin/env bash
# Runs remmap-mcp-monitor from the action checkout. Inputs arrive as MM_* env vars.
set -uo pipefail

args=()
# bash 3.2 treats an empty array as unbound under set -u; expand safely below.
[ -n "${MM_URL:-}" ] && args+=("$MM_URL")
[ -n "${MM_CONFIG:-}" ] && args+=(--config "$MM_CONFIG")
if [ -n "${MM_EXPECT_TOOL:-}" ]; then
  IFS=',' read -r -a tools <<< "$MM_EXPECT_TOOL"
  for t in "${tools[@]}"; do
    t="$(printf '%s' "$t" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')"
    [ -n "$t" ] && args+=(--expect-tool "$t")
  done
fi
[ -n "${MM_CALL_TOOL:-}" ] && args+=(--call-tool "$MM_CALL_TOOL")
[ -n "${MM_CALL_ARGS:-}" ] && args+=(--call-args "$MM_CALL_ARGS")
[ -n "${MM_ASSERT_JSON_PATH:-}" ] && args+=(--assert-json-path "$MM_ASSERT_JSON_PATH")
[ -n "${MM_ASSERT_EQUALS:-}" ] && args+=(--assert-equals "$MM_ASSERT_EQUALS")
[ -n "${MM_ASSERT_CONTAINS:-}" ] && args+=(--assert-contains "$MM_ASSERT_CONTAINS")
case "${MM_ASSERT_NOT_ERROR:-false}" in true|TRUE|True|1|yes) args+=(--assert-not-error) ;; esac
[ -n "${MM_MAX_LATENCY_MS:-}" ] && args+=(--max-latency-ms "$MM_MAX_LATENCY_MS")
[ -n "${MM_TIMEOUT_MS:-}" ] && args+=(--timeout-ms "$MM_TIMEOUT_MS")
if [ -n "${MM_HEADERS:-}" ]; then
  while IFS= read -r h; do
    [ -n "$h" ] && args+=(--header "$h")
  done <<< "$MM_HEADERS"
fi
[ -n "${MM_AUTH_TOKEN:-}" ] && args+=(--header "Authorization: Bearer ${MM_AUTH_TOKEN}")
[ -n "${MM_WEBHOOK_URL:-}" ] && args+=(--webhook-url "$MM_WEBHOOK_URL")
case "${MM_ALLOW_LOCALHOST:-false}" in true|TRUE|True|1|yes) args+=(--allow-localhost) ;; esac

fmt="${MM_FORMAT:-markdown}"
report="${MM_REPORT_FILE:-mcp-monitor-report.md}"
json_report="$(mktemp)"
trap 'rm -f "$json_report"' EXIT

PYTHONPATH="$MM_ACTION_PATH/src${PYTHONPATH:+:$PYTHONPATH}" python3 -m remmap_mcp_monitor ${args[@]+"${args[@]}"} --format json --output "$json_report" > /dev/null
code=$?

if [ -s "$json_report" ]; then
  if [ "$fmt" = "json" ]; then
    cp "$json_report" "$report"
    cat "$report"
  else
    PYTHONPATH="$MM_ACTION_PATH/src" python3 -m remmap_mcp_monitor --render "$fmt" < "$json_report" > "$report" 2>/dev/null || cp "$json_report" "$report"
    cat "$report"
  fi
  status="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["summary"]["status"])' "$json_report" 2>/dev/null || echo failed)"
else
  status="error"
  echo "remmap-mcp-monitor exited with code $code before writing a report" >&2
fi

if [ -n "${GITHUB_OUTPUT:-}" ]; then
  echo "status=$status" >> "$GITHUB_OUTPUT"
  echo "report-file=$report" >> "$GITHUB_OUTPUT"
fi
if [ "$fmt" = "markdown" ] && [ -n "${GITHUB_STEP_SUMMARY:-}" ] && [ -f "$report" ]; then
  cat "$report" >> "$GITHUB_STEP_SUMMARY"
fi

if [ "$code" -eq 2 ]; then exit 2; fi
case "${MM_FAIL_ON_UNHEALTHY:-true}" in false|FALSE|False|0|no) exit 0 ;; esac
exit "$code"
