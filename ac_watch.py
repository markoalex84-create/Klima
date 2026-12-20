#!/usr/bin/env python3
"""Klima-Wächter Peru: meldet per Push, sobald mobile Klimaanlagen wieder lieferbar sind.

Nur Python-Standardbibliothek, keine Installation nötig.

  python3 ac_watch.py --notify-test   # sendet eine Test-Push-Nachricht
  python3 ac_watch.py --test          # zeigt pro Shop, was gefunden wird (ohne Push)
  python3 ac_watch.py                 # ein Durchlauf (für cron)
  python3 ac_watch.py --loop          # läuft dauerhaft, Intervall aus config.json
"""
import argparse
import html as htmllib
import json
import os
import random
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFIG_FILE = HERE / "config.json"
STATE_FILE = HERE / "state.json"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")


def norm(text):
    """Kleinbuchstaben, ohne Akzente (portátil -> portatil)."""
    text = unicodedata.normalize("NFKD", text.lower())
    return "".join(c for c in text if not unicodedata.combining(c))


def log(msg):
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def http_get(url, timeout=25):
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept-Language": "es-PE,es;q=0.9",
        "Accept": "text/html,application/json;q=0.9,*/*;q=0.8",
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", errors="replace")


# ---------------------------------------------------------------- Filter

def parse_btu(name):
    m = re.search(r"(\d[\d.,]*)\s*(k)?\s*btu", norm(name))
    if not m:
        return None
    digits = re.sub(r"[.,]", "", m.group(1))
    if not digits:
        return None
    val = int(digits)
    if m.group(2) or val < 100:
        val *= 1000
    return val


def matches(name, price, cfg):
    n = norm(name)
    if cfg["include_words"] and not any(norm(w) in n for w in cfg["include_words"]):
        return False
    tokens = set(re.split(r"[^a-z0-9]+", n))
    if any(norm(w) in tokens for w in cfg["exclude_words"]):
        return False
    btu = parse_btu(name)
    if btu is not None and btu < cfg["min_btu"]:
        return False
    if cfg["max_price_pen"] and price and price > cfg["max_price_pen"]:
        return False
    return True


# ---------------------------------------------------------------- Quellen

def fetch_vtex(src, cfg):
    """VTEX-Shops (Promart, Oechsle, Plaza Vea): öffentliche JSON-Suche mit echtem Lagerbestand."""
    found = {}
    for q in cfg["queries"]:
        url = (f"{src['base']}/api/catalog_system/pub/products/search"
               f"?ft={urllib.parse.quote(q)}&_from=0&_to=49")
        data = json.loads(http_get(url))
        for p in data:
            best_price, available = None, False
            for item in p.get("items", []):
                for seller in item.get("sellers", []):
                    offer = seller.get("commertialOffer", {})
                    if offer.get("AvailableQuantity", 0) > 0:
                        available = True
                        price = offer.get("Price")
                        if price and (best_price is None or price < best_price):
                            best_price = price
            link = p.get("link") or f"{src['base']}/{p.get('linkText', '')}/p"
            found[link] = {"name": p.get("productName", "?"), "price": best_price,
                           "available": available, "url": link}
    return found


def fetch_html(src, cfg):
    """Shops ohne offene API: Produktlinks aus der Listing-Seite lesen.
    Hier ist nur 'neu gelistet' erkennbar, nicht der echte Lagerbestand."""
    page = http_get(src["url"])
    rx = re.compile(src["link_regex"])
    found = {}
    for m in re.finditer(r'href="([^"#]+)"', page):
        url = urllib.parse.urljoin(src["base"], htmllib.unescape(m.group(1)))
        if not rx.search(url):
            continue
        clean = url.split("?")[0].split("#")[0]
        segs = [s for s in urllib.parse.urlparse(clean).path.split("/") if s]
        slug = max(segs, key=lambda s: s.count("-")) if segs else clean
        slug = re.sub(r"_JM$", "", slug)
        name = slug.replace("-", " ").replace("_", " ")
        found[clean] = {"name": name, "price": None, "available": True, "url": clean}
    return found


FETCHERS = {"vtex": fetch_vtex, "html": fetch_html}


# ---------------------------------------------------------------- Benachrichtigung

