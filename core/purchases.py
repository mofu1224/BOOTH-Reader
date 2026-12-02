"""Purchase list acquisition: browser cookies -> HTML -> parsed rows.

BOOTH publishes no purchase API, so the library page is scraped. When the
markup no longer matches, parsing stops with
:class:`~core.errors.BoothLayoutChangedError` instead of returning an empty
list that looks like "you bought nothing".
"""

from __future__ import annotations

import contextlib
import csv
import os
import re
import sqlite3
import tempfile
import time
from collections.abc import Iterable
from datetime import date
from itertools import islice
from pathlib import Path
from typing import Any, cast
from urllib.parse import urldefrag, urljoin, urlsplit

from . import net
from .auth import LIBRARY_URL, load_cookies
from .errors import (
    BoothAuthError,
    BoothError,
    BoothLayoutChangedError,
    BoothLimitExceededError,
    BoothNetworkError,
    BoothPrerequisiteError,
)
from .logging_setup import get_logger

log = get_logger(__name__)

ORDER_HREF_RE = re.compile(r"/orders/([0-9a-zA-Z\-_]+)")
PRODUCT_HREF_RE = re.compile(r"booth\.pm/(?:[a-z]{2}/)?items/(\d+)")
PRICE_RE = re.compile(r"[¥￥]\s?[\d,]+|無料|FREE", re.I)
ITEM_LINK_RE = re.compile(r"/items/")
SHOP_CLASS_RE = re.compile(r"shop", re.I)
ORDER_DATE_RE = re.compile(r"注文日時\s*(\d{4})/(\d{1,2})/(\d{1,2})")
ORDER_DATE_FALLBACK_RE = re.compile(r"(\d{4})/(\d{1,2})/(\d{1,2})")
ORDER_ID_RE = re.compile(r"^[0-9a-zA-Z_-]{1,80}$")

ORDERS_URL = "https://accounts.booth.pm/orders"

TIMEOUT = 30
MAX_ROWS = 20_000
MAX_ORDER_PAGES = 200
MAX_ORDER_DETAILS = 500
CONTAINER_WALK = 4
# A row container holds a handful of nodes. Anything larger is a list or page
# wrapper, and searching it would make parsing quadratic.
MAX_CONTAINER_CHILDREN = 64
MAX_CONTAINER_DESCENDANTS = 400

# Text that identifies a genuinely empty library, as opposed to a parse failure.
EMPTY_LIBRARY_MARKERS = (
    "まだ購入",
    "購入履歴がありません",
    "ライブラリに何もありません",
    "购买的商品がありません",
    "No orders",
)


def _looks_logged_out(url: str) -> bool:
    lowered = (url or "").lower()
    if "login" in lowered:
        return True
    try:
        host = urlsplit(lowered).hostname
    except ValueError:
        return False
    return host == "accounts.pixiv.net"


def fetch_library_html(
    cookies: list[dict[str, Any]] | None = None,
    cookie_path: str | Path | None = None,
    timeout: int = TIMEOUT,
) -> tuple[str, str]:
    """Fetch the purchase library page. Returns ``(html, final_url)``."""
    if cookies is None:
        cookies = load_cookies(cookie_path)
    log.info("library fetch cookies count=%d", len(cookies or []))
    response = net.request(LIBRARY_URL, cookies=cookies, timeout=timeout)
    final = str(response.url)
    if response.status_code in (401, 403) or _looks_logged_out(final):
        raise BoothAuthError("Failed to fetch purchases.")
    return response.text, final


def _text(el: Any) -> str:
    return el.get_text(" ", strip=True) if el is not None else ""


def _attr(el: Any, name: str) -> str:
    """Read a BeautifulSoup attribute as ``str``.

    ``bs4`` returns a list for multi-valued attributes (e.g. ``class``) and
    ``None`` when absent, so every read has to be coerced.
    """
    if el is None:
        return ""
    value = el.get(name)
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return " ".join(str(part) for part in cast("Iterable[Any]", value))
    return str(value)


