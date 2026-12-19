import json

import pytest
from conftest import load

from olxscraper.backends.base import BlockedError, NotFoundError
from olxscraper.backends.html import HtmlBackend, html_routes
from olxscraper.backends.rest import RestClient
from olxscraper.backends.transport import (
    ChainedTransport,
    CurlTransport,
    HttpResult,
    JinaTransport,
    TransportFailure,
    build_transport,
    extract_jina_json,
)
from olxscraper.config import Config
from olxscraper.models import SearchFilters


class FakeRoute:
    """Transport stub: records calls, returns (or raises) a canned outcome."""

    def __init__(self, name, outcome):
        self.name = name
        self.outcome = outcome
        self.calls = []

    async def fetch(self, url, params=None, headers=None, *, expect_json=False):
        self.calls.append({"url": url, "params": params, "headers": headers,
                           "expect_json": expect_json})
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def make_runner(outcome):
    calls = []

    async def runner(url, headers, cfg):
        calls.append({"url": url, "headers": headers})
        if isinstance(outcome, Exception):
            raise outcome
        return outcome
    runner.calls = calls
    return runner


# --------------------------------------------------------------------------- #
# curl route
# --------------------------------------------------------------------------- #

async def test_curl_route_encodes_params_and_keeps_headers():
    runner = make_runner(HttpResult(200, '{"data": []}', via="curl"))
    t = CurlTransport(Config(), runner=runner)
    res = await t.fetch("https://www.olx.ua/api/v1/offers",
                        {"query": "монітор LCD", "filter_float_price:to": 600.0},
                        {"User-Agent": "UA/1", "X-Sitecode": "olxua"})
    assert res.status_code == 200 and res.via == "curl"
    url = runner.calls[0]["url"]
    assert "query=%D0%BC%D0%BE%D0%BD%D1%96%D1%82%D0%BE%D1%80+LCD" in url
    # the colon must survive URL-encoding, otherwise the API ignores the filter
    assert "filter_float_price%3Ato=600.0" in url
    assert runner.calls[0]["headers"]["X-Sitecode"] == "olxua"


async def test_curl_route_rejects_non_json_when_json_expected():
    # OLX answers 200 with an interstitial page instead of JSON
    runner = make_runner(HttpResult(200, "<html>Request blocked</html>"))
    t = CurlTransport(Config(), runner=runner)
    with pytest.raises(TransportFailure):
        await t.fetch("https://www.olx.ua/api/v1/offers", None, {}, expect_json=True)
    assert t.name == "curl"


# --------------------------------------------------------------------------- #
# jina route
# --------------------------------------------------------------------------- #

def test_extract_jina_json_from_markdown_banner():
    payload = {"data": [{"id": 1, "title": "x"}]}
    body = ("Title: \n\nURL Source: https://www.olx.ua/api/v1/offers\n\n"
            "Markdown Content:\n" + json.dumps(payload, ensure_ascii=False))
    assert extract_jina_json(body) == payload
    # already-clean JSON and JSON arrays also parse
    assert extract_jina_json(json.dumps(payload)) == payload
    assert extract_jina_json("Markdown Content:\n[1, 2]") == [1, 2]
    assert extract_jina_json("Markdown Content:\nno json here") is None


async def test_jina_route_prefixes_host_and_reserialises_json():
    payload = load("rest_ad_single.json")
    wrapped = "Title: x\n\nMarkdown Content:\n" + json.dumps(payload)
    runner = make_runner(HttpResult(200, wrapped, via="curl"))
    t = JinaTransport(Config(), runner=runner)
    res = await t.fetch("https://www.olx.ua/api/v1/offers", {"query": "x"}, {},
                        expect_json=True)
    assert runner.calls[0]["url"].startswith("https://r.jina.ai/https://www.olx.ua/api/v1/offers?query=x")
    assert json.loads(res.text) == payload and res.via == "jina"


async def test_jina_route_fails_when_body_is_not_json():
    runner = make_runner(HttpResult(200, "Markdown Content:\nYou've been blocked"))
    t = JinaTransport(Config(), runner=runner)
    with pytest.raises(TransportFailure):
        await t.fetch("https://www.olx.ua/api/v1/offers", None, {}, expect_json=True)


