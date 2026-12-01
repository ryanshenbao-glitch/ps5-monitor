#!/usr/bin/env python3
"""Read PChome's public purchase status and email on newly eligible stock."""

import argparse
import json
import os
import smtplib
import ssl
import sys
from email.message import EmailMessage
from pathlib import Path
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
STATES = {"available", "sold_out", "over_budget"}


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
        if button in ("OrderRefill", "SoldOut") or (button == "ForSale" and count == 0):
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


def new_stock(previous, current):
    return [
        (sku, price) for sku, (state, price) in current.items()
        if state == "available" and previous.get(sku) in ("sold_out", "over_budget")
    ]


def mail_settings():
    address = os.getenv("GMAIL_ADDRESS", "").strip()
    password = "".join(os.getenv("GMAIL_APP_PASSWORD", "").split())
    return address, password


def use_smtp(address, password, message=None):
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=15, context=ssl.create_default_context()) as server:
        server.login(address, password)
        if message is not None:
            server.send_message(message)


def notify(items, address, password):
    lines = [f"PChome｜{PRODUCTS[sku][0]} NT${price:,}\n{PRODUCT_URL}{sku}" for sku, price in items]
    mail = EmailMessage()
    mail["Subject"] = f"【PS5 補貨】PChome 有 {len(items)} 項可購買"
    mail["From"] = mail["To"] = address
    mail.set_content("\n\n".join(lines))
    use_smtp(address, password, mail)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, default=Path(".ps5-stock-state.json"))
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--dry-run", action="store_true")
    modes.add_argument("--check-mail", action="store_true")
    args = parser.parse_args()
    address, password = mail_settings()
    configured = bool(address and password)
    print("Gmail secrets:", "configured" if configured else "missing")
    if args.check_mail:
        if not configured:
            raise SystemExit("Set GMAIL_ADDRESS and GMAIL_APP_PASSWORD in GitHub Actions secrets")
        use_smtp(address, password)
        print("Gmail SMTP authentication succeeded")
        return

    current = fetch_stock()
    for sku in PRODUCTS:
        state, price = current.get(sku, ("unknown", None))
        print(f"{sku} {state}" + (f" NT${price:,}" if price is not None else ""))
    if not current:
        raise SystemExit("No verified PChome stock statuses")
    if args.dry_run:
        return

    previous = json.loads(args.state.read_text()) if args.state.exists() else {}
    if not isinstance(previous, dict) or any(state not in STATES for state in previous.values()):
        raise ValueError("Invalid saved stock state")

    alerts = new_stock(previous, current)
    if alerts and configured:
        notify(alerts, address, password)
        print(f"Email accepted by Gmail for {len(alerts)} product(s)")
    elif alerts:
        print("Pending restock notification: Gmail secrets are missing")

    pending = {sku for sku, _ in alerts} if not configured else set()
    updated = {**previous, **{sku: state for sku, (state, _) in current.items() if sku not in pending}}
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
