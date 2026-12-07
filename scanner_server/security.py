"""ASGI security middleware for a public deployment behind a Cloudflare Tunnel.

* Network allow-list: only peers on private/tunnel networks may connect at all, so a router port forward or
  any other direct internet path gets 403 instead of reaching the app (all public traffic must come through
  the tunnel, which connects from the LAN).
* Real client IP: taken from CF-Connecting-IP only when the TCP peer is a trusted proxy (the tunnel host);
  otherwise the header is ignored, so it can't be spoofed.
* Per-IP rate limiting (token bucket) for HTTP requests and WebSocket handshakes, applied before the geo/bot
  checks so refused traffic is limited too, and a per-IP cap on concurrent WebSocket connections. An IPv6
  client is counted by its /64.
* Admin routes (/api/admin/...) are refused here, before any request body is read, unless the token is right;
  request bodies over the configured size get 413.
* Security headers on every HTTP response (CSP, nosniff, frame-ancestors, referrer, permissions).
"""
from __future__ import annotations

import hmac
import ipaddress
import logging
import time
from collections import defaultdict

from .bots import identify

log = logging.getLogger("scanner.security")

CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: https://tile.openstreetmap.org; "
       "media-src 'self'; connect-src 'self'; font-src 'self'; object-src 'none'; base-uri 'none'; "
       "form-action 'self'; frame-ancestors 'none'")

HEADERS = [
    (b"content-security-policy", CSP.encode()),
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"strict-origin-when-cross-origin"),
    (b"permissions-policy", b"camera=(), microphone=(), geolocation=(), payment=(), usb=(), serial=()"),
    (b"cross-origin-opener-policy", b"same-origin"),
]


def _nets(items):
    out = []
    for s in items:
        try:
            out.append(ipaddress.ip_network(s, strict=False))
        except ValueError:
            log.error("bad network in config: %r", s)
    return out


def limit_key(ip: str) -> str:
    """What rate limits are counted against: the address itself, or the /64 for IPv6 (one home line owns a whole /64)."""
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    if a.version == 4:
        return ip
    if a.ipv4_mapped:
        return str(a.ipv4_mapped)
    return str(ipaddress.IPv6Network((int(a) >> 64 << 64, 64)))


def _same(given: bytes, secret: str) -> bool:
    return bool(secret) and bool(given) and hmac.compare_digest(given, secret.encode())


# the only routes the ingest token opens (POST, from this machine)
INGEST_ROUTES = ("/api/admin/announce/", "/api/admin/retranscribe/")


