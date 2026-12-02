#!/usr/bin/env python3
"""SSRF/LFI-hardened WeasyPrint CLI wrapper.

Usage: weasyprint_safe.py INPUT.html OUTPUT.pdf

The PDF export pipeline feeds WeasyPrint HTML derived from 100% user-controlled
Markdown. WeasyPrint will, by default, fetch every referenced resource. That
turns the export endpoint into a Server-Side Request Forgery primitive
(e.g. ``![](http://169.254.169.254/latest/meta-data/...)`` would let an
unauthenticated caller read cloud-metadata / internal services and exfiltrate
the response inside the produced PDF), as well as a Local File disclosure
primitive (``<img src="file:///etc/passwd">``).

This wrapper routes every fetch through ``safe_url_fetcher`` which:
  * allows ``data:`` URIs (inline images, e.g. rendered Mermaid PNGs);
  * allows ``file://`` only under an explicit allow-list of directories
    (the bundled print.css + fonts, the input HTML's own temp dir, system
    font dirs) — everything else (``/etc``, ``/run/secrets``, ``/data`` …)
    is rejected;
  * allows ``http(s)`` only when the host resolves exclusively to public
    IP addresses — private, loopback, link-local, reserved, multicast and
    cloud-metadata ranges are rejected;
  * rejects every other scheme.

The pandoc HTML stage no longer uses ``--embed-resources`` (which would make
*pandoc* the SSRF egress point instead), so this wrapper is the single,
guarded network/file egress for the whole PDF pipeline.
"""

import ipaddress
import gzip
import http.client
import io
import os
import socket
import sys
import ssl
import urllib.error
import urllib.request
import zlib
from urllib.parse import urlsplit, urljoin, unquote

from weasyprint import HTML

try:  # url_fetcher location moved across WeasyPrint versions
    from weasyprint.urls import default_url_fetcher
except ImportError:  # pragma: no cover - depends on installed version
    from weasyprint import default_url_fetcher


def _allowed_file_roots(html_path):
    roots = [
        "/app/pandoc",          # bundled print.css + fonts
        "/usr/share/fonts",
        "/usr/share/weasyprint",
        "/etc/fonts",
    ]
    try:
        roots.append(os.path.dirname(os.path.realpath(html_path)))
    except OSError:
        pass
    return [os.path.realpath(r) + os.sep for r in roots]


def _is_blocked_ip(ip_str):
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return True
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
        or not ip.is_global
    ):
        return True
    # Explicit cloud metadata endpoints (IMDS) — belt and suspenders.
    if str(ip) in ("169.254.169.254", "fd00:ec2::254"):
        return True
    # IPv4-mapped / 6to4 / Teredo wrappers around private space.
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return _is_blocked_ip(str(ip.ipv4_mapped))
    return False


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host, pinned_ip, **kwargs):
        super().__init__(host, **kwargs)
        self.pinned_ip = pinned_ip

    def connect(self):
        self.sock = socket.create_connection(
            (self.pinned_ip, self.port), self.timeout, self.source_address
        )


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, pinned_ip, **kwargs):
        super().__init__(host, **kwargs)
        self.pinned_ip = pinned_ip

    def connect(self):
        raw_socket = socket.create_connection(
            (self.pinned_ip, self.port), self.timeout, self.source_address
        )
        self.sock = self._context.wrap_socket(raw_socket, server_hostname=self.host)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _pinned_opener(scheme, address):
    if scheme == "https":
        context = ssl.create_default_context()

        class PinnedHTTPSHandler(urllib.request.HTTPSHandler):
            def https_open(self, req):
                return self.do_open(
                    lambda connection_host, **kwargs: _PinnedHTTPSConnection(
                        connection_host, address, context=context, **kwargs
                    ),
                    req,
                )

        transport_class = PinnedHTTPSHandler
    else:
        class PinnedHTTPHandler(urllib.request.HTTPHandler):
            def http_open(self, req):
                return self.do_open(
                    lambda connection_host, **kwargs: _PinnedHTTPConnection(
                        connection_host, address, **kwargs
                    ),
                    req,
                )

        transport_class = PinnedHTTPHandler

    # Don't use environment proxies: they would choose the actual destination.
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}), transport_class(), _NoRedirectHandler()
    )


# Mêmes en-têtes que le chargeur d'origine de WeasyPrint : sans agent déclaré, beaucoup
# d'hébergeurs d'images (Cloudflare, Wikimedia) répondent 403.
_HTTP_HEADERS = {
    "User-Agent": "WeasyPrint",
    "Accept": "*/*",
    "Accept-Encoding": "gzip, deflate",
}


def _request_pinned_url(url, scheme, address):
    opener = _pinned_opener(scheme, address)
    request = urllib.request.Request(url, headers=_HTTP_HEADERS)
    return opener.open(request, timeout=10)


# Plafonds par ressource distante : une archive minuscule peut se décompresser en
# plusieurs gigaoctets et épuiser la mémoire partagée avec le serveur.
MAX_RESOURCE_BYTES = 32 * 1024 * 1024
_READ_CHUNK = 64 * 1024


class _ResourceTooLarge(ValueError):
    pass


def _read_capped(response):
    chunks, total = [], 0
    while True:
        chunk = response.read(_READ_CHUNK)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_RESOURCE_BYTES:
            raise _ResourceTooLarge("remote resource too large")
        chunks.append(chunk)
    # Une lecture par blocs ne signale pas une connexion coupée avant la fin annoncée.
    declared = response.headers.get("Content-Length")
    if declared is not None and declared.strip().isdigit() and total < int(declared):
        raise ValueError("incomplete remote resource")
    return b"".join(chunks)


