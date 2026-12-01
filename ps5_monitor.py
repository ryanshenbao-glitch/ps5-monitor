#!/usr/bin/env python3
"""Read public retailer purchase status and email on verified stock changes."""

import argparse
import json
import os
import smtplib
import ssl
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from email.message import EmailMessage
from html import escape
from html.parser import HTMLParser
from pathlib import Path
from zoneinfo import ZoneInfo
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen

# ID: (model, maximum live sale price in TWD)
PRODUCTS = {
    "DGBJG9-A900JDN77": ("PS5 Slim 數位版", 21000),
    "DGBJG9-A900JDN7K": ("PS5 Slim 光碟版", 21000),
    "DGBJG9-1900K6UXK": ("PS5 Slim 數位版", 21000),
    "DGBJG9-1900K6UX3": ("PS5 Slim 數位版", 21000),
    "DGBJG9-1900KFREG": ("PS5 Slim 光碟版", 21000),
    "DGBJG9-1900KBPTW": ("PS5 Slim 光碟版", 21000),
    "DGBJQS-1900I1ETI": ("PS5 Pro", 28000),
}
PRODUCT_URL = "https://24h.pchome.com.tw/prod/"
ENDPOINT = "https://ecapi-cdn.pchome.com.tw/ecshop/prodapi/v2/prod/button"
STATES = {"available", "sold_out", "notify_me", "over_budget"}
RETAILER_PAGES = {
    "momo:14882040": ("momo", "PS5 Slim 數位版", "https://www.momoshop.com.tw/product/14882040"),
    "momo:14881502": ("momo", "PS5 Slim 光碟版", "https://www.momoshop.com.tw/product/14881502"),
    "momo:13246501": ("momo", "PS5 Pro", "https://www.momoshop.com.tw/product/13246501"),
    "coupang:620855897669693": ("酷澎", "PS5 Slim 光碟版", "https://www.tw.coupang.com/products/PlayStation-PS5-Slim%E5%85%89%E7%A2%9F%E7%89%88-620855897669693?itemId=620855897735233"),
    "coupang:620459796070429": ("酷澎", "PS5 Slim 數位版", "https://www.tw.coupang.com/products/PlayStation-PS5-Slim-%E6%95%B8%E4%BD%8D%E7%89%88-620459796070429?itemId=620459796086814&vendorItemId=620459791876176"),
    "coupang:488508145713152": ("酷澎", "PS5 主機", "https://www.tw.coupang.com/products/488508145713152?itemId=488508145696768&vendorItemId=488508145762304"),
}


def integer(value):
    if type(value) is int:
        return value
    if isinstance(value, str) and value.isdecimal():
        return int(value)
    return None


def read_stock(rows):
    if not isinstance(rows, list):
        raise ValueError("Unexpected PChome response format")
    result = {}
    for item in rows:
        if not isinstance(item, dict):
            continue
        item_id = item.get("Id")
        if not isinstance(item_id, str):
            continue
        sku = item_id if item_id in PRODUCTS else item_id.rsplit("-", 1)[0]
        if sku not in PRODUCTS:
            continue
        button = item.get("ButtonType")
        count = integer(item.get("Qty"))
        price = item.get("Price")
        if isinstance(price, dict):
            price = price.get("P")
        price = integer(price)
        if button == "OrderRefill":
            result[sku] = ("notify_me", price)
        elif button == "SoldOut" or (button == "ForSale" and count == 0):
            result[sku] = ("sold_out", price)
        elif button == "ForSale" and count is not None and count > 0 and price and price > 0:
            result[sku] = ("available" if price <= PRODUCTS[sku][1] else "over_budget", price)
    return result


def fetch_stock():
    request = Request(
        ENDPOINT + "&id=" + ",".join(PRODUCTS) + "&fields=Id,Price,Qty,ButtonType",
        headers={"Accept": "application/json", "Cache-Control": "no-cache",
                 "User-Agent": "PS5-restock-monitor/1.0"},
    )
    with urlopen(request, timeout=12) as response:
        return read_stock(json.load(response))