def push(cfg, title, message, url=None, priority="high"):
    ok = False
    topic = cfg.get("ntfy_topic")
    if topic:
        headers = {"Title": title.encode("ascii", "ignore").decode(), "Priority": priority,
                   "Tags": "snowflake"}
        if url:
            headers["Click"] = url
        req = urllib.request.Request(f"https://ntfy.sh/{topic}", data=message.encode("utf-8"),
                                     headers=headers, method="POST")
        try:
            urllib.request.urlopen(req, timeout=20).read()
            ok = True
        except Exception as e:
            log(f"ntfy fehlgeschlagen: {e}")
    if cfg.get("telegram_bot_token") and cfg.get("telegram_chat_id"):
        text = f"{title}\n{message}" + (f"\n{url}" if url else "")
        api = f"https://api.telegram.org/bot{cfg['telegram_bot_token']}/sendMessage"
        body = urllib.parse.urlencode({"chat_id": cfg["telegram_chat_id"], "text": text}).encode()
        try:
            urllib.request.urlopen(urllib.request.Request(api, data=body), timeout=20).read()
            ok = True
        except Exception as e:
            log(f"Telegram fehlgeschlagen: {e}")
    return ok


# ---------------------------------------------------------------- Ablauf

def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {"items": {}, "fails": {}, "baselined": [], "last_heartbeat": 0}


def run_once(cfg, state, dry=False):
    ok_sources = 0
    for src in cfg["sources"]:
        name = src["name"]
        try:
            items = FETCHERS[src["type"]](src, cfg)
            state["fails"][name] = 0
            ok_sources += 1
        except Exception as e:
            state["fails"][name] = state["fails"].get(name, 0) + 1
            log(f"{name}: Fehler ({e}) [{state['fails'][name]}x in Folge]")
            if not dry and state["fails"][name] == cfg["fail_alert_after"]:
                push(cfg, f"Waechter: {name} nicht erreichbar",
                     f"{name} liefert seit {cfg['fail_alert_after']} Durchlaeufen Fehler: {e}",
                     priority="default")
            continue

        hits = {u: it for u, it in items.items() if matches(it["name"], it["price"], cfg)}
        in_stock = {u: it for u, it in hits.items() if it["available"]}
        log(f"{name}: {len(items)} Produkte, {len(hits)} passend, {len(in_stock)} lieferbar")

        if dry:
            for it in sorted(hits.values(), key=lambda i: not i["available"]):
                flag = "LIEFERBAR" if it["available"] else "ausverkauft"
                price = f"S/ {it['price']:.0f}" if it["price"] else "-"
                print(f"   {flag:12} {price:>9}  {it['name'][:70]}\n{'':25}{it['url']}")
            continue

        first_html_run = src["type"] == "html" and name not in state["baselined"]
        for url, it in in_stock.items():
            key = f"{name}|{url}"
            if state["items"].get(key):
                continue
            state["items"][key] = True
            if first_html_run:
                continue  # erster Lauf: nur merken, sonst Flut an Meldungen
            price = f" - S/ {it['price']:.0f}" if it["price"] else ""
            label = "Wieder lieferbar" if src["type"] == "vtex" else "Neu gelistet"
            push(cfg, f"Klima {label}: {name}", f"{it['name']}{price}", url)
            log(f"MELDUNG: {name}: {it['name']}")
        for key in [k for k in state["items"] if k.startswith(f"{name}|")]:
            if key.split("|", 1)[1] not in in_stock:
                state["items"].pop(key)  # weg/ausverkauft -> bei Rueckkehr erneut melden
        if first_html_run:
            state["baselined"].append(name)

    hb = cfg["heartbeat_hours"]
    if not dry and hb and time.time() - state["last_heartbeat"] > hb * 3600:
        if state["last_heartbeat"]:  # beim allerersten Lauf keine Meldung
            push(cfg, "Klima-Waechter laeuft",
                 f"{ok_sources}/{len(cfg['sources'])} Shops erreichbar, noch nichts lieferbar.",
                 priority="min")
        state["last_heartbeat"] = time.time()
    return state


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--loop", action="store_true")
    ap.add_argument("--test", action="store_true", help="Treffer anzeigen, nichts melden")
    ap.add_argument("--notify-test", action="store_true")
    args = ap.parse_args()
    cfg = json.loads(CONFIG_FILE.read_text())
    cfg["ntfy_topic"] = os.environ.get("NTFY_TOPIC") or cfg.get("ntfy_topic", "")

    if args.notify_test:
        ok = push(cfg, "Klima-Waechter Test", "Wenn du das liest, funktionieren die Meldungen.")
        sys.exit(0 if ok else 1)
    if args.test:
        run_once(cfg, load_state(), dry=True)
        return

    while True:
        state = load_state()
        state = run_once(cfg, state)
        STATE_FILE.write_text(json.dumps(state, indent=1))
        if not args.loop:
            break
        time.sleep(cfg["interval_minutes"] * 60 * random.uniform(0.8, 1.2))


if __name__ == "__main__":
    main()
