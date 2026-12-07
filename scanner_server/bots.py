"""User-agent classification for bot logging and scraper blocking.

`identify(ua)` returns (label, category):
  category is one of 'preview' | 'search' | 'ai' | 'seo' | 'tool' | '' (not a recognised bot).
Callers decide what to block: search engines and link-preview fetchers are usually left alone
(so the site stays findable and a shared link shows its card) while 'ai', 'seo' and 'tool' are
the scrapers worth turning away. Matching is by
substring on the lower-cased UA. This stops honest and lazy bots; a scraper that forges a
real browser UA will slip through — Cloudflare's bot management is the layer for those.
"""
from __future__ import annotations

# (substring, label) — order matters; first hit wins within a category.
# link-preview fetchers: someone pasted the address into a chat app. iMessage and Google Messages
# both send "... facebookexternalhit/1.1 Facebot Twitterbot/1.0". Checked first so the generic
# "bot" rule below does not catch them.
_PREVIEW = [
    ("googlemessages", "Google Messages preview"), ("facebookexternalhit", "link preview (iMessage/Facebook)"),
    ("twitterbot", "Twitter/X preview"), ("discordbot", "Discord preview"), ("slackbot", "Slack preview"),
    ("telegrambot", "Telegram preview"), ("whatsapp", "WhatsApp preview"), ("linkedinbot", "LinkedIn preview"),
    ("skypeuripreview", "Skype preview"),
]
_SEARCH = [
    ("googlebot", "Googlebot"), ("google-inspectiontool", "Google Inspection"),
    ("bingbot", "Bingbot"), ("duckduckbot", "DuckDuckBot"), ("applebot", "Applebot"),
    ("yandexbot", "YandexBot"), ("baiduspider", "Baiduspider"), ("slurp", "Yahoo Slurp"),
]
_AI = [
    ("gptbot", "OpenAI GPTBot"), ("oai-searchbot", "OpenAI SearchBot"), ("chatgpt-user", "ChatGPT-User"),
    ("claudebot", "ClaudeBot"), ("anthropic-ai", "Anthropic AI"), ("claude-web", "Claude-Web"),
    ("google-extended", "Google-Extended"), ("ccbot", "CCBot (Common Crawl)"),
    ("perplexitybot", "PerplexityBot"), ("bytespider", "Bytespider (TikTok)"),
    ("amazonbot", "Amazonbot"), ("facebookbot", "FacebookBot"), ("meta-externalagent", "Meta ExternalAgent"),
    ("diffbot", "Diffbot"), ("imagesiftbot", "ImagesiftBot"), ("omgili", "Omgili"),
    ("cohere-ai", "Cohere AI"), ("timpibot", "Timpibot"), ("youbot", "YouBot"),
]
_SEO = [
    ("ahrefsbot", "AhrefsBot"), ("semrushbot", "SemrushBot"), ("mj12bot", "MJ12bot"),
    ("dotbot", "DotBot"), ("dataforseo", "DataForSeoBot"), ("blexbot", "BLEXBot"),
    ("petalbot", "PetalBot"), ("mauibot", "MauiBot"), ("seokicks", "SEOkicks"),
    ("rogerbot", "rogerbot"), ("screaming frog", "Screaming Frog"), ("serpstatbot", "serpstatbot"),
]
_TOOL = [
    ("python-requests", "python-requests"), ("python-urllib", "python-urllib"), ("aiohttp", "aiohttp"),
    ("scrapy", "Scrapy"), ("curl/", "curl"), ("wget", "Wget"), ("libwww-perl", "libwww-perl"),
    ("go-http-client", "Go-http-client"), ("node-fetch", "node-fetch"), ("axios", "axios"),
    ("okhttp", "okhttp"), ("java/", "Java HTTP"), ("httpclient", "Apache HttpClient"),
    ("headlesschrome", "HeadlessChrome"), ("phantomjs", "PhantomJS"), ("puppeteer", "Puppeteer"),
    ("playwright", "Playwright"), ("http_request", "http_request"), ("winhttp", "WinHTTP"),
    ("zgrab", "zgrab (scanner)"), ("masscan", "masscan"), ("nmap", "nmap"),
]

_CATS = [("preview", _PREVIEW), ("search", _SEARCH), ("ai", _AI), ("seo", _SEO), ("tool", _TOOL)]


def identify(ua: str) -> tuple[str, str]:
    """Return (label, category). ('', '') when the UA doesn't match a known bot."""
    if not ua:
        return ("", "")
    u = ua.lower()
    for cat, table in _CATS:
        for needle, label in table:
            if needle in u:
                return (label, cat)
    # generic self-declared bots we couldn't name
    if "bot" in u or "crawler" in u or "spider" in u or "scrap" in u:
        return ("other bot", "seo")
    return ("", "")