def listing(sku):
    if sku in RETAILER_PAGES:
        return RETAILER_PAGES[sku]
    return "PChome", PRODUCTS[sku][0], PRODUCT_URL + sku


class ProductPage(HTMLParser):
    def __init__(self):
        super().__init__()
        self.meta = {}
        self.scripts = []
        self.buttons = []
        self.button = None
        self.json_data = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "button" and "hidden" not in attrs and attrs.get("aria-hidden") != "true":
            self.button = []
        if tag == "meta":
            key = attrs.get("property") or attrs.get("name")
            if key and attrs.get("content"):
                self.meta[key.lower()] = attrs["content"]
        if tag == "script" and attrs.get("type") == "application/ld+json":
            self.json_data = []

    def handle_endtag(self, tag):
        if tag == "button" and self.button is not None:
            self.buttons.append("".join("".join(self.button).split()))
            self.button = None
        if tag == "script" and self.json_data is not None:
            try:
                self.scripts.append(json.loads("".join(self.json_data)))
            except ValueError:
                pass
            self.json_data = None

    def handle_data(self, data):
        if self.button is not None:
            self.button.append(data)
        if self.json_data is not None:
            self.json_data.append(data)


def offer_state(value):
    value = str(value or "").rsplit("/", 1)[-1].lower().replace(" ", "").replace("_", "")
    return {"instock": "available", "outofstock": "sold_out", "soldout": "sold_out"}.get(value)


def same_listing(candidate, expected):
    if not isinstance(candidate, str):
        return False
    left, right = urlsplit(candidate), urlsplit(expected)
    if left.scheme != "https" or left.netloc != right.netloc or left.path.rstrip("/") != right.path.rstrip("/"):
        return False
    left_params, right_params = parse_qs(left.query), parse_qs(right.query)
    return all(left_params.get(key) == right_params[key] for key in ("itemId", "vendorItemId") if key in right_params)


def read_page(sku, html):
    shop, _, url = RETAILER_PAGES[sku]
    page = ProductPage()
    page.feed(html)
    title = page.meta.get("og:title", "").lower()
    if not any(token in title for token in ("ps5", "playstation 5", "playstation®5")):
        return None
    on_selected_listing = same_listing(page.meta.get("og:url"), url)
    actions = set(page.buttons)
    restock_buttons = {"到貨通知", "到貨通知我", "可訂購時通知我", "登記補貨通知", "售完補貨中", "補貨通知"}
    buy_buttons = {"加入購物車", "立即購買", "直接購買"}
    if on_selected_listing and actions & restock_buttons and not actions & buy_buttons:
        return "notify_me", None
    if shop == "momo" and on_selected_listing:
        state = offer_state(page.meta.get("product:availability"))
        price = integer(page.meta.get("product:price:amount"))
        if state == "sold_out" or (state == "available" and price and price > 0):
            return state, price
    offers = []
    for script in page.scripts:
        nodes = script if isinstance(script, list) else script.get("@graph", [script]) if isinstance(script, dict) else []
        for node in nodes:
            if not isinstance(node, dict) or node.get("@type") != "Product":
                continue
            data = node.get("offers")
            for offer in data if isinstance(data, list) else [data]:
                if not isinstance(offer, dict) or not (
                    same_listing(offer.get("url"), url) or same_listing(node.get("url"), url)
                ):
                    continue
                state = offer_state(offer.get("availability"))
                if state:
                    offers.append((state, integer(offer.get("price")) if offer.get("priceCurrency") == "TWD" else None))
    states = {state for state, _ in offers}
    if states == {"sold_out"}:
        return "sold_out", None
    if states == {"available"}:
        prices = [price for _, price in offers if price and price > 0]
        if prices:
            return "available", min(prices)
    return None


