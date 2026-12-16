"""The weekly recap: a card to share, free for everyone.

Built on this Mac from the session history and the Autopilot log. It shows
totals only: no project names, no commands, no code. `awaytap recap` writes it
as an SVG (and a PNG when Chrome is installed); the app shows it too.
"""
from __future__ import annotations

import time
from datetime import date, datetime, timedelta
from typing import List, Optional
from xml.sax.saxutils import escape

from . import autopilot, tokens as tokens_mod, value

MARK = ('<path d="M30 10H96V24H30Z M74 10H88V90H74Z M30 10H46L66 90H52L38 34L24 90H10Z"/>'
        '<path fill="none" stroke="#fff" stroke-width="12" d="M23 62L33 73L51 50"/>')


def _day(ts: float) -> date:
    return datetime.fromtimestamp(ts).date()


def streak(sessions: List[dict], today: Optional[date] = None) -> int:
    """Consecutive days, up to today (or yesterday), with at least one session."""
    days = {_day(s["started_at"]) for s in sessions if s.get("started_at")}
    day = today or date.today()
    if day not in days:
        day -= timedelta(days=1)
    n = 0
    while day in days:
        n += 1
        day -= timedelta(days=1)
    return n


def build(sessions: List[dict], entries: Optional[List[dict]] = None, now: Optional[float] = None) -> dict:
    now = now or time.time()
    since = now - 7 * 86400
    week = [s for s in sessions if (s.get("started_at") or 0) >= since]
    per_day = {}
    for s in week:
        d = _day(s["started_at"])
        per_day[d] = per_day.get(d, 0) + (s.get("active_s") or 0)
    best = max(per_day.items(), key=lambda kv: kv[1]) if per_day else None
    entries = entries if entries is not None else autopilot.load_log(since)
    ap = autopilot.stats(e for e in entries if (e.get("ts") or 0) >= since)
    tokens = 0
    for s in week:
        tokens += sum((s.get("tokens") or {}).values())
    start = _day(since + 86400)
    return {
        "period": f"{start.strftime('%d %b')} – {_day(now).strftime('%d %b %Y')}",
        "active_s": sum(s.get("active_s") or 0 for s in week),
        "sessions": len(week),
        "prompts": sum(s.get("prompts") or 0 for s in week),
        "tokens": tokens,
        "api_usd": value.summary(sessions, now)["week"],        # estimate, same count as `awaytap value`
        "api_tokens": tokens_mod.summary(sessions, now)["week"]["total"],
        "streak": streak(sessions, _day(now)),
        "best_day": best[0].strftime("%A") if best else None,
        "days": [round(per_day.get(_day(since + 86400 * (i + 1)), 0) / 3600, 1) for i in range(7)],
        "day_labels": [_day(since + 86400 * (i + 1)).strftime("%a")[0] for i in range(7)],
        "answered_away": ap["answered_away"],
        "auto_approved": ap["auto_approved"],
        "interruptions": ap["interruptions"],
        "saved_s": ap["saved_s"],
    }


def _hours(seconds: float) -> str:
    h, m = divmod(int(seconds) // 60, 60)
    return f"{h}h{m:02d}" if h else f"{m} min"


def _compact(n: int) -> str:
    if n >= 1_000_000_000:
        return f"{n / 1_000_000_000:.1f}B"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1000:
        return f"{n / 1000:.0f}k"
    return str(n)


def svg(r: dict) -> str:
    """1200 x 630 card, Awaytap blue, totals only."""
    tiles = [
        (_hours(r["active_s"]), "agent at work"),
        (str(r["sessions"]), "sessions"),
        (f"{r['streak']} day{'s' if r['streak'] != 1 else ''}", "streak") if r["streak"] > 1
        else (_compact(r["prompts"]), "prompts"),
        (str(r["answered_away"] + r["auto_approved"]), "approvals off the keyboard"),
    ]
    out = ['<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1200 630" width="1200" height="630" '
           'font-family="-apple-system, BlinkMacSystemFont, Inter, Helvetica, Arial, sans-serif">',
           '<rect width="1200" height="630" fill="#3355d1"/>',
           '<rect x="0" y="430" width="1200" height="200" fill="#2a48b8"/>',
           f'<g transform="translate(72 64) scale(.56)" fill="#fff">{MARK}</g>',
           '<text x="140" y="104" fill="#fff" font-size="30" font-weight="600" letter-spacing="-1">awaytap</text>',
           f'<text x="1128" y="102" fill="#cdd7fb" font-size="22" text-anchor="end">{escape(r["period"])}</text>',
           '<text x="72" y="196" fill="#fff" font-size="54" font-weight="600" letter-spacing="-1.5">My week with my coding agent</text>']
    for i, (big, small) in enumerate(tiles):
        x = 72 + i * 270
        out.append(f'<text x="{x}" y="300" fill="#fff" font-size="64" font-weight="600" letter-spacing="-2">{escape(big)}</text>')
        out.append(f'<text x="{x}" y="340" fill="#cdd7fb" font-size="22">{escape(small)}</text>')
    peak = max(r["days"]) or 1
    for i, h in enumerate(r["days"]):
        x = 72 + i * 72
        bar = max(4, round(110 * h / peak))
        out.append(f'<rect x="{x}" y="{580 - bar}" width="44" height="{bar}" rx="6" fill="#ffffff" opacity="{0.35 + 0.65 * h / peak:.2f}"/>')
        out.append(f'<text x="{x + 22}" y="608" fill="#cdd7fb" font-size="16" text-anchor="middle">{escape(r["day_labels"][i])}</text>')
    line = (f"Autopilot: {r['auto_approved']} requests, {_hours(r['saved_s'])} saved"
            if r["auto_approved"] else f"{r['interruptions']} requests answered")
    out.append(f'<text x="640" y="520" fill="#fff" font-size="26" font-weight="600">{escape(line)}</text>')
    if r.get("api_usd", 0) >= 1:
        # What the week's tokens would cost on the pay-as-you-go API: the number people share.
        out.append(f'<text x="640" y="560" fill="#cdd7fb" font-size="22">≈ {escape(value.money(r["api_usd"]))}'
                   f' at API prices · {_compact(r["api_tokens"])} tokens</text>')
    elif r.get("best_day"):
        out.append(f'<text x="640" y="560" fill="#cdd7fb" font-size="22">Busiest day: {escape(r["best_day"])}'
                   f' · {_compact(r["tokens"])} tokens</text>')
    out.append('<text x="1128" y="600" fill="#cdd7fb" font-size="20" text-anchor="end">awaytap.com</text>')
    out.append('</svg>')
    return "\n".join(out)
