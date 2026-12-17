"""
Telegram DM control bot for the AI key-rotating proxy.
Polling mode (no webhook/firewall needed). Owner-only via TELEGRAM_ADMIN_IDS.
Shares the same KeyPool object (same process) -> live health + config changes.

Upgraded for Telegram Bot API 10.0 (python-telegram-bot >= 22.7):
  - HTML formatting with <blockquote> & collapsible <blockquote expandable> cards
  - Styled inline buttons (PRIMARY / SUCCESS / DANGER)
  - One-tap CopyTextButton for site endpoints, URLs, and model names
  - Disabled link previews, typing chat actions, native MenuButtonCommands, reactions
"""
import html
import inspect
import os
import re

from telegram import (
    BotCommand,
    BotCommandScopeAllPrivateChats,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MenuButtonCommands,
    MenuButtonWebApp,
    Update,
    WebAppInfo,
)
from telegram.constants import ChatAction, ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    Defaults,
    MessageHandler,
    filters,
)

try:
    from telegram import CopyTextButton
except ImportError:
    CopyTextButton = None

try:
    from telegram import LinkPreviewOptions
except ImportError:
    LinkPreviewOptions = None

try:
    from telegram.constants import KeyboardButtonStyle
    STYLE_PRIMARY = KeyboardButtonStyle.PRIMARY
    STYLE_SUCCESS = KeyboardButtonStyle.SUCCESS
    STYLE_DANGER = KeyboardButtonStyle.DANGER
except ImportError:
    STYLE_PRIMARY = None
    STYLE_SUCCESS = None
    STYLE_DANGER = None

_BTN_PARAMS = set(inspect.signature(InlineKeyboardButton.__init__).parameters)
_SUPPORTS_STYLE = "style" in _BTN_PARAMS and STYLE_PRIMARY is not None
_SUPPORTS_COPY = "copy_text" in _BTN_PARAMS and CopyTextButton is not None

PENDING_TTL = 300  # seconds to reply with a budget number
GUIDED_ACTIONS = ("limit", "reqlimit", "reqmin", "rm")

ADMIN_IDS = {s.strip() for s in os.getenv("TELEGRAM_ADMIN_IDS", "").split(",") if s.strip()}
MILESTONES = (50, 80, 100)  # live progress pushes when a key crosses these %


def _h(value) -> str:
    """Escape dynamic text safely for Telegram HTML parse mode."""
    return html.escape(str(value), quote=False)


def _btn(
    text: str,
    *,
    style: str | None = None,
    copy_text: str | None = None,
    **kwargs,
) -> InlineKeyboardButton:
    """Create an InlineKeyboardButton using Bot API 10.0 styles/copy_text when supported."""
    if style is not None and _SUPPORTS_STYLE:
        kwargs["style"] = style
    if copy_text is not None:
        if _SUPPORTS_COPY:
            kwargs["copy_text"] = CopyTextButton(text=copy_text)
        elif "callback_data" not in kwargs and "url" not in kwargs:
            kwargs["callback_data"] = "noop"
    return InlineKeyboardButton(text, **kwargs)


async def _typing(update: Update):
    try:
        if update.effective_chat:
            await update.effective_chat.send_action(ChatAction.TYPING)
    except Exception:
        pass


async def _react(update: Update, emoji: str = "👍"):
    try:
        if update.effective_message and hasattr(update.effective_message, "set_reaction"):
            await update.effective_message.set_reaction(emoji)
    except Exception:
        pass


COMMAND_MENU = [
    ("start", "Control panel with buttons"),
    ("dashboard", "Open in-app WebApp dashboard"),
    ("health", "Upstream + overall usage"),
    ("stats", "Keys by website: /stats [V1]"),
    ("config", "Budget, store, timeouts"),
    ("sites", "List upstream websites V1–V10"),
    ("siteadd", "Add website: /siteadd <url>"),
    ("sitename", "Set site title: /sitename <V1> <name>"),
    ("siteuse", "Fix website URL: /siteuse <V1> <url>"),
    ("siteswap", "Swap two sites: /siteswap <V1> <V2>"),
    ("models", "List upstream models: /models [V1]"),
    ("sitereset", "Auto-reset: /sitereset <V1> <day|week|month|off>"),
    ("sitelimit", "Site token budget: /sitelimit <V1> <n>"),
    ("sitereqlimit", "Site request budget: /sitereqlimit <V1> <n>"),
    ("sitereqmin", "Site req/min/key: /sitereqmin <V1> <rpm>"),
    ("sitetimeout", "Site timeout: /sitetimeout <V1> <sec>"),
    ("siteheaders", "Site headers: /siteheaders <V1> <ref> <title>"),
    ("siterm", "Remove website: /siterm <V1>"),
    ("add", "Add keys: /add [V1] key1, key2, ..."),
    ("limit", "Token budget per key: /limit <num> <n>"),
    ("reqlimit", "Request budget per key: /reqlimit <num> <n>"),
    ("reqmin", "Req/min limit per key: /reqmin <num> <rpm>"),
    ("syncendpoints", "Sync OpenAI endpoints now"),
    ("port", "Check free ports or set PORT"),
    ("rm", "Remove a key: /rm <num>"),
    ("enable", "Re-enable a key: /enable <num>"),
    ("disable", "Take a key offline: /disable <num>"),
    ("reset", "Zero all token/request counters"),
    ("cancel", "Cancel a pending input"),
    ("menu", "Re-sync the / command menu now"),
    ("help", "All commands guide"),
]

HELP_TEXT = (
    "🤖 <b>AI Key-Rotating Proxy Commands (V1–V10)</b>\n\n"
    "<blockquote>📊 <b>Monitoring:</b>\n"
    "/dashboard – open in-app Telegram Mini App dashboard\n"
    "/health – totals, store health &amp; sites status\n"
    "/stats <code>[V1..V10]</code> – keys and metrics grouped by website\n"
    "/models <code>[V1..V10]</code> – fetch accepted models from upstream\n"
    "/config – global budget, store, retries &amp; timeouts</blockquote>\n\n"
    "<blockquote expandable>🌐 <b>Sites Management (V1 through V10):</b>\n"
    "/sites – list all configured websites with routing paths\n"
    "/siteadd &lt;url&gt; – add website to next available slot\n"
    "/sitename &lt;V1..V10&gt; &lt;title&gt; – set friendly name\n"
    "/siteuse &lt;V1..V10&gt; &lt;url&gt; – set or inspect site upstream URL\n"
    "/siteswap &lt;V1&gt; &lt;V2&gt; – exchange URLs, schedules and keys\n"
    "/sitereset &lt;V1..V10&gt; &lt;day|week|month|off&gt; – UTC calendar reset (00:00 UTC)\n"
    "/sitelimit &lt;V1..V10&gt; &lt;tokens&gt; – default token budget/key\n"
    "/sitereqlimit &lt;V1..V10&gt; &lt;n&gt; – default request budget/key\n"
    "/sitereqmin &lt;V1..V10&gt; &lt;rpm&gt; – max req/min per key\n"
    "/sitetimeout &lt;V1..V10&gt; &lt;sec&gt; – request timeout on that site\n"
    "/siteheaders &lt;V1..V10&gt; &lt;ref&gt; &lt;title&gt; – custom headers\n"
    "/siterm &lt;V1..V10&gt; – remove website slot\n"
    "/syncendpoints – update OpenAI endpoint list from OpenAPI spec\n"
    "/port <code>[port|auto]</code> – check free ports or set PORT in .env</blockquote>\n\n"
    "<blockquote expandable>🔑 <b>Keys Management:</b>\n"
    "/add <code>[V1..V10]</code> &lt;key1, key2, …&gt; – add one or many keys\n"
    "/limit &lt;num&gt; &lt;tokens&gt; – token budget (<code>0</code>/<code>off</code> = unlimited)\n"
    "/reqlimit &lt;num&gt; &lt;n&gt; – request budget (<code>0</code>/<code>off</code> = unlimited)\n"
    "/reqmin &lt;num&gt; &lt;rpm&gt; – req/min cap (<code>0</code>/<code>off</code> = unlimited)\n"
    "/rm &lt;num|mask&gt; – remove key\n"
    "/enable &lt;num&gt; – re-enable key\n"
    "/disable &lt;num&gt; – take key offline\n"
    "/reset – zero all token and request counters\n"
    "/cancel – cancel guided input\n"
    "/menu – force re-sync of this / menu</blockquote>\n\n"
    "💡 <b>Path Routing:</b> <code>/v1/…</code>→V1 … <code>/v10/…</code>→V10\n"
    "📈 <b>Live Push:</b> Automatic alerts at 50%, 80%, and 100% per key."
)

def webapp_url() -> str:
    try:
        import app as appmod
        domain = appmod.get_domain_url()
        return f"{domain}/webapp" if domain.startswith("https://") else ""
    except Exception:
        return ""


def main_keyboard() -> InlineKeyboardMarkup:
    rows = []
    wurl = webapp_url()
    if wurl:
        rows.append([_btn("📱 Open Dashboard", web_app=WebAppInfo(url=wurl), style=STYLE_PRIMARY)])
    rows.extend([
        [_btn("📊 Stats", callback_data="stats", style=STYLE_PRIMARY),
         _btn("❤️ Health", callback_data="health", style=STYLE_SUCCESS)],
        [_btn("🌐 Sites (V1–V10)", callback_data="sites", style=STYLE_PRIMARY),
         _btn("⚙️ Config", callback_data="config")],
        [_btn("🎛 Limits & Keys", callback_data="limitsmenu"),
         _btn("🔄 Sync OpenAI", callback_data="syncendpoints")],
        [_btn("♻️ Reset Counters", callback_data="reset:ask", style=STYLE_DANGER),
         _btn("📋 Menu", callback_data="menu"),
         _btn("ℹ️ Help", callback_data="help")],
    ])
    return InlineKeyboardMarkup(rows)


MAIN_KEYBOARD = main_keyboard()

HOME_BUTTON = _btn("🏠 Panel", callback_data="panel", style=STYLE_PRIMARY)

LIMITS_KEYBOARD = InlineKeyboardMarkup([
    [_btn("🪙 Token Budget", callback_data="guided:limit", style=STYLE_PRIMARY),
     _btn("🧾 Request Budget", callback_data="guided:reqlimit", style=STYLE_PRIMARY)],
    [_btn("🚦 Req/Min (RPM)", callback_data="guided:reqmin", style=STYLE_PRIMARY),
     _btn("🗑 Remove Key", callback_data="guided:rm", style=STYLE_DANGER)],
    [HOME_BUTTON],
])


def _site_badge(keys) -> str:
    if not keys:
        return "⚪"
    usable = sum(1 for k in keys if k.available)
    if usable == 0:
        return "⛔"
    return "✅" if usable == len(keys) else "⚠️"


def panel_text(pool) -> str:
    import app as appmod
    total = len(pool.keys)
    avail = sum(1 for k in pool.keys if k.available)
    used = sum(k.tokens_used for k in pool.keys)
    overall_tokens = _bar(used, _cap_sum(pool.keys))
    req_used = sum(k.req_used for k in pool.keys)
    req_cap = _req_cap_sum(pool.keys)
    has_req = any(k.eff_req_limit() > 0 for k in pool.keys)
    req_line = (
        f"🧾 Requests {_bar(req_used, req_cap) if req_cap else f'<code>{req_used:,}</code> reqs'}\n"
        if (has_req or req_used > 0) else ""
    )
    site_lines = []
    for s in appmod.sites.sites:
        keys = [k for k in pool.keys if k.site == s["id"]]
        usable = sum(1 for k in keys if k.available)
        badge = _site_badge(keys)
        title_suffix = f" · <code>{_h(s['title'][:14])}</code>" if s.get("title") else ""
        rpm_bit = f" · {s['req_per_min']}/m" if (s.get("req_per_min") or 0) > 0 else ""
        site_lines.append(f"{badge} <code>{_h(s['id'])}</code> <b>{usable}/{len(keys)}</b>{title_suffix}{rpm_bit}")
    store_ok = getattr(pool, "store_ok", True)
    store = "ok" if store_ok else "⚠️ issue"
    store_err = getattr(pool, "last_store_error", "")
    pend = pool.pending_count()
    tail = ""
    if pend:
        tail += f"\n⚠️ <code>{pend}</code> updates unsynced"
    if store_err and not store_ok:
        tail += f"\n⚠️ Storage error: <code>{_h(store_err[:80])}</code>"
    sites_block = "\n".join(site_lines) or "<code>no sites</code>"
    return (
        "🤖 <b>Proxy Control (V1–V10)</b>\n"
        f"🔑 <b>{avail}/{total}</b> keys ready · 💾 store {_h(store)}\n\n"
        f"<blockquote>🌐 <b>Sites Status:</b>\n{sites_block}</blockquote>\n\n"
        f"<blockquote>📊 Tokens {overall_tokens}\n"
        f"{req_line}"
        "🎯 Rotation: Key 1 → 2 → 3 as limits fill\n"
        "📈 Live alerts at 50% · 80% · 100%</blockquote>" + tail
    )


