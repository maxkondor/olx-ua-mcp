# olx-ua-mcp

[![PyPI](https://img.shields.io/pypi/v/olx-ua-mcp)](https://pypi.org/project/olx-ua-mcp/)
[![Python](https://img.shields.io/pypi/pyversions/olx-ua-mcp)](https://pypi.org/project/olx-ua-mcp/)
[![CI](https://img.shields.io/github/actions/workflow/status/maxkondor/olx-ua-mcp/ci.yml?label=CI)](https://github.com/maxkondor/olx-ua-mcp/actions)

OLX.ua offers client for your AI agent: **MCP server**, **CLI** and **Python library**.

MCP tools: `olx_categories` · `olx_search` · `olx_ad` · `olx_watch_add` · `olx_watch_check` · `olx_watch_list`.
Primary backend is OLX's internal mobile REST API (one request = full ads); an HTML parser is the
resilience fallback. **No seller phones are ever fetched.**

## Quick start: add to your AI agent

No install step — the client runs the server on demand with
[uv](https://docs.astral.sh/uv/): `uvx olx-ua-mcp` (first run downloads it, then it is cached).
Pick your agent:

<details open>
<summary><b>Claude Code</b></summary>

One command, user-wide:

```shell
claude mcp add --scope user olx -- uvx olx-ua-mcp
```

Or per-project — `.mcp.json` in the repo root (gets shared with teammates):

```json
{ "mcpServers": { "olx": { "command": "uvx", "args": ["olx-ua-mcp"] } } }
```

Verify with `claude mcp list`, remove with `claude mcp remove olx`.
</details>

<details>
<summary><b>Claude Desktop</b></summary>

`claude_desktop_config.json`:

```json
{ "mcpServers": { "olx": { "command": "uvx", "args": ["olx-ua-mcp"] } } }
```

Restart the app to pick it up.
</details>

<details>
<summary><b>OpenCode</b></summary>

`~/.config/opencode/opencode.json`:

```json
{
  "mcp": {
    "olx": {
      "type": "local",
      "command": ["uvx", "olx-ua-mcp"],
      "enabled": true
    }
  }
}
```
</details>

<details>
<summary><b>Hermes Agent</b> (Nous Research)</summary>

`~/.hermes/config.yaml`, top-level `mcp_servers` key (YAML, `command` is a string, `args` a list):

```yaml
mcp_servers:
  olx:
    command: "uvx"
    args: ["olx-ua-mcp"]
    enabled: true
    tools:
      include: [olx_categories, olx_search, olx_ad, olx_watch_add, olx_watch_check, olx_watch_list]
```

Or add it from the shell (`--args` must come last), then pick the tools interactively:

```shell
hermes mcp add olx --command uvx --args olx-ua-mcp
```

After editing `config.yaml` by hand, run `/reload mcp` inside a live Hermes session (or restart `hermes chat`) to register the server.
</details>

Then just ask your agent:

> *Find LCD monitors under 5000 грн in Kyiv, newest first.*
> *Add a watch for "rtx 3060" in Lviv and tell me when something new appears.*

Watch dedup is persistent: `olx_watch_check` returns only never-seen ads (local SQLite,
`~/.local/share/olx-mcp/`).

## Use it as a CLI

```shell
uv tool install olx-ua-mcp      # or: pipx install olx-ua-mcp

olx search "монітор LCD" --limit 10 --json
olx ad 941340660
olx watch add gpu --query "rtx 3060" --city-id 268
olx watch check gpu             # only never-seen ads
```

## How requests are made (transport chain)

Plain Python HTTP is not the first choice here: OLX's bot filter fingerprints the TLS
handshake, not the source IP — from a datacenter host the very same
`GET /api/v1/offers` answers **200** to system `curl` (HTTP/2) and **403**
`Request blocked` to `httpx`, `urllib` or `requests`, even with `http2=True`
(`curl --http1.1` gets 403 as well). A silent fallback to the HTML parser in that
situation returns degraded ads — `id=0`, no numeric price, date glued to the city,
watch dedup broken — so the REST call itself has to go through a transport that
works. Routes are tried in order:

| Route | What it does |
|---|---|
| `curl` (default, first) | shells out to system `curl` (HTTP/2, your `User-Agent` + `X-Sitecode`/`Version` headers) |
| `jina` (default, second) | retries the same URL through the `r.jina.ai` reader proxy, which fetches from its own IP — the rescue route when OLX answers 403/429 to your IP |
| `httpx` | the plain client — right choice on a residential IP |

A route is skipped when it answers 401/403/429/5xx, errors out, or returns a body that
is not JSON (an interstitial page). `404` is a real answer and is passed straight through.
When every route fails, the error names each one: `all routes failed: curl: HTTP 403; jina: ...`.
The HTML fallback scrapes with the same chain minus `jina` (the proxy returns markdown,
which the BeautifulSoup selectors cannot read). `curl` must be on `PATH` (or set
`Config(curl_path=...)`).

```shell
OLX_TRANSPORT_CHAIN=curl,jina olx search "монітор LCD"   # default
OLX_TRANSPORT_CHAIN=jina       olx search "монітор LCD"   # proxy only
OLX_TRANSPORT_CHAIN=httpx      olx search "монітор LCD"   # plain client
```

## Development

```shell
git clone https://github.com/maxkondor/olx-ua-mcp && cd olx-ua-mcp
uv sync --dev
uv run pytest                   # 49 offline tests, no network (CI: Python 3.10–3.14)
uv run python scripts/smoke_mcp.py
```

To make an agent use a local clone instead of PyPI, replace `uvx olx-ua-mcp`
with `uv run --directory /path/to/olx-ua-mcp olx-mcp`.

### Release flow

`git tag vX.Y.Z && git push origin main vX.Y.Z` → GitHub Action builds with `uv build`,
attaches sdist+wheel to the **GitHub Release**, and publishes to **PyPI** via
[trusted publishing](https://docs.pypi.org/trusted-publishers/). The PyPI page's README and
version badges are rendered from the tagged commit, so a README change needs a release
(bump the patch version) to appear on PyPI.

### Layout

```
src/olxscraper/
  models.py      pydantic models (REST JSON mapping)
  config.py      endpoint/version/headers knobs
  backends/      rest.py (primary), html.py (fallback), transport.py (curl/jina/httpx chain), base.py (protocol)
  policy.py      rate limiter, retry, TTL cache (injectable clocks for tests)
  store.py       SQLite: seen-ads dedup + saved watches
  service.py     facade shared by CLI and MCP
  cli.py         `olx` command
  mcp_server.py  `olx-mcp` / `olx-ua-mcp` commands (mcp SDK 2.x MCPServer)
```

## API notes (verified 2026-12)

- `GET /api/v1/offers` + `GET /api/v1/offers/<id>` with headers `X-Sitecode: olxua`, `Version: v1.21`.
- Filter params are NOT wrapped in `search[...]` — the wrapped form is silently ignored.
- `city_id` works; pagination by `offset` (links.next hrefs are signed/short-lived — do not chase them).
- Rate limiting: OLX publishes no docs/headers (no Retry-After / X-RateLimit-*). Empirically
  (2026-12-15): ~15-20 rapid requests within 30 min trigger an IP-level 403 lasting ~30 min.
  Client defense: 1.2s min spacing, TTL cache 10 min, retry ONLY on 429/5xx (403 never retried).

## Status / limitations

- Watch dedup is per local SQLite; views/ratings/seller-reviews are JS-only and unsupported.
- HTML fallback covers search/details; deep category browse is REST-only.
- Category ids: top menu only (18), not the full tree.
