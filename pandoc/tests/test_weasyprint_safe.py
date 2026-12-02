import importlib.util
import gzip
import socket
import sys
import types
import unittest
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch


MODULE_PATH = Path(__file__).parents[1] / "weasyprint_safe.py"
weasyprint_stub = types.ModuleType("weasyprint")
weasyprint_stub.HTML = object
weasyprint_urls_stub = types.ModuleType("weasyprint.urls")
weasyprint_urls_stub.default_url_fetcher = lambda url, *args, **kwargs: {"url": url}
with patch.dict(sys.modules, {"weasyprint": weasyprint_stub, "weasyprint.urls": weasyprint_urls_stub}):
    spec = importlib.util.spec_from_file_location("weasyprint_safe", MODULE_PATH)
    safe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(safe)


class FetchHandler(BaseHTTPRequestHandler):
    internal_hits = 0

    def do_GET(self):
        if self.path == "/redirect-internal":
            self.send_response(302)
            self.send_header("Location", "http://127.0.0.1:%d/internal" % self.server.server_port)
            self.end_headers()
            return
        if self.path == "/redirect-public":
            self.send_response(302)
            self.send_header("Location", "http://second.test:%d/public" % self.server.server_port)
            self.end_headers()
            return
        if self.path == "/internal":
            type(self).internal_hits += 1
        if self.path in ("/image.svg", "/style.css"):
            content_type, body = (
                ("image/svg+xml", b'<svg xmlns="http://www.w3.org/2000/svg" width="1" height="1"/>')
                if self.path == "/image.svg"
                else ("text/css; charset=utf-8", b"body { color: #123456; }")
            )
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Encoding", "gzip")
            self.end_headers()
            self.wfile.write(gzip.compress(body))
            return
        if self.path == "/deflate.css":
            self.send_response(200)
            self.send_header("Content-Type", "text/css; charset=utf-8")
            self.send_header("Content-Encoding", "deflate")
            self.end_headers()
            self.wfile.write(zlib.compress(b"h1 { margin: 0 }"))
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"public fixture")

    def log_message(self, *_args):
        pass


class WeasyPrintSafeFetchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), FetchHandler)
        cls.server_thread = __import__("threading").Thread(target=cls.server.serve_forever, daemon=True)
        cls.server_thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.server_thread.join(timeout=2)

    def setUp(self):
        FetchHandler.internal_hits = 0

    def _connector(self, requested_addresses):
        def connect(address, timeout=None, source_address=None):
            requested_addresses.append(address)
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(timeout)
            sock.connect(("127.0.0.1", address[1]))
            return sock

        return connect

    def _public_dns(self, expected_host, address, calls):
        def resolve(host, port, type=None):
            if host != expected_host:
                raise AssertionError("unexpected second hostname resolution: %s" % host)
            calls.append((host, port))
            return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, port))]

        return resolve

    def _two_public_dns(self, calls):
        def resolve(host, port, type=None):
            if host not in ("public.test", "second.test"):
                raise AssertionError("unexpected hostname: %s" % host)
            calls.append((host, port))
            return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", port))]

        return resolve

    def test_refuses_redirect_to_internal_address(self):
        port = self.server.server_port
        calls = []
        requested = []
        url = "http://public.test:%d/redirect-internal" % port
        def resolve(host, query_port, type=None):
            calls.append((host, query_port))
            address = "93.184.216.34" if host == "public.test" else "127.0.0.1"
            return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, query_port))]

        with patch.object(safe.socket, "getaddrinfo", side_effect=resolve), patch.object(
            safe.socket, "create_connection", side_effect=self._connector(requested)
        ):
            fetcher = safe._make_fetcher([])
            with self.assertRaisesRegex(ValueError, "blocked SSRF target"):
                fetcher(url)
        self.assertEqual(calls, [("public.test", port), ("127.0.0.1", port)])
        self.assertEqual(FetchHandler.internal_hits, 0)
        self.assertEqual(requested, [("93.184.216.34", port)])

    def test_dns_change_does_not_change_connected_address(self):
        port = self.server.server_port
        resolutions = []
        requested = []

        def rebinding_dns(host, query_port, type=None):
            resolutions.append(host)
            address = "93.184.216.34" if len(resolutions) == 1 else "127.0.0.1"
            return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, query_port))]

        with patch.object(safe.socket, "getaddrinfo", side_effect=rebinding_dns), patch.object(
            safe.socket, "create_connection", side_effect=self._connector(requested)
        ):
            response = safe._make_fetcher([])("http://rebind.test:%d/public" % port)
            try:
                self.assertEqual(response["file_obj"].read(), b"public fixture")
                self.assertEqual(response["mime_type"], "text/plain")
            finally:
                response["file_obj"].close()
        self.assertEqual(resolutions, ["rebind.test"])
        self.assertEqual(requested, [("93.184.216.34", port)])

    def test_follows_public_redirect_and_revalidates_each_hop(self):
        port = self.server.server_port
        calls = []
        requested = []
        url = "http://public.test:%d/redirect-public" % port
        with patch.object(safe.socket, "getaddrinfo", side_effect=self._two_public_dns(calls)), patch.object(
            safe.socket, "create_connection", side_effect=self._connector(requested)
        ):
            response = safe._make_fetcher([])(url)
            try:
                self.assertEqual(response["file_obj"].read(), b"public fixture")
                self.assertEqual(response["redirected_url"], "http://second.test:%d/public" % port)
            finally:
                response["file_obj"].close()
        self.assertEqual(calls, [("public.test", port), ("second.test", port)])
        self.assertEqual(requested, [("93.184.216.34", port), ("93.184.216.34", port)])

    def test_rejects_shared_address_space(self):
        port = self.server.server_port
        requested = []
        with patch.object(safe.socket, "getaddrinfo", return_value=[
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("100.100.100.100", port))
        ]), patch.object(safe.socket, "create_connection", side_effect=self._connector(requested)):
            with self.assertRaisesRegex(ValueError, "100.100.100.100"):
                safe._make_fetcher([])("http://shared.test:%d/public" % port)
        self.assertEqual(requested, [])

    def test_decompresses_gzipped_svg_and_css(self):
        port = self.server.server_port
        requested = []
        with patch.object(safe.socket, "getaddrinfo", side_effect=self._public_dns("public.test", "93.184.216.34", [])), patch.object(
            safe.socket, "create_connection", side_effect=self._connector(requested)
        ):
            fetcher = safe._make_fetcher([])
            svg = fetcher("http://public.test:%d/image.svg" % port)
            css = fetcher("http://public.test:%d/style.css" % port)
        try:
            self.assertEqual(svg["mime_type"], "image/svg+xml")
            self.assertIn(b"<svg", svg["file_obj"].read())
            self.assertEqual(css["mime_type"], "text/css")
            self.assertEqual(css["encoding"], "utf-8")
            self.assertEqual(css["file_obj"].read(), b"body { color: #123456; }")
        finally:
            svg["file_obj"].close()
            css["file_obj"].close()

    def test_decompresses_deflate_resource(self):
        port = self.server.server_port
        with patch.object(safe.socket, "getaddrinfo", side_effect=self._public_dns("public.test", "93.184.216.34", [])), patch.object(
            safe.socket, "create_connection", side_effect=self._connector([])
        ):
            response = safe._make_fetcher([])("http://public.test:%d/deflate.css" % port)
        try:
            self.assertEqual(response["file_obj"].read(), b"h1 { margin: 0 }")
        finally:
            response["file_obj"].close()


    def test_refuses_decompression_bomb(self):
        class Response:
            def __init__(self, body):
                import email.message
                import io
                self._body = io.BytesIO(body)
                self.headers = email.message.Message()
                self.headers["Content-Encoding"] = "gzip"
                self.headers["Content-Type"] = "image/png"

            def read(self, size=-1):
                return self._body.read(size)

        bomb = gzip.compress(b"\0" * (safe.MAX_RESOURCE_BYTES + 1024 * 1024), 1)
        self.assertLess(len(bomb), 1024 * 1024)
        with self.assertRaises(ValueError):
            safe._decode_content(Response(bomb))

    def test_refuses_oversized_plain_resource(self):
        class Response:
            headers = __import__("email.message").message.Message()

            def read(self, size=-1):
                return b"x" * (size if size and size > 0 else 65536)

        with self.assertRaises(ValueError):
            safe._decode_content(Response())

    def test_falls_back_to_next_validated_address(self):
        port = self.server.server_port
        requested = []

        def resolve(host, port_, type=None):
            return [
                (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", port_)),
                (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.35", port_)),
            ]

        def connect(address, timeout=None, source_address=None):
            requested.append(address[0])
            if address[0] == "93.184.216.34":
                raise ConnectionRefusedError("first address down")
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(timeout)
            sock.connect(("127.0.0.1", address[1]))
            return sock

        with patch.object(safe.socket, "getaddrinfo", side_effect=resolve), patch.object(
            safe.socket, "create_connection", side_effect=connect
        ):
            css = safe._make_fetcher([])("http://public.test:%d/style.css" % port)
        try:
            self.assertEqual(requested, ["93.184.216.34", "93.184.216.35"])
            self.assertEqual(css["file_obj"].read(), b"body { color: #123456; }")
        finally:
            css["file_obj"].close()

    def test_mixed_public_private_resolution_is_refused_before_any_connection(self):
        requested = []

        def resolve(host, port_, type=None):
            return [
                (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", port_)),
                (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("10.0.0.5", port_)),
            ]

        with patch.object(safe.socket, "getaddrinfo", side_effect=resolve), patch.object(
            safe.socket, "create_connection", side_effect=lambda *a, **k: requested.append(a)
        ):
            with self.assertRaises(ValueError):
                safe._make_fetcher([])("http://public.test/style.css")
        self.assertEqual(requested, [])


    def _inflate(self, body, coding="gzip", extra=None):
        import email.message
        import io

        class Response:
            def __init__(self):
                self._body = io.BytesIO(body)
                self.headers = email.message.Message()
                self.headers["Content-Encoding"] = coding
                self.headers["Content-Type"] = "text/css"
                for key, value in (extra or {}).items():
                    self.headers[key] = value

            def read(self, size=-1):
                return self._body.read(size)

        return safe._decode_content(Response())["file_obj"].read()

    def test_multi_member_gzip_is_fully_decoded_and_capped(self):
        first, second = b"a" * 65537, b"b" * 1048576
        self.assertEqual(self._inflate(gzip.compress(first) + gzip.compress(second)), first + second)
        small = gzip.compress(b"x{}") + gzip.compress(b"y{}")
        self.assertEqual(self._inflate(small), b"x{}y{}")
        member = gzip.compress(b"\0" * (8 * 1024 * 1024), 1)
        with self.assertRaises(ValueError):
            self._inflate(member * 5)

    def test_truncated_streams_are_refused(self):
        full = gzip.compress(b"body { color: red; } " * 500)
        with self.assertRaises(ValueError):
            self._inflate(full[: len(full) // 2])
        deflated = zlib.compress(b"body { color: red; } " * 500)
        with self.assertRaises((ValueError, zlib.error)):
            self._inflate(deflated[: len(deflated) // 2], coding="deflate")

    def test_short_body_against_content_length_is_refused(self):
        with self.assertRaises(ValueError):
            self._inflate(b"0123456789abcdef", coding="identity", extra={"Content-Length": "10000"})


    def test_raw_deflate_edge_cases_and_member_limit(self):
        raw = zlib.compressobj(wbits=-15)
        payload = b"a" * 65537
        stream = raw.compress(payload) + raw.flush()
        self.assertEqual(self._inflate(stream, coding="deflate"), payload)
        ambiguous = bytes.fromhex("789c0063ff9c00") + b"A" * 154 + bytes.fromhex("010000ffff")
        self.assertEqual(len(self._inflate(ambiguous, coding="deflate")), 156)
        for size in (0, 1, 65535, 65536, 65537, 131072, 200001):
            data = bytes(range(256)) * (size // 256) + b"z" * (size % 256)
            self.assertEqual(self._inflate(gzip.compress(data)), data)
            self.assertEqual(self._inflate(zlib.compress(data), coding="deflate"), data)
            co = zlib.compressobj(wbits=-15)
            self.assertEqual(self._inflate(co.compress(data) + co.flush(), coding="deflate"), data)
        with self.assertRaises(ValueError):
            self._inflate(gzip.compress(b"") * 40000)
        with self.assertRaises(ValueError):
            self._inflate(b"\x1f\x8b\x08")


if __name__ == "__main__":
    unittest.main()