def _row_container(anchor: Any, order_id: str) -> tuple[Any, list[Any]]:
    """Find a bounded subtree belonging to exactly this order, never a neighbour."""
    node = anchor.parent
    fallback = None
    for _ in range(CONTAINER_WALK):
        if node is None or not _is_row_sized(node):
            break
        links = node.find_all("a", href=True)
        orders = {m.group(1) for a in links if (m := ORDER_HREF_RE.search(_attr(a, "href")))}
        if orders != {order_id}:
            break
        fallback = node
        products = [a for a in links if ITEM_LINK_RE.search(_attr(a, "href"))]
        if products:
            return node, products
        node = node.parent
    return fallback, []


def _item_id_for(links: list[Any], order_id: str) -> str:
    """Use only a unique product link in the order's own bounded row."""
    if links:
        products: set[str] = set()
        for link in links:
            href = _attr(link, "href")
            host = (urlsplit(href).hostname or "").lower()
            scoped = PRODUCT_HREF_RE.search(href)
            if scoped and (host == "booth.pm" or host.endswith(".booth.pm")):
                products.add(scoped.group(1))
        if len(products) == 1:
            return products.pop()
    log.warning(
        "order %s: no product link, using provisional ID order_%s; possible layout change",
        order_id,
        order_id,
    )
    return f"order_{order_id}"


def _is_row_sized(node: Any) -> bool:
    """True when ``node`` is small enough to be a single row rather than the page.

    The metadata walk climbs towards the root looking for the shop name, image
    and price. Without this guard it reaches ``<body>`` on a long library and
    runs a CSS selector over the whole document *once per row* -- 2.9 million
    selector matches for a 2000-item library, which took ~98 seconds. The
    descendant count is taken with ``islice`` so the check itself stays O(cap).
    """
    if len(node.contents) > MAX_CONTAINER_CHILDREN:
        return False
    descendants = cast("Iterable[Any]", node.descendants)
    for seen, _entry in enumerate(islice(descendants, MAX_CONTAINER_DESCENDANTS + 1), start=1):
        if seen > MAX_CONTAINER_DESCENDANTS:
            return False
    return True


def _row_metadata(container: Any) -> tuple[str, str, str]:
    """Best-effort shop / thumbnail / price for one row."""
    if container is None:
        return "", "", ""
    shop = _text(container.find(class_=SHOP_CLASS_RE))
    img = container.find("img")
    thumb = _attr(img, "data-src") or _attr(img, "data-original") or _attr(img, "src")
    if thumb:
        thumb = urljoin(LIBRARY_URL, thumb)
    match = PRICE_RE.search(container.get_text(" ", strip=True))
    price = match.group(0) if match else ""
    return shop, thumb, price


def _library_product_id(href: str) -> str:
    parts = urlsplit(urljoin("https://booth.pm", href))
    host = (parts.hostname or "").lower()
    match = re.fullmatch(r"/(?:[a-z]{2}/)?items/(\d+)/?", parts.path)
    return match.group(1) if match and (host == "booth.pm" or host.endswith(".booth.pm")) else ""


def library_card(thumbnail: Any) -> tuple[Any, str]:
    """Find one current library card without crossing into another product."""
    node, card, item_id = thumbnail.parent, None, ""
    for _ in range(CONTAINER_WALK):
        if node is None or not _is_row_sized(node):
            break
        if len(node.select("img.l-library-item-thumbnail")) != 1:
            break
        ids = {_library_product_id(_attr(a, "href")) for a in node.select("a[href]")}
        if node.name == "a":
            ids.add(_library_product_id(_attr(node, "href")))
        ids.discard("")
        if len(ids) != 1:
            break
        card, item_id = node, next(iter(ids))
        node = node.parent
    if card is None:
        raise BoothLayoutChangedError("Product card has no product ID.")
    return card, item_id


