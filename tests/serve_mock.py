"""Run the mock MCP server on 127.0.0.1:8765 for CI smoke tests."""
import os
import sys
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(__file__))
from mock_mcp_server import Handler  # noqa: E402

srv = ThreadingHTTPServer(("127.0.0.1", 8765), Handler)
srv.requests, srv.hooks = [], []
srv.serve_forever()