_MAX_GZIP_MEMBERS = 64


def _inflate_capped(body, wbits):
    """Décompression bornée. Gère les flux gzip à membres multiples, refuse les flux tronqués."""
    out, total, data = [], 0, body
    multi_member = wbits > zlib.MAX_WBITS
    for _member in range(_MAX_GZIP_MEMBERS if multi_member else 1):
        decoder = zlib.decompressobj(wbits)
        while not decoder.eof:
            # Entrée épuisée : le décompresseur peut encore garder de la sortie en interne.
            piece = decoder.decompress(data, _READ_CHUNK)
            if not piece and not data and not decoder.eof:
                raise ValueError("truncated compressed remote resource")
            data = decoder.unconsumed_tail
            total += len(piece)
            if total > MAX_RESOURCE_BYTES:
                raise _ResourceTooLarge("decompressed remote resource too large")
            out.append(piece)
        data = decoder.unused_data
        if not multi_member:
            return b"".join(out)
        data = data.lstrip(b"\x00")
        if not data:
            return b"".join(out)
    raise _ResourceTooLarge("too many gzip members in remote resource")


def _decode_content(response):
    body = _read_capped(response)
    codings = response.headers.get("Content-Encoding", "").lower().split(",")
    for coding in reversed([c.strip() for c in codings if c.strip()]):
        if coding in ("identity",):
            continue
        if coding in ("gzip", "x-gzip"):
            body = _inflate_capped(body, 16 + zlib.MAX_WBITS)
        elif coding == "deflate":
            try:
                body = _inflate_capped(body, zlib.MAX_WBITS)
            except _ResourceTooLarge:
                raise
            except (zlib.error, ValueError):
                # Certains serveurs envoient du deflate brut, sans enveloppe zlib.
                body = _inflate_capped(body, -zlib.MAX_WBITS)
        else:
            raise ValueError("unsupported HTTP content encoding: %s" % coding)
    return {
        "file_obj": io.BytesIO(body),
        "mime_type": response.headers.get_content_type(),
        "encoding": response.headers.get_content_charset(),
    }


def _fetch_public_url(url):
    current_url = url
    for redirects in range(6):
        parts = urlsplit(current_url)
        scheme = parts.scheme.lower()
        if scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("blocked redirect URL: %s" % current_url)
        host = parts.hostname
        port = parts.port or (443 if scheme == "https" else 80)
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise ValueError("blocked URL: DNS resolution failed: %s" % host) from exc
        if not infos:
            raise ValueError("blocked URL: no address for host: %s" % host)
        for info in infos:
            ip_str = info[4][0]
            if _is_blocked_ip(ip_str):
                raise ValueError("blocked SSRF target: %s -> %s" % (host, ip_str))
        # Toutes les adresses sont déjà validées : on essaie les suivantes si une est injoignable.
        addresses = list(dict.fromkeys(info[4][0] for info in infos))[:4]
        try:
            response = None
            last_error = None
            for address in addresses:
                try:
                    response = _request_pinned_url(current_url, scheme, address)
                    break
                except urllib.error.HTTPError:
                    raise
                except (urllib.error.URLError, OSError) as exc:
                    if isinstance(getattr(exc, "reason", None), ssl.SSLError) or isinstance(exc, ssl.SSLError):
                        raise
                    last_error = exc
            if response is None:
                raise last_error
        except urllib.error.HTTPError as exc:
            if 300 <= exc.code < 400:
                location = exc.headers.get("Location")
                exc.close()
                if not location:
                    raise ValueError("blocked HTTP redirect without Location: %s" % current_url) from exc
                if redirects == 5:
                    raise ValueError("too many HTTP redirects: %s" % url) from exc
                current_url = urljoin(current_url, location)
                continue
            raise
        try:
            result = _decode_content(response)
            result["redirected_url"] = current_url
            return result
        finally:
            response.close()
    raise ValueError("too many HTTP redirects: %s" % url)


def _make_fetcher(allowed_roots):
    def safe_url_fetcher(url, *args, **kwargs):
        parts = urlsplit(url)
        scheme = parts.scheme.lower()

        if scheme in ("data", ""):
            return default_url_fetcher(url, *args, **kwargs)

        if scheme == "file":
            target = os.path.realpath(unquote(parts.path))
            for root in allowed_roots:
                if (target + os.sep).startswith(root) or target == root.rstrip(os.sep):
                    return default_url_fetcher(url, *args, **kwargs)
            raise ValueError("blocked local file outside allow-list: %s" % target)

        if scheme not in ("http", "https"):
            raise ValueError("blocked URL scheme: %s" % scheme)

        host = parts.hostname
        if not host:
            raise ValueError("blocked URL: missing host")
        return _fetch_public_url(url)

    return safe_url_fetcher


def main(argv):
    if len(argv) != 3:
        sys.stderr.write("usage: weasyprint_safe.py INPUT.html OUTPUT.pdf\n")
        return 2
    html_path, pdf_path = argv[1], argv[2]
    fetcher = _make_fetcher(_allowed_file_roots(html_path))
    HTML(filename=html_path, url_fetcher=fetcher).write_pdf(pdf_path)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