class SecurityMiddleware:
    def __init__(self, app, allowed_networks, trusted_proxies, rate_per_sec: float, burst: int, ws_per_ip: int,
                 block_bots: bool = False, block_empty_ua: bool = False, bot_sink=None, block_countries=None,
                 admin_token: str = "", ingest_token: str = "", max_body: int = 65536):
        self.app = app
        self.allowed = _nets(allowed_networks)
        self.trusted = _nets(trusted_proxies)
        self.rate, self.burst, self.ws_per_ip = rate_per_sec, burst, ws_per_ip
        self.block_bots = block_bots
        self.block_empty_ua = block_empty_ua
        self.bot_sink = bot_sink
        self.block_countries = {c.strip().upper() for c in (block_countries or []) if c.strip()}
        self.admin_token, self.ingest_token, self.max_body = admin_token, ingest_token, max_body
        self.buckets: dict[str, list[float]] = {}
        self.ws_open: dict[str, int] = defaultdict(int)
        self._last_gc = time.monotonic()

    def _header(self, scope, name: bytes) -> str:
        for k, v in scope.get("headers", []):
            if k == name:
                return v.decode("latin-1").strip()
        return ""

    def _is_external(self, scope) -> bool:
        """True only for traffic that came through the trusted proxy (Cloudflare) carrying a real client IP."""
        peer = (scope.get("client") or ("", 0))[0]
        return self._in(peer, self.trusted) and bool(self._header(scope, b"cf-connecting-ip"))

    def _bot_verdict(self, scope):
        """For external HTTP only: (label, category, blocked) or None if not a bot / not applicable."""
        ua = self._header(scope, b"user-agent")
        if not ua:
            if self.block_empty_ua or self.bot_sink:
                return ("(no user-agent)", "tool", self.block_empty_ua)
            return None
        label, cat = identify(ua)
        if not label:
            return None
        blocked = self.block_bots and cat in ("ai", "seo", "tool")
        return (label, cat, blocked)

    @staticmethod
    def _in(ip: str, nets) -> bool:
        try:
            a = ipaddress.ip_address(ip)
        except ValueError:
            return False
        if a.version == 6 and a.ipv4_mapped:
            a = a.ipv4_mapped
        return any(a in n for n in nets)

    def real_ip(self, scope) -> str:
        peer = (scope.get("client") or ("", 0))[0]
        if self._in(peer, self.trusted):
            for k, v in scope.get("headers", []):
                if k == b"cf-connecting-ip":
                    return v.decode("latin-1").strip()
        return peer

    def role(self, scope) -> str:
        """'admin' for the admin token, 'ingest' for the ingest token sent straight from this machine, else ''."""
        tok = b""
        for k, v in scope.get("headers", []):
            if k == b"x-admin-token":
                tok = v.strip()
        if _same(tok, self.admin_token):
            return "admin"
        if _same(tok, self.ingest_token):
            peer = (scope.get("client") or ("", 0))[0]
            try:
                a = ipaddress.ip_address(peer)
                local = (a.version == 6 and a.ipv4_mapped or a).is_loopback
            except ValueError:
                local = False
            # a tunnel running on this machine also connects from loopback, but always adds these headers
            if local and not any(k in (b"cf-connecting-ip", b"x-forwarded-for") for k, _ in scope.get("headers", [])):
                return "ingest"
        return ""

    @staticmethod
    def may_use(role: str, method: str, path: str) -> bool:
        """Whether a request with this role may reach an /api/admin/ route."""
        if role == "admin":
            return True
        return role == "ingest" and method == "POST" and path.startswith(INGEST_ROUTES)

    def _allow_request(self, ip: str) -> bool:
        now = time.monotonic()
        tokens, last = self.buckets.get(ip, (float(self.burst), now))
        tokens = min(self.burst, tokens + (now - last) * self.rate)
        ok = tokens >= 1
        self.buckets[ip] = (tokens - 1 if ok else tokens, now)
        if now - self._last_gc > 300:
            self._last_gc = now
            self.buckets = {k: v for k, v in self.buckets.items() if now - v[1] < 600}
        return ok

    async def __call__(self, scope, receive, send):
        kind = scope["type"]
        if kind not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        peer = (scope.get("client") or ("", 0))[0]
        if self.allowed and not self._in(peer, self.allowed):
            log.warning("rejected direct connection from %s", peer)
            return await self._deny(kind, send, 403)
        ip = self.real_ip(scope)
        key = limit_key(ip)
        path = scope.get("path", "")
        role = self.role(scope)
        state = scope.setdefault("state", {})
        state["real_ip"], state["role"] = ip, role
        external = self._is_external(scope)

        # the token bucket comes first so refused traffic (blocked countries, bots) is rate limited as well and
        # cannot queue an unbounded number of bot-log writes
        if not self._allow_request(key):
            return await self._deny(kind, send, 429)

        # geo block — public traffic only (page loads AND the live-audio WebSocket). Cloudflare tags every
        # proxied request with CF-IPCountry; LAN/Tailscale/localhost never carry it, so they are exempt.
        if external and self.block_countries:
            cc = self._header(scope, b"cf-ipcountry").upper()
            if cc and cc in self.block_countries:
                if self.bot_sink:
                    try:
                        self.bot_sink(ip, self._header(scope, b"user-agent"), path,
                                      f"blocked country {cc}", "geo", True)
                    except Exception:  # noqa: BLE001 - logging must never break a request
                        log.debug("geo bot_sink failed", exc_info=True)
                log.info("blocked %s visitor on %s %s", cc, kind, path)
                return await self._deny(kind, send, 403)

        # bot logging / scraper blocking — public HTTP traffic only (never LAN, Tailscale, localhost or health checks)
        if kind == "http" and external:
            verdict = self._bot_verdict(scope)
            if verdict:
                label, cat, blocked = verdict
                blocked = blocked and path != "/robots.txt"     # every crawler may read the rules
                if self.bot_sink:
                    try:
                        self.bot_sink(ip, self._header(scope, b"user-agent"), path,
                                      label, cat, blocked)
                    except Exception:  # noqa: BLE001 - logging must never break a request
                        log.debug("bot_sink failed", exc_info=True)
                if blocked:
                    log.info("blocked bot %s (%s) on %s", label, cat, path)
                    return await self._deny(kind, send, 403)

        if kind == "websocket":
            if self.ws_open[key] >= self.ws_per_ip:
                return await self._deny(kind, send, 429)
            self.ws_open[key] += 1
            try:
                return await self.app(scope, receive, send)
            finally:
                self.ws_open[key] -= 1
                if self.ws_open[key] <= 0:
                    self.ws_open.pop(key, None)

        # admin routes: check the token before anything reads (or parses) the request body
        if path.startswith("/api/admin/") and not self.may_use(role, scope.get("method", ""), path):
            return await self._deny(kind, send, 403, b'{"detail":"admin token required"}')

        # request bodies are small JSON objects: refuse anything bigger rather than buffer it
        length = self._header(scope, b"content-length")
        if length or self._header(scope, b"transfer-encoding"):
            if length and (not length.isdigit() or len(length) > 12):
                return await self._deny(kind, send, 400, b'{"detail":"bad content-length"}')
            if length and int(length) > self.max_body:
                return await self._deny(kind, send, 413, b'{"detail":"request body too large"}')
            body, more = b"", True
            while more:
                msg = await receive()
                if msg["type"] != "http.request":
                    return
                body += msg.get("body", b"")
                more = msg.get("more_body", False)
                if len(body) > self.max_body:
                    return await self._deny(kind, send, 413, b'{"detail":"request body too large"}')
            inner, sent = receive, False

            async def receive():
                nonlocal sent
                if not sent:
                    sent = True
                    return {"type": "http.request", "body": body, "more_body": False}
                return await inner()

        async def send_wrapper(msg):
            if msg["type"] == "http.response.start":
                hdrs = [h for h in msg.get("headers", []) if h[0].lower() != b"server"]
                hdrs.extend(HEADERS)
                msg = {**msg, "headers": hdrs}
            await send(msg)

        return await self.app(scope, receive, send_wrapper)

    @staticmethod
    async def _deny(kind, send, code, json_body: bytes = b""):
        if kind == "websocket":
            await send({"type": "websocket.close", "code": 1008 if code == 403 else 1013})
            return
        body = json_body or (b"forbidden" if code == 403 else b"too many requests")
        ctype = b"application/json" if json_body else b"text/plain"
        await send({"type": "http.response.start", "status": code,
                    "headers": [(b"content-type", ctype), (b"content-length", str(len(body)).encode()),
                                *HEADERS]})
        await send({"type": "http.response.body", "body": body})
