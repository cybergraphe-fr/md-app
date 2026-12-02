"""Exercise gzip resource loading through the production WeasyPrint runtime."""

import gzip
import importlib.util
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import unittest
from pathlib import Path
from unittest.mock import patch

from weasyprint import HTML


MODULE_PATH = Path(__file__).parents[1] / "weasyprint_safe.py"
spec = importlib.util.spec_from_file_location("weasyprint_safe_integration", MODULE_PATH)
safe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(safe)


class GzipResourceHandler(BaseHTTPRequestHandler):
    hits = []

    def do_GET(self):
        type(self).hits.append(self.path)
        if self.path == "/image.svg":
            content_type = "image/svg+xml"
            body = b'<svg xmlns="http://www.w3.org/2000/svg" width="20" height="20"><rect width="20" height="20" fill="red"/></svg>'
        else:
            content_type = "text/css; charset=utf-8"
            body = b"@page { size: 100px 100px; margin: 0 } body { background: #123456 }"
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Encoding", "gzip")
        self.end_headers()
        self.wfile.write(gzip.compress(body))

    def log_message(self, *_args):
        pass


class WeasyPrintGzipIntegrationTests(unittest.TestCase):
    def test_weasyprint_renders_gzipped_css_and_svg(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), GzipResourceHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        port = server.server_port
        GzipResourceHandler.hits = []

        def resolve(host, query_port, type=None):
            self.assertEqual(host, "public.test")
            return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", query_port))]

        def connect(address, timeout=None, source_address=None):
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(timeout)
            sock.connect(("127.0.0.1", address[1]))
            return sock

        html = (
            '<link rel="stylesheet" href="http://public.test:%d/style.css">'
            '<img src="http://public.test:%d/image.svg">' % (port, port)
        )
        try:
            with patch.object(safe.socket, "getaddrinfo", side_effect=resolve), patch.object(
                safe.socket, "create_connection", side_effect=connect
            ):
                pdf = HTML(string=html, url_fetcher=safe._make_fetcher([])).write_pdf()
            self.assertTrue(pdf.startswith(b"%PDF"))
            self.assertEqual(GzipResourceHandler.hits.count("/style.css"), 1)
            self.assertEqual(GzipResourceHandler.hits.count("/image.svg"), 1)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
