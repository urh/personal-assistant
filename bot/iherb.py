"""iHerb search for Israel.

Talks only to https://il.iherb.com. No affiliate parameters, no third-party
scraper, no account, no password, no checkout. iHerb's own edge is Cloudflare.
Declining the cookie banner keeps the optional partner cookies off.
"""

from __future__ import annotations

import re
from html.parser import HTMLParser
from urllib.parse import quote, urlsplit

ORIGIN = "https://il.iherb.com"
ALLOWED_HOST = "il.iherb.com"
_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_PRICE_RE = re.compile(r"₪\s*([\d,]+(?:\.\d+)?)")
_PRODUCT_HREF_RE = re.compile(
    r"https://il\.iherb\.com/pr/[a-z0-9-]+/\d+$",
    re.I,
)


class IHerbError(RuntimeError):
    pass


def assert_iherb_url(url: str) -> str:
    """Accept only an https page on the Israel iHerb host.

    The query string is kept so a search still has its keyword. A query that
    carries a password or token is refused.
    """
    parsed = urlsplit((url or "").strip())
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or host != ALLOWED_HOST:
        raise IHerbError(f"refusing URL outside {ORIGIN}")
    if parsed.username or parsed.password:
        raise IHerbError("refusing URL with credentials")
    if parsed.query and any(
        key in parsed.query.lower() for key in ("password", "passwd", "token")
    ):
        raise IHerbError("refusing URL that carries a secret")
    query = f"?{parsed.query}" if parsed.query else ""
    return f"https://{ALLOWED_HOST}{parsed.path or '/'}{query}"


def search_url(query: str) -> str:
    text = re.sub(r"\s+", " ", (query or "").strip())
    if not text:
        raise IHerbError("empty search")
    return assert_iherb_url(f"{ORIGIN}/search?kw={quote(text)}")


class _CardParser(HTMLParser):
    """Collect product-card text and the product href inside each card."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.cards: list[dict[str, str]] = []
        self._depth = 0
        self._card_depth = 0
        self._bits: list[str] = []
        self._href = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr = {key: value or "" for key, value in attrs}
        classes = attr.get("class", "")
        if tag == "div" and "ga-product" in classes.split() and self._card_depth == 0:
            self._card_depth = self._depth + 1
            self._bits = []
            self._href = ""
        if self._card_depth:
            self._depth += 1 if tag == "div" else 0
            if tag == "a" and not self._href:
                href = attr.get("href", "")
                if "/pr/" in href:
                    self._href = href
        elif tag == "div":
            self._depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag != "div" or self._depth == 0:
            return
        self._depth -= 1
        if self._card_depth and self._depth < self._card_depth:
            text = re.sub(r"\s+", " ", " ".join(self._bits)).strip()
            if self._href and text:
                self.cards.append({"href": self._href, "text": text})
            self._card_depth = 0
            self._bits = []
            self._href = ""

    def handle_data(self, data: str) -> None:
        if self._card_depth and data.strip():
            self._bits.append(data.strip())


def _abs_product_url(href: str) -> str | None:
    href = href.split("?")[0].split("#")[0]
    if href.startswith("/pr/"):
        href = f"{ORIGIN}{href}"
    if not _PRODUCT_HREF_RE.match(href):
        return None
    try:
        return assert_iherb_url(href)
    except IHerbError:
        return None


def _price(text: str) -> float | None:
    match = _PRICE_RE.search(text)
    if not match:
        return None
    return float(match.group(1).replace(",", ""))


def _stock(text: str) -> tuple[bool, str]:
    lowered = text.lower()
    if "out of stock" in lowered or "אזל מהמלאי" in text:
        return False, "out of stock"
    back = re.search(r"(?:back on|in stock)\s+([A-Z][a-z]+ \d{1,2})", text, re.I)
    if back:
        return False, f"back on {back.group(1)}"
    if "notify me" in lowered and "add to cart" not in lowered:
        return False, "out of stock"
    if "add to cart" in lowered or "הוסף לעגלה" in text:
        return True, "in stock"
    return False, "stock unknown"


def _title(text: str) -> str:
    cut = re.split(
        r"\s+(?:Add to Cart|₪|\d[\d,]*\s+Reviews|Out of stock|Back on|Notify me|\d{1,3}(?:,\d{3})+)\b",
        text,
        maxsplit=1,
        flags=re.I,
    )[0]
    cut = re.sub(r"^(?:Quality Pick|Add to Cart|\+ More options)\s+", "", cut, flags=re.I)
    return re.sub(r"\s+", " ", cut).strip(" |")


def parse_search_html(html: str) -> list[dict]:
    parser = _CardParser()
    parser.feed(html)
    products: list[dict] = []
    seen: set[str] = set()
    for card in parser.cards:
        url = _abs_product_url(card["href"])
        if not url or url in seen:
            continue
        seen.add(url)
        text = card["text"]
        in_stock, note = _stock(text)
        products.append({
            "title": _title(text) or url.rsplit("/", 2)[-2],
            "url": url,
            "price_ils": _price(text),
            "in_stock": in_stock,
            "stock": note,
        })
    return products


def parse_product_html(html: str, url: str) -> dict:
    url = assert_iherb_url(url.split("?")[0])
    title_match = re.search(r"<title>(.*?)</title>", html, re.I | re.S)
    title = re.sub(r"\s+", " ", title_match.group(1)).strip() if title_match else ""
    title = re.sub(r"\s*\|\s*iHerb\s*$", "", title)
    text = re.sub(r"<[^>]+>", " ", html)
    text = re.sub(r"\s+", " ", text)
    in_stock, note = _stock(text)
    active = re.search(
        r"(Selenium sulfide\s+[\d.]+%\s*[A-Za-z ]{0,40}|Pyrithione zinc\s+[\d.]+%)",
        text,
        re.I,
    )
    return {
        "title": title,
        "url": url,
        "price_ils": _price(text),
        "in_stock": in_stock,
        "stock": note,
        "active_ingredient": active.group(1).strip() if active else "",
    }


def _fetch_html(url: str) -> str:
    """Open one iHerb page in a local browser. Nothing else is requested by us."""
    url = assert_iherb_url(url)
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise IHerbError("playwright is not installed") from exc

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled"],
        )
        try:
            context = browser.new_context(user_agent=_UA, locale="en-US")
            page = context.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(3500)
            if "just a moment" in page.title().lower():
                page.wait_for_timeout(6000)
            for label in ("Decline All", "דחה הכל"):
                button = page.get_by_role("button", name=label)
                if button.count():
                    button.first.click()
                    break
            html = page.content()
        finally:
            browser.close()
    if "just a moment" in html.lower() and "ga-product" not in html and "<title>" in html:
        if "Performing security verification" in html:
            raise IHerbError("iHerb blocked the browser check")
    return html


def search_products(query: str, *, limit: int = 8, fetch_html=_fetch_html) -> dict:
    url = search_url(query)
    html = fetch_html(url)
    products = parse_search_html(html)[: max(1, min(limit, 20))]
    return {"query": query, "url": url, "products": products}


def product_details(url: str, *, fetch_html=_fetch_html) -> dict:
    clean = assert_iherb_url(url.split("?")[0])
    if "/pr/" not in clean:
        raise IHerbError("not an iHerb product URL")
    return parse_product_html(fetch_html(clean), clean)