def _parse_current_library(thumbnails: list[Any], base_url: str) -> list[dict[str, Any]]:
    source, _ = urldefrag(base_url)
    parts = urlsplit(source)
    if parts.scheme != "https" or parts.hostname != "accounts.booth.pm" or parts.path != "/library":
        raise BoothLayoutChangedError("Unexpected library source URL.")
    rows: list[dict[str, Any]] = []
    for thumbnail in thumbnails:
        if len(rows) >= MAX_ROWS:
            raise BoothLimitExceededError(f"Purchase count exceeds {MAX_ROWS}.")
        card, item_id = library_card(thumbnail)
        anchors = card.select("a[href]")
        title = next(
            (
                _text(a)
                for a in anchors
                if _library_product_id(_attr(a, "href")) == item_id and _text(a)
            ),
            "",
        )
        if not title:
            raise BoothLayoutChangedError("Product card has no title.")
        shop = ""
        for anchor in anchors:
            shop_url = urlsplit(urljoin(source, _attr(anchor, "href")))
            if (shop_url.hostname or "").endswith(".booth.pm") and shop_url.path in ("", "/"):
                shop = _text(anchor)
                break
        image = (
            _attr(thumbnail, "data-src")
            or _attr(thumbnail, "data-original")
            or _attr(thumbnail, "src")
        )
        date_node = card.find("time")
        rows.append(
            {
                "item_id": item_id,
                "order_id": f"item_{item_id}",
                "title": title,
                # Resolve downloads from the purchased card, never its public product page.
                "url": f"{source}#item-{item_id}",
                "shop": shop,
                "thumbnail": urljoin(source, image) if image else "",
                "category": "",
                "published_at": "",
                "purchase_date": _attr(date_node, "datetime") or _text(date_node),
                "price": "",
            }
        )
    return rows


def parse_library_html(html: str, base_url: str = LIBRARY_URL) -> list[dict[str, Any]]:
    """Parse the BOOTH purchase library into rows.

    Raises :class:`BoothLayoutChangedError` when the page does not look like a
    library we can read, so a markup change is reported instead of guessed at.
    """
    return _parse_library_document(_library_document(html), html, base_url)


def _html_parser() -> Any:
    try:
        from bs4 import BeautifulSoup
    except ImportError as e:
        raise BoothPrerequisiteError(
            "beautifulsoup4 (HTML parser)",
            "Run `start.bat --repair` to restore bundled dependencies.",
        ) from e
    return BeautifulSoup


def _library_document(html: str) -> Any:
    parser = _html_parser()
    if not html or not html.strip():
        raise BoothLayoutChangedError("Empty purchases HTML.")

    return parser(html, "html.parser")


def _parse_library_document(soup: Any, html: str, base_url: str) -> list[dict[str, Any]]:
    thumbnails = soup.select("img.l-library-item-thumbnail")
    if thumbnails:
        current_rows = _parse_current_library(thumbnails, base_url)
        log.info("parsed current library rows=%d", len(current_rows))
        return current_rows

    # Age-gate and other interstitial pages are surfaced, never treated as data.
    page_text = soup.get_text(" ", strip=True)
    if "年齢確認" in page_text and len(page_text) < 2000 and not soup.select('a[href*="/orders/"]'):
        raise BoothLayoutChangedError("Possible age verification page. Check in the browser.")
    if "ギフト" in page_text:
        log.warning("gifts may be included as normal rows")

    anchors = soup.select('a[href*="/orders/"]')
    if not anchors:
        if "booth" not in html.lower() and "pixiv" not in html.lower():
            raise BoothLayoutChangedError("Purchase markers missing; possible HTML layout change.")
        if any(marker in page_text for marker in EMPTY_LIBRARY_MARKERS):
            log.info("library empty")
            return []
        raise BoothLayoutChangedError(f"No product cards or order links (html={len(html)} bytes).")

    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for anchor in anchors:
        href = _attr(anchor, "href")
        if not href:
            continue
        order_match = ORDER_HREF_RE.search(href)
        if not order_match:
            continue
        order_id = order_match.group(1)
        if order_id in seen:
            continue
        seen.add(order_id)
        if len(rows) >= MAX_ROWS:
            raise BoothLimitExceededError(f"Purchase count exceeds {MAX_ROWS}. Database unchanged.")

        title = _text(anchor) or _attr(anchor, "title")
        container, product_links = _row_container(anchor, order_id)
        shop, thumb, price = _row_metadata(container)
        item_id = _item_id_for(product_links, order_id)
        date_node = container.find("time") if container is not None else None
        purchase_date = _attr(date_node, "datetime") or _text(date_node)

        rows.append(
            {
                "item_id": item_id,
                "order_id": order_id,
                "title": title or item_id,
                "url": urljoin("https://accounts.booth.pm", href),
                "shop": shop,
                "thumbnail": thumb,
                "category": "",
                "published_at": "",
                "purchase_date": purchase_date,
                "price": price,
            }
        )

    if not rows:
        raise BoothLayoutChangedError("Could not parse valid orders from order links.")
    log.info("parsed library rows=%d", len(rows))
    return rows


