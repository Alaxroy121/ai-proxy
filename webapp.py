"""
Telegram Mini App (WebApp) dashboard for the AI key-rotating proxy.

Served directly from FastAPI at /webapp with static CSS/JS assets at
/webapp/static/webapp.css and /webapp/static/webapp.js, and authenticated
cryptographically using Telegram WebApp initData (HMAC-SHA256).
"""
import hashlib
import hmac
import json
import os
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional
from urllib.parse import parse_qsl

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, Response


_STATIC_DIR = Path(__file__).resolve().parent / "static"


def _admin_ids() -> set:
    return {s.strip() for s in os.getenv("TELEGRAM_ADMIN_IDS", "").split(",") if s.strip()}


def verify_telegram_init_data(
    init_data: str,
    bot_token: str,
    admin_ids: Optional[set] = None,
    max_age_sec: int = 86400,
) -> Dict[str, Any]:
    """Verify Telegram WebApp initData signature and authorize admin user ID."""
    if not init_data or not bot_token:
        raise HTTPException(status_code=401, detail="Missing Telegram initData or bot token")
    try:
        pairs = parse_qsl(init_data, strict_parsing=True)
    except ValueError:
        raise HTTPException(status_code=401, detail="Malformed initData")

    data = dict(pairs)
    recv_hash = data.pop("hash", None)
    if not recv_hash:
        raise HTTPException(status_code=401, detail="Missing initData hash")

    try:
        auth_date = int(data.get("auth_date", "0"))
    except ValueError:
        raise HTTPException(status_code=401, detail="Invalid auth_date")
    if auth_date <= 0 or (time.time() - auth_date) > max_age_sec:
        raise HTTPException(status_code=401, detail="Expired Telegram session; reopen Mini App")

    check_str = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    expected_hash = hmac.new(secret_key, check_str.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected_hash, recv_hash):
        raise HTTPException(status_code=401, detail="Invalid initData signature")

    user_raw = data.get("user")
    if not user_raw:
        raise HTTPException(status_code=401, detail="Missing Telegram user in initData")
    try:
        user_obj = json.loads(user_raw)
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid user JSON in initData")

    uid = str(user_obj.get("id", ""))
    allowed = admin_ids if admin_ids is not None else _admin_ids()
    if not allowed:
        raise HTTPException(status_code=403, detail="TELEGRAM_ADMIN_IDS is not configured")
    if uid not in allowed:
        raise HTTPException(status_code=403, detail="Not authorized (not in TELEGRAM_ADMIN_IDS)")

    return user_obj


DASHBOARD_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no, viewport-fit=cover" />
  <title>AI Proxy Dashboard</title>
  <link rel="preconnect" href="https://fonts.googleapis.com" />
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
  <link href="https://fonts.googleapis.com/css2?family=Bricolage+Grotesque:opsz,wght@12..96,600;12..96,700;12..96,800&family=DM+Sans:wght@400;500;600;700&display=swap" rel="stylesheet" />
  <script src="https://telegram.org/js/telegram-web-app.js"></script>
  <link rel="stylesheet" href="/webapp/static/webapp.css" />
