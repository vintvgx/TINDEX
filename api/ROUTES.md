# API Route Structure

`app.py` is the Flask entry point (~175 lines). It registers blueprints, owns the two WebSocket handlers (which need direct access to `sock`), and initialises the ORB strategy engine. All HTTP routes live in `routes/`.

---

## Blueprint files

| File | Blueprint name | URL prefix | Owns |
|------|---------------|------------|------|
| `routes/ticker_routes.py` | `ticker` | *(none)* | Ticker research, blog posts, ticker updates, FINVIZ trending |
| `routes/brief_routes.py` | `brief` | *(none)* | Morning brief (TODO 8): `POST /brief/generate` (pg_cron 9:00/9:10/9:20/9:28), `GET /brief/today`, `PATCH /brief/plays/<ticker>` (mode), `POST /brief/plays/<ticker>/confirm` and `/skip`; paper-testing loop: `GET /brief/review`, `POST /brief/review/resolve` (pg_cron 16:15), `GET`/`PATCH /brief/config` |
| `routes/news_routes.py` | `news` | *(none)* | `GET /market-news` — general market news (Finnhub `general_news`) for the Home card's headlines: `[{headline, source, url, image, published_at}]`, newest first, ≤20, cached 15 min |
| `routes/ticker_brief_routes.py` | `ticker_brief` | *(none)* | Ticker sheet brief — one GET per section (`/ticker/<sym>/snapshot`, `levels`, `flow`, `analysts`, `institutional`, `linked`, `catalysts`) + `POST /ticker/<sym>/explain`; always 200 with a `{data, asOf, ttlSeconds, stale}` envelope |
| `routes/yahoo_routes.py` | `yahoo` | *(none)* | Yahoo Finance gainers/losers/trending/most-active, `/watchlist/all` |
| `routes/monitoring_routes.py` | `monitoring` | *(none)* | ORB service, options contract monitor, `/services/*` unified control, global `ORB_SERVICE` / `OPTIONS_MONITOR_SERVICE` state; `POST /admin/restart-server` (Railway deployment restart via `RAILWAY_API_TOKEN` / `RAILWAY_DEPLOYMENT_ID` env vars) |
| `routes/options_routes.py` | `options` | *(none)* | Options chain fetch, track-option CRUD, tracked-options list, suggested contracts |
| `routes/portfolio_routes.py` | `portfolio` | *(none)* | Portfolio price refresh, portfolio metrics |
| `routes/agent_routes.py` | `agent` | *(none)* | TINDEX AI chat (SSE stream), contract AI scoring |
| `routes/flow_routes.py` | `flow` | *(none)* | Unusual Whales flow alerts (global + per-ticker) |
| `routes/strategy_routes.py` | `strategy_bp` | *(none)* | ORB strategy CRUD, immediate-trade engine, strategy WebSocket helper |
| `routes/swing_routes.py` | `swing` | *(none)* | Swing trade pipeline, scores, watchlist, positions (paper+live), run logs |
| `routes/price_level_routes.py` | `price_levels` | *(none)* | Watched key-price-level CRUD (`/price-levels*`) — see `services/strategy/key_level_watcher.py` |
| `routes/muse.py` | `muse` | `/muse` | External API for the Muse assistant — key-protected (`MUSE_API_KEY`), read + watch only, self-describing spec at `/muse/openapi.json`. See `docs/MUSE_API.md` |

> All blueprints use **no `url_prefix`** — every URL path is identical to what it was before the split.

---

## Where to put new routes

| New route is about… | Add to |
|--------------------|--------|
| Stock research, blog/post generation, ticker data | `ticker_routes.py` |
| Yahoo Finance screener / watchlists | `yahoo_routes.py` |
| Starting/stopping background services, ORB monitoring, contract price polling | `monitoring_routes.py` |
| Options chain, tracking contracts, suggested contracts | `options_routes.py` |
| Portfolio positions, P&L, metrics | `portfolio_routes.py` |
| AI chat, AI contract scoring | `agent_routes.py` |
| Option flow / dark pool alerts | `flow_routes.py` |
| ORB strategy config, paper/live toggle, trade history | `strategy_routes.py` |
| Swing trade pipeline, scores, watchlist, positions, logs | `swing_routes.py` |
| Watched key price levels (flow-report levels, confirmation, suggestions) | `price_level_routes.py` |
| Anything the Muse assistant calls (also update `_OPENAPI` in the same file) | `muse.py` |
| WebSocket handlers | `app.py` (needs `sock` object directly) |

---

## Adding a new blueprint

1. Create `routes/<name>_routes.py`:

```python
from flask import Blueprint, jsonify, request
from log.logging_config import get_logger

logger = get_logger(__name__)
bp = Blueprint("<name>", __name__)   # no url_prefix — URLs stay as-is

@bp.route("/your/path", methods=["GET"])
def your_handler():
    ...
```

2. Register it in `app.py`:

```python
from routes.<name>_routes import bp as <name>_bp
app.register_blueprint(<name>_bp)
```

---

## Global state

| Variable | Lives in |
|----------|----------|
| `ORB_SERVICE`, `ORB_TASK`, `orb_lock` | `monitoring_routes.py` |
| `OPTIONS_MONITOR_SERVICE`, `OPTIONS_MONITOR_TASK`, `options_monitor_lock` | `monitoring_routes.py` |
| `_strategy_engines` | `app.py` (init block) + imported by `strategy_routes.py` via `_engines` |
| `price_stream` | `services/websocket/price_stream_service.py` (started in `app.py`) |

---

## Shared helpers

| Helper | Lives in |
|--------|----------|
| `RequestData` / `RequestDataError` dataclasses | `ticker_routes.py` |
| `validate_and_create_ticker_request_data` | `ticker_routes.py` |
| `_build_ticker_context` (live yfinance snapshot for agent) | `agent_routes.py` |
| `DEFAULT_AGENT_SYSTEM_PROMPT` | `agent_routes.py` |
| `SERVICE_REGISTRY` | `monitoring_routes.py` |