def fetch_order_ids(
    cookies: list[dict[str, Any]] | None = None, timeout: int = TIMEOUT
) -> list[str]:
    """Return all order IDs from the BOOTH purchase history.

    The library page no longer carries order dates, but the order history does.
    Only the IDs are read here; each detail page is fetched lazily and cached in
    the local ``orders`` tables.
    """
    if cookies is None:
        cookies = load_cookies()
    ids: list[str] = []
    seen_ids: set[str] = set()
    visited: set[str] = set()
    url = ORDERS_URL
    for _ in range(MAX_ORDER_PAGES):
        if url in visited:
            raise BoothLayoutChangedError("Cyclic order pagination link.")
        visited.add(url)
        response = net.request(url, cookies=cookies, timeout=timeout)
        final = str(response.url)
        if _looks_logged_out(final):
            raise BoothAuthError("Failed to fetch purchase history.")
        soup = _library_document(response.text)
        for anchor in soup.select('a[href*="/orders/"]'):
            match = ORDER_HREF_RE.search(_attr(anchor, "href"))
            if match and match.group(1) not in seen_ids:
                seen_ids.add(match.group(1))
                ids.append(match.group(1))
        if len(ids) > MAX_ROWS:
            raise BoothLimitExceededError(f"Order count exceeds {MAX_ROWS}.")
        next_link = soup.select_one('a[rel~="next"]')
        if next_link is None:
            return ids
        next_url = urljoin(final, _attr(next_link, "href"))
        parts = urlsplit(next_url)
        if (
            parts.scheme != "https"
            or parts.hostname != "accounts.booth.pm"
            or parts.path.rstrip("/") != "/orders"
        ):
            raise BoothLayoutChangedError("Invalid order pagination link.")
        url = next_url
    raise BoothLimitExceededError(f"Order pages exceed {MAX_ORDER_PAGES}.")


def parse_order_page(html: str, order_id: str = "") -> tuple[str, list[str]]:
    """Return ``(purchase_date, item_ids)`` from one order detail page."""
    soup = _library_document(html)
    text = soup.get_text(" ", strip=True)
    match = ORDER_DATE_RE.search(text) or ORDER_DATE_FALLBACK_RE.search(text)
    if match is None:
        raise BoothLayoutChangedError(f"Order date missing (order={order_id or '?'}).")
    try:
        purchased_at = date(
            int(match.group(1)), int(match.group(2)), int(match.group(3))
        ).isoformat()
    except ValueError as e:
        raise BoothLayoutChangedError(f"Invalid order date (order={order_id or '?'}).") from e

    containers = soup.select(".l-order-detail-by-shop") or [soup]
    item_ids: list[str] = []
    seen: set[str] = set()
    for container in containers:
        for anchor in container.select('a[href*="/items/"]'):
            href = _attr(anchor, "href")
            host = (urlsplit(href).hostname or "").lower()
            scoped = PRODUCT_HREF_RE.search(href)
            if scoped and (host == "booth.pm" or host.endswith(".booth.pm")):
                item_id = scoped.group(1)
                if item_id not in seen:
                    seen.add(item_id)
                    item_ids.append(item_id)
    if not item_ids:
        raise BoothLayoutChangedError(f"Order items missing (order={order_id or '?'}).")
    return purchased_at, item_ids


def fetch_order_detail(
    order_id: str,
    cookies: list[dict[str, Any]] | None = None,
    timeout: int = TIMEOUT,
) -> tuple[str, list[str]]:
    """Fetch one order detail page and return its date and product IDs."""
    value = (order_id or "").strip()
    if not ORDER_ID_RE.fullmatch(value):
        raise ValueError("Invalid order ID")
    if cookies is None:
        cookies = load_cookies()
    response = net.request(f"{ORDERS_URL}/{value}", cookies=cookies, timeout=timeout)
    final = str(response.url)
    if _looks_logged_out(final):
        raise BoothAuthError("Session expired while reading purchase history.")
    return parse_order_page(response.text, value)