</head>
<body>
  <header class="topbar">
    <div class="topbar-inner">
      <div class="brand">
        <div class="brand-badge">⚡</div>
        <div class="brand-text">AI Proxy<span>.</span></div>
      </div>
      <div class="topbar-actions">
        <span id="storePill" class="pill"><span id="statusDot" class="dot"></span> loading</span>
        <button class="btn icon" onclick="loadState(true)" aria-label="Refresh">
          <span id="refreshIco">↻</span>
        </button>
      </div>
    </div>
  </header>

  <main class="app-shell">
    <div id="skelWrap">
      <div class="skel"></div>
      <div class="skel"></div>
      <div class="skel"></div>
    </div>

    <div id="authErr" class="card hidden"></div>

    <section id="tab-overview" class="tab-panel">
      <div class="grid2">
        <div class="card kpi-card kpi-mint">
          <div class="stat-label">Keys Ready</div>
          <div id="ovKeys" class="stat-val">-</div>
          <div id="ovKeysSub" class="stat-sub">-</div>
        </div>
        <div class="card kpi-card kpi-mustard">
          <div class="stat-label">Total Tokens</div>
          <div id="ovTokens" class="stat-val">-</div>
          <div id="ovTokensSub" class="stat-sub">-</div>
        </div>
        <div class="card kpi-card kpi-sky">
          <div class="stat-label">Total Requests</div>
          <div id="ovReqs" class="stat-val">-</div>
          <div id="ovReqsSub" class="stat-sub">-</div>
        </div>
        <div class="card kpi-card kpi-coral">
          <div class="stat-label">OpenAI Catalog</div>
          <div id="ovEps" class="stat-val">-</div>
          <div id="ovEpsSub" class="stat-sub">-</div>
        </div>
      </div>

      <div class="card">
        <div class="row" style="margin-bottom:10px;">
          <strong>Quick Actions</strong>
          <span class="muted">Tap a site below to inspect keys</span>
        </div>
        <div class="row">
          <button class="btn primary" onclick="openAddKey()">+ Add Key</button>
          <button class="btn primary" onclick="openAddSite()">+ Add Site</button>
          <button class="btn" onclick="syncEndpoints()">🔄 Sync OpenAI</button>
          <button class="btn danger" onclick="resetUsage('')">♻️ Reset All</button>
        </div>
      </div>

      <div id="ovSitesSummary"></div>
    </section>

    <section id="tab-sites" class="tab-panel hidden">
      <div class="row" style="margin-bottom:10px;">
        <strong>Websites (V1–V10)</strong>
        <button class="btn primary" onclick="openAddSite()">+ Add Site</button>
      </div>
      <div id="sitesList"></div>
    </section>

    <section id="tab-keys" class="tab-panel hidden">
      <div class="row" style="margin-bottom:8px;">
        <strong>API Keys</strong>
        <button class="btn primary" onclick="openAddKey()">+ Add Key</button>
      </div>
      <input id="keySearch" class="search-box" type="search" placeholder="Search key, site (V1..V10), or status…" oninput="onKeySearch(this.value)" />
      <div id="keySiteChips" class="chips"></div>
      <div id="keyStatusChips" class="chips"></div>
      <div id="keysList"></div>
    </section>

    <section id="tab-settings" class="tab-panel hidden">
      <div class="card">
        <strong>Runtime &amp; Port</strong>
        <div class="muted" style="margin-top:8px;">Domain URL: <span id="setDomain" class="mono">-</span></div>
        <div class="muted" style="margin-top:6px;">Active Port (API + WebApp): <span id="setPort" class="mono">-</span></div>
        <div class="muted" style="margin-top:6px;">Cloudflare Tunnel: <span id="setTunnel" class="mono">-</span></div>
        <div class="muted" style="margin-top:6px;">Storage: <span id="setStore" class="mono">-</span></div>
        <div class="muted" style="margin-top:6px;">OpenAI Endpoints: <span id="setEndpoints" class="mono">-</span></div>
      </div>

      <div class="card">
        <div class="row" style="margin-bottom:8px;">
          <strong>Server Port (PORT in .env)</strong>
          <button class="btn sm" onclick="scanFreePorts()">🔍 Find Free Ports</button>
        </div>
        <div class="form-row">
          <label>Set single server port (1–65535 or <code>auto</code>)</label>
          <div class="row-nowrap">
            <input id="portInput" placeholder="8000 or auto" />
            <button class="btn primary" onclick="savePort()">Save</button>
          </div>
        </div>
        <div id="freePortsBox" class="chips" style="margin-top:6px;"></div>
      </div>

      <div class="card">
        <strong>BotFather Domain Hint</strong>
        <div class="muted" style="margin-top:6px;">
          Telegram automatically syncs the Dashboard menu button via Bot API (<code>setChatMenuButton</code>) when <code>DOMAIN_URL</code> is HTTPS.
          Telegram security still requires setting your domain once via <code>/setdomain</code> in <b>@BotFather</b> if Telegram rejects launching the WebApp.
        </div>
      </div>
    </section>
  </main>

  <nav class="bottom-nav">
    <div class="bottom-nav-inner">
      <button class="nav-btn active" onclick="switchTab('overview', this)">
        <span class="ico">📊</span><span>Overview</span>
      </button>
      <button class="nav-btn" onclick="switchTab('sites', this)">
        <span class="ico">🌐</span><span>Sites</span>
      </button>
      <button class="nav-btn" onclick="switchTab('keys', this)">
        <span class="ico">🔑</span><span>Keys</span>
      </button>
      <button class="nav-btn" onclick="switchTab('settings', this)">
        <span class="ico">⚙️</span><span>Settings</span>
      </button>
    </div>
  </nav>

  <div id="modalBg" class="modal-backdrop" onclick="if(event.target===this)closeModal()">
    <div class="modal" id="modalBody"></div>
  </div>
  <div id="toast" class="toast"></div>

  <script src="/webapp/static/webapp.js"></script>
