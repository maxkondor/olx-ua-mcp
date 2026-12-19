"""HTTP transports with an ordered fallback chain.

Why this module exists
----------------------
OLX.ua sits behind a bot filter that fingerprints the TLS handshake, not the
source IP. Verified 2026-12 from a datacenter host:

* ``GET https://www.olx.ua/api/v1/offers?query=...`` -> **200** with system
  ``curl`` (HTTP/2), and **403** ``Request blocked`` (919 B) from Python's ssl
  stack -- ``httpx``, ``urllib``, ``requests`` alike, even with ``http2=True``;
* ``curl --http1.1`` on the same URL -> **403**, so the subprocess call must
  keep curl's default ALPN (do not pass ``--http1.1``).

Consequences for the client: plain ``httpx`` hits 403 on the very first
request, ``OlxService`` then silently falls back to the HTML parser and returns
degraded ads (``id=0``, no numeric price, date glued to the city name, watch
dedup broken). So the primary route is a ``curl`` subprocess; when OLX does
rate-limit *that* (IP-level 403/429 after a burst), the request is retried
through the r.jina.ai reader proxy, which answers from its own egress IP.
``expect_json=True`` makes a route validate the body, so an interstitial page
counts as a failure and the chain moves on instead of returning junk.

The chain order is set by ``Config.transport_chain`` (env
``OLX_TRANSPORT_CHAIN=curl,jina`` or ``httpx`` for a plain client).
"""
from __future__ import annotations

import asyncio
import json
import os
import tempfile
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable
from urllib.parse import urlencode

FAILURE_STATUSES = (401, 403, 429)
JINA_MARKER = "Markdown Content:"