def enrich_purchase_dates(
    conn: sqlite3.Connection,
    cookies: list[dict[str, Any]] | None = None,
    timeout: int = TIMEOUT,
) -> dict[str, int]:
    """Backfill ``purchases.purchase_date`` from the order history.

    Order dates are only available on the order history pages. Each detail page
    is cached in ``orders``/``order_items`` so later syncs only fetch new orders.
    """
    if cookies is None:
        cookies = load_cookies()
    order_ids = fetch_order_ids(cookies, timeout=timeout)
    known = {str(row[0]) for row in conn.execute("SELECT order_id FROM orders")}
    pending = [order_id for order_id in order_ids if order_id not in known]
    stats = {
        "orders": len(order_ids),
        "fetched": 0,
        "updated": 0,
        "cached": len(order_ids) - len(pending),
    }

    for order_id in pending[:MAX_ORDER_DETAILS]:
        try:
            purchased_at, item_ids = fetch_order_detail(order_id, cookies, timeout=timeout)
            with conn:
                conn.execute(
                    """INSERT INTO orders(order_id,purchased_at) VALUES(?,?)
                       ON CONFLICT(order_id) DO UPDATE SET purchased_at=excluded.purchased_at""",
                    (order_id, purchased_at),
                )
                conn.execute("DELETE FROM order_items WHERE order_id=?", (order_id,))
                conn.executemany(
                    "INSERT INTO order_items(order_id,item_id) VALUES(?,?)",
                    [(order_id, item_id) for item_id in item_ids],
                )
        except BoothAuthError:
            raise
        except (BoothLayoutChangedError, BoothNetworkError) as e:
            log.warning("order %s skipped: %s", order_id, type(e).__name__)
            continue
        except sqlite3.Error as e:
            log.warning("order %s cache write failed: %s", order_id, type(e).__name__)
            continue
        stats["fetched"] += 1

    cursor = conn.execute(
        """UPDATE purchases
           SET purchase_date=COALESCE((
               SELECT MAX(o.purchased_at)
               FROM order_items oi JOIN orders o ON o.order_id=oi.order_id
               WHERE oi.item_id=purchases.item_id AND o.purchased_at<>''
           ), purchase_date)
           WHERE purchase_date=''"""
    )
    conn.commit()
    stats["updated"] = max(cursor.rowcount, 0)
    log.info(
        "purchase dates orders=%d fetched=%d updated=%d cached=%d",
        stats["orders"],
        stats["fetched"],
        stats["updated"],
        stats["cached"],
    )
    return stats


def upsert_purchases(conn: sqlite3.Connection, rows: list[dict[str, Any]]) -> int:
    """Insert or refresh items and purchases in one transaction.

    Returning 0 rows is not an error; the caller reports the count.
    """
    if not rows:
        return 0
    n = 0
    try:
        for library_order, row in enumerate(rows):
            conn.execute(
                """INSERT INTO items(item_id,title,url,shop,thumbnail,category,published_at,source)
                   VALUES(?,?,?,?,?,?,?,'purchase')
                   ON CONFLICT(item_id) DO UPDATE SET
                     title=excluded.title, url=excluded.url, shop=excluded.shop,
                     thumbnail=excluded.thumbnail, category=excluded.category,
                     published_at=excluded.published_at, source='purchase'""",
                (
                    str(row.get("item_id", "")),
                    str(row.get("title", "")),
                    str(row.get("url", "")),
                    str(row.get("shop", "")),
                    str(row.get("thumbnail", "")),
                    str(row.get("category", "")),
                    str(row.get("published_at", "")),
                ),
            )
            conn.execute(
                """INSERT INTO purchases(item_id,purchase_date,price,library_order) VALUES(?,?,?,?)
                   ON CONFLICT(item_id) DO UPDATE SET
                      purchase_date=CASE WHEN excluded.purchase_date<>'' THEN excluded.purchase_date
                                         ELSE purchases.purchase_date END,
                      price=CASE WHEN excluded.price<>'' THEN excluded.price ELSE purchases.price END,
                      library_order=excluded.library_order""",
                (
                    str(row.get("item_id", "")),
                    str(row.get("purchase_date", "")),
                    str(row.get("price", "")),
                    library_order,
                ),
            )
            n += 1
        conn.commit()
    except Exception as e:
        conn.rollback()
        raise BoothNetworkError(f"Failed to save purchases ({type(e).__name__})") from e
    return n