def fetch_listing(sku):
    _, _, url = RETAILER_PAGES[sku]
    request = Request(url, headers={"Accept": "text/html", "User-Agent": "PS5-restock-monitor/1.0"})
    try:
        with urlopen(request, timeout=8) as response:
            if not same_listing(response.geturl(), url):
                return sku, None, "unexpected_redirect"
            body = response.read(2_000_001)
            if len(body) > 2_000_000:
                return sku, None, "page_size"
            result = read_page(sku, body.decode("utf-8", errors="replace"))
            return sku, result, None if result else "no_verified_status"
    except HTTPError as error:
        return sku, None, f"http_{error.code}"
    except (OSError, ValueError) as error:
        return sku, None, type(error).__name__


def check_all():
    current = {}
    try:
        current.update(fetch_stock())
    except (OSError, ValueError) as error:
        print(f"PChome unavailable: {type(error).__name__}")
    with ThreadPoolExecutor(max_workers=6) as pool:
        for sku, result, reason in pool.map(fetch_listing, RETAILER_PAGES):
            if result:
                current[sku] = result
            else:
                print(f"{sku} unknown ({reason})")
    return current


OUT_OF_STOCK = {"sold_out", "notify_me"}
MIDNIGHT_REPORT_KEY = "_midnight_report_date"
TAIPEI = ZoneInfo("Asia/Taipei")


def stock_changes(previous, current):
    changes = []
    for sku, (state, price) in current.items():
        prior = previous.get(sku)
        if state == "available" and prior in OUT_OF_STOCK | {"over_budget"}:
            changes.append((sku, state, price))
        elif sku in PRODUCTS or sku.startswith("momo:"):
            if prior == "available" and state in OUT_OF_STOCK:
                changes.append((sku, state, price))
    return changes


def mail_settings():
    address = os.getenv("GMAIL_ADDRESS", "").strip()
    password = "".join(os.getenv("GMAIL_APP_PASSWORD", "").split())
    return address, password


def use_smtp(address, password, message=None):
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=15, context=ssl.create_default_context()) as server:
        server.login(address, password)
        if message is not None:
            server.send_message(message)


