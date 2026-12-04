"""A small HTTPS client with the guarantees the plugin needs.

urllib follows redirects on its own and carries the Authorization header to
whatever host the redirect names. That is the wrong default for a client
holding calendar passwords, so redirects are followed here by hand:

* only https:// is ever contacted;
* credentials are attached only inside the account's scope: the configured
  origin itself (exact host and port), plus the few provider hosts named in
  SIBLING_HOSTS (iCloud's regional pNN-caldav.icloud.com);
* a request with a body, or any method but GET/HEAD, follows a redirect
  only inside that same scope, so a CalDAV body or a login form is never
  replayed to another origin;
* responses are capped in size, and the whole exchange has one deadline:
  name lookup, connection, TLS handshake, sending and reading, across every
  redirect. Past it the connection is cut, so neither a slow resolver nor a
  stalled server can hold the request worker.
"""

import http.client
import ipaddress
import re
import socket
import ssl
import threading
import time
import urllib.parse

from . import USER_AGENT

MAX_RESPONSE_BYTES = 10 * 1024 * 1024
MAX_REDIRECTS = 5
REDIRECT_CODES = (301, 302, 303, 307, 308)
SAFE_METHODS = ("GET", "HEAD")

# The only hosts a configured origin may hand credentials and request bodies
# on to: providers known to serve one account from regional hosts. Each entry
# is the configured host and the exact pattern of its siblings (port 443).
SIBLING_HOSTS = {
    # iCloud discovery answers from caldav.icloud.com, then points the
    # account at its partition, e.g. p42-caldav.icloud.com.
    "caldav.icloud.com": re.compile(r"^p[0-9]{1,3}-caldav\.icloud\.com$"),
}


class NetError(Exception):
    """A failure with a stable machine-readable code for the UI."""

    def __init__(self, code, detail="", status=0):
        super().__init__(code if not detail else code + ": " + detail)
        self.code = code
        self.detail = detail
        self.status = status


class Response:
    def __init__(self, status, headers, body, url):
        self.status = status
        self.headers = headers
        self.body = body
        self.url = url

    def header(self, name, default=""):
        return self.headers.get(name.lower(), default)

    def text(self):
        return self.body.decode("utf-8", errors="replace")


def _origin(url):
    """(scheme, host, port) of `url`, or None when it has no usable origin."""
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port or 443
    except ValueError:
        return None
    host = (parts.hostname or "").lower().rstrip(".")
    if not host:
        return None
    return parts.scheme.lower(), host, port


class Scope:
    """Where the credentials and request bodies of one account may go: the
    https origin it was configured with (exact host and port), plus that
    host's SIBLING_HOSTS on port 443. Nothing else, not even subdomains."""

    def __init__(self, url):
        origin = _origin(url)
        self.host = origin[1] if origin else ""
        self.port = origin[2] if origin else 0
        self.siblings = SIBLING_HOSTS.get(self.host)

    def allows(self, url):
        origin = _origin(url)
        if not origin or not self.host or origin[0] != "https":
            return False
        _, host, port = origin
        if host == self.host and port == self.port:
            return True
        return self.siblings is not None and port == 443 and bool(self.siblings.match(host))

    def __repr__(self):
        return "Scope(%s:%d)" % (self.host, self.port)


def _host_detail(url):
    return (urllib.parse.urlsplit(url).hostname or "").lower()


def _is_internal_ip(ip):
    return (ip.is_private or ip.is_loopback or ip.is_link_local
            or ip.is_multicast or ip.is_reserved or ip.is_unspecified)


def _is_internal_host(host):
    """True for a name or literal address on the local machine or network.
    Names are not looked up here: Connection checks the addresses it
    actually connects to."""
    h = (host or "").strip("[]").lower().rstrip(".")
    if not h or h == "localhost" or h.endswith(".localhost") or h.endswith(".local"):
        return True
    try:
        return _is_internal_ip(ipaddress.ip_address(h))
    except ValueError:
        return False


def _clean_headers(headers):
    out = {}
    for k, v in (headers or {}).items():
        ks = str(k).replace("\r", "").replace("\n", "").replace("\x00", "")
        vs = str(v).replace("\r", "").replace("\n", "").replace("\x00", "")
        if ks:
            out[ks] = vs
    return out


def _ssl_context():
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def _resolve(host, port, wait):
    """getaddrinfo() cannot be interrupted, so it runs on its own thread and
    is waited for no longer than the deadline allows. A lookup that outlives
    the wait finishes in the background and is discarded."""
    box = {}

    def run():
        try:
            box["infos"] = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except (OSError, UnicodeError) as exc:
            box["error"] = exc
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(wait)
    if thread.is_alive():
        raise NetError("timeout", host)
    if "error" in box:
        raise NetError("network", str(box["error"]))
    return box["infos"]