def stats_keyboard(pool, site_id=None) -> InlineKeyboardMarkup:
    if site_id:
        items = [(i, ks) for i, ks in enumerate(pool.keys, start=1) if ks.site == site_id]
        tag = lambda n: f"tg:{n}:{site_id}"
    else:
        items = [(i, ks) for i, ks in enumerate(pool.keys, start=1)]
        tag = lambda n: f"toggle:{n}"
    rows, row = [], []
    for i, ks in items:
        if ks.disabled:
            icon, st = "⛔", STYLE_DANGER
        elif not ks.available:
            icon, st = "❌", STYLE_DANGER
        else:
            icon, st = "✅", STYLE_SUCCESS
        row.append(_btn(f"{i} {icon}", callback_data=tag(i), style=st))
        if len(row) == 4:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    if site_id:
        rows.append([
            _btn("🧠 Models", callback_data=f"models:{site_id}", style=STYLE_PRIMARY),
            _btn("🌐 Site", callback_data=f"site:{site_id}", style=STYLE_PRIMARY),
        ])
        rows.append([
            _btn("🌐 Websites", callback_data="stats"),
            HOME_BUTTON,
        ])
    else:
        rows.append([
            _btn("🔄 Refresh", callback_data="refresh:stats", style=STYLE_PRIMARY),
            _btn("♻️ Reset", callback_data="reset:ask", style=STYLE_DANGER),
        ])
        rows.append([
            _btn("🌐 Sites", callback_data="sites"),
            HOME_BUTTON,
        ])
    return InlineKeyboardMarkup(rows)


async def stats_picker_keyboard(pool) -> InlineKeyboardMarkup:
    import app as appmod
    rows = []
    curr_row = []
    for s in await appmod.sites.list_sites():
        keys = [k for k in pool.keys if k.site == s["id"]]
        usable = sum(1 for k in keys if k.available)
        title_str = f" {s['title'][:6]}" if s.get("title") else ""
        st = STYLE_SUCCESS if usable == len(keys) and keys else (STYLE_DANGER if keys and usable == 0 else None)
        curr_row.append(_btn(
            f"{_site_badge(keys)} {s['id']}{title_str} ({usable}/{len(keys)})",
            callback_data=f"statssite:{s['id']}",
            style=st,
        ))
        if len(curr_row) == 2:
            rows.append(curr_row)
            curr_row = []
    if curr_row:
        rows.append(curr_row)
    rows.append([_btn("🌍 All sites", callback_data="statssite:ALL", style=STYLE_PRIMARY)])
    rows.append([_btn("🌐 Sites", callback_data="sites"), HOME_BUTTON])
    return InlineKeyboardMarkup(rows)


def health_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [_btn("📊 Stats", callback_data="stats", style=STYLE_PRIMARY),
         _btn("🌐 Sites", callback_data="sites", style=STYLE_PRIMARY)],
        [_btn("🔄 Refresh", callback_data="refresh:health"),
         HOME_BUTTON],
    ])


def sites_keyboard(pool=None) -> InlineKeyboardMarkup:
    import app as appmod
    rows = []
    curr_row = []
    for s in appmod.sites.sites:
        keys = [k for k in pool.keys if k.site == s["id"]] if pool is not None else []
        usable = sum(1 for k in keys if k.available)
        title_str = f" {s['title'][:6]}" if s.get("title") else ""
        btn_text = f"{_site_badge(keys)} {s['id']}{title_str} ({usable}/{len(keys)})"
        st = STYLE_SUCCESS if usable == len(keys) and keys else (STYLE_DANGER if keys and usable == 0 else None)
        curr_row.append(_btn(btn_text, callback_data=f"site:{s['id']}", style=st))
        if len(curr_row) == 2:
            rows.append(curr_row)
            curr_row = []
    if curr_row:
        rows.append(curr_row)
    rows.append([_btn("📊 All Stats", callback_data="statssite:ALL", style=STYLE_PRIMARY),
                 _btn("❤️ Health", callback_data="health", style=STYLE_SUCCESS)])
    rows.append([_btn("🔄 Refresh", callback_data="refresh:sites"),
                 HOME_BUTTON])
    return InlineKeyboardMarkup(rows)


def site_detail_keyboard(sid: str) -> InlineKeyboardMarkup:
    import app as appmod
    known = [s["id"] for s in appmod.sites.sites]
    sid = appmod.SiteManager.norm(sid)
    site = appmod.sites.get_site(sid)
    prev_sid = next_sid = sid
    if sid in known and len(known) > 1:
        idx = known.index(sid)
        prev_sid = known[(idx - 1) % len(known)]
        next_sid = known[(idx + 1) % len(known)]

    rows = []
    if len(known) > 1:
        rows.append([
            _btn(f"⬅️ {prev_sid}", callback_data=f"site:{prev_sid}"),
            _btn("🌐 Sites (V1–V10)", callback_data="sites"),
            _btn(f"{next_sid} ➡️", callback_data=f"site:{next_sid}"),
        ])
    else:
        rows.append([_btn("🌐 Sites (V1–V10)", callback_data="sites")])

    rows.append([
        _btn(f"📊 Keys ({sid})", callback_data=f"statssite:{sid}", style=STYLE_PRIMARY),
        _btn("🧠 Models", callback_data=f"models:{sid}", style=STYLE_PRIMARY),
    ])
    domain = appmod.get_domain_url()
    ep_path = f"{domain}/v{sid[1:].lower()}/chat/completions" if domain else f"/v{sid[1:].lower()}/chat/completions"
    copy_row = [_btn(f"📋 Copy /v{sid[1:].lower()}", copy_text=ep_path)]
    if site and site.get("url"):
        copy_row.append(_btn("🔗 Copy URL", copy_text=site["url"]))
    rows.append(copy_row)
    rows.append([
        _btn("🔄 Refresh", callback_data=f"site:{sid}"),
        HOME_BUTTON,
    ])
    return InlineKeyboardMarkup(rows)


def models_keyboard(sid: str, first_model: str | None = None) -> InlineKeyboardMarkup:
    import app as appmod
    known = [s["id"] for s in appmod.sites.sites]
    sid = appmod.SiteManager.norm(sid)
    prev_sid = next_sid = sid
    if sid in known and len(known) > 1:
        idx = known.index(sid)
        prev_sid = known[(idx - 1) % len(known)]
        next_sid = known[(idx + 1) % len(known)]

    rows = []
    if len(known) > 1:
        rows.append([
            _btn(f"⬅️ {prev_sid}", callback_data=f"models:{prev_sid}"),
            _btn(f"🌐 Site {sid}", callback_data=f"site:{sid}"),
            _btn(f"{next_sid} ➡️", callback_data=f"models:{next_sid}"),
        ])
    else:
        rows.append([_btn(f"🌐 Site {sid}", callback_data=f"site:{sid}")])

    rows.append([
        _btn("🔄 Refresh models", callback_data=f"models:{sid}:r", style=STYLE_PRIMARY),
        _btn("🌐 All Sites", callback_data="sites"),
    ])
    if first_model:
        rows.append([_btn(f"📋 Copy {first_model[:20]}", copy_text=first_model)])
    rows.append([HOME_BUTTON])
    return InlineKeyboardMarkup(rows)


RESET_CONFIRM_KEYBOARD = InlineKeyboardMarkup([
    [_btn("✅ Yes, zero them", callback_data="reset:yes", style=STYLE_DANGER),
     _btn("❌ Cancel", callback_data="reset:no", style=STYLE_SUCCESS)],
])


