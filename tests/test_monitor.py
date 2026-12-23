import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.dirname(__file__))

from mock_mcp_server import start  # noqa: E402
from remmap_mcp_monitor.cli import main  # noqa: E402
from remmap_mcp_monitor.net import BlockedTarget, check_ip, validate_url  # noqa: E402
from remmap_mcp_monitor.probe import json_path_get  # noqa: E402


def run(*args):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = main(list(args))
    return code, out.getvalue(), err.getvalue()


class MonitorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv, cls.base = start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def local(self, path, *args):
        return run(self.base + path, "--allow-localhost", "--format", "json", *args)

    def test_healthy_handshake_and_tool_call(self):
        code, out, _ = self.local("/mcp", "--expect-tool", "echo", "--call-tool", "echo",
                                  "--call-args", '{"text": "hello"}', "--assert-not-error",
                                  "--assert-json-path", "result.content[0].text",
                                  "--assert-contains", "hell", "--assert-equals", "hello",
                                  "--max-latency-ms", "5000")
        rep = json.loads(out)
        self.assertEqual(code, 0, out)
        r = rep["results"][0]
        self.assertEqual(r["status"], "healthy")
        self.assertEqual([s["name"] for s in r["steps"]][:1], ["initialize"])
        self.assertIn("tools/call", [s["name"] for s in r["steps"]])
        self.assertEqual(sorted(r["tools"]), ["echo", "ping"])
        self.assertTrue(all(c["ok"] for c in r["checks"]))
        methods = [q["body"].get("method") for q in self.srv.requests if q["path"] == "/mcp"]
        self.assertIn("notifications/initialized", methods)

    def test_sse_responses(self):
        code, out, _ = self.local("/sse", "--call-tool", "ping", "--assert-not-error")
        self.assertEqual(code, 0, out)

    def test_redirect_followed(self):
        code, out, _ = self.local("/redirect")
        self.assertEqual(code, 0, out)

    def test_missing_tool(self):
        code, out, _ = self.local("/missing", "--expect-tool", "echo")
        self.assertEqual(code, 1)
        self.assertIn("expected tool missing: echo", json.loads(out)["results"][0]["errors"])

    def test_json_assertion_fail(self):
        code, out, _ = self.local("/mcp", "--call-tool", "echo", "--call-args", '{"text": "abc"}',
                                  "--assert-json-path", "result.content[0].text", "--assert-contains", "zzz")
        self.assertEqual(code, 1)
        code, out, _ = self.local("/mcp", "--assert-json-path", "result.nope")
        self.assertEqual(code, 1)

    def test_tool_error_and_rpc_error(self):
        code, out, _ = self.local("/tool-error", "--call-tool", "echo", "--assert-not-error")
        self.assertEqual(code, 1)
        code, out, _ = self.local("/rpc-error", "--call-tool", "echo")
        self.assertEqual(code, 1)

    def test_latency_breach_is_degraded(self):
        code, out, _ = self.local("/slow", "--max-latency-ms", "100")
        rep = json.loads(out)
        self.assertEqual(code, 1)
        self.assertEqual(rep["results"][0]["status"], "degraded")

    def test_http_error(self):
        code, out, _ = self.local("/http500")
        self.assertEqual(code, 1)
        self.assertIn("HTTP 500", " ".join(json.loads(out)["results"][0]["errors"]))

    def test_localhost_blocked_by_default(self):
        code, out, _ = run(self.base + "/mcp", "--format", "json")
        self.assertEqual(code, 1)
        self.assertIn("blocked target", " ".join(json.loads(out)["results"][0]["errors"]))

    def test_ssrf_private_addresses(self):
        for ip in ["10.0.0.1", "192.168.1.1", "172.16.5.4", "169.254.169.254", "100.64.0.1",
                   "0.0.0.0", "127.0.0.1", "::1", "fd00::1", "fe80::1", "::ffff:10.0.0.1"]:
            with self.assertRaises(BlockedTarget, msg=ip):
                check_ip(ip, allow_localhost=False)
        check_ip("127.0.0.1", allow_localhost=True)
        with self.assertRaises(BlockedTarget):
            check_ip("10.0.0.1", allow_localhost=True)
        check_ip("8.8.8.8", allow_localhost=False)
        for url in ["http://10.1.2.3/mcp", "http://169.254.169.254/latest", "http://[fd00::1]/mcp",
                    "http://metadata.google.internal/", "http://foo.local/mcp"]:
            code, out, _ = run(url, "--format", "json", "--timeout-ms", "2000")
            self.assertEqual(code, 1, url)
            self.assertIn("blocked", " ".join(json.loads(out)["results"][0]["errors"]), url)

    def test_config_file_mode(self):
        cfg = {"defaults": {"max_latency_ms": 5000}, "servers": [
            {"name": "good", "url": self.base + "/mcp", "expect_tools": ["echo"],
             "call_tool": "echo", "call_args": {"text": "hi"}, "assert_not_error": True},
            {"name": "bad", "url": self.base + "/missing", "expect_tools": ["echo"]},
        ]}
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "mcp-monitor.json")
            with open(path, "w") as fh:
                json.dump(cfg, fh)
            md = os.path.join(d, "report.md")
            code, out, _ = run("--config", path, "--allow-localhost", "--format", "markdown", "--output", md)
            self.assertEqual(code, 1)
            self.assertIn("| good | healthy |", out)
            self.assertIn("| bad | failed |", out)
            with open(md) as fh:
                self.assertEqual(fh.read(), out)
            cfg["servers"] = cfg["servers"][:1]
            with open(path, "w") as fh:
                json.dump(cfg, fh)
            code, out, _ = run("-c", path, "--allow-localhost")
            self.assertEqual(code, 0, out)
            self.assertIn("[OK] good", out)

    def test_webhook_on_failure_only(self):
        self.srv.hooks.clear()
        code, _, _ = self.local("/mcp", "--webhook-url", self.base + "/hook")
        self.assertEqual(code, 0)
        self.assertEqual(self.srv.hooks, [])
        code, out, _ = self.local("/http500", "--webhook-url", self.base + "/hook")
        self.assertEqual(code, 1)
        self.assertEqual(len(self.srv.hooks), 1)
        self.assertIn("text", self.srv.hooks[0])
        self.assertIn("content", self.srv.hooks[0])
        self.assertIn("sent", json.loads(out)["webhook"])
        code, out, _ = run(self.base + "/http500", "--allow-localhost", "--format", "json",
                           "--webhook-url", "http://10.0.0.9/hook")
        self.assertIn("blocked", json.loads(out)["webhook"])

    def test_usage_errors_exit_2(self):
        self.assertEqual(run()[0], 2)
        self.assertEqual(run("--config", "/nonexistent/mcp-monitor.json")[0], 2)
        self.assertEqual(run("ftp://example.com/mcp")[0], 2)
        self.assertEqual(run(self.base + "/mcp", "--format", "xml")[0], 2)
        self.assertEqual(run(self.base + "/mcp", "--max-latency-ms", "abc")[0], 2)
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "bad.json")
            with open(p, "w") as fh:
                fh.write("{not json")
            self.assertEqual(run("--config", p)[0], 2)

    def test_header_env_reference(self):
        os.environ["MCP_TEST_TOKEN"] = "Bearer xyz"
        try:
            code, _, _ = self.local("/mcp", "--header", "Authorization: env:MCP_TEST_TOKEN")
        finally:
            del os.environ["MCP_TEST_TOKEN"]
        self.assertEqual(code, 0)
        seen = [q["headers"].get("Authorization") for q in self.srv.requests if q["path"] == "/mcp"]
        self.assertIn("Bearer xyz", seen)

    def test_json_path(self):
        doc = {"result": {"content": [{"text": "a"}], "x.y": 1}}
        self.assertEqual(json_path_get(doc, "$.result.content[0].text"), "a")
        self.assertEqual(json_path_get(doc, "result.content.0.text"), "a")
        self.assertEqual(json_path_get({"a": [{"b": 2}]}, "a[0].b"), 2)


if __name__ == "__main__":
    unittest.main()