def list_purchases(conn: sqlite3.Connection, limit: int | None = None) -> list[dict[str, Any]]:
    query = """SELECT i.item_id,i.title,i.url,i.shop,i.thumbnail,i.category,i.published_at,
                      p.purchase_date,p.price,p.library_order,i.created_at,i.source
               FROM items i LEFT JOIN purchases p ON p.item_id=i.item_id
               ORDER BY p.purchase_date DESC,
                        p.library_order ASC, i.item_id ASC"""
    if limit is not None and int(limit) > 0:
        capped = max(1, min(int(limit), MAX_ROWS))
        return [dict(r) for r in conn.execute(query + " LIMIT ?", (capped,)).fetchall()]
    return [dict(r) for r in conn.execute(query + " LIMIT ?", (MAX_ROWS,)).fetchall()]


CSV_FIELDS = ("item_id", "title", "url", "shop", "purchase_date", "price", "thumbnail")


def _csv_cell(value: Any) -> str:
    text = str(value) if value is not None else ""
    # CSV quoting does not stop Excel from executing a seller-provided formula.
    return (
        "'" + text if text.lstrip(" ").startswith(("=", "+", "-", "@", "\t", "\r", "\n")) else text
    )


def export_csv(rows: list[dict[str, Any]], path: str | Path) -> Path:
    """Write rows to CSV atomically, with a BOM so Excel reads UTF-8 correctly."""
    target = Path(path)
    tmp = None
    try:
        if target.parent and str(target.parent) not in ("", "."):
            target.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=".br-csv-", suffix=".tmp", dir=target.parent)
        tmp = Path(temporary)
        with os.fdopen(fd, "w", newline="", encoding="utf-8-sig") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(CSV_FIELDS), extrasaction="ignore")
            writer.writeheader()
            writer.writerows(
                {key: _csv_cell(row.get(key, "")) for key in CSV_FIELDS} for row in rows or []
            )
            handle.flush()
            os.fsync(handle.fileno())
        # os.replace is the atomic rename on both Windows and POSIX and, unlike
        # Path.replace, cannot be shadowed by a subclass; tmp and target are on
        # the same volume by construction.
        for attempt in range(3):
            try:
                os.replace(tmp, target)  # noqa: PTH105
                break
            except PermissionError:
                # Windows can briefly deny replacement while another writer
                # publishes. Persistent locks still fail with the original intact.
                if os.name != "nt" or attempt == 2:
                    raise
                time.sleep(0.01 * (attempt + 1))
    except OSError as e:
        raise BoothNetworkError(f"CSV export failed ({target}: {type(e).__name__})") from e
    finally:
        if tmp is not None:
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)
    return target


def update_from_network(db_path: str | Path, cookie_path: str | Path | None = None) -> int:
    """Fetch, parse and store the purchase list. Returns the number of rows."""
    from .db import get_connection

    _html_parser()
    cookies = load_cookies(cookie_path)
    html, final = fetch_library_html(cookies=cookies)
    rows_by_order: dict[str, dict[str, Any]] = {}
    visited = {final}
    for _ in range(200):
        soup = _library_document(html)
        for row in _parse_library_document(soup, html, final):
            rows_by_order.setdefault(row["order_id"], row)
        if len(rows_by_order) > MAX_ROWS:
            raise BoothLimitExceededError(f"Purchase count exceeds {MAX_ROWS}. Database unchanged.")
        next_link = soup.select_one('a[rel~="next"]')
        if next_link is None:
            break
        next_url = urljoin(final, _attr(next_link, "href"))
        parts = urlsplit(next_url)
        if (
            parts.scheme != "https"
            or parts.hostname != "accounts.booth.pm"
            or parts.path.rstrip("/") != "/library"
            or next_url in visited
        ):
            raise BoothLayoutChangedError("Invalid or cyclic purchase pagination link.")
        visited.add(next_url)
        response = net.request(next_url, cookies=cookies)
        final = str(response.url)
        if _looks_logged_out(final):
            raise BoothAuthError("Session expired during purchase pagination.")
        html = response.text
    else:
        raise BoothLimitExceededError("Purchase pages exceed 200. Database unchanged.")
    rows = list(rows_by_order.values())
    conn = get_connection(db_path)
    try:
        n = upsert_purchases(conn, rows)
        try:
            enrich_purchase_dates(conn, cookies)
        except BoothError as e:
            # Dates are supplemental: a purchase sync must still succeed when
            # the order history is temporarily unavailable.
            log.warning("purchase date enrichment skipped: %s", type(e).__name__)
        return n
    finally:
        conn.close()