def _fmt_reset_sched(site: dict) -> str:
    import app as appmod
    info = appmod.SiteManager.next_reset_info(site)
    if not info:
        return ""
    mode, _, left = info
    total_mins = int(left // 60)
    days, rem_m = divmod(total_mins, 1440)
    hrs, mins = divmod(rem_m, 60)
    cd = f"{days}d {hrs}h{mins:02d}m" if days > 0 else f"{hrs}h{mins:02d}m"
    if mode == "day":
        return f"🔁 day (00:00 UTC · {cd})"
    if mode == "week":
        return f"🔁 week (Mon 00:00 UTC · {cd})"
    if mode == "month":
        return f"🔁 month (1st 00:00 UTC · {cd})"
    rh = float(site.get("reset_hours") or 0)
    return f"🔁 {rh:g}h (~{cd})"


async def render_sites(pool=None) -> str:
    import app as appmod
    domain = appmod.get_domain_url()
    lines = []
    for s in await appmod.sites.list_sites():
        keys = [k for k in pool.keys if k.site == s["id"]] if pool is not None else []
        usable = sum(1 for k in keys if k.available)
        keys_note = f"{usable}/{len(keys)}"
        title_bit = f" <code>{_h(s['title'])}</code>" if s.get("title") else ""
        sched_txt = _fmt_reset_sched(s)
        sched = f" · {sched_txt}" if sched_txt else ""
        bits = ""
        if (s.get("token_budget") or 0) > 0:
            bits += f" · lim {_fmt(s['token_budget'])}"
        if (s.get("req_budget") or 0) > 0:
            bits += f" · req {_fmt(s['req_budget'])}"
        if (s.get("req_per_min") or 0) > 0:
            bits += f" · {s['req_per_min']}/m"
        if (s.get("timeout") or 0) > 0:
            bits += f" · t/o {s['timeout']}s"
        if s.get("referer") or s.get("title"):
            bits += " · H"
        ep_prefix = f"/v{s['id'][1:].lower()}"
        proxy_ep = f"<code>{_h(domain + ep_prefix)}</code> → " if domain else f"<code>{_h(ep_prefix)}</code> → "
        lines.append(
            f"{_site_badge(keys)} <code>{_h(s['id'])}</code>{title_bit} ({keys_note}) · "
            f"{proxy_ep}<code>{_h(s['url'])}</code>{sched}{bits}"
        )
    body = "\n".join(lines or ["(none)"])
    if domain:
        foot = (
            f"💡 <b>Endpoints:</b> <code>{_h(domain)}/v1</code> … <code>{_h(domain)}/v10</code> "
            "(isolated per site)."
        )
    else:
        foot = "💡 <b>Path routing:</b> <code>/v1/…</code>→V1 … <code>/v10/…</code>→V10 (set <code>DOMAIN_URL</code> in .env)."
    return (
        "🌐 <b>Websites (V1–V10) — tap one for details</b>\n\n"
        f"<blockquote>{body}</blockquote>\n\n"
        f"{foot}"
    )


async def render_site_detail(pool, sid: str) -> str:
    import app as appmod
    sid = appmod.SiteManager.norm(sid)
    site = appmod.sites.get_site(sid)
    if site is None:
        return "❓ Unknown site."
    domain = appmod.get_domain_url()
    keys = [k for k in pool.keys if k.site == sid]
    usable = sum(1 for k in keys if k.available)
    used = sum(k.tokens_used for k in keys)
    nxt = await pool.next_key(sid)
    nxt_txt = "none available"
    if nxt is not None:
        num = next((i for i, k in enumerate(pool.keys, 1) if k is nxt), "?")
        nxt_txt = f"<code>{_h(nxt.masked)}</code> (#{num})"
    title_hdr = f" — <code>{_h(site['title'])}</code>" if site.get("title") else ""
    ep_prefix = f"/v{sid[1:].lower()}"
    ep_line = (
        f"🛣 Endpoint: <code>{_h(domain + ep_prefix)}/chat/completions</code>"
        if domain else f"🛣 Endpoint: <code>{_h(ep_prefix)}/chat/completions</code> (or <code>/V{sid[1:]}/…</code>)"
    )
    lines = [
        f"🌐 <b>Site {_h(sid)}</b>{title_hdr}",
        f"🔗 Upstream: <code>{_h(site['url'])}</code>",
        ep_line,
        "",
        f"🔑 <b>{usable}/{len(keys)}</b> keys usable",
        f"▶️ Next key in rotation: {nxt_txt}",
        f"📊 Tokens: {_bar(used, _cap_sum(keys))}",
    ]
    req_used = sum(k.req_used for k in keys)
    req_caps = [k.eff_req_limit() for k in keys]
    if any(c > 0 for c in req_caps):
        if all(c > 0 for c in req_caps):
            lines.append(f"🧾 Requests: {_bar(req_used, sum(req_caps))}")
        else:
            lines.append(f"🧾 Requests: <code>{req_used:,}</code> (mixed limits)")
    elif req_used > 0:
        lines.append(f"🧾 Requests: <code>{req_used:,}</code> (no limit)")
    sched_txt = _fmt_reset_sched(site)
    if sched_txt:
        lines.append(sched_txt)
    else:
        lines.append("🔁 Auto-reset: off")
    if (site.get("token_budget") or 0) > 0:
        lines.append(f"⚙️ Token budget/key: <code>{_fmt(site['token_budget'])}</code>")
    if (site.get("req_budget") or 0) > 0:
        lines.append(f"⚙️ Request budget/key: <code>{site['req_budget']:,}</code>")
    if (site.get("req_per_min") or 0) > 0:
        lines.append(f"🚦 Rate limit/key: <code>{site['req_per_min']:,} req/min</code>")
    if (site.get("timeout") or 0) > 0:
        lines.append(f"⏱ Timeout: <code>{site['timeout']}s</code>")
    if site.get("referer") or site.get("title"):
        lines.append("🏷 Custom headers: on")
    lines.append("")
    lines.append("Tap 🧠 <b>Models</b> to see the exact model names this site accepts.")
    return "\n".join(lines)


async def fetch_site_models(pool, sid: str, bot_data, force: bool = False) -> str:
    """Fetch /models from one site so V4 etc. are easy to verify."""
    import app as appmod
    import httpx
    import time
    sid = appmod.SiteManager.norm(sid)
    site = appmod.sites.get_site(sid)
    if site is None:
        return "❓ Unknown site."
    cache = bot_data.setdefault("models_cache", {})
    now = time.time()
    hit = cache.get(sid)
    if hit and not force and now - hit[0] < 300:
        models, err = hit[1], hit[2]
    else:
        models, err = [], ""
        keys = [k for k in pool.keys if k.site == sid]
        key = next((k for k in keys if k.available), keys[0] if keys else None)
        if key is None:
            err = "no key assigned to this site"
        else:
            candidates = appmod.build_upstream_candidates(site["url"], "/models")
            headers = {"Accept": "application/json"}
            if site.get("referer") or appmod.HTTP_REFERER:
                headers["HTTP-Referer"] = site.get("referer") or appmod.HTTP_REFERER
            if site.get("title") or appmod.X_TITLE:
                headers["X-Title"] = site.get("title") or appmod.X_TITLE
            try:
                resp = None
                async with httpx.AsyncClient(timeout=20, follow_redirects=True) as client:
                    for idx, url in enumerate(candidates):
                        resp = await client.get(
                            url, headers={**headers, "Authorization": f"Bearer {key.key}"})
                        if resp.status_code in (401, 403):
                            resp = await client.get(
                                url, headers={**headers, "X-Api-Key": key.key})
                        if resp.status_code in (404, 405) and idx + 1 < len(candidates):
                            continue
                        break
                if resp.status_code >= 400:
                    err = f"HTTP {resp.status_code}: {resp.text[:160]}"
                else:
                    data = resp.json()
                    arr = data if isinstance(data, list) else (
                        data.get("data") or data.get("models") or [])
                    seen = set()
                    for m in arr:
                        mid = m if isinstance(m, str) else (
                            m.get("id") if isinstance(m, dict) else None)
                        if mid and mid not in seen:
                            seen.add(mid)
                            models.append(str(mid))
                    if not models:
                        err = "upstream returned no models"
            except Exception as e:
                err = str(e)[:160]
        cache[sid] = (now, models, err)

    if err:
        return (
            f"🧠 <b>{_h(sid)} models</b>\n<code>{_h(site['url'])}</code>\n\n"
            f"❌ <code>{_h(err)}</code>\n\nCheck <code>/siteuse {_h(sid)} &lt;url&gt;</code> or the site key."
        )
    show = models[:45]
    model_lines = [f"{i}. <code>{_h(m)}</code>" for i, m in enumerate(show, 1)]
    if len(models) > len(show):
        model_lines.append(f"… +{len(models) - len(show)} more")
    tag = "blockquote expandable" if len(model_lines) > 10 else "blockquote"
    domain = appmod.get_domain_url()
    ep_show = f"{domain}/v{sid[1:].lower()}/chat/completions" if domain else f"/v{sid[1:].lower()}/chat/completions"
    return (
        f"🧠 <b>{_h(sid)} models</b> ({len(models)})\n"
        f"<code>{_h(site['url'])}</code>\n\n"
        f"<{tag}>{chr(10).join(model_lines)}</blockquote>\n\n"
        f"Use exact name with <code>{_h(ep_show)}</code>."
    )


def _admin_ids() -> set:
    ids = {s.strip() for s in os.getenv("TELEGRAM_ADMIN_IDS", "").split(",") if s.strip()}
    return ids or ADMIN_IDS


def _is_admin(update: Update) -> bool:
    u = update.effective_user
    return u is not None and str(u.id) in _admin_ids()


async def _deny(update: Update):
    if update.message:
        await update.message.reply_text("⛔ Not authorized. Your ID is not in TELEGRAM_ADMIN_IDS.")


def _fmt(n: int) -> str:
    """Compact token counts: 950 -> 950, 12,400 -> 12.4k, 13,808,000 -> 13.8m."""
    n = int(n)
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}".rstrip("0").rstrip(".") + "m"
    if n >= 1000:
        return f"{n / 1000:.1f}".rstrip("0").rstrip(".") + "k"
    return f"{n:,}"


def _bar(used: int, limit: int, width: int = 12) -> str:
    """Unique progress style: ▰ filled, ▱ empty, clamped, with %."""
    if limit <= 0:
        return f"<code>{_fmt(used)}</code> (no limit)"
    pct = min(100, int(used * 100 / limit))
    fill = min(width, int(used * width / limit))
    return f"<code>{'▰' * fill}{'▱' * (width - fill)}</code> {pct}% ({_fmt(used)}/{_fmt(limit)})"


def _cap_sum(keys) -> int:
    caps = [ks.eff_token_limit() for ks in keys]
    return sum(caps) if caps and all(c > 0 for c in caps) else 0


def _req_cap_sum(keys) -> int:
    caps = [ks.eff_req_limit() for ks in keys]
    return sum(caps) if caps and all(c > 0 for c in caps) else 0


def _stats_lines(items) -> list[str]:
    """items: [(1-based number, KeyState)]. Numbers stay global (toggle/rm use them)."""
    lines = []
    for i, ks in items:
        if ks.disabled:
            state = "⛔"
        elif ks.available:
            state = "✅"
        else:
            state = "❌"
        extra = ks.status_reason() if hasattr(ks, "status_reason") else ("over budget" if ks.over_budget() else "in rotation")
        bits = f"{_bar(ks.tokens_used, ks.eff_token_limit())}"
        if ks.eff_req_limit() > 0:
            bits += f" | req {_bar(ks.req_used, ks.eff_req_limit(), width=8)}"
        elif ks.req_used:
            bits += f" | req {ks.req_used:,}"
        if hasattr(ks, "eff_rpm_limit") and ks.eff_rpm_limit() > 0:
            bits += f" | {ks.rpm_used()}/{ks.eff_rpm_limit()}/m"
        bits += f" ok={ks.success} fail={ks.fails}"
        if ks.cached_tokens:
            bits += f" ({_fmt(ks.cached_tokens)} cached)"
        if ks.token_limit:
            bits += f" [lim {_fmt(ks.token_limit)}]"
        lines.append(f"{i}. {state} <code>{_h(ks.masked)}</code> {bits} (<code>{_h(extra)}</code>)")
    return lines or ["(no keys)"]


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return await _deny(update)
    await update.message.reply_text(
        panel_text(ctx.bot_data["pool"]),
        parse_mode=ParseMode.HTML,
        reply_markup=main_keyboard(),
    )


