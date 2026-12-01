#!/usr/bin/env python3
"""
PS5 台灣電商補貨監控（只用 Python 內建套件，不需安裝任何東西）

運作方式：
  每隔 INTERVAL 秒去各平台的商品頁 / API 看一次庫存，
  和上一次的狀態比對，只要某商品從「沒貨」變成「有貨」，就寄 email（可選 Discord）通知。

使用方式：
  1. 填好下方 EMAIL 設定（Gmail 需用「應用程式密碼」，不是登入密碼）
  2. 執行：python3 ps5_monitor.py
  3. 第一次會印出每個商品目前狀態，確認判斷正確後放著跑即可（電腦不能睡眠）
  只想測一次：python3 ps5_monitor.py --once
"""

import json
import os
import random
import re
import smtplib
import sys
import time
import urllib.request
from datetime import datetime
from email.mime.text import MIMEText

# ======================= 設定 =======================
INTERVAL = int(os.environ.get("INTERVAL", 180))   # 每幾秒檢查一次（建議 60~300，太頻繁可能被平台擋 IP）
NIGHT_HOURS = range(0, 3)   # momo 官方館原價主機多在 00:00~03:00 分批補貨
NIGHT_INTERVAL = 60         # 這段時間改成每 60 秒檢查

EMAIL_ENABLED = True
SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 465
SMTP_USER = os.environ.get("GMAIL_ADDRESS", "你的gmail@gmail.com")
# Google 帳戶 > 安全性 > 應用程式密碼。可直接填在這裡，或設環境變數 GMAIL_APP_PASSWORD（GitHub Actions 用）
SMTP_APP_PASSWORD = os.environ.get("GMAIL_APP_PASSWORD", "xxxx xxxx xxxx xxxx")
EMAIL_TO = [SMTP_USER]

DISCORD_WEBHOOK = os.environ.get("DISCORD_WEBHOOK", "")    # 選填：貼上 Discord 頻道 webhook 網址，就會像截圖那樣推播

# ---- 要監控的商品（可自行增減）----
# PChome：商品 ID（網址 24h.pchome.com.tw/prod/ 後面那串）
PCHOME_IDS = {
    "DGBJG9-A900JDN77": "PS5 Slim 數位版 CFI-2118B01 $18,180",
    "DGBJG9-A900JDN7K": "PS5 Slim 光碟版 CFI-2118A01 $20,180",
    "DGBJG9-1900K6UXK": "PS5 遊戲主機（數位版）$18,180",
    "DGBJG9-1900K6UX3": "PS5 遊戲主機（數位版）$18,180 (2)",
    "DGBJG9-1900KFREG": "PS5 Slim 光碟版 $20,180",
    "DGBJG9-1900KBPTW": "PS5 Slim 光碟版 $20,180 (2)",
    "DGBJQS-1900I1ETI": "PS5 Pro $27,680",
    "DGBJG9-1900K3EAS": "PS5 數位版 + PlayStation Portal $24,469",
}

# momo：i_code（官方旗艦館自營商品）
MOMO_CODES = {
    "14882040": "PS5 Slim 數位版 CFI-2118B01 $18,180",
    "14881502": "PS5 Slim 光碟版 CFI-2118A01 $20,180",
    "15597095": "PS5 數位版《漫威金鋼狼》限量版 $19,989",
}

# 其他平台：直接給商品頁網址，用頁面文字判斷（較粗略，第一次執行請核對）
GENERIC_PAGES = {
    "全國電子｜PS5 光碟版 CFI-2118A01 $20,180": "https://www.elifemall.com.tw/product/2159509",
    "全國電子｜PS5 NBA 2K26 同捆 $17,580": "https://www.elifemall.com.tw/product/2157676",
    "全國電子｜PS5 Slim 數位版 CFI-2018B01 $14,580": "https://www.elifemall.com.tw/product/2144333",
    "燦坤｜PS5 數位版加購組合 $24,117": "https://www.tk3c.com/product/270273-261127",
    "Yahoo｜PS5 Slim 光碟版 CFI-2118A01": "https://tw.buy.yahoo.com/gdsale/gdsale.asp?gdid=11829896",
    "Yahoo｜PS5 Slim 數位版 CFI-2118B01": "https://tw.buy.yahoo.com/gdsale/gdsale.asp?gdid=11829912",
}
SOLD_OUT_WORDS = ["售完", "已售完", "補貨中", "缺貨", "貨源不足", "已完售", "sold out", "out of stock"]
BUY_WORDS = ["加入購物車", "立即購買", "直接購買", "放入購物車"]
# ====================================================

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")


def fetch(url, timeout=20, headers=None):
    h = {"User-Agent": UA, "Accept-Language": "zh-TW"}
    h.update(headers or {})
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", errors="ignore")


