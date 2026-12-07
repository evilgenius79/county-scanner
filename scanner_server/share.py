"""Link previews: the title, description and picture shown when a page of the site is shared or indexed.

Chat apps, Facebook and search engines read these from the page's HTML without running its scripts, so the
server writes them into each page as it is sent: fixed ones for the main pages, and the call's or incident's
own details for a shared call or incident.
"""
from __future__ import annotations

import html
import re
from datetime import datetime
from typing import Any, Optional

_TITLE = re.compile(r"<title>.*?</title>", re.S | re.I)
_DESC = re.compile(r'<meta\s+name="description"\s+content="([^"]*)"\s*/?>', re.I)
_NO_PLACE = re.compile(r"\b(not given|unknown|unclear|no location)\b", re.I)


def when(ts: float) -> str:
    """'Sat, Dec 5 at 9:14 PM' in the server's (the county's) local time."""
    d = datetime.fromtimestamp(ts)
    return f"{d.strftime('%a, %b')} {d.day} at {d.strftime('%I:%M %p').lstrip('0')}"


def clip(text: str, limit: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[:limit - 1].rsplit(" ", 1)[0].rstrip(",;:") + "…"


def tx_meta(tx: dict[str, Any]) -> tuple[str, str]:
    """Preview title and description for one recorded call."""
    name = tx.get("channel") or "Radio call"
    said = tx.get("ai_text") or tx.get("transcript") or ""
    title = f"{name} · {when(tx['started_at'])}"
    return title, clip(f"“{clip(said, 220)}”" if said.strip() else "A recorded radio call. Tap to listen.", 240)


def incident_meta(inc: dict[str, Any]) -> tuple[str, str]:
    """Preview title and description for one incident."""
    title = str(inc.get("title") or "").strip() or "Incident heard on the radio"
    parts = [when(inc["started_at"])]
    place = str(inc.get("location") or "").strip()
    if place and not _NO_PLACE.search(place):
        parts.append(place)
    lead = " · ".join(parts)
    summary = clip(inc.get("summary") or "", 200)
    return title, clip(f"{lead}. {summary}" if summary else lead + ". Heard on public-safety radio.", 280)


def render(page: str, *, site: str, url: str, image: str, title: Optional[str] = None,
           description: Optional[str] = None, kind: str = "website", index: bool = True) -> str:
    """A page's HTML with its preview tags written in. `title`/`description` replace the page's own when
    given; otherwise the page's own are reused for the preview."""
    if title is None:
        m = _TITLE.search(page)
        title = html.unescape(re.sub(r"</?title>", "", m.group(0), flags=re.I)).strip() if m else site
        full = title
    else:
        full = f"{title} · {site}"
        page = _TITLE.sub(lambda _: f"<title>{html.escape(full)}</title>", page, count=1)
    m = _DESC.search(page)
    if description is None:
        description = html.unescape(m.group(1)) if m else ""
    elif m:
        page = page[:m.start()] + f'<meta name="description" content="{html.escape(description)}">' + page[m.end():]
    e = lambda s: html.escape(s, quote=True)  # noqa: E731
    tags = [
        f'<link rel="canonical" href="{e(url)}">',
        f'<meta property="og:site_name" content="{e(site)}">',
        f'<meta property="og:type" content="{e(kind)}">',
        f'<meta property="og:title" content="{e(title)}">',
        f'<meta property="og:description" content="{e(description)}">',
        f'<meta property="og:url" content="{e(url)}">',
        f'<meta property="og:image" content="{e(image)}">',
        '<meta property="og:image:width" content="1200">',
        '<meta property="og:image:height" content="630">',
        f'<meta property="og:image:alt" content="{e(site)}">',
        '<meta property="og:locale" content="en_US">',
        '<meta name="twitter:card" content="summary_large_image">',
        f'<meta name="twitter:title" content="{e(title)}">',
        f'<meta name="twitter:description" content="{e(description)}">',
        f'<meta name="twitter:image" content="{e(image)}">',
    ]
    if not m and description:
        tags.insert(0, f'<meta name="description" content="{e(description)}">')
    if not index:
        tags.append('<meta name="robots" content="noindex">')
    return page.replace("</head>", "\n".join(tags) + "\n</head>", 1)


# ---- page content written by the server, so search engines (and browsers without scripts) see the words;
# ---- the page's script replaces it with the full version (players, tags, share buttons)
def _tx_article(tx: dict[str, Any]) -> str:
    e = html.escape
    said = str(tx.get("ai_text") or tx.get("transcript") or "").strip()
    return (f'<article class="tx"><div class="head"><div class="title">{e(str(tx.get("channel") or "Radio call"))}</div>'
            f'<div class="time"><a href="/t/{int(tx["id"])}">{e(when(tx["started_at"]))}</a></div></div>'
            f'<div class="transcript"><div class="text">{e(said)}</div></div></article>')


def tx_html(tx: dict[str, Any]) -> str:
    return _tx_article(tx)


def incident_html(inc: dict[str, Any]) -> tuple[str, str]:
    """(the incident's summary block, its recorded calls) as plain HTML."""
    e = html.escape
    place = str(inc.get("location") or "").strip()
    place = "" if _NO_PLACE.search(place) else place
    head = (f'<article class="inc"><div class="inc-top"><h1 class="inc-title" style="margin:0">'
            f'{e(str(inc.get("title") or "Incident heard on the radio"))}</h1></div>'
            f'<div class="inc-when">{e(when(inc["started_at"]))}{" · " + e(place) if place else ""}</div>'
            f'<div class="inc-sum">{e(str(inc.get("summary") or ""))}</div></article>')
    return head, "".join(_tx_article(c) for c in inc.get("clips", [])[:100])