</body>
</html>
"""


def register_webapp_routes(
    app: FastAPI,
    *,
    pool,
    sites,
    get_domain_url: Callable[[], str],
    sync_openai_endpoints: Callable[[], Any],
    health_fn: Callable[[], Any],
    check_proxy_auth: Callable[..., Any],
    scan_free_ports_fn: Optional[Callable[[int, int], list]] = None,
    set_env_port_fn: Optional[Callable[[str], int]] = None,
    build_upstream_candidates_fn: Optional[Callable[[str, str], list]] = None,
):
    """Mount the Telegram Mini App dashboard HTML, static CSS/JS, and JSON API on FastAPI."""

    async def check_webapp_auth(request: Request):
        init_data = request.headers.get("x-telegram-init-data", "").strip()
        if not init_data:
            raise HTTPException(status_code=401, detail="Locked: open inside Telegram Mini App only")
        bot_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        verify_telegram_init_data(init_data, bot_token)

    @app.get("/webapp", response_class=HTMLResponse)
    @app.get("/dashboard", response_class=HTMLResponse)
    async def webapp_page():
        return HTMLResponse(DASHBOARD_HTML)

    @app.get("/webapp/static/{filename}")
    async def webapp_static(filename: str):
        if filename not in ("webapp.css", "webapp.js"):
            raise HTTPException(status_code=404, detail="Not Found")
        fpath = _STATIC_DIR / filename
        if not fpath.exists():
            raise HTTPException(status_code=404, detail="Static asset missing")
        media = "text/css; charset=utf-8" if filename.endswith(".css") else "application/javascript; charset=utf-8"
        return Response(content=fpath.read_text(encoding="utf-8"), media_type=media)

    @app.get("/webapp/api/state")
    async def webapp_state(_=Depends(check_webapp_auth)):
        st = await pool.status()
        for idx, item in enumerate(st, start=1):
            item["index"] = idx
        site_list = await sites.list_sites()
        for s in site_list:
            info = sites.next_reset_info(s)
            if info:
                mode, next_ts, left = info
                s["next_reset_ts"] = next_ts
                mins = int(left // 60)
                d, rm = divmod(mins, 1440)
                h, m = divmod(rm, 60)
                cd = f"{d}d {h}h{m:02d}m" if d > 0 else f"{h}h{m:02d}m"
                labels = {"day": "00:00 UTC daily", "week": "Mon 00:00 UTC", "month": "1st 00:00 UTC"}
                s["reset_label"] = f"{labels.get(mode, mode)} · {cd}"
            else:
                s["next_reset_ts"] = 0
                s["reset_label"] = ""
        return {
            "domain_url": get_domain_url(),
            "health": await health_fn(),
            "sites": site_list,
            "keys": st,
        }

    @app.get("/webapp/api/sites/models")
    async def webapp_site_models(sid: str, _=Depends(check_webapp_auth)):
        sid_norm = sites.norm(sid)
        site = sites.get_site(sid_norm)
        if not site:
            raise HTTPException(status_code=404, detail="Unknown site")
        keys = [k for k in pool.keys if k.site == sid_norm]
        key = next((k for k in keys if k.available), keys[0] if keys else None)
        if not key:
            return {"ok": False, "error": "No key assigned to this site", "models": []}
        candidates = (
            build_upstream_candidates_fn(site["url"], "/models")
            if build_upstream_candidates_fn
            else [f"{site['url'].rstrip('/')}/models"]
        )
        headers = {"Accept": "application/json"}
        try:
            resp = None
            async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
                for idx, url in enumerate(candidates):
                    resp = await client.get(url, headers={**headers, "Authorization": f"Bearer {key.key}"})
                    if resp.status_code in (401, 403):
                        resp = await client.get(url, headers={**headers, "X-Api-Key": key.key})
                    if resp.status_code in (404, 405) and idx + 1 < len(candidates):
                        continue
                    break
            if resp is None or resp.status_code >= 400:
                return {
                    "ok": False,
                    "error": f"HTTP {resp.status_code if resp else 'err'}: {(resp.text[:160] if resp else '')}",
                    "models": [],
                }
            data = resp.json()
            arr = data if isinstance(data, list) else (data.get("data") or data.get("models") or [])
            models = []
            seen = set()
            for m in arr:
                mid = m if isinstance(m, str) else (m.get("id") if isinstance(m, dict) else None)
                if mid and mid not in seen:
                    seen.add(mid)
                    models.append(str(mid))
            return {"ok": True, "models": models}
        except Exception as e:
            return {"ok": False, "error": str(e)[:160], "models": []}

    @app.get("/webapp/api/port/check")
    async def webapp_port_check(start: int = 8000, _=Depends(check_webapp_auth)):
        if not scan_free_ports_fn:
            return {"free_ports": []}
        return {"free_ports": scan_free_ports_fn(max(1024, min(65000, start)), 8)}

    @app.post("/webapp/api/port/set")
    async def webapp_port_set(request: Request, _=Depends(check_webapp_auth)):
        if not set_env_port_fn:
            raise HTTPException(status_code=500, detail="Port config unavailable")
        body = await request.json()
        raw = str(body.get("port") or "").strip()
        try:
            port = set_env_port_fn(raw)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        return {"ok": True, "port": port, "note": "restart proxy to bind new port"}

    @app.post("/webapp/api/keys/add")
    async def webapp_add_key(request: Request, _=Depends(check_webapp_auth)):
        import re
        body = await request.json()
        raw_key = str(body.get("key") or "").strip()
        site = sites.norm(str(body.get("site") or "V1"))
        items = [k for k in re.split(r"[\s,;]+", raw_key) if k]
        if not items:
            raise HTTPException(status_code=400, detail="At least one key is required")
        added, dups = await pool.add_keys(items, site=site)
        if not added:
            raise HTTPException(status_code=400, detail="All provided keys already exist")
        return {"ok": True, "added": len(added), "duplicates": len(dups)}

    @app.post("/webapp/api/keys/toggle")
    async def webapp_toggle_key(request: Request, _=Depends(check_webapp_auth)):
        body = await request.json()
        ident = str(body.get("index") or body.get("ident") or "").strip()
        enabled = bool(body.get("enabled"))
        masked = await pool.set_enabled(ident, enabled)
        if not masked:
            raise HTTPException(status_code=404, detail="Key not found")
        return {"ok": True, "key": masked}

    @app.post("/webapp/api/keys/delete")
    async def webapp_delete_key(request: Request, _=Depends(check_webapp_auth)):
        body = await request.json()
        ident = str(body.get("index") or body.get("ident") or "").strip()
        masked = await pool.remove_key(ident)
        if not masked:
            raise HTTPException(status_code=404, detail="Key not found")
        return {"ok": True, "key": masked}

    @app.post("/webapp/api/keys/limits")
    async def webapp_key_limits(request: Request, _=Depends(check_webapp_auth)):
        body = await request.json()
        ident = str(body.get("index") or body.get("ident") or "").strip()
        masked = None
        if "token_limit" in body:
            masked = await pool.set_token_limit(ident, int(body["token_limit"]))
        if "req_limit" in body:
            masked = await pool.set_req_limit(ident, int(body["req_limit"]))
        if "rpm_limit" in body:
            masked = await pool.set_rpm_limit(ident, int(body["rpm_limit"]))
        if not masked:
            raise HTTPException(status_code=404, detail="Key not found")
        return {"ok": True, "key": masked}

    @app.post("/webapp/api/sites/add")
    async def webapp_add_site(request: Request, _=Depends(check_webapp_auth)):
        body = await request.json()
        url = str(body.get("url") or "").strip()
        title = str(body.get("title") or "").strip()
        sid = await sites.add_site(url)
        if not sid:
            raise HTTPException(status_code=400, detail="Valid http(s) URL required or all 10 slots full")
        if title:
            await sites.set_title(sid, title)
        return {"ok": True, "site": sid}

    @app.post("/webapp/api/sites/update")
    async def webapp_update_site(request: Request, _=Depends(check_webapp_auth)):
        body = await request.json()
        sid = sites.norm(str(body.get("sid") or ""))
        if not sites.get_site(sid):
            raise HTTPException(status_code=404, detail="Unknown site")
        if body.get("url"):
            if not await sites.set_url(sid, str(body["url"])):
                raise HTTPException(status_code=400, detail="Invalid http(s) URL")
        await sites.configure_site(
            sid,
            token_budget=body.get("token_budget"),
            req_budget=body.get("req_budget"),
            req_per_min=body.get("req_per_min"),
            timeout=body.get("timeout"),
            title=body.get("title"),
        )
        if body.get("reset_spec") is not None:
            await sites.set_reset(sid, str(body["reset_spec"]))
        return {"ok": True}

    @app.post("/webapp/api/sites/delete")
    async def webapp_delete_site(request: Request, _=Depends(check_webapp_auth)):
        body = await request.json()
        sid = sites.norm(str(body.get("sid") or ""))
        if any(k.site == sid for k in pool.keys):
            raise HTTPException(status_code=400, detail="Remove site keys first")
        if not await sites.remove_site(sid):
            raise HTTPException(status_code=400, detail="Cannot remove site")
        return {"ok": True}

    @app.post("/webapp/api/reset")
    async def webapp_reset(request: Request, _=Depends(check_webapp_auth)):
        body = await request.json()
        sid = str(body.get("site_id") or "").strip()
        await pool.reset_usage(sites.norm(sid) if sid else None)
        return {"ok": True}

    @app.post("/webapp/api/endpoints/sync")
    async def webapp_sync_endpoints(_=Depends(check_webapp_auth)):
        return await sync_openai_endpoints()