class TransportFailure(Exception):
    """A route could not deliver a usable response. ``status`` is the HTTP
    status that killed it (403/429 = OLX refused, 0 = network/parse)."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


@dataclass
class HttpResult:
    status_code: int
    text: str
    via: str = ""

    def json(self) -> Any:
        return json.loads(self.text)


@runtime_checkable
class Transport(Protocol):
    name: str

    async def fetch(self, url: str, params: dict | None = None,
                    headers: dict | None = None, *,
                    expect_json: bool = False) -> HttpResult: ...


def _full_url(url: str, params: dict | None) -> str:
    if not params:
        return url
    sep = "&" if "?" in url else "?"
    return url + sep + urlencode(params)


# --------------------------------------------------------------------------- #
# curl (primary)
# --------------------------------------------------------------------------- #

def _read_text(path: str) -> str:
    with open(path, encoding="utf-8", errors="replace") as fh:
        return fh.read()


async def _run_curl(url: str, headers: dict, cfg) -> HttpResult:
    with tempfile.TemporaryDirectory(prefix="olx-curl-") as td:
        body_path = os.path.join(td, "body")
        args = [
            cfg.curl_path, "-sS", "--compressed", "-L",
            "--max-time", f"{cfg.timeout_s:g}",
            "-A", headers.get("User-Agent", cfg.user_agent),
            "-o", body_path, "-w", "%{http_code}",
        ]
        for key, value in headers.items():
            if key.lower() == "user-agent":
                continue  # already passed via -A
            args += ["-H", f"{key}: {value}"]
        args.append(url)
        try:
            proc = await asyncio.create_subprocess_exec(
                *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        except FileNotFoundError as exc:
            raise TransportFailure(f"curl not found: {cfg.curl_path}") from exc
        out, err = await proc.communicate()
        code_text = (out or b"").decode("utf-8", "replace").strip()
        try:
            status = int(code_text or "0")
        except ValueError:
            status = 0
        text = await asyncio.to_thread(_read_text, body_path) if os.path.exists(body_path) else ""
        if status == 0:
            detail = (err or b"").decode("utf-8", "replace").strip()[:200]
            raise TransportFailure(f"curl failed: {detail or 'no response'}", status=0)
        return HttpResult(status, text, via="curl")


class CurlTransport:
    """Shell out to system curl (HTTP/2 by default). ``runner`` is injectable
    for offline tests."""

    name = "curl"

    def __init__(self, cfg, runner=None):
        self.cfg = cfg
        self._runner = runner or _run_curl

    async def fetch(self, url: str, params: dict | None = None,
                    headers: dict | None = None, *,
                    expect_json: bool = False) -> HttpResult:
        res = await self._runner(_full_url(url, params), headers or self.cfg.headers, self.cfg)
        if expect_json and res.status_code == 200:
            _require_json(res, self.name)
        return res


# --------------------------------------------------------------------------- #
# r.jina.ai reader proxy (second route, different egress IP)
# --------------------------------------------------------------------------- #

def extract_jina_json(text: str) -> Any | None:
    """r.jina.ai wraps JSON bodies as ``Markdown Content:\\n{...}``."""
    body = text
    idx = text.find(JINA_MARKER)
    if idx >= 0:
        body = text[idx + len(JINA_MARKER):].lstrip()
    else:
        body = text.lstrip()
    if body[:1] in "{[":
        try:
            return json.loads(body)
        except ValueError:
            pass
    decoder = json.JSONDecoder()
    attempts = 0
    for pos, ch in enumerate(body[:20000]):
        if ch not in "{[":
            continue
        attempts += 1
        try:
            return decoder.raw_decode(body[pos:])[0]
        except ValueError:
            if attempts >= 20:
                break
    return None


class JinaTransport:
    """GET <jina_base>/<target url> — the reader proxy fetches the page from its
    own IP and returns markdown (HTML targets) or the raw JSON body (API)."""

    name = "jina"

    def __init__(self, cfg, runner=None):
        self.cfg = cfg
        self._runner = runner or _run_curl

    async def fetch(self, url: str, params: dict | None = None,
                    headers: dict | None = None, *,
                    expect_json: bool = False) -> HttpResult:
        target = f"{self.cfg.jina_base.rstrip('/')}/{_full_url(url, params)}"
        # the proxy sets its own headers; forwarding X-Sitecode/Version is harmless
        res = await self._runner(target, headers or self.cfg.headers, self.cfg)
        if res.status_code != 200:
            raise TransportFailure(f"jina: HTTP {res.status_code}", status=res.status_code)
        if expect_json:
            data = extract_jina_json(res.text)
            if data is None:
                raise TransportFailure("jina: response is not JSON", status=0)
            # re-serialise so callers parse one shape regardless of the route
            return HttpResult(200, json.dumps(data, ensure_ascii=False), via="jina")
        return HttpResult(200, res.text, via="jina")


# --------------------------------------------------------------------------- #
# plain httpx (kept for residential IPs and for tests injecting a mock client)
# --------------------------------------------------------------------------- #

class HttpxTransport:
    name = "httpx"

    def __init__(self, cfg, client=None):
        self.cfg = cfg
        self._client = client

    async def fetch(self, url: str, params: dict | None = None,
                    headers: dict | None = None, *,
                    expect_json: bool = False) -> HttpResult:
        import httpx
        own = self._client is None
        client = self._client or httpx.AsyncClient(timeout=self.cfg.timeout_s)
        try:
            resp = await client.get(url, params=params, headers=headers or self.cfg.headers)
        except httpx.TransportError as exc:
            raise TransportFailure(f"httpx: {exc}", status=0) from exc
        finally:
            if own:
                await client.aclose()
        res = HttpResult(resp.status_code, resp.text, via="httpx")
        if expect_json and res.status_code == 200:
            _require_json(res, self.name)
        return res


def _require_json(res: HttpResult, route: str) -> None:
    try:
        json.loads(res.text)
    except ValueError as exc:
        raise TransportFailure(f"{route}: response is not JSON", status=0) from exc


# --------------------------------------------------------------------------- #
# chain
# --------------------------------------------------------------------------- #

class ChainedTransport:
    """Try routes in order; move on when a route is refused (401/403/429),
    errors out (5xx, network, non-JSON body) . 404 and other 4xx are real
    answers and are returned as-is."""

    name = "chain"

    def __init__(self, links: list[Transport]):
        self.links = list(links)

    async def fetch(self, url: str, params: dict | None = None,
                    headers: dict | None = None, *,
                    expect_json: bool = False) -> HttpResult:
        failures: list[str] = []
        last_status: int | None = None
        for link in self.links:
            try:
                res = await link.fetch(url, params, headers, expect_json=expect_json)
            except TransportFailure as exc:
                failures.append(f"{link.name}: {exc}")
                last_status = exc.status
                continue
            if res.status_code in FAILURE_STATUSES or res.status_code >= 500:
                failures.append(f"{link.name}: HTTP {res.status_code}")
                last_status = res.status_code
                continue
            return res
        if not failures:
            failures.append("no transports configured")
        # every route's verdict in one line: "all routes failed: curl: HTTP 403; jina: ..."
        raise TransportFailure("all routes failed: " + "; ".join(failures), status=last_status)

    @property
    def route_names(self) -> list[str]:
        return [getattr(link, "name", "?") for link in self.links]


def build_transport(cfg, names: tuple[str, ...] | list[str] | None = None,
                    http_client=None) -> Transport:
    """Instantiate the configured routes. ``names`` overrides ``cfg.transport_chain``
    (the HTML backend drops ``jina``: the proxy returns markdown, which the
    BeautifulSoup scrapers cannot read)."""
    order = list(names if names is not None else cfg.transport_chain)
    if http_client is not None:
        return HttpxTransport(cfg, client=http_client)
    links: list[Transport] = []
    for name in order:
        key = name.strip().lower()
        if not key:
            continue
        if key == "curl":
            links.append(CurlTransport(cfg))
        elif key == "jina":
            links.append(JinaTransport(cfg))
        elif key == "httpx":
            links.append(HttpxTransport(cfg))
        else:
            raise ValueError(f"unknown transport {name!r} (use curl|jina|httpx)")
    if not links:
        links.append(HttpxTransport(cfg))
    return links[0] if len(links) == 1 else ChainedTransport(links)