async def cmd_dashboard(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return await _deny(update)
    wurl = webapp_url()
    if not wurl:
        await update.message.reply_text(
            "📱 <b>Telegram Mini App Dashboard</b>\n\n"
            "Set an <code>https://</code> <code>DOMAIN_URL</code> in <code>.env</code> "
            "(Telegram requires HTTPS for Mini Apps), then run /menu.",
            parse_mode=ParseMode.HTML,
        )
        return
    kb = InlineKeyboardMarkup([
        [_btn("📱 Launch Dashboard", web_app=WebAppInfo(url=wurl), style=STYLE_PRIMARY)],
        [HOME_BUTTON],
    ])
    await update.message.reply_text(
        f"📱 <b>In-App Dashboard Ready</b>\n<code>{_h(wurl)}</code>",
        parse_mode=ParseMode.HTML,
        reply_markup=kb,
    )


async def cmd_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return await _deny(update)
    await update.message.reply_text(HELP_TEXT, parse_mode=ParseMode.HTML)


def _numbered(pool, site_id=None):
    return [(i, ks) for i, ks in enumerate(pool.keys, start=1)
            if site_id is None or ks.site == site_id]


def render_stats(pool, site_filter=None) -> str:
    import app as appmod
    known = [s["id"] for s in appmod.sites.sites]
    groups = []
    if site_filter:
        groups = [(site_filter, _numbered(pool, site_filter))]
    else:
        for s in appmod.sites.sites:
            items = _numbered(pool, s["id"])
            if items:
                groups.append((s["id"], items))
        orphans = [(i, ks) for i, ks in enumerate(pool.keys, start=1) if ks.site not in known]
        if orphans:
            groups.append(("?", orphans))
    sections = []
    for sid, items in groups:
        site_obj = appmod.sites.get_site(sid) if sid != "?" else None
        title_str = f" — <code>{_h(site_obj['title'])}</code>" if site_obj and site_obj.get("title") else ""
        if sid == "?":
            title = "❓ <b>unknown site</b>"
        else:
            title = f"<b>{_h(sid)}</b>{title_str} <code>{_h(appmod.sites.resolve(sid) or '?')}</code>"
        used = sum(ks.tokens_used for _, ks in items)
        cap = _cap_sum([ks for _, ks in items])
        overall = _bar(used, cap)
        req_used = sum(ks.req_used for _, ks in items)
        req_cap = _req_cap_sum([ks for _, ks in items])
        req_line = f" · 🧾 {_bar(req_used, req_cap) if req_cap else f'<code>{req_used:,}</code> reqs'}" if (req_cap or req_used) else ""
        key_lines = _stats_lines(items)
        tag = "blockquote expandable" if (len(key_lines) > 5 or (site_filter is None and len(groups) > 1)) else "blockquote"
        sections.append(
            f"{title}\n📊 ({_h(sid)}) {overall}{req_line}\n"
            f"<{tag}>{chr(10).join(key_lines)}</blockquote>"
        )
    body = "\n\n".join(sections) or "(no keys on this site)"
    if site_filter is None:
        all_used = sum(k.tokens_used for k in pool.keys)
        all_cap = _cap_sum(pool.keys)
        grand = _bar(all_used, all_cap)
        all_reqs = sum(k.req_used for k in pool.keys)
        all_rcap = _req_cap_sum(pool.keys)
        req_grand = (
            f"\n🧾 <b>overall reqs</b> {_bar(all_reqs, all_rcap) if all_rcap else f'<code>{all_reqs:,}</code> reqs'}"
            if any(k.eff_req_limit() > 0 for k in pool.keys) else ""
        )
        body = f"🌍 <b>overall tokens</b> {grand}{req_grand}\n\n" + body
    if pool.pending_count() and site_filter is None:
        body += f"\n\n⚠️ <code>{pool.pending_count()}</code> updates not yet saved to store"
    return f"🔑 <b>keys by website (V1–V10)</b>\n\n{body}"


def render_config(pool=None) -> str:
    import app as appmod
    store_ok = getattr(pool, "store_ok", True) if pool is not None else True
    store = pool.store.label if pool is not None and pool.store else "file"
    if not store_ok and pool is not None and getattr(pool, "last_store_error", ""):
        store += f" (⚠️ {pool.last_store_error[:60]})"
    sitelines = []
    for s in appmod.sites.sites:
        bits = ""
        if s.get("title"):
            bits += f" title=<code>{_h(s['title'])}</code>"
        if (s.get("token_budget") or 0) > 0:
            bits += f" lim={_fmt(s['token_budget'])}"
        if (s.get("req_budget") or 0) > 0:
            bits += f" req={s['req_budget']}"
        if (s.get("req_per_min") or 0) > 0:
            bits += f" rpm={s['req_per_min']}/m"
        if (s.get("timeout") or 0) > 0:
            bits += f" t/o={s['timeout']}s"
        if s.get("referer") or s.get("title"):
            bits += " headers=custom"
        n = sum(1 for k in (pool.keys if pool else []) if k.site == s["id"])
        sitelines.append(f"  <code>{_h(s['id'])}</code> <code>{_h(s['url'])}</code> ({n} keys){bits}")
    sites_txt = "\n".join(sitelines) or "  (none)"
    domain = appmod.get_domain_url()
    domain_line = f"domain url: <code>{_h(domain)}</code>\n" if domain else "domain url: <code>unset</code> (set <code>DOMAIN_URL</code> in .env)\n"
    port_num = appmod.get_active_port() if hasattr(appmod, "get_active_port") else os.getenv("PORT", "8000")
    cf = appmod.get_cloudflared_status() if hasattr(appmod, "get_cloudflared_status") else {}
    if cf.get("enabled"):
        cf_bit = f"<code>{_h(cf.get('state', 'unknown'))}</code>" + (f" (pid={cf['pid']})" if cf.get("pid") else "")
    else:
        cf_bit = "<code>disabled</code>"
    return (
        "⚙️ <b>Configuration (V1–V10)</b>\n"
        f"{domain_line}"
        f"port: <code>{_h(port_num)}</code> (single port for API + WebApp)\n"
        f"cloudflared tunnel: {cf_bit}\n"
        "mode: isolated paths per site — /v1→V1 … /v10→V10 (X-Site overrides)\n"
        f"<blockquote expandable><b>websites:</b>\n{sites_txt}</blockquote>\n"
        f"<blockquote>token budget/key: <code>{appmod.MAX_TOKENS_PER_KEY}</code> (0 = unlimited)\n"
        f"request budget/key: <code>{getattr(appmod, 'MAX_REQS_PER_KEY', 0)}</code> (0 = unlimited)\n"
        f"rate limit/key: <code>{getattr(appmod, 'MAX_RPM_PER_KEY', 0)} req/min</code> (0 = unlimited)\n"
        f"OpenAI endpoints: <code>{len(getattr(appmod, '_KNOWN_API_ENDPOINTS', ()))}</code> "
        f"(auto-sync <code>{getattr(appmod, 'OPENAI_ENDPOINTS_SYNC_HOURS', 24):g}h</code>)\n"
        "live milestones: <code>50/80/100%</code> (tokens &amp; requests)\n"
        f"auto digest: <code>{_h(os.getenv('LIVE_DIGEST_MIN', '0'))} min (0 = off)</code>\n"
        f"store: <code>{_h(store)}</code>\n"
        f"max retries: <code>{appmod.MAX_RETRIES_PER_REQUEST}</code>\n"
        f"timeout: <code>{appmod.REQUEST_TIMEOUT_SEC}s</code>\n"
        f"keys file: <code>{_h(appmod.KEYS_FILE)}</code></blockquote>"
    )


async def _safe_edit_message(q, text: str, reply_markup=None):
    from telegram.error import BadRequest
    try:
        await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=reply_markup)
    except BadRequest as e:
        err = str(e)
        if "Message is not modified" in err:
            try:
                await q.answer("Refreshed")
            except Exception:
                pass
            return
        if "can't parse entities" in err.lower() or "entity" in err.lower():
            print(f"[bot] html parse error ({err}); falling back to plain text")
            try:
                clean = html.unescape(re.sub(r"<[^>]+>", "", text))
                await q.edit_message_text(clean, parse_mode=None, reply_markup=reply_markup)
                return
            except BadRequest as e2:
                if "Message is not modified" in str(e2):
                    try:
                        await q.answer("Refreshed")
                    except Exception:
                        pass
                    return
                print(f"[bot] plain text fallback failed: {e2}")
        else:
            print(f"[bot] edit failed: {e}")
    except Exception as e:
        print(f"[bot] unexpected edit error: {e}")