# --------------------------------------------------------------------------- #
# chain
# --------------------------------------------------------------------------- #

async def test_chain_moves_to_next_route_on_403():
    first = FakeRoute("curl", HttpResult(403, "Request blocked"))
    second = FakeRoute("jina", HttpResult(200, '{"data": []}', via="jina"))
    chain = ChainedTransport([first, second])
    res = await chain.fetch("https://www.olx.ua/api/v1/offers", {"query": "x"}, {},
                            expect_json=True)
    assert res.via == "jina" and len(first.calls) == 1 and len(second.calls) == 1
    assert second.calls[0]["expect_json"] is True


async def test_chain_moves_on_failure_exception_and_keeps_429_status():
    first = FakeRoute("curl", HttpResult(429, ""))
    second = FakeRoute("jina", TransportFailure("jina: HTTP 429", status=429))
    chain = ChainedTransport([first, second])
    with pytest.raises(TransportFailure) as ei:
        await chain.fetch("https://www.olx.ua/api/v1/offers", None, {})
    assert ei.value.status == 429  # RetryTransport / HTML fallback read this


async def test_chain_returns_404_without_trying_next_route():
    first = FakeRoute("curl", HttpResult(404, ""))
    second = FakeRoute("jina", HttpResult(200, "{}"))
    chain = ChainedTransport([first, second])
    res = await chain.fetch("https://www.olx.ua/api/v1/offers/1", None, {})
    assert res.status_code == 404 and not second.calls


# --------------------------------------------------------------------------- #
# wiring: config -> service -> rest/html
# --------------------------------------------------------------------------- #

def test_build_transport_defaults_to_curl_then_jina(monkeypatch):
    monkeypatch.delenv("OLX_TRANSPORT_CHAIN", raising=False)
    t = build_transport(Config())
    assert isinstance(t, ChainedTransport) and t.route_names == ["curl", "jina"]


def test_build_transport_honours_env_override(monkeypatch):
    monkeypatch.setenv("OLX_TRANSPORT_CHAIN", "httpx")
    t = build_transport(Config())
    assert not isinstance(t, ChainedTransport) and t.name == "httpx"


def test_html_routes_skip_reader_proxy():
    cfg = Config(transport_chain=("curl", "jina"))
    assert html_routes(cfg) == ("curl",)
    assert html_routes(Config(transport_chain=("jina",))) == ("httpx",)


async def test_rest_client_reads_through_transport_and_reports_block_status():
    payload = load("rest_q_noutbuk.json")
    ok = RestClient(Config(), transport=FakeRoute("curl", HttpResult(200, json.dumps(payload))),
                    limiter=None)
    ads = await ok.search(SearchFilters(query="ноутбук"), 5)
    assert len(ads) == 5 and all(a.id > 0 and a.price.value for a in ads)

    blocked = ChainedTransport([FakeRoute("curl", HttpResult(403, "")),
                                FakeRoute("jina", TransportFailure("403", status=403))])
    with pytest.raises(BlockedError) as ei:
        await RestClient(Config(), transport=blocked).search(SearchFilters(query="x"), 5)
    assert ei.value.status == 403

    gone = RestClient(Config(), transport=ChainedTransport([FakeRoute("curl", HttpResult(404, ""))]))
    with pytest.raises(NotFoundError):
        await gone.get_ad(1)


async def test_html_backend_uses_transport_chain():
    page = ('<div data-testid="l-card"><div data-testid="ad-card-title"><h6>t</h6></div>'
            '<a data-testid="card-title-link" href="/d/uk/obyavlenie/x-ID1234567.html">x</a>'
            '<p data-testid="ad-price">1 грн.</p></div>')
    route = FakeRoute("curl", HttpResult(200, page))
    hb = HtmlBackend(Config(), transport=route)
    ads = await hb.search(SearchFilters(query="x"), 5)
    assert len(ads) == 1 and ads[0].id == 1234567
    assert route.calls[0]["url"].endswith("/uk/list/q-x/")
