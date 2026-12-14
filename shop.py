"""What is in stock (Bito) and what it costs for the customer (the price list from Telegram).

Purchase prices are never requested: stock comes from product-warehouse (product, warehouse, amount).
"""

import asyncio
import logging
import os
import re
import time

log = logging.getLogger("bot.shop")

MARKUP = int(os.environ.get("PRICE_MARKUP", "100000"))  # added to the price list
PRICE_MAX_DAYS = float(os.environ.get("PRICE_MAX_DAYS", "3"))  # older prices are not quoted
PRICE_JUMP = 0.15  # a change bigger than this looks like a typo

PRICE_RE = re.compile(
    r"^\W*(?P<name>.*?[A-Za-zА-Яа-я].*?)\s*[\s\-–—:]\s*"
    r"(?P<price>\d{1,2}(?:[ .,  ]\d{3}){2}|\d{3}[ .,  ]\d{3}|\d{6,8})"
    r"\s*(?:so['’‘]?m|сум|сўм)?\W*$", re.I)
USED_RE = re.compile(r"^\W*(?:b\s*[/\\.]\s*u|бу\b|б\s*[/\\.]\s*у)", re.I)
DEVICE_RE = re.compile(r"\d+\s*(?:gb|tb|гб)\b|\d+\s*/\s*\d+", re.I)
# words that make it another model: they must be in both names or in neither
DISTINCT = {"pro", "max", "plus", "ultra", "fe", "mini", "lite", "air", "esim", "5g", "se"}


def parse_prices(text):
    """[(name, price)] from a price list message."""
    out = []
    for line in (text or "").splitlines():
        m = PRICE_RE.match(line.strip())
        if not m:
            continue
        price = int(re.sub(r"\D", "", m.group("price")))
        name = m.group("name").strip(" -–—:")
        if 300000 <= price < 100000000 and len(name) >= 3:
            out.append((name, price))
    return out


def tokens(name):
    t = (name or "").lower().replace("гб", "gb")
    t = re.sub(r"(\d+)\s*(gb|tb)\b", lambda m: m.group(1) + ("" if m.group(2) == "gb" else "tb"), t)
    t = t.replace("e-sim", "esim").replace("e sim", "esim").replace("+", " plus ")
    return set(re.findall(r"[a-zа-я0-9]+", t))


def key_of(name):
    return " ".join(sorted(tokens(name)))


def is_used(name):
    return bool(USED_RE.match(name or ""))


def match_price(product, prices):
    """Price-list price for a product name, or None when there is no exact enough match.
    prices: [(name, price)]."""
    have = tokens(product)
    best, found = 0, set()
    for name, price in prices:
        need = tokens(name)
        if not need or not need <= have or (have - need) & DISTINCT:
            continue
        if len(need) > best:
            best, found = len(need), {price}
        elif len(need) == best:
            found.add(price)
    return found.pop() if len(found) == 1 else None


def money(n):
    return "{:,}".format(n).replace(",", " ")


def branch(warehouse):
    return re.sub(r"^\s*основной\s+", "", warehouse or "", flags=re.I).strip() or "?"


def catalog(stock, prices):
    """Lines for the model. stock: {product name: set of branches}; prices: [(name, price)] that are fresh."""
    lines = []
    for name in sorted(stock):
        if is_used(name):
            continue  # used devices are the operator's business
        price = match_price(name, prices)
        lines.append("%s | %s | %s" % (name, ", ".join(sorted(stock[name])),
                                       money(price + MARKUP) + " so'm" if price else "price: manager"))
    return "\n".join(lines)


async def _call(session, base, key, path, body):
    for attempt in range(4):
        async with session.post("%s/%s" % (base, path), json=body,
                                headers={"api-key": key, "Accept-Language": "ru"}) as r:
            data = await r.json(content_type=None)
        if data.get("code") == 10021:  # too many requests
            await asyncio.sleep(2 * (attempt + 1))
            continue
        if data.get("code") != 0:
            raise RuntimeError("%s: %s (код %s)" % (path, data.get("message"), data.get("code")))
        return data.get("data") or {}
    raise RuntimeError("%s: слишком много запросов" % path)


async def _all(session, base, key, path):
    rows, page = [], 1
    while page <= 500:
        data = await _call(session, base, key, path, {"page": page, "limit": 200})
        part = data.get("data") or []
        rows.extend(part)
        if not part or page * 200 >= int(data.get("total") or 0):
            break
        page += 1
        await asyncio.sleep(0.1)
    return rows


class Stock:
    def __init__(self):
        self.items = {}  # product name -> set of branches
        self.ts = 0
        self.error = ""

    def fresh(self):
        return bool(self.ts) and time.time() - self.ts < 7200

    async def refresh(self, session, base, key):
        try:
            warehouses = {w["_id"]: branch(w.get("name")) for w in await _all(session, base, key,
                                                                              "warehouse/get-paging")}
            names = {p["_id"]: " ".join(str(p.get("name") or "").split())
                     for p in await _all(session, base, key, "product/get-paging")}
            items = {}
            for row in await _all(session, base, key, "product-warehouse/get-paging"):
                name = names.get(row.get("product_id"))
                if name and (row.get("amount") or 0) > 0 and DEVICE_RE.search(name):
                    items.setdefault(name, set()).add(warehouses.get(row.get("warehouse_id"), "?"))
            self.items, self.ts, self.error = items, time.time(), ""
            log.info("bito stock: %d names in stock", len(items))
        except Exception as e:
            self.error = str(e)[:300] or type(e).__name__
            log.warning("bito stock refresh failed: %s", self.error)