async def on_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Button router: panel, views, key toggles, site switching, reset confirm."""
    q = update.callback_query
    if not q:
        return
    if not _is_admin(update):
        await q.answer("⛔ Not authorized.", show_alert=True)
        return
    try:
        await q.answer()
    except Exception:
        pass
    pool = ctx.bot_data["pool"]
    data = q.data or ""
    if data == "noop":
        return
    try:
        uid = update.effective_user.id if update.effective_user else "?"
        print(f"[bot] button '{data}' from {uid}")
        text, kb = await _route_button(data, pool, ctx, update)
    except Exception as e:
        print(f"[bot] button '{data}' failed: {e}")
        import traceback
        traceback.print_exc()
        text, kb = f"❌ Button error: <code>{_h(e)}</code>\nTry again or use the typed command.", main_keyboard()
    await _safe_edit_message(q, text, kb)


async def _route_button(data: str, pool, ctx, update=None):
    """Returns (text, keyboard). Raises on failure (caller shows it)."""
    if data == "panel":
        return panel_text(pool), main_keyboard()
    if data == "limitsmenu":
        return "🎛 <b>Limits &amp; Keys Management</b> — pick an action:", LIMITS_KEYBOARD
    if data == "syncendpoints":
        import app as _appmod
        res = await _appmod.sync_openai_endpoints()
        if res.get("ok"):
            return (
                f"🔄 <b>OpenAI endpoints synced:</b> <code>{res['count']}</code> total "
                f"(<code>+{res.get('added', 0)}</code> new).",
                main_keyboard(),
            )
        return (
            f"⚠️ Endpoint sync failed: <code>{_h(res.get('error', 'unknown'))}</code> "
            f"(<code>{res.get('count', 0)}</code> cached).",
            main_keyboard(),
        )
    if data == "stats":
        return "📊 <b>Stats — pick a website</b>", await stats_picker_keyboard(pool)
    if data.startswith("statssite:"):
        sid = data.split(":", 1)[1]
        if sid == "ALL":
            return render_stats(pool), stats_keyboard(pool)
        import app as _appmod
        if sid not in [s["id"] for s in _appmod.sites.sites]:
            return "❓ Unknown site.", await stats_picker_keyboard(pool)
        return render_stats(pool, sid), stats_keyboard(pool, sid)
    if data == "health":
        return _make_health(pool), health_keyboard()
    if data == "config":
        return render_config(pool), main_keyboard()
    if data == "help":
        return HELP_TEXT, main_keyboard()
    if data == "menu":
        ok, info = await sync_menu_now(ctx.bot)
        if ok:
            return (
                f"✅ Menu synced — <code>{info}</code> commands.\n"
                "Tap <code>/</code> to see them (reopen chat if cached).",
                main_keyboard(),
            )
        return f"❌ Menu sync failed: <code>{_h(info)}</code>", main_keyboard()
    if data == "sites":
        return await render_sites(pool), sites_keyboard(pool)
    if data.startswith("site:"):
        import app as _appmod
        sid = _appmod.SiteManager.norm(data.split(":", 1)[1])
        if _appmod.sites.get_site(sid) is None:
            return "❓ Unknown site.", sites_keyboard(pool)
        return await render_site_detail(pool, sid), site_detail_keyboard(sid)
    if data.startswith("models:"):
        parts = data.split(":")
        import app as _appmod
        sid = _appmod.SiteManager.norm(parts[1] if len(parts) > 1 else "")
        if _appmod.sites.get_site(sid) is None:
            return "❓ Unknown site.", sites_keyboard(pool)
        force = len(parts) > 2 and parts[2] == "r"
        txt = await fetch_site_models(pool, sid, ctx.bot_data, force)
        cached = ctx.bot_data.get("models_cache", {}).get(sid)
        first_m = cached[1][0] if (cached and cached[1]) else None
        return txt, models_keyboard(sid, first_model=first_m)
    if data == "refresh:stats":
        return render_stats(pool), stats_keyboard(pool)
    if data == "refresh:health":
        return _make_health(pool), health_keyboard()
    if data == "refresh:sites":
        return await render_sites(pool), sites_keyboard(pool)
    if data.startswith("tg:"):
        parts = data.split(":")
        num = parts[1] if len(parts) > 1 else ""
        site = parts[2] if len(parts) > 2 else ""
        masked = await pool.set_enabled(num, _key_disabled(pool, f"toggle:{num}"))
        if not masked:
            return "❓ Key not found.", stats_keyboard(pool, site or None)
        if site:
            return render_stats(pool, site), stats_keyboard(pool, site)
        return render_stats(pool), stats_keyboard(pool)
    if data.startswith("toggle:"):
        masked = await pool.set_enabled(data.split(":", 1)[1], _key_disabled(pool, data))
        text = render_stats(pool) if masked else "❓ Key not found."
        return text, stats_keyboard(pool)
    if data.startswith("siteuse:"):
        import app as appmod
        sid = appmod.SiteManager.norm(data.split(":", 1)[1])
        hit = next((s for s in appmod.sites.sites if s["id"] == sid), None)
        if hit is None:
            return "❓ Unknown site.", sites_keyboard(pool)
        nkeys = sum(1 for k in pool.keys if k.site == sid)
        return (
            f"<code>{_h(sid)}</code> → <code>{_h(hit['url'])}</code> ({nkeys} keys)\n"
            f"Fix it: <code>/siteuse {_h(sid)} &lt;new-url&gt;</code>",
            sites_keyboard(pool),
        )
    if data == "reset:ask":
        return "⚠️ Zero <b>all</b> token/request counters?", RESET_CONFIRM_KEYBOARD
    if data == "reset:yes":
        await pool.reset_usage()
        ctx.bot_data.pop("ms", None)
        return "♻️ Counters zeroed — sequence restarts at key 1.\n\n" + render_stats(pool), stats_keyboard(pool)
    if data == "reset:no":
        return render_stats(pool), stats_keyboard(pool)
    for _act in ("limit", "reqlimit", "reqmin", "rm"):
        if data == f"guided:{_act}":
            titles = {
                "limit": "⚙️ Token budget",
                "reqlimit": "⚙️ Request budget",
                "reqmin": "🚦 Req/min limit",
                "rm": "🗑 Remove a key",
            }
            return titles[_act] + " — pick a website:", await action_site_keyboard(pool, _act)
    for _act in ("limit", "reqlimit", "reqmin", "rm"):
        if data.startswith(f"{_act}site:"):
            sid = data.split(":", 1)[1]
            import app as _appmod
            if sid not in [s["id"] for s in _appmod.sites.sites]:
                return "❓ Unknown site.", await action_site_keyboard(pool, _act)
            nouns = {
                "limit": "token budget",
                "reqlimit": "request budget",
                "reqmin": "req/min limit",
                "rm": "removal",
            }
            return (
                f"<b>{_h(nouns[_act].title())}</b> — pick a key on <code>{_h(sid)}</code>:",
                await action_key_keyboard(pool, _act, sid),
            )
    for _act in ("limit", "reqlimit", "reqmin"):
        if data.startswith(f"{_act}key:"):
            parts = data.split(":")
            num = parts[1] if len(parts) > 2 else ""
            site = parts[2] if len(parts) > 2 else ""
            import time
            i = pool._find_index(num)
            if i is None:
                return "❓ Key not found.", await action_key_keyboard(pool, _act, site)
            ks = pool.keys[i]
            uid = (update.effective_user.id if update is not None and update.effective_user else 0)
            ctx.bot_data.setdefault("pending", {})[uid] = {
                "action": _act, "key": ks.key, "site": site, "ts": time.time()}
            nouns = {"limit": "token budget", "reqlimit": "request budget", "reqmin": "req/min limit"}
            return (
                f"✏️ Reply with the {nouns[_act]} number for <code>{_h(ks.masked)}</code> "
                "(<code>0</code> or <code>off</code> = unlimited), or /cancel.",
                CANCEL_KEYBOARD,
            )
    if data.startswith("rmkey:"):
        parts = data.split(":")
        num = parts[1] if len(parts) > 2 else ""
        site = parts[2] if len(parts) > 2 else ""
        i = pool._find_index(num)
        if i is None:
            return "❓ Key not found.", await action_key_keyboard(pool, "rm", site)
        ks = pool.keys[i]
        kb = InlineKeyboardMarkup([
            [_btn("✅ Yes, delete", callback_data=f"rmyes:{num}:{site}", style=STYLE_DANGER),
             _btn("❌ Keep", callback_data=f"rmno:{site}", style=STYLE_SUCCESS)],
        ])
        return f"⚠️ Delete <code>{_h(ks.masked)}</code>?", kb
    if data.startswith("rmyes:"):
        parts = data.split(":")
        num = parts[1] if len(parts) > 2 else ""
        site = parts[2] if len(parts) > 2 else ""
        masked = await pool.remove_key(num)
        text = (
            f"🗑 Removed <code>{_h(masked)}</code>." if masked else "❓ Key not found."
        ) + "\n\n" + render_stats(pool, site or None)
        return text, await action_key_keyboard(pool, "rm", site) if site else stats_keyboard(pool)
    if data.startswith("rmno:"):
        site = data.split(":", 1)[1]
        return render_stats(pool, site or None), stats_keyboard(pool, site or None)
    if data == "cancel:":
        uid = (update.effective_user.id if update is not None and update.effective_user else 0)
        ctx.bot_data.get("pending", {}).pop(uid, None)
        return "Cancelled.", main_keyboard()
    return HELP_TEXT, main_keyboard()


def _key_disabled(pool, data: str) -> bool:
    try:
        i = int(data.split(":", 1)[1]) - 1
        return pool.keys[i].disabled
    except Exception:
        return False


def _make_health(pool):
    import app as appmod
    total = len(pool.keys)
    avail = sum(1 for k in pool.keys if k.available)
    used = sum(k.tokens_used for k in pool.keys)
    pend = pool.pending_count()
    store_ok = getattr(pool, "store_ok", True)
    store = "ok" if store_ok else "⚠️ issue"
    store_err = getattr(pool, "last_store_error", "")
    label = pool.store.label if pool is not None and pool.store else "file"
    req_used = sum(k.req_used for k in pool.keys)
    req_cap = _req_cap_sum(pool.keys)
    has_req = any(k.eff_req_limit() > 0 for k in pool.keys)

    lines = [
        "❤️ <b>Proxy Health (V1–V10)</b>",
        f"🔑 Keys: <b>{avail}/{total}</b> usable · 💾 {_h(label)} ({_h(store)})",
        f"📊 Tokens total: {_bar(used, _cap_sum(pool.keys))}",
    ]
    if store_err and not store_ok:
        lines.append(f"⚠️ Store warning: <code>{_h(store_err[:100])}</code>")
    if has_req or req_used > 0:
        lines.append(f"🧾 Requests total: {_bar(req_used, req_cap) if req_cap else f'<code>{req_used:,}</code> reqs'}")
    lines.append("")

    site_lines = []
    for s in appmod.sites.sites:
        keys = [k for k in pool.keys if k.site == s["id"]]
        su = sum(1 for k in keys if k.available)
        s_rcap = _req_cap_sum(keys)
        req_bit = f" · req {_bar(sum(k.req_used for k in keys), s_rcap)}" if s_rcap else ""
        rpm_bit = f" · {s['req_per_min']}/m" if (s.get("req_per_min") or 0) > 0 else ""
        title_bit = f" (<code>{_h(s['title'])}</code>)" if s.get("title") else ""
        site_lines.append(
            f"{_site_badge(keys)} <code>{_h(s['id'])}</code>{title_bit} <b>{su}/{len(keys)}</b> · "
            f"{_bar(sum(k.tokens_used for k in keys), _cap_sum(keys))}{req_bit}{rpm_bit}"
        )
    lines.append(f"<blockquote>{chr(10).join(site_lines) or '(none)'}</blockquote>")
    if pend:
        lines.append(f"\n⚠️ <code>{pend}</code> updates unsynced")
    cf = appmod.get_cloudflared_status() if hasattr(appmod, "get_cloudflared_status") else {}
    if cf.get("enabled"):
        cf_detail = cf.get("state", "unknown")
        if cf.get("pid"):
            cf_detail += f", pid={cf['pid']}"
        if cf.get("error"):
            cf_detail += f" — {cf['error'][:60]}"
        lines.append(f"☁️ Tunnel: <code>{_h(cf_detail)}</code>")
    lines.append("\n🛣 <code>/v1/…</code>→V1 … <code>/v10/…</code>→V10 · isolated routing")
    return "\n".join(lines)


async def cmd_health(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return await _deny(update)
    await update.message.reply_text(_make_health(ctx.bot_data["pool"]), parse_mode=ParseMode.HTML)


async def cmd_stats(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return await _deny(update)
    import app as appmod
    site = appmod.SiteManager.norm(ctx.args[0]) if ctx.args else None
    if site and site not in [s["id"] for s in appmod.sites.sites]:
        return await update.message.reply_text("❓ Unknown site (V1–V10). See /sites.")
    await update.message.reply_text(
        render_stats(ctx.bot_data["pool"], site),
        parse_mode=ParseMode.HTML,
        reply_markup=stats_keyboard(ctx.bot_data["pool"], site),
    )


async def cmd_config(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return await _deny(update)
    await update.message.reply_text(render_config(ctx.bot_data["pool"]), parse_mode=ParseMode.HTML)


def parse_add_args(text: str, default_site: str = "V1", max_sites: int = 10) -> tuple:
    """Parse '/add [V2] key1, key2, ...' or '/add key1, key2 [V2]' into (site, keys, error)."""
    body = re.sub(r"^/add(?:@\S+)?\s*", "", (text or "").strip(), count=1, flags=re.I)
    tokens = [t for t in re.split(r"[\s,;]+", body) if t]
    if not tokens:
        return default_site, [], None

    def _site_tok(tok: str):
        m = re.match(r"^[vV](\d+)$", tok)
        if not m:
            return None
        n = int(m.group(1))
        return f"V{n}" if 1 <= n <= max_sites else "INVALID"

    first_site = _site_tok(tokens[0])
    last_site = _site_tok(tokens[-1])
    if first_site == "INVALID" or last_site == "INVALID":
        return default_site, [], "❓ Unknown site. Must be V1 through V10. See /sites."

    if len(tokens) == 1 and first_site:
        return first_site, [], None
    if first_site and len(tokens) >= 2:
        site = first_site
        raw_keys = tokens[1:]
    elif last_site and len(tokens) >= 2:
        site = last_site
        raw_keys = tokens[:-1]
    else:
        site = default_site
        raw_keys = tokens

    deduped = []
    seen = set()
    for k in raw_keys:
        if k not in seen:
            seen.add(k)
            deduped.append(k)
    return site, deduped, None


async def cmd_add(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return await _deny(update)
    import app as appmod
    default_site = appmod.sites.sites[0]["id"] if appmod.sites.sites else "V1"
    raw_text = (update.message.text if update.message and update.message.text else "")
    if not raw_text and ctx.args:
        raw_text = "/add " + " ".join(ctx.args)
    site, keys, err = parse_add_args(raw_text, default_site=default_site, max_sites=appmod.SiteManager.MAX_SITES)
    if err:
        return await update.message.reply_text(err)
    if not keys:
        return await update.message.reply_text(
            "Usage:\n"
            "• <code>/add V1 key1, key2, key3</code>\n"
            "• <code>/add key1, key2 V2</code>\n"
            "• <code>/add key1</code> (defaults to first site)",
            parse_mode=ParseMode.HTML,
        )
    if site not in [s["id"] for s in appmod.sites.sites]:
        await appmod.sites.add_site(appmod.UPSTREAM_BASE_URL, sid=site)
    pool = ctx.bot_data["pool"]
    added, dups = await pool.add_keys(keys, site=site)
    if added:
        await _react(update, "👍")
        lines = [f"✅ Added <b>{len(added)}</b> key(s) to <code>{_h(site)}</code> and saved:"]
        preview = ", ".join(f"<code>{_h(m)}</code>" for m in added[:10])
        if len(added) > 10:
            preview += f" … (+{len(added) - 10} more)"
        lines.append(preview)
        if dups:
            lines.append(f"ℹ️ Skipped {len(dups)} duplicate(s).")
        lines.append("Please delete your /add message for safety.")
        await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)
    else:
        await update.message.reply_text(
            f"⚠️ All {len(dups)} key(s) are already in the pool.",
            parse_mode=ParseMode.HTML,
        )


async def cmd_rm(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return await _deny(update)
    if not ctx.args:
        return await update.message.reply_text(
            "🗑 Remove a key — pick a website first:",
            parse_mode=ParseMode.HTML,
            reply_markup=await action_site_keyboard(ctx.bot_data["pool"], "rm"),
        )
    masked = await ctx.bot_data["pool"].remove_key(ctx.args[0])
    await update.message.reply_text(
        f"🗑 Removed <code>{_h(masked)}</code>" if masked else "❓ Not found.",
        parse_mode=ParseMode.HTML,
    )


async def action_site_keyboard(pool, action: str) -> InlineKeyboardMarkup:
    """Site picker starting a guided flow (limit / reqlimit / reqmin / rm)."""
    import app as appmod
    rows, row = [], []
    for s in await appmod.sites.list_sites():
        n = sum(1 for k in pool.keys if k.site == s["id"])
        label_title = f" {s['title'][:6]}" if s.get("title") else ""
        row.append(_btn(
            f"🌐 {s['id']}{label_title} ({n})",
            callback_data=f"{action}site:{s['id']}",
            style=STYLE_PRIMARY,
        ))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([HOME_BUTTON])
    return InlineKeyboardMarkup(rows)


async def action_key_keyboard(pool, action: str, site: str) -> InlineKeyboardMarkup:
    rows, row = [], []
    for i, ks in enumerate(pool.keys, start=1):
        if ks.site != site:
            continue
        if ks.disabled:
            icon, st = "⛔", STYLE_DANGER
        elif not ks.available:
            icon, st = "❌", STYLE_DANGER
        else:
            icon, st = "✅", STYLE_SUCCESS
        row.append(_btn(f"{i} {icon} {ks.masked}", callback_data=f"{action}key:{i}:{site}", style=st))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([_btn("🌐 Websites", callback_data=f"guided:{action}"),
                 HOME_BUTTON])
    return InlineKeyboardMarkup(rows)


CANCEL_KEYBOARD = InlineKeyboardMarkup([
    [_btn("❌ Cancel", callback_data="cancel:", style=STYLE_DANGER)],
])


def pending_for(ctx, uid):
    return ctx.bot_data.get("pending", {}).get(uid)


async def cmd_cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return await _deny(update)
    uid = update.effective_user.id if update.effective_user else None
    if uid is not None and ctx.bot_data.get("pending", {}).pop(uid, None) is not None:
        await update.message.reply_text("Cancelled.")
    else:
        await update.message.reply_text("Nothing pending.")


async def on_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Completes a guided limit/reqlimit/reqmin flow with the typed number."""
    import time
    if not update.message or not update.message.text:
        return
    if not _is_admin(update):
        return
    uid = update.effective_user.id
    pend = pending_for(ctx, uid)
    if not pend:
        return
    if time.time() - pend.get("ts", 0) > PENDING_TTL:
        ctx.bot_data["pending"].pop(uid, None)
        await update.message.reply_text("⌛ Expired — start again with /limit, /reqlimit, or /reqmin.")
        return
    raw = update.message.text.strip().replace(",", "").replace(" ", "").lower()
    if raw in ("0", "off", "unlim", "unlimited", "none", "-1"):
        val = -1
    elif raw.isdigit():
        val = int(raw)
    else:
        await update.message.reply_text(
            "❓ Send a number, <code>0</code>/<code>off</code> for unlimited, or /cancel.",
            parse_mode=ParseMode.HTML,
        )
        return
    pool = ctx.bot_data["pool"]
    if pend["action"] == "limit":
        masked = await pool.set_token_limit(pend["key"], val)
        what = "Token budget"
        desc = "<code>unlimited</code> (token limit disabled)" if val < 0 else f"<code>{val:,}</code> tokens"
    elif pend["action"] == "reqmin":
        masked = await pool.set_rpm_limit(pend["key"], val)
        what = "Req/min limit"
        desc = "<code>unlimited</code> (req/min limit disabled)" if val < 0 else f"<code>{val:,}</code> req/min"
    else:
        masked = await pool.set_req_limit(pend["key"], val)
        what = "Request budget"
        desc = "<code>unlimited</code> (request limit disabled)" if val < 0 else f"<code>{val:,}</code> requests"
    ctx.bot_data["pending"].pop(uid, None)
    if not masked:
        await update.message.reply_text("❓ That key is gone. Start again.")
        return
    await _react(update, "👍")
    await update.message.reply_text(f"⚙️ {what} for <code>{_h(masked)}</code>: {desc}", parse_mode=ParseMode.HTML)


