"""AliExpress search for Israel.

Talks only to www.aliexpress.com. No affiliate parameters, no sponsored
ranking. Prices come back in shekels when the ship-to cookie is Israel.

The cart is a list this assistant keeps. It does not check out or pay, and
it is not the cart inside an AliExpress account.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, unquote

SEARCH_ORIGIN = "https://www.aliexpress.com"
_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/139.0.0.0 Safari/537.36"
)
_ORDER_RE = re.compile(
    r"([\d,.]+)\s*([kKmM])?\s*\+?\s*(?:sold|נמכר)",
)
_TITLE_WORD_RE = re.compile(r"[a-z0-9\u0590-\u05ff]{3,}")
_TITLE_JACCARD = 0.72


class AliExpressError(RuntimeError):
    pass


def cart_path() -> Path:
    data = Path(os.environ.get("BOT_DATA_DIR", "bot/data"))
    if not data.is_absolute():
        data = Path(__file__).resolve().parent.parent / data
    return data / "aliexpress_cart.json"


def search_url(query: str, page: int = 1) -> str:
    slug = quote(re.sub(r"\s+", "-", (query or "").strip()), safe="-")
    if not slug:
        raise AliExpressError("empty search")
    return (
        f"{SEARCH_ORIGIN}/w/wholesale-{slug}.html"
        f"?page={max(1, page)}&sortType=total_tranpro_desc"
    )


def session_cookie() -> str:
    """Cookie header for search.

    The saved login is the user's account, which is not a new user. Without it
    the search card shows a new-user coupon (a few shekels) instead of the
    price he actually pays. Ship-to stays Israel, prices in shekels.
    """
    ship = "aep_usuc_f=site=isr&c_tp=ILS&region=IL&b_locale=en_US"
    try:
        payload = json.loads(state_path().read_text())
    except (OSError, json.JSONDecodeError):
        return ship
    cookies = payload.get("cookies") if isinstance(payload, dict) else None
    if not isinstance(cookies, list):
        return ship
    parts: list[str] = []
    for cookie in cookies:
        if not isinstance(cookie, dict):
            continue
        name = str(cookie.get("name") or "")
        value = str(cookie.get("value") or "")
        domain = str(cookie.get("domain") or "")
        if not name or not value or "aliexpress" not in domain:
            continue
        if name in {"_m_h5_tk", "_m_h5_tk_enc", "aep_usuc_f"}:
            continue
        parts.append(f"{name}={value}")
    if not parts:
        return ship
    parts.append(ship)
    return "; ".join(parts)


def fetch_search_html(query: str, page: int = 1) -> str:
    """Download one search page. curl is what the bot machine already uses."""
    url = search_url(query, page)
    if not url.startswith(SEARCH_ORIGIN + "/"):
        raise AliExpressError("refusing a non-AliExpress URL")
    proc = subprocess.run(
        [
            "curl", "-sS", "--max-time", "30", "--max-redirs", "2",
            "-A", _UA,
            "-H", f"Cookie: {session_cookie()}",
            "-H", "Accept-Language: en-US,en;q=0.9",
            "-H", f"Referer: {SEARCH_ORIGIN}/",
            url,
        ],
        capture_output=True,
        text=True,
        timeout=40,
    )
    if proc.returncode != 0:
        err = (proc.stderr or "").strip()[:200]
        raise AliExpressError(f"search request failed: {err or proc.returncode}")
    html = proc.stdout or ""
    if "_____tmd_____" in html or "punish" in html.lower()[:4000]:
        raise AliExpressError("AliExpress blocked the search")
    return html


def extract_json_object(html: str, start: int, max_scan: int = 2_000_000) -> dict | None:
    depth = 0
    in_string = False
    escape = False
    end = min(start + max_scan, len(html))
    for i in range(start, end):
        ch = html[i]
        if escape:
            escape = False
            continue
        if ch == "\\" and in_string:
            escape = True
            continue
        if ch == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    parsed = json.loads(html[start : i + 1])
                except json.JSONDecodeError:
                    return None
                return parsed if isinstance(parsed, dict) else None
    return None


def extract_init_data(html: str) -> dict | None:
    start_idx = html.find("init-data-start")
    end_idx = html.find("init-data-end")
    if start_idx == -1 or end_idx == -1 or end_idx <= start_idx:
        return None
    data_offset = html.find("data:", start_idx)
    if data_offset == -1 or data_offset >= end_idx:
        return None
    json_start = html.find("{", data_offset + 5)
    if json_start == -1 or json_start >= end_idx:
        return None
    return extract_json_object(html, json_start, end_idx - json_start + 100)


def iter_products(node: object) -> list[dict]:
    found: list[dict] = []

    def walk(obj: object) -> None:
        if isinstance(obj, dict):
            if "productId" in obj and ("title" in obj or "prices" in obj):
                found.append(obj)
                return
            for value in obj.values():
                walk(value)
        elif isinstance(obj, list):
            for value in obj:
                walk(value)

    walk(node)
    return found


def _title(item: dict) -> str:
    title = item.get("title") or ""
    if isinstance(title, dict):
        title = title.get("displayTitle") or title.get("seoTitle") or ""
    return str(title).strip()


def _price(item: dict) -> float | None:
    prices = item.get("prices") or {}
    sale = prices.get("salePrice") if isinstance(prices, dict) else None
    if not isinstance(sale, dict):
        return None
    raw = sale.get("minPrice")
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _currency(item: dict) -> str:
    prices = item.get("prices") or {}
    sale = prices.get("salePrice") if isinstance(prices, dict) else None
    if isinstance(sale, dict) and sale.get("currencyCode"):
        return str(sale["currencyCode"])
    return "ILS"


def parse_orders(text: str) -> int:
    match = _ORDER_RE.search(text or "")
    if not match:
        return 0
    number = float(match.group(1).replace(",", ""))
    suffix = (match.group(2) or "").lower()
    if suffix == "k":
        number *= 1_000
    elif suffix == "m":
        number *= 1_000_000
    return int(number)


def _orders(item: dict) -> int:
    trace = item.get("trace") or {}
    params = trace.get("pdpParams") if isinstance(trace, dict) else None
    raw = params.get("pdp_cdi") if isinstance(params, dict) else None
    if isinstance(raw, str) and raw:
        try:
            decoded = json.loads(unquote(raw))
            return int(float(decoded.get("order") or 0))
        except (json.JSONDecodeError, TypeError, ValueError):
            pass
    trade = item.get("trade") or {}
    desc = trade.get("tradeDesc") if isinstance(trade, dict) else ""
    return parse_orders(str(desc or ""))


def _rating(item: dict) -> float | None:
    evaluation = item.get("evaluation") or {}
    if not isinstance(evaluation, dict):
        return None
    raw = evaluation.get("starRating")
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def is_organic(item: dict) -> bool:
    kind = str(item.get("productType") or "natural").lower()
    return kind in {"natural", "item", ""}


def is_free_shipping(item: dict) -> bool:
    for point in item.get("sellingPoints") or []:
        if not isinstance(point, dict):
            continue
        label = f"{point.get('source') or ''} {point.get('sellingPointTagId') or ''}".lower()
        if "freeshipping" in label or "free_shipping" in label:
            return True
        for material in point.get("materials") or []:
            if not isinstance(material, dict):
                continue
            value = str(material.get("value") or "").lower()
            if "free shipping" in value or "משלוח חינם" in value:
                return True
    return False


def _image_key(item: dict) -> str:
    image = item.get("image") or {}
    url = image.get("imgUrl") if isinstance(image, dict) else ""
    name = str(url or "").rsplit("/", 1)[-1].lower()
    return name


def _title_tokens(title: str) -> set[str]:
    return set(_TITLE_WORD_RE.findall(title.lower()))


def _same_item(left: dict, right: dict) -> bool:
    image = left.get("image_key") or ""
    if image and image == right.get("image_key"):
        return True
    a = left.get("tokens") or set()
    b = right.get("tokens") or set()
    if not a or not b:
        return False
    return len(a & b) / len(a | b) >= _TITLE_JACCARD


def _listing(item: dict) -> dict | None:
    if not is_organic(item):
        return None
    price = _price(item)
    product_id = str(item.get("productId") or "").strip()
    title = _title(item)
    if price is None or not product_id or not title:
        return None
    return {
        "id": product_id,
        "title": title,
        "price_ils": price,
        "currency": _currency(item),
        "orders": _orders(item),
        "rating": _rating(item),
        "free_shipping": is_free_shipping(item),
        "url": f"{SEARCH_ORIGIN}/item/{product_id}.html",
        "image_key": _image_key(item),
        "tokens": _title_tokens(title),
    }


def pick_products(items: list[dict], limit: int = 4) -> dict:
    """Rank organic listings for Israel.

    Clusters are the same product listed by many sellers. Popularity is the
    highest order count in the cluster. The listing we keep is the cheapest
    one in that cluster, free shipping first when the page has any.
    """
    listings = [row for row in (_listing(item) for item in items) if row]
    free = [row for row in listings if row["free_shipping"]]
    pool = free or listings
    clusters: list[dict] = []
    for row in pool:
        for cluster in clusters:
            if any(_same_item(row, member) for member in cluster["members"]):
                cluster["members"].append(row)
                break
        else:
            clusters.append({"members": [row]})

    ranked = []
    for cluster in clusters:
        members = cluster["members"]
        cheapest = min(members, key=lambda row: (row["price_ils"], -row["orders"]))
        popular = max(members, key=lambda row: (row["orders"], -row["price_ils"]))
        also = None
        if popular["id"] != cheapest["id"]:
            also = {
                "id": popular["id"],
                "price_ils": popular["price_ils"],
                "orders": popular["orders"],
                "url": popular["url"],
            }
        ranked.append({
            "id": cheapest["id"],
            "title": cheapest["title"],
            "price_ils": cheapest["price_ils"],
            "currency": cheapest["currency"],
            "orders": cheapest["orders"],
            "cluster_orders": popular["orders"],
            "listing_count": len(members),
            "rating": cheapest["rating"],
            "free_shipping": cheapest["free_shipping"],
            "url": cheapest["url"],
            "also": also,
        })
    ranked.sort(key=lambda row: (-row["cluster_orders"], row["price_ils"]))
    return {
        "ship_to": "IL",
        "currency": "ILS",
        "free_shipping_only": bool(free),
        "picks": ranked[:limit],
    }


def search_products(query: str, limit: int = 4) -> dict:
    html = fetch_search_html(query)
    data = extract_init_data(html)
    if not data:
        raise AliExpressError("search page had no product data")
    result = pick_products(iter_products(data), limit=limit)
    result["query"] = query
    return result


def _read_cart() -> list[dict]:
    path = cart_path()
    if not path.exists():
        return []
    try:
        payload = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return []
    items = payload.get("items") if isinstance(payload, dict) else None
    return items if isinstance(items, list) else []


def _write_cart(items: list[dict]) -> None:
    path = cart_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"items": items}, ensure_ascii=False, indent=2) + "\n")


def cart_add(item: dict) -> dict:
    product_id = str(item.get("id") or "").strip()
    title = str(item.get("title") or "").strip()
    url = str(item.get("url") or "")
    if not product_id or not title or not url.startswith(SEARCH_ORIGIN + "/item/"):
        raise AliExpressError("cart item needs id, title, and an AliExpress item URL")
    try:
        price = float(item.get("price_ils"))
    except (TypeError, ValueError) as exc:
        raise AliExpressError("cart item needs a price") from exc
    items = [row for row in _read_cart() if str(row.get("id")) != product_id]
    items.append({
        "id": product_id,
        "title": title,
        "price_ils": price,
        "currency": "ILS",
        "orders": int(item.get("orders") or 0),
        "free_shipping": bool(item.get("free_shipping")),
        "url": url,
        "added_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    })
    _write_cart(items)
    return {"count": len(items), "items": items}


def cart_list() -> dict:
    items = _read_cart()
    return {"count": len(items), "items": items}


def cart_remove(product_id: str) -> dict:
    product_id = str(product_id or "").strip()
    items = [row for row in _read_cart() if str(row.get("id")) != product_id]
    _write_cart(items)
    return {"count": len(items), "items": items}


ACCOUNT_EMAIL = os.environ.get("ALIEXPRESS_EMAIL", "")


def _secure_dir() -> Path:
    return Path(os.environ.get("ALIEXPRESS_SECURE_DIR", "/srv/secure/bot/aliexpress"))


def password_path() -> Path:
    return Path(os.environ.get("ALIEXPRESS_PASSWORD_FILE", str(_secure_dir() / "password")))


def state_path() -> Path:
    return Path(os.environ.get("ALIEXPRESS_STATE", str(_secure_dir() / "state.json")))


def _run_browser(command: str, extra: dict | None = None) -> dict:
    """Run the Camoufox helper. The password is read from a file, not argv."""
    script = Path(__file__).with_name("aliexpress_browser.mjs")
    env = os.environ.copy()
    env["ALIEXPRESS_EMAIL"] = ACCOUNT_EMAIL
    env["ALIEXPRESS_PASSWORD_FILE"] = str(password_path())
    env["ALIEXPRESS_STATE"] = str(state_path())
    env.setdefault(
        "NODE_PATH",
        "/opt/assistant/finance/amex-camoufox/node_modules",
    )
    env.setdefault(
        "CAMOUFOX_MODULE",
        "/opt/assistant/finance/amex-camoufox/node_modules/@hieutran094/camoufox-js/dist/index.js",
    )
    env.setdefault("ALIEXPRESS_PYTHON", sys.executable)
    env.setdefault("ALIEXPRESS_WORKDIR", str(Path(__file__).resolve().parent.parent))
    if extra:
        env.update(extra)
    try:
        proc = subprocess.run(
            ["node", str(script), command],
            capture_output=True,
            text=True,
            timeout=240,
            env=env,
        )
    except subprocess.TimeoutExpired as exc:
        raise AliExpressError(f"AliExpress {command} timed out") from exc
    line = ""
    for candidate in reversed((proc.stdout or "").splitlines()):
        if candidate.startswith("{"):
            line = candidate
            break
    if not line:
        detail = (proc.stderr or "").strip().splitlines()
        tail = " | ".join(detail[-4:])[:400] if detail else f"exit {proc.returncode}"
        secret = ""
        try:
            secret = password_path().read_text().strip()
        except OSError:
            secret = ""
        if secret:
            tail = tail.replace(secret, "[redacted]")
        raise AliExpressError(f"AliExpress {command} failed: {tail}")
    try:
        payload = json.loads(line)
    except json.JSONDecodeError as exc:
        raise AliExpressError(f"AliExpress {command} returned junk") from exc
    if not isinstance(payload, dict):
        raise AliExpressError(f"AliExpress {command} returned junk")
    return payload


def account_login() -> dict:
    result = _run_browser("login")
    if not result.get("ok"):
        raise AliExpressError(result.get("error") or "login failed")
    return result


def account_cart_add(item: dict) -> dict:
    """Record the pick and add it to the logged-in AliExpress cart."""
    saved = cart_add(item)
    result = _run_browser("add", {"ALIEXPRESS_ITEM_URL": str(item.get("url") or "")})
    if not result.get("ok"):
        raise AliExpressError(result.get("error") or "could not add to the AliExpress cart")
    return {"saved": saved["count"], "account": result}


def checkout_preview() -> dict:
    """Read the cart total and ship-to. Does not pay."""
    result = _run_browser("preview")
    if not result.get("ok"):
        raise AliExpressError(result.get("error") or "could not read the cart")
    return result


def place_order(*, confirm: bool) -> dict:
    """Pay only when the user has just agreed to this exact total."""
    if confirm is not True:
        raise AliExpressError("need an explicit yes before paying")
    result = _run_browser("place", {"CONFIRM": "yes"})
    if not result.get("ok"):
        raise AliExpressError(result.get("error") or "order was not placed")
    return result