def notify(items, address, password, midnight_links=None, snapshot=None):
    lines = []
    restocked = 0
    for sku, state, price in items:
        shop, title, url = listing(sku)
        available = state == "available"
        restocked += available
        label = "補貨，可購買" if available else ("缺貨，頁面顯示到貨通知" if state == "notify_me" else "缺貨")
        price_text = f" NT${price:,}" if price is not None else ""
        lines.append(f"{shop}｜{title}｜{label}{price_text}\n{url}")
    mail = EmailMessage()
    sold_out = len(items) - restocked
    if midnight_links is not None:
        mail["Subject"] = "【PS5 午夜庫存】到貨通知清單"
        lines.insert(0, "查詢時間（台灣） " + datetime.now(TAIPEI).strftime("%Y/%m/%d %H:%M"))
        lines.append("PChome、momo 顯示缺貨或到貨通知的商品")
        lines.extend(
            f"{shop}｜{title}\n{url}" for shop, title, url in midnight_links
        )
        if not midnight_links:
            lines.append("本輪未確認到缺貨或到貨通知的商品。")
        lines.append("只列本輪確認的狀態。")
    elif restocked and sold_out:
        mail["Subject"] = f"【PS5 庫存變動】{restocked} 項補貨、{sold_out} 項缺貨"
    elif restocked:
        mail["Subject"] = f"【PS5 補貨】有 {restocked} 項可購買"
    else:
        mail["Subject"] = f"【PS5 缺貨】{sold_out} 項商品已售完"
    mail["From"] = mail["To"] = address
    status_names = {
        "available": "🟢 有貨，可購買",
        "sold_out": "🔴 缺貨",
        "notify_me": "🔴 缺貨，顯示到貨通知",
        "over_budget": "🟠 有貨但高於價格上限",
        "unknown": "⚪ 本輪未確認"
    }
    rows = []
    if snapshot is not None:
        lines.append("本輪全部追蹤商品狀態")
        lines.append("查詢時間（台灣） " + datetime.now(TAIPEI).strftime("%Y/%m/%d %H:%M"))
        for sku in (*PRODUCTS, *RETAILER_PAGES):
            shop, title, url = listing(sku)
            state, price = snapshot.get(sku, ("unknown", None))
            label = status_names[state]
            amount = f"NT${price:,}" if price is not None else "未確認"
            lines.append(f"{shop}｜{title}｜{label}｜{amount}\n{url}")
            rows.append(
                f'<tr><td>{escape(shop)}</td><td><a href="{escape(url, quote=True)}">{escape(title)}</a></td>'
                f'<td>{escape(amount)}</td><td>{escape(label)}</td></tr>'
            )
    mail.set_content("\n\n".join(lines))
    if rows:
        intro = escape("\n".join(lines[:1]))
        mail.add_alternative(
            f'<p>{intro}</p><p>查詢時間（台灣） {datetime.now(TAIPEI).strftime("%Y/%m/%d %H:%M")}</p>'
            '<table border="1" cellpadding="6" cellspacing="0"><tr><th>通路</th><th>商品連結</th>'
            '<th>本輪價格</th><th>庫存狀態</th></tr>' + "".join(rows) + "</table>",
            subtype="html"
        )
    use_smtp(address, password, mail)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, default=Path(".ps5-stock-state.json"))
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--dry-run", action="store_true")
    modes.add_argument("--check-mail", action="store_true")
    modes.add_argument("--midnight-report", action="store_true")
    args = parser.parse_args()
    address, password = mail_settings()
    configured = bool(address and password)
    if configured:
        print("Gmail secrets: configured")
    else:
        missing = []
        if not address:
            missing.append("GMAIL_ADDRESS")
        if not password:
            missing.append("GMAIL_APP_PASSWORD")
        print("Missing Gmail secrets: " + ", ".join(missing))
    if args.check_mail:
        if not configured:
            raise SystemExit("Set GMAIL_ADDRESS and GMAIL_APP_PASSWORD in GitHub Actions secrets")
        use_smtp(address, password)
        print("Gmail SMTP authentication succeeded")
        return

    if args.dry_run and configured:
        use_smtp(address, password)
        print("Gmail SMTP authentication succeeded")

    current = check_all()
    for sku in (*PRODUCTS, *RETAILER_PAGES):
        state, price = current.get(sku, ("unknown", None))
        print(f"{sku} {state}" + (f" NT${price:,}" if price is not None else ""))
    if not current:
        raise SystemExit("No verified retailer stock statuses")
    if args.dry_run:
        return

    previous = json.loads(args.state.read_text()) if args.state.exists() else {}
    if not isinstance(previous, dict) or any(
        state not in STATES for sku, state in previous.items() if sku != MIDNIGHT_REPORT_KEY
    ):
        raise ValueError("Invalid saved stock state")

    alerts = stock_changes(previous, current)
    report_date = datetime.now(TAIPEI).date().isoformat()
    midnight_links = None
    if args.midnight_report and previous.get(MIDNIGHT_REPORT_KEY) != report_date:
        midnight_links = [
            listing(sku) for sku, (state, _) in current.items()
            if state in OUT_OF_STOCK and (sku in PRODUCTS or sku.startswith("momo:"))
        ]
    should_send = bool(alerts) or midnight_links is not None
    if should_send and configured:
        notify(alerts, address, password, midnight_links, current)
        print(f"Email accepted by Gmail for {len(alerts)} stock change(s)")
        if midnight_links is not None:
            print(f"Midnight report sent with {len(midnight_links)} product link(s)")
    elif should_send:
        print("Pending stock notification: Gmail secrets are missing")

    pending = {sku for sku, _, _ in alerts} if not configured else set()
    updated = {**previous, **{sku: state for sku, (state, _) in current.items() if sku not in pending}}
    if midnight_links is not None and configured:
        updated[MIDNIGHT_REPORT_KEY] = report_date
    if updated != previous:
        temporary = args.state.with_suffix(".tmp")
        temporary.write_text(json.dumps(updated, sort_keys=True) + "\n")
        temporary.replace(args.state)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, smtplib.SMTPException) as error:
        # SMTP responses can contain private account information.
        print(f"Monitor failed: {type(error).__name__}", file=sys.stderr)
        sys.exit(1)