async def cmd_enable(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return await _deny(update)
    if not ctx.args:
        return await update.message.reply_text("Usage: /enable <num>")
    masked = await ctx.bot_data["pool"].set_enabled(ctx.args[0], True)
    if masked:
        await _react(update, "👍")
    await update.message.reply_text(
        f"✅ Enabled <code>{_h(masked)}</code>" if masked else "❓ Not found.",
        parse_mode=ParseMode.HTML,
    )


async def cmd_disable(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return await _deny(update)
    if not ctx.args:
        return await update.message.reply_text("Usage: /disable <num>")
    masked = await ctx.bot_data["pool"].set_enabled(ctx.args[0], False)
    if masked:
        await _react(update, "👍")
    await update.message.reply_text(
        f"🚫 Disabled <code>{_h(masked)}</code>" if masked else "❓ Not found.",
        parse_mode=ParseMode.HTML,
    )


async def cmd_reset(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return await _deny(update)
    await ctx.bot_data["pool"].reset_usage()
    ctx.bot_data.pop("ms", None)
    await _react(update, "👍")
    await update.message.reply_text(
        "♻️ All token/request counters zeroed.\n"
        "Key sequence restarts at key 1 on every website."
    )


async def cmd_limit(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return await _deny(update)
    if len(ctx.args) == 2:
        val_str = ctx.args[1].lower().strip()
        if val_str in ("0", "off", "unlim", "unlimited", "none", "-1"):
            limit_val = -1
            desc = "<code>unlimited</code> (token limit disabled)"
        elif val_str.isdigit():
            limit_val = int(val_str)
            desc = f"<code>{limit_val:,}</code> tokens"
        else:
            return await update.message.reply_text("Usage: /limit <num> <tokens|0|off>")
        masked = await ctx.bot_data["pool"].set_token_limit(ctx.args[0], limit_val)
        if not masked:
            return await update.message.reply_text("❓ Key not found.")
        await _react(update, "👍")
        await update.message.reply_text(f"⚙️ Token budget for <code>{_h(masked)}</code>: {desc}", parse_mode=ParseMode.HTML)
        return
    if len(ctx.args) == 1:
        return await _begin_guided(update, ctx, "limit", ctx.args[0])
    await update.message.reply_text(
        "⚙️ Token budget — pick a website first (or type <code>/limit &lt;num&gt; &lt;tokens&gt;</code>):",
        parse_mode=ParseMode.HTML,
        reply_markup=await action_site_keyboard(ctx.bot_data["pool"], "limit"),
    )


async def cmd_reqlimit(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return await _deny(update)
    if len(ctx.args) == 2:
        val_str = ctx.args[1].lower().strip()
        if val_str in ("0", "off", "unlim", "unlimited", "none", "-1"):
            limit_val = -1
            desc = "<code>unlimited</code> (request limit disabled)"
        elif val_str.isdigit():
            limit_val = int(val_str)
            desc = f"<code>{limit_val:,}</code> requests"
        else:
            return await update.message.reply_text("Usage: /reqlimit <num> <n|0|off>")
        pool = ctx.bot_data["pool"]
        masked = await pool.set_req_limit(ctx.args[0], limit_val)
        if not masked:
            return await update.message.reply_text("❓ Key not found.")
        i = pool._find_index(ctx.args[0])
        ks = pool.keys[i] if i is not None else None
        extra_note = ""
        if ks and limit_val > 0 and ks.eff_token_limit() > 0:
            extra_note = (
                f"\n\nℹ️ <b>Note:</b> Key also has a token limit of <code>{_fmt(ks.eff_token_limit())}</code>. "
                "Key shifts when <i>either</i> limit is reached.\n"
                f"💡 To rotate <i>purely</i> after {limit_val} requests, run <code>/limit {_h(ctx.args[0])} 0</code>."
            )
        await _react(update, "👍")
        await update.message.reply_text(
            f"⚙️ Request budget for <code>{_h(masked)}</code>: {desc}{extra_note}",
            parse_mode=ParseMode.HTML,
        )
        return
    if len(ctx.args) == 1:
        return await _begin_guided(update, ctx, "reqlimit", ctx.args[0])
    await update.message.reply_text(
        "⚙️ Request budget — pick a website first (or type <code>/reqlimit &lt;num&gt; &lt;n&gt;</code>):",
        parse_mode=ParseMode.HTML,
        reply_markup=await action_site_keyboard(ctx.bot_data["pool"], "reqlimit"),
    )


async def cmd_reqmin(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return await _deny(update)
    if len(ctx.args) == 2:
        val_str = ctx.args[1].lower().strip()
        if val_str in ("0", "off", "unlim", "unlimited", "none", "-1"):
            limit_val = -1
            desc = "<code>unlimited</code> (req/min limit disabled)"
        elif val_str.isdigit():
            limit_val = int(val_str)
            desc = f"<code>{limit_val:,}</code> req/min"
        else:
            return await update.message.reply_text("Usage: /reqmin <num> <rpm|0|off>")
        masked = await ctx.bot_data["pool"].set_rpm_limit(ctx.args[0], limit_val)
        if not masked:
            return await update.message.reply_text("❓ Key not found.")
        await _react(update, "👍")
        await update.message.reply_text(f"🚦 Req/min limit for <code>{_h(masked)}</code>: {desc}", parse_mode=ParseMode.HTML)
        return
    if len(ctx.args) == 1:
        return await _begin_guided(update, ctx, "reqmin", ctx.args[0])
    await update.message.reply_text(
        "🚦 Req/min limit — pick a website first (or type <code>/reqmin &lt;num&gt; &lt;rpm&gt;</code>):",
        parse_mode=ParseMode.HTML,
        reply_markup=await action_site_keyboard(ctx.bot_data["pool"], "reqmin"),
    )


async def _begin_guided(update, ctx, action: str, ident: str):
    """Jump straight to the value prompt when the key is already known."""
    import time
    pool = ctx.bot_data["pool"]
    i = pool._find_index(ident)
    if i is None:
        await update.message.reply_text("❓ Key not found. See /stats.")
        return
    ks = pool.keys[i]
    uid = update.effective_user.id
    ctx.bot_data.setdefault("pending", {})[uid] = {
        "action": action, "key": ks.key, "site": ks.site, "ts": time.time()}
    nouns = {"limit": "token budget", "reqlimit": "request budget", "reqmin": "req/min limit"}
    noun = nouns.get(action, "request budget")
    await update.message.reply_text(
        f"✏️ Reply with the {noun} number for <code>{_h(ks.masked)}</code> (<code>0</code> or <code>off</code> = unlimited), or /cancel.",
        parse_mode=ParseMode.HTML,
        reply_markup=CANCEL_KEYBOARD,
    )


async def cmd_sites(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return await _deny(update)
    await update.message.reply_text(
        await render_sites(ctx.bot_data["pool"]),
        parse_mode=ParseMode.HTML,
        reply_markup=sites_keyboard(ctx.bot_data["pool"]),
    )


async def cmd_siteadd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return await _deny(update)
    if len(ctx.args) != 1:
        return await update.message.reply_text("Usage: /siteadd <https-url>  e.g. /siteadd https://api.other.com/v1")
    import app as appmod
    nid = await appmod.sites.add_site(ctx.args[0])
    if nid:
        await _react(update, "👍")
    await update.message.reply_text(
        f"✅ Website added as <code>{_h(nid)}</code>" if nid else "❓ Need an http(s) URL.",
        parse_mode=ParseMode.HTML,
    )


async def cmd_siteuse(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return await _deny(update)
    import app as appmod
    if len(ctx.args) == 2:
        ok = await appmod.sites.set_url(ctx.args[0], ctx.args[1])
        if not ok:
            return await update.message.reply_text("❓ Invalid site (must be V1–V10) or bad URL (must start with http).")
        await _react(update, "👍")
        await update.message.reply_text(
            f"🔗 <code>{_h(appmod.SiteManager.norm(ctx.args[0]))}</code> URL updated.{_h(appmod.sites.save_status_note())}",
            parse_mode=ParseMode.HTML,
        )
        return
    if len(ctx.args) != 1:
        return await update.message.reply_text("Usage: /siteuse <V1..V10> <new-url> — or one arg to show it")
    sid = appmod.SiteManager.norm(ctx.args[0])
    hit = next((s for s in appmod.sites.sites if s["id"] == sid), None)
    if hit is None:
        return await update.message.reply_text("❓ Unknown site (V1–V10). See /sites.")
    nkeys = sum(1 for k in ctx.bot_data["pool"].keys if k.site == sid)
    await update.message.reply_text(
        f"<code>{_h(sid)}</code> → <code>{_h(hit['url'])}</code> ({nkeys} keys)\n"
        f"Fix it: <code>/siteuse {_h(sid)} &lt;new-url&gt;</code>",
        parse_mode=ParseMode.HTML,
    )


async def cmd_sitename(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return await _deny(update)
    if len(ctx.args) < 2:
        return await update.message.reply_text("Usage: /sitename <V1..V10> <Title>  e.g. /sitename V1 OpenRouter")
    import app as appmod
    sid = appmod.SiteManager.norm(ctx.args[0])
    digits = "".join(filter(str.isdigit, sid))
    if not digits or not (1 <= int(digits) <= appmod.SiteManager.MAX_SITES):
        return await update.message.reply_text("❓ Invalid site. Must be V1 through V10.")
    title = " ".join(ctx.args[1:]).strip()
    ok = await appmod.sites.set_title(sid, title)
    if not ok:
        return await update.message.reply_text("❓ Failed to set site title.")
    await _react(update, "👍")
    await update.message.reply_text(
        f"🏷 Title for <code>{_h(sid)}</code> set to <b>{_h(title)}</b>.{_h(appmod.sites.save_status_note())}",
        parse_mode=ParseMode.HTML,
    )


async def cmd_models(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return await _deny(update)
    import app as appmod
    default_site = appmod.sites.sites[0]["id"] if appmod.sites.sites else "V1"
    sid = appmod.SiteManager.norm(ctx.args[0]) if ctx.args else default_site
    if appmod.sites.get_site(sid) is None:
        return await update.message.reply_text("❓ Unknown site (V1–V10). See /sites.")
    await _typing(update)
    text = await fetch_site_models(ctx.bot_data["pool"], sid, ctx.bot_data, force=True)
    cached = ctx.bot_data.get("models_cache", {}).get(sid)
    first_m = cached[1][0] if (cached and cached[1]) else None
    await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=models_keyboard(sid, first_model=first_m))


async def cmd_siteswap(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return await _deny(update)
    if len(ctx.args) != 2:
        return await update.message.reply_text("Usage: /siteswap <V1> <V2> — exchange URLs, schedules and keys")
    import app as appmod
    sa, sb = appmod.SiteManager.norm(ctx.args[0]), appmod.SiteManager.norm(ctx.args[1])
    if sa == sb:
        return await update.message.reply_text("❓ Pick two different sites.")
    known = [s["id"] for s in appmod.sites.sites]
    if sa not in known or sb not in known:
        return await update.message.reply_text("❓ Unknown site. See /sites.")
    ok = await appmod.sites.swap_sites(sa, sb)
    if not ok:
        return await update.message.reply_text("❓ Swap failed.")
    pool = ctx.bot_data["pool"]
    moved_ab, moved_ba = await pool.swap_key_sites(sa, sb)
    await _react(update, "👍")
    await update.message.reply_text(
        f"🔀 Swapped <code>{_h(sa)}</code> ⇄ <code>{_h(sb)}</code> "
        f"(<code>{moved_ab}</code> keys → <code>{_h(sb)}</code>, <code>{moved_ba}</code> keys → <code>{_h(sa)}</code>)."
        f"{_h(appmod.sites.save_status_note())}",
        parse_mode=ParseMode.HTML,
    )


async def cmd_siterm(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return await _deny(update)
    if len(ctx.args) != 1:
        return await update.message.reply_text("Usage: /siterm <V1..V10> (can't remove the last one)")
    import app as appmod
    sid = appmod.SiteManager.norm(ctx.args[0])
    if any(ks.site == sid for ks in ctx.bot_data["pool"].keys):
        return await update.message.reply_text("❓ Site still has keys — /rm them first (see /stats).")
    ok = await appmod.sites.remove_site(ctx.args[0])
    await update.message.reply_text("🗑 Removed." if ok else "❓ Can't remove (unknown site or last one).")


async def cmd_sitelimit(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return await _deny(update)
    if len(ctx.args) != 2:
        return await update.message.reply_text("Usage: /sitelimit <V1..V10> <tokens|0|off>  e.g. /sitelimit V1 0 (0 = unlimited)")
    import app as appmod
    val_str = ctx.args[1].lower().strip()
    if val_str in ("0", "off", "unlim", "unlimited", "none", "-1"):
        budget = -1
        desc = "<code>unlimited</code> (token limit disabled for this site)"
    elif val_str.isdigit():
        budget = int(val_str)
        desc = f"<code>{budget:,}</code> tokens"
    else:
        return await update.message.reply_text("Usage: /sitelimit <V1..V10> <tokens|0|off>")
    ok = await appmod.sites.configure_site(ctx.args[0], token_budget=budget)
    if not ok:
        return await update.message.reply_text("❓ Unknown site (V1–V10).")
    await _react(update, "👍")
    await update.message.reply_text(
        f"⚙️ Token budget on <code>{_h(appmod.SiteManager.norm(ctx.args[0]))}</code>: {desc}"
        f"{_h(appmod.sites.save_status_note())}",
        parse_mode=ParseMode.HTML,
    )


async def cmd_sitereqlimit(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return await _deny(update)
    if len(ctx.args) != 2:
        return await update.message.reply_text("Usage: /sitereqlimit <V1..V10> <n|0|off>  e.g. /sitereqlimit V1 50 (0 = unlimited)")
    import app as appmod
    val_str = ctx.args[1].lower().strip()
    if val_str in ("0", "off", "unlim", "unlimited", "none", "-1"):
        budget = -1
        desc = "<code>unlimited</code> (request limit disabled for this site)"
    elif val_str.isdigit():
        budget = int(val_str)
        desc = f"<code>{budget:,}</code> requests"
    else:
        return await update.message.reply_text("Usage: /sitereqlimit <V1..V10> <n|0|off>")
    ok = await appmod.sites.configure_site(ctx.args[0], req_budget=budget)
    if not ok:
        return await update.message.reply_text("❓ Unknown site (V1–V10).")
    await _react(update, "👍")
    await update.message.reply_text(
        f"⚙️ Request budget on <code>{_h(appmod.SiteManager.norm(ctx.args[0]))}</code>: {desc}"
        f"{_h(appmod.sites.save_status_note())}",
        parse_mode=ParseMode.HTML,
    )


async def cmd_sitereqmin(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return await _deny(update)
    if len(ctx.args) != 2:
        return await update.message.reply_text("Usage: /sitereqmin <V1..V10> <rpm|0|off>  e.g. /sitereqmin V1 15 (0 = unlimited)")
    import app as appmod
    val_str = ctx.args[1].lower().strip()
    if val_str in ("0", "off", "unlim", "unlimited", "none", "-1"):
        rpm = -1
        desc = "<code>unlimited</code> (req/min limit disabled for this site)"
    elif val_str.isdigit():
        rpm = int(val_str)
        desc = f"<code>{rpm:,}</code> req/min per key"
    else:
        return await update.message.reply_text("Usage: /sitereqmin <V1..V10> <rpm|0|off>")
    ok = await appmod.sites.configure_site(ctx.args[0], req_per_min=rpm)
    if not ok:
        return await update.message.reply_text("❓ Unknown site (V1–V10).")
    await _react(update, "👍")
    await update.message.reply_text(
        f"🚦 Rate limit on <code>{_h(appmod.SiteManager.norm(ctx.args[0]))}</code>: {desc}"
        f"{_h(appmod.sites.save_status_note())}",
        parse_mode=ParseMode.HTML,
    )


async def cmd_syncendpoints(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return await _deny(update)
    await _typing(update)
    import app as appmod
    res = await appmod.sync_openai_endpoints()
    if res.get("ok"):
        await _react(update, "👍")
        await update.message.reply_text(
            f"🔄 OpenAI endpoints synced: <code>{res['count']}</code> total (<code>+{res.get('added', 0)}</code> new).",
            parse_mode=ParseMode.HTML,
        )
    else:
        await update.message.reply_text(
            f"⚠️ Endpoint sync failed: <code>{_h(res.get('error', 'unknown'))}</code> (<code>{res.get('count', 0)}</code> cached).",
            parse_mode=ParseMode.HTML,
        )


async def cmd_sitetimeout(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return await _deny(update)
    if len(ctx.args) != 2 or not ctx.args[1].isdigit():
        return await update.message.reply_text("Usage: /sitetimeout <V1..V10> <seconds>  e.g. /sitetimeout V1 90 (0 = global default)")
    import app as appmod
    ok = await appmod.sites.configure_site(ctx.args[0], timeout=int(ctx.args[1]))
    if not ok:
        return await update.message.reply_text("❓ Unknown site (V1–V10).")
    await _react(update, "👍")
    await update.message.reply_text(
        f"⚙️ Timeout on <code>{_h(appmod.SiteManager.norm(ctx.args[0]))}</code>: <code>{int(ctx.args[1])}s</code>"
        f"{_h(appmod.sites.save_status_note())}",
        parse_mode=ParseMode.HTML,
    )


async def cmd_siteheaders(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return await _deny(update)
    if len(ctx.args) < 3:
        return await update.message.reply_text("Usage: /siteheaders <V1..V10> <referer> <title…>  (`-` keeps global)")
    import app as appmod
    ok = await appmod.sites.configure_site(ctx.args[0], referer=ctx.args[1], title=" ".join(ctx.args[2:]))
    if not ok:
        return await update.message.reply_text("❓ Unknown site (V1–V10).")
    await _react(update, "👍")
    await update.message.reply_text(
        f"⚙️ Headers on <code>{_h(appmod.SiteManager.norm(ctx.args[0]))}</code> updated."
        f"{_h(appmod.sites.save_status_note())}",
        parse_mode=ParseMode.HTML,
    )


async def cmd_sitereset(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return await _deny(update)
    if len(ctx.args) != 2:
        return await update.message.reply_text(
            "Usage: /sitereset &lt;V1..V10&gt; &lt;day|week|month|off|Nh&gt;\n"
            "• <code>day</code> (or <code>24h</code>): resets daily at 00:00 UTC\n"
            "• <code>week</code> (or <code>168h</code>): resets Monday 00:00 UTC (ISO calendar week)\n"
            "• <code>month</code> (or <code>30d</code>): full reset on 1st of month 00:00 UTC\n"
            "• <code>off</code> / <code>0</code>: disable auto-reset",
            parse_mode=ParseMode.HTML,
        )
    import app as appmod
    from datetime import datetime, timezone
    parsed = appmod.SiteManager.parse_reset_spec(ctx.args[1])
    if parsed is None:
        return await update.message.reply_text("❓ Use <code>day</code>, <code>week</code>, <code>month</code>, <code>off</code>, or hours like <code>12h</code>.", parse_mode=ParseMode.HTML)
    rmode, hours = parsed
    ok = await appmod.sites.set_reset(ctx.args[0], hours, mode=rmode)
    if not ok:
        return await update.message.reply_text("❓ Unknown site (V1–V10).")
    sid = appmod.SiteManager.norm(ctx.args[0])
    site_obj = appmod.sites.get_site(sid) or {}
    info = appmod.SiteManager.next_reset_info(site_obj)
    if not rmode or not info:
        msg = f"🔁 Auto-reset off for <code>{_h(sid)}</code>."
    else:
        _, next_ts, _ = info
        next_str = datetime.fromtimestamp(next_ts, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        labels = {
            "day": "daily at <code>00:00 UTC</code>",
            "week": "weekly at <code>Monday 00:00 UTC</code> (ISO calendar week)",
            "month": "monthly full reset at <code>1st 00:00 UTC</code>",
            "hours": f"every <code>{hours:g}h</code>",
        }
        msg = f"🔁 <code>{_h(sid)}</code> auto-reset set to {labels.get(rmode, rmode)}.\nNext reset: <code>{next_str}</code>"
    await _react(update, "👍")
    await update.message.reply_text(msg, parse_mode=ParseMode.HTML)


def _pct(used: int, limit: int) -> int:
    return min(100, int(used * 100 / limit)) if limit > 0 else 0


async def live_progress(ctx: ContextTypes.DEFAULT_TYPE):
    """Live usage pushes: milestones 50/80/100% per key for BOTH tokens and requests."""
    import time
    pool = ctx.bot_data["pool"]
    ms: dict = ctx.bot_data.setdefault("ms", {})
    seeded = "ms_seeded" in ctx.bot_data

    for ks in list(pool.keys):
        tlim = ks.eff_token_limit()
        if tlim > 0:
            tpct = _pct(ks.tokens_used, tlim)
            tprev = ms.get(f"token:{ks.masked}")
            if not seeded:
                ms[f"token:{ks.masked}"] = tpct
            elif tpct < (tprev or 0):
                ms[f"token:{ks.masked}"] = tpct
            else:
                thit = [m for m in MILESTONES if (tprev or 0) < m <= tpct]
                ms[f"token:{ks.masked}"] = tpct
                if thit:
                    bar = _bar(ks.tokens_used, tlim)
                    for aid in _admin_ids():
                        try:
                            await ctx.bot.send_message(
                                int(aid),
                                f"📈 🪙 Token limit: <code>{_h(ks.masked)}</code> hit {thit[-1]}%\n"
                                f"{bar}\n🎯 Shift to next key at 100%",
                                parse_mode=ParseMode.HTML,
                            )
                        except Exception:
                            pass
        else:
            ms.pop(f"token:{ks.masked}", None)

        rlim = ks.eff_req_limit()
        if rlim > 0:
            rpct = _pct(ks.req_used, rlim)
            rprev = ms.get(f"req:{ks.masked}")
            if not seeded:
                ms[f"req:{ks.masked}"] = rpct
            elif rpct < (rprev or 0):
                ms[f"req:{ks.masked}"] = rpct
            else:
                rhit = [m for m in MILESTONES if (rprev or 0) < m <= rpct]
                ms[f"req:{ks.masked}"] = rpct
                if rhit:
                    rbar = _bar(ks.req_used, rlim)
                    for aid in _admin_ids():
                        try:
                            await ctx.bot.send_message(
                                int(aid),
                                f"📈 🧾 Request limit: <code>{_h(ks.masked)}</code> hit {rhit[-1]}%\n"
                                f"{rbar}\n🎯 Shift to next key at 100%",
                                parse_mode=ParseMode.HTML,
                            )
                        except Exception:
                            pass
        else:
            ms.pop(f"req:{ks.masked}", None)

    ctx.bot_data["ms_seeded"] = True
    try:
        every = int(os.getenv("LIVE_DIGEST_MIN", "0"))
    except ValueError:
        every = 0
    if every > 0:
        used = sum(k.tokens_used for k in pool.keys)
        last_t = ctx.bot_data.get("digest_t", 0)
        if time.time() - last_t >= every * 60 and used != ctx.bot_data.get("digest_used"):
            ctx.bot_data["digest_t"] = time.time()
            ctx.bot_data["digest_used"] = used
            for aid in _admin_ids():
                try:
                    await ctx.bot.send_message(
                        int(aid),
                        f"⏱ <b>auto update</b>\n{render_stats(pool)}",
                        parse_mode=ParseMode.HTML,
                    )
                except Exception:
                    pass


async def watch_keys(ctx: ContextTypes.DEFAULT_TYPE):
    """Background job: alert when a key hits budget / all keys over budget."""
    pool = ctx.bot_data["pool"]
    prev: dict = ctx.bot_data.setdefault("prev_over", {})
    cur = {k.key: (not k.available) for k in list(pool.keys)}
    if not prev:
        ctx.bot_data["prev_over"] = cur
        return
    for k_key, out in cur.items():
        was = prev.get(k_key, False)
        if out and not was:
            ks = next((k for k in pool.keys if k.key == k_key), None)
            if not ks:
                continue
            num = next((i for i, k in enumerate(pool.keys, 1) if k.key == k_key), "?")
            why = ks.status_reason() if hasattr(ks, "status_reason") else (
                "disabled" if ks.disabled else "budget hit"
            )
            next_ks = await pool.next_key(ks.site)
            if next_ks is not None:
                next_num = next((i for i, k in enumerate(pool.keys, 1) if k.key == next_ks.key), "?")
                shift_line = (
                    f"🎯 Shifted to next key on <code>{_h(ks.site)}</code>: "
                    f"<code>#{next_num}</code> <code>{_h(next_ks.masked)}</code>."
                )
            else:
                shift_line = (
                    f"🚨 No more usable keys on <code>{_h(ks.site)}</code>! "
                    f"Use <code>/add &lt;key&gt; {_h(ks.site)}</code> or /resetusage."
                )
            for aid in _admin_ids():
                try:
                    await ctx.bot.send_message(
                        int(aid),
                        f"⚠️ Key out of rotation: <code>#{num}</code> <code>{_h(ks.masked)}</code> (<code>{_h(ks.site)}</code>)\n"
                        f"Reason: <code>{_h(why)}</code>\n{shift_line}",
                        parse_mode=ParseMode.HTML,
                    )
                except Exception:
                    pass
        elif was and not out:
            ks = next((k for k in pool.keys if k.key == k_key), None)
            if ks:
                num = next((i for i, k in enumerate(pool.keys, 1) if k.key == k_key), "?")
                for aid in _admin_ids():
                    try:
                        await ctx.bot.send_message(
                            int(aid),
                            f"✅ Key back in rotation: <code>#{num}</code> <code>{_h(ks.masked)}</code> (<code>{_h(ks.site)}</code>)",
                            parse_mode=ParseMode.HTML,
                        )
                    except Exception:
                        pass
    if cur and all(cur.values()) and not all(prev.values()):
        for aid in _admin_ids():
            try:
                await ctx.bot.send_message(int(aid), "🚨 ALL keys across all websites are over budget/disabled! /resetusage or /add <key>")
            except Exception:
                pass
    ctx.bot_data["prev_over"] = cur
    ok = getattr(pool, "store_ok", True)
    was_ok = ctx.bot_data.get("store_was_ok", True)
    if was_ok and not ok:
        for aid in _admin_ids():
            try:
                await ctx.bot.send_message(
                    int(aid),
                    f"⚠️ Storage failing — usage may lag (<code>{pool.pending_count()}</code> unsynced). Mongo/disk issue?",
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                pass
    elif ok and not was_ok:
        for aid in _admin_ids():
            try:
                await ctx.bot.send_message(int(aid), "✅ Storage recovered, counters synced.")
            except Exception:
                pass
    ctx.bot_data["store_was_ok"] = ok


async def sync_menu_now(bot) -> tuple:
    """Register the / menu via setMyCommands and auto-register WebApp MenuButton globally + per admin chat."""
    import asyncio
    try:
        from dotenv import load_dotenv
        load_dotenv(override=True)
    except Exception:
        pass
    commands = [BotCommand(cmd, desc) for cmd, desc in COMMAND_MENU]
    err = "unknown"
    for attempt in range(1, 4):
        try:
            await bot.set_my_commands(commands)
            try:
                await bot.set_my_commands(
                    commands, scope=BotCommandScopeAllPrivateChats())
            except Exception as e:
                print(f"[telegram] private-scope menu failed: {e}")
            try:
                wurl = webapp_url()
                if wurl and os.getenv("TELEGRAM_MENU_WEBAPP", "1") != "0":
                    menu_btn = MenuButtonWebApp(text="Dashboard", web_app=WebAppInfo(url=wurl))
                    await bot.set_chat_menu_button(menu_button=menu_btn)
                    for aid in _admin_ids():
                        try:
                            await bot.set_chat_menu_button(chat_id=int(aid), menu_button=menu_btn)
                        except Exception as ce:
                            print(f"[telegram] menu button for chat {aid} failed: {ce}")
                    print(f"[telegram] WebApp menu button synced: {wurl}")
                else:
                    await bot.set_chat_menu_button(menu_button=MenuButtonCommands())
            except Exception as e:
                print(f"[telegram] menu button update failed: {e}")
            check = await bot.get_my_commands()
            print(f"[telegram] menu registered: {len(check)} commands (attempt {attempt})")
            return True, len(check)
        except Exception as e:
            err = str(e)[:200]
            print(f"[telegram] menu attempt {attempt} failed: {e}")
            await asyncio.sleep(2 * attempt)
    print("[telegram] menu registration failed after retries")
    return False, err


async def _post_init(app: Application):
    """Register the / command menu via setMyCommands (no @BotFather needed)."""
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        print("[telegram] ERROR: TELEGRAM_BOT_TOKEN not set in environment!")
        return
    ok, _ = await sync_menu_now(app.bot)
    if not ok:
        return
    for aid in _admin_ids():
        try:
            await app.bot.send_message(
                int(aid),
                "🤖 Proxy bot online — command menu synced.",
                reply_markup=main_keyboard(),
            )
        except Exception:
            pass


async def _resync_menu(ctx: ContextTypes.DEFAULT_TYPE):
    """Second-chance menu sync a minute after boot (unstable networks)."""
    try:
        ok, info = await sync_menu_now(ctx.bot)
        if ok:
            print(f"[telegram] menu re-sync ok: {info} commands")
    except Exception as e:
        print(f"[telegram] menu re-sync failed: {e}")


async def cmd_menu(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return await _deny(update)
    ok, info = await sync_menu_now(ctx.bot)
    if ok:
        wurl = webapp_url()
        if wurl:
            from urllib.parse import urlparse
            host = urlparse(wurl).hostname or wurl
            wa_note = (
                f"\n\n📱 <b>Dashboard button synced:</b> <code>{_h(wurl)}</code>\n"
                f"ℹ️ Note: Telegram's Bot API registers the menu button automatically, "
                f"but <b>@BotFather</b> <code>/setdomain</code> (<code>{_h(host)}</code>) "
                "must be set once in @BotFather if Telegram blocks opening the Mini App."
            )
        else:
            wa_note = "\n\nℹ️ Set an <code>https://</code> <code>DOMAIN_URL</code> in <code>.env</code> to enable the in-app Dashboard button."
        await update.message.reply_text(
            f"✅ Menu synced — <code>{info}</code> commands registered.\n"
            "Tap <code>/</code> in this chat to see them (reopen chat if cached)." + wa_note,
            parse_mode=ParseMode.HTML,
        )
    else:
        await update.message.reply_text(
            f"❌ Menu sync failed: <code>{_h(info)}</code>\nPaste this to support.",
            parse_mode=ParseMode.HTML,
        )


async def cmd_port(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return await _deny(update)
    import app as appmod
    if not ctx.args:
        api_p = appmod.get_active_port()
        free_list = [p for p in appmod.scan_free_ports(8000, 6) if p != api_p]
        free_str = ", ".join(f"<code>{p}</code>" for p in free_list) or "none"
        await update.message.reply_text(
            f"🔌 <b>Active Port (API + WebApp):</b> <code>{api_p}</code>\n"
            f"🟢 <b>Free Ports:</b> {free_str}\n\n"
            "Set port for next restart:\n"
            "• <code>/port 8000</code> (set specific port)\n"
            "• <code>/port auto</code> (auto-pick a free port)",
            parse_mode=ParseMode.HTML,
        )
        return
    try:
        res = appmod.set_env_port(ctx.args[0])
    except ValueError as e:
        return await update.message.reply_text(f"❓ {_h(e)}")
    await _react(update, "👍")
    await update.message.reply_text(
        f"✅ Saved <code>PORT</code> → <code>{_h(res)}</code> in <code>.env</code>.\n"
        "Restart the proxy (e.g. <code>./start.sh restart</code>) to apply.",
        parse_mode=ParseMode.HTML,
    )


async def _bot_error_handler(update: object, ctx: ContextTypes.DEFAULT_TYPE):
    """Prevent transient long-polling network blips from crashing or stalling Telegram polling."""
    err = ctx.error
    print(f"[telegram] polling/handler error: {err}")


def build_bot_app(pool) -> Application:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()

    if not token:
        raise ValueError("TELEGRAM_BOT_TOKEN environment variable is not set!")

    defaults_kwargs = {"parse_mode": ParseMode.HTML}
    if LinkPreviewOptions is not None:
        defaults_kwargs["link_preview_options"] = LinkPreviewOptions(is_disabled=True)

    app = (
        Application.builder()
        .token(token)
        .defaults(Defaults(**defaults_kwargs))
        .connect_timeout(20.0)
        .read_timeout(30.0)
        .write_timeout(30.0)
        .pool_timeout(20.0)
        .get_updates_connect_timeout(20.0)
        .get_updates_read_timeout(45.0)
        .get_updates_pool_timeout(20.0)
        .post_init(_post_init)
        .build()
    )
    app.add_error_handler(_bot_error_handler)
    app.bot_data["pool"] = pool
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler(["dashboard", "app"], cmd_dashboard))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("health", cmd_health))
    app.add_handler(CommandHandler(["stats", "keys"], cmd_stats))
    app.add_handler(CommandHandler("config", cmd_config))
    app.add_handler(CommandHandler("add", cmd_add))
    app.add_handler(CommandHandler(["rm", "remove", "del"], cmd_rm))
    app.add_handler(CommandHandler("enable", cmd_enable))
    app.add_handler(CommandHandler("disable", cmd_disable))
    app.add_handler(CommandHandler(["reset", "resetusage"], cmd_reset))
    app.add_handler(CommandHandler("menu", cmd_menu))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_handler(CommandHandler("limit", cmd_limit))
    app.add_handler(CommandHandler("reqlimit", cmd_reqlimit))
    app.add_handler(CommandHandler(["reqmin", "rpmlimit"], cmd_reqmin))
    app.add_handler(CommandHandler("sites", cmd_sites))
    app.add_handler(CommandHandler("siteadd", cmd_siteadd))
    app.add_handler(CommandHandler("sitename", cmd_sitename))
    app.add_handler(CommandHandler("siteuse", cmd_siteuse))
    app.add_handler(CommandHandler("siteswap", cmd_siteswap))
    app.add_handler(CommandHandler("models", cmd_models))
    app.add_handler(CommandHandler("sitereset", cmd_sitereset))
    app.add_handler(CommandHandler("sitelimit", cmd_sitelimit))
    app.add_handler(CommandHandler("sitereqlimit", cmd_sitereqlimit))
    app.add_handler(CommandHandler(["sitereqmin", "siterpmlimit"], cmd_sitereqmin))
    app.add_handler(CommandHandler("syncendpoints", cmd_syncendpoints))
    app.add_handler(CommandHandler("port", cmd_port))
    app.add_handler(CommandHandler("sitetimeout", cmd_sitetimeout))
    app.add_handler(CommandHandler("siteheaders", cmd_siteheaders))
    app.add_handler(CommandHandler("siterm", cmd_siterm))
    if app.job_queue:
        app.job_queue.run_repeating(watch_keys, interval=30, first=10)
        app.job_queue.run_repeating(live_progress, interval=30, first=15)
        app.job_queue.run_once(_resync_menu, when=60)
    return app