class Connection(http.client.HTTPSConnection):
    """An HTTPSConnection whose connect() keeps to the request's deadline.

    The name lookup is bounded by the time left, the TCP connect gets at most
    that time too, and the socket is exposed as `self.sock` before the TLS
    handshake, so the request's watchdog can cut a handshake, a send or a
    read that drags on. With `refuse_internal`, the addresses actually
    connected to are checked, so a name that resolves to a local address is
    refused even if it changes between lookups.
    """

    def __init__(self, host, port, timeout, context, end, refuse_internal=False):
        super().__init__(host, port, timeout=timeout, context=context)
        self._tls_context = context
        self._end = end
        self._refuse_internal = refuse_internal

    def _left(self):
        left = self._end - time.monotonic()
        if left <= 0:
            raise NetError("timeout", self.host)
        return left

    def connect(self):
        infos = _resolve(self.host, self.port, self._left())
        if self._refuse_internal:
            for info in infos:
                try:
                    ip = ipaddress.ip_address(info[4][0].split("%", 1)[0])
                except ValueError:
                    continue
                if _is_internal_ip(ip):
                    raise NetError("insecure_url", self.host)
        last = None
        sock = None
        for family, type_, proto, _, addr in infos[:6]:
            sock = socket.socket(family, type_, proto)
            self.sock = sock
            try:
                sock.settimeout(min(self.timeout, self._left()))
                sock.connect(addr)
                break
            except NetError:
                sock.close()
                self.sock = None
                raise
            except OSError as exc:
                sock.close()
                self.sock = sock = None
                last = exc
        if sock is None:
            raise last or OSError("no address for " + self.host)
        tls = self._tls_context.wrap_socket(sock, server_hostname=self.host,
                                            do_handshake_on_connect=False)
        self.sock = tls
        tls.settimeout(min(self.timeout, self._left()))
        tls.do_handshake()
        tls.settimeout(self.timeout)


def request(method, url, headers=None, body=None, auth=None, scope=None,
            timeout=12, max_bytes=MAX_RESPONSE_BYTES, deadline=None):
    """Send one request, following redirects under the rules above.

    `auth` is a full Authorization header value. `scope` (a Scope) defaults
    to the origin of the first URL. `timeout` bounds each socket operation;
    `deadline` (seconds, default 3 x timeout) bounds the whole exchange,
    name lookups and connections included.
    """
    if isinstance(body, str):
        body = body.encode("utf-8")
    if scope is None:
        scope = Scope(url)
    ctx = _ssl_context()
    end = time.monotonic() + (deadline if deadline else 3 * timeout)

    initial_host = _host_detail(url)
    # A server on the local network may redirect within it; a public one may
    # not send the request (and its credentials) there.
    initial_internal = _is_internal_host(initial_host)
    for hop in range(MAX_REDIRECTS + 1):
        origin = _origin(url)
        if not origin or origin[0] != "https":
            raise NetError("insecure_url", _host_detail(url))
        _, host, port = origin
        parts = urllib.parse.urlsplit(url)
        guard = hop > 0 and not initial_internal and host != initial_host
        if guard and _is_internal_host(host):
            raise NetError("insecure_url", host)
        sensitive = body is not None or method.upper() not in SAFE_METHODS
        if hop > 0 and sensitive and not scope.allows(url):
            raise NetError("cross_origin_redirect", host)
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query

        send_headers = {"User-Agent": USER_AGENT, "Accept-Encoding": "identity"}
        if headers:
            send_headers.update(_clean_headers(headers))
        if auth and scope.allows(url):
            send_headers["Authorization"] = _clean_headers({"Authorization": auth})["Authorization"]

        left = end - time.monotonic()
        if left <= 0:
            raise NetError("timeout", host)
        conn = Connection(parts.hostname, port, min(timeout, left), ctx, end, refuse_internal=guard)
        # Per-operation timeouts do not stop a server that drips a byte at a
        # time; at the deadline the watchdog shuts the socket down, which
        # wakes a blocked handshake, send or read. Name lookup and connect
        # are bounded by Connection itself.
        expired = threading.Event()

        def cut(conn=conn):
            expired.set()
            sock = getattr(conn, "sock", None)
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
        watchdog = threading.Timer(left, cut)
        watchdog.daemon = True
        watchdog.start()
        try:
            conn.request(method, path, body=body, headers=send_headers)
            if expired.is_set():
                raise NetError("timeout", host)
            resp = conn.getresponse()
            status = resp.status
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            if status in REDIRECT_CODES and resp_headers.get("location"):
                resp.read(64 * 1024)
                loc = resp_headers["location"].replace("\r", "").replace("\n", "").strip()
                url = urllib.parse.urljoin(url, loc)
                if status == 303:
                    method, body = "GET", None
                continue
            data = resp.read(max_bytes + 1)
            if expired.is_set():
                raise NetError("timeout", host)
            if len(data) > max_bytes:
                raise NetError("response_too_large", host)
            return Response(status, resp_headers, data, url)
        except NetError:
            raise
        except (OSError, http.client.HTTPException) as exc:
            if expired.is_set() or isinstance(exc, (socket.timeout, TimeoutError)):
                raise NetError("timeout", host)
            if isinstance(exc, ssl.SSLError):
                raise NetError("tls_error", str(exc))
            raise NetError("network", str(exc))
        finally:
            watchdog.cancel()
            conn.close()
    raise NetError("too_many_redirects", _host_detail(url))


def raise_for_status(resp, ok=(200, 201, 204, 207)):
    if resp.status in ok:
        return
    if resp.status == 401:
        raise NetError("auth_failed", status=401)
    if resp.status == 403:
        raise NetError("forbidden", status=403)
    if resp.status == 404:
        raise NetError("not_found", _host_detail(resp.url), status=404)
    if resp.status == 412:
        raise NetError("conflict", status=412)
    if resp.status == 429:
        raise NetError("rate_limited", status=429)
    if resp.status >= 500:
        raise NetError("server_error", str(resp.status), status=resp.status)
    raise NetError("http_error", str(resp.status), status=resp.status)