def check_pchome():
    """PChome 有公開的按鈕 API：ButtonType = ForSale(可買) / OrderRefill(補貨中) / SoldOut"""
    out = {}
    ids = ",".join(PCHOME_IDS)
    url = (f"https://ecapi-cdn.pchome.com.tw/ecshop/prodapi/v2/prod/button&id={ids}"
           f"&fields=Id,Price,Qty,ButtonType&_={int(time.time())}")
    for item in json.loads(fetch(url)):
        pid = item["Id"].rsplit("-", 1)[0]
        in_stock = item.get("ButtonType") == "ForSale"
        out[f"PChome｜{PCHOME_IDS.get(pid, pid)}"] = (
            in_stock, f"https://24h.pchome.com.tw/prod/{pid}")
    return out


def check_momo():
    """momo 商品頁 <meta property="product:availability" content="in stock / out of stock">"""
    out = {}
    headers = {
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
        "Referer": "https://www.momoshop.com.tw/",
        "Cache-Control": "no-cache",
    }
    for code, name in MOMO_CODES.items():
        buy_url = f"https://www.momoshop.com.tw/goods/GoodsDetail.jsp?i_code={code}"
        candidates = [
            f"https://www.momoshop.com.tw/product/{code}",
            buy_url,
            f"https://m.momoshop.com.tw/goods.momo?i_code={code}",
        ]
        for url in candidates:
            try:
                html = fetch(url, headers=headers)
            except Exception as e:
                print(f"  ⚠️  momo {code} {url.split('/')[2]} 失敗：{e}")
                continue
            m = re.search(r'product:availability"\s+content="([^"]+)"', html) or \
                re.search(r'content="([^"]+)"\s+property="product:availability"', html)
            if m:
                out[f"momo｜{name}"] = (m.group(1).strip().lower() == "in stock", buy_url)
                break
            if "售完補貨中" in html:
                out[f"momo｜{name}"] = (False, buy_url)
                break
            # 讀到了但看不出狀態：換下一個網址
        time.sleep(random.uniform(1, 3))
    return out


def check_generic():
    out = {}
    for name, url in GENERIC_PAGES.items():
        html = fetch(url)
        text = re.sub(r"<script.*?</script>|<style.*?</style>", "", html, flags=re.S)
        sold = any(w in text for w in SOLD_OUT_WORDS)
        buy = any(w in text for w in BUY_WORDS)
        out[name] = (buy and not sold, url)
        time.sleep(random.uniform(1, 3))
    return out


def notify(items):
    now = datetime.now().strftime("%Y/%m/%d %H:%M:%S")
    lines = [f"🟢 {name}\n{url}" for name, url in items]
    body = f"PS5 補貨通知（{now}）\n\n" + "\n\n".join(lines) + "\n\n手刀下單，通常幾分鐘內就會賣完！"
    subject = f"【PS5 補貨】{items[0][0]}" + (f" 等 {len(items)} 項" if len(items) > 1 else "")

    if EMAIL_ENABLED:
        try:
            msg = MIMEText(body, "plain", "utf-8")
            msg["Subject"], msg["From"], msg["To"] = subject, SMTP_USER, ", ".join(EMAIL_TO)
            with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=30) as s:
                s.login(SMTP_USER, SMTP_APP_PASSWORD)
                s.sendmail(SMTP_USER, EMAIL_TO, msg.as_string())
            print("  ✉️  email 已寄出")
        except Exception as e:
            print(f"  ⚠️  email 寄送失敗：{e}")

    if DISCORD_WEBHOOK:
        try:
            data = json.dumps({"content": body[:1900]}).encode()
            req = urllib.request.Request(DISCORD_WEBHOOK, data=data,
                                         headers={"Content-Type": "application/json", "User-Agent": UA})
            urllib.request.urlopen(req, timeout=15)
        except Exception as e:
            print(f"  ⚠️  Discord 推播失敗：{e}")


def run_once(prev):
    status = {}
    for checker in (check_pchome, check_momo, check_generic):
        try:
            status.update(checker())
        except Exception as e:
            print(f"  ⚠️  {checker.__name__} 失敗：{e}")
    restocked = [(n, u) for n, (ok, u) in status.items() if ok and not prev.get(n, False)]
    return status, restocked


def main():
    once = "--once" in sys.argv
    prev = {}
    first = True
    while True:
        ts = datetime.now().strftime("%H:%M:%S")
        status, restocked = run_once(prev)
        if first:
            print(f"[{ts}] 初始狀態：")
            for n, (ok, u) in status.items():
                print(f"  {'🟢 有貨' if ok else '🔴 無貨'}  {n}")
        else:
            n_in = sum(ok for ok, _ in status.values())
            print(f"[{ts}] 檢查 {len(status)} 項，有貨 {n_in} 項，新補貨 {len(restocked)} 項")
        if restocked:
            for n, _ in restocked:
                print(f"  🚨 補貨：{n}")
            notify(restocked)
        # 抓取失敗的商品沿用上次狀態，避免誤報
        prev = {**prev, **{n: ok for n, (ok, _) in status.items()}}
        first = False
        if once:
            break
        tw_hour = (time.gmtime().tm_hour + 8) % 24   # 以台灣時間判斷半夜（雲端主機是 UTC）
        wait = min(NIGHT_INTERVAL, INTERVAL) if tw_hour in NIGHT_HOURS else INTERVAL
        time.sleep(max(30, wait + random.uniform(-15, 15)))


if __name__ == "__main__":
    main()
