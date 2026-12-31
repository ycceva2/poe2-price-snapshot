"""POE2 物价采集器（国际服官版）。

采集六类公开聚合源，统一换算为 Exalted 计价的价格快照 data/prices.json。
单位校准（2026-12-30 实测）：
  - poe.ninja primaryValue = Divine，需乘 core.rates.exalted（源码内动态读取）
  - poe2scout CurrentPrice = Exalted
  - poe2box valueExalted   = Exalted（校准基准：Divine Orb=378.7, Perfect Exalted Orb=980.8）
  - poe2way p10Ex/p25Ex/medianEx = Exalted
  - trade2 listing price   = 按 currency 字段换算
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
PROBE = ROOT.parent / "probe"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"

EXCHANGE_TYPES = [
    "Currency", "Fragments", "Abyss", "UncutGems", "LineageSupportGems",
    "Essences", "SoulCores", "Idols", "Runes", "Ritual", "Expedition",
    "Delirium", "Breach", "Verisium", "Forgemarks",
]
STASH_TYPES = [
    "UniqueWeapons", "UniqueArmours", "UniqueAccessories", "UniqueFlasks",
    "UniqueCharms", "UniqueJewels", "UniqueSanctumRelics", "UniqueTablets",
    "PrecursorTablets",
]
BAND_PRIORITY = ["82", "81", "80", "75-79", "<75"]


def norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


def slug2en(slug: str) -> str:
    return " ".join(w.capitalize() for w in str(slug).split("-"))


def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def fetch_json(url: str, timeout: int = 30, retries: int = 2, post: dict | None = None):
    last = None
    for i in range(retries + 1):
        try:
            data = json.dumps(post).encode("utf-8") if post is not None else None
            headers = {"User-Agent": UA, "Accept": "application/json"}
            if post is not None:
                headers["Content-Type"] = "application/json"
            req = urllib.request.Request(url, data=data, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.load(r), dict(r.headers)
        except Exception as e:
            last = e
            if i < retries:
                time.sleep(1.2 * (i + 1))
    raise last


def atomic_write(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


class SnapshotBuilder:
    def __init__(self):
        self.items: dict[str, dict] = {}
        self.source_status: dict[str, dict] = {}

    def add(self, key: str, price: float, source: str, kind: str,
            listings: int | None = None, as_of: str = "", aliases=(),
            variants: dict | None = None, meta: dict | None = None):
        if not key or price is None or price <= 0:
            return
        nk = norm(key)
        if not nk:
            return
        rec = self.items.get(nk)
        if rec is None:
            rec = {
                "key": nk,
                "display": key,
                "prices": {},       # source -> price_ex
                "price_kinds": {},  # source -> kind
                "listings": {},     # source -> listing count
                "as_of": {},
                "kind": kind,
                "aliases": set(),
                "variants": {},
                "meta": {},
            }
            self.items[nk] = rec
        rec["display"] = rec["display"] or key
        rec["prices"][source] = round(float(price), 6)
        rec["price_kinds"][source] = kind
        if listings is not None:
            rec["listings"][source] = int(listings)
        if as_of:
            rec["as_of"][source] = as_of
        rec["aliases"].update(norm(a) for a in aliases if a)
        if variants:
            rec["variants"].update(variants)
        if meta:
            rec["meta"].update(meta)

    def status(self, name: str, ok: bool, rows: int = 0, note: str = ""):
        self.source_status[name] = {
            "ok": ok, "rows": rows, "at": now_iso(), "note": note,
        }

    def finalize(self, league: str, offline: bool = False) -> dict:
        items = {}
        for nk, rec in self.items.items():
            prices = rec["prices"]
            # 多源冲突时取较高价（宁可多显示）；仅在同一 kind 内判定冲突
            vals = sorted(prices.values())
            conservative = vals[-1]
            by_kind = defaultdict(list)
            for src, p in prices.items():
                by_kind[rec["price_kinds"].get(src, rec["kind"])].append(p)
            conflict = any(max(vs) > min(vs) * 2.5 for vs in by_kind.values() if len(vs) >= 2)
            listings = max(rec["listings"].values()) if rec["listings"] else None
            items[nk] = {
                "key": nk,
                "display": rec["display"],
                "price_ex": conservative,
                "min_price_ex": vals[0],
                "source": max(prices, key=lambda k: prices[k]),
                "sources": sorted(prices.keys()),
                "source_conflict": conflict,
                "listings": listings,
                "as_of": max(rec["as_of"].values()) if rec["as_of"] else "",
                "kind": rec["kind"],
                "aliases": sorted(rec["aliases"]),
                "variants": rec["variants"],
                "meta": rec["meta"],
            }
        return {
            "generated_at": now_iso(),
            "league": league,
            "unit": "Exalted Orb",
            "offline": offline,
            "sources": self.source_status,
            "items": items,
            "count": len(items),
        }


def load_json_file(path: Path):
    return json.load(open(path, encoding="utf-8"))


def read_probe(name: str):
    p = PROBE / name
    if not p.exists():
        raise FileNotFoundError(p)
    return load_json_file(p)


def collect_ninja_exchange(b: SnapshotBuilder, league: str, offline: bool, ex_rate: float):
    base = "https://poe.ninja/poe2/api/economy/exchange/current/overview"
    rows = 0
    if offline:
        ninja = read_probe("poe2_ninja_all.json")
        for category, lines in ninja["exchange"].items():
            for l in lines:
                v = l.get("primaryValue") or 0
                if v <= 0:
                    continue
                slug = l.get("id", "")
                en = slug2en(slug)
                b.add(en, v * ex_rate, "ninja_ex:" + category, "exchange",
                      aliases=[slug], meta={"raw_primary": v, "unit": "Divine"})
                rows += 1
    else:
        for category in EXCHANGE_TYPES:
            u = f"{base}?league={urllib.parse.quote(league)}&type={category}"
            try:
                d, _ = fetch_json(u)
                for l in d.get("lines", []):
                    v = l.get("primaryValue") or 0
                    if v <= 0:
                        continue
                    slug = l.get("id", "")
                    b.add(slug2en(slug), v * ex_rate, "ninja_ex:" + category, "exchange",
                          aliases=[slug], meta={"raw_primary": v, "unit": "Divine"})
                    rows += 1
            except Exception as e:
                b.status("ninja_ex:" + category, False, 0, str(e)[:120])
    b.status("poe_ninja_exchange", True, rows, f"ex_rate={ex_rate}")


def collect_ninja_stash(b: SnapshotBuilder, league: str, offline: bool, ex_rate: float):
    base = "https://poe.ninja/poe2/api/economy/stash/current/item/overview"
    rows = 0
    if offline:
        ninja = read_probe("poe2_ninja_all.json")
        cats = ninja["stash"]
    else:
        cats = {}
        for category in STASH_TYPES:
            u = f"{base}?league={urllib.parse.quote(league)}&type={category}"
            try:
                d, _ = fetch_json(u)
                cats[category] = d.get("lines", [])
            except Exception as e:
                b.status("ninja_st:" + category, False, 0, str(e)[:120])
    for category, lines in cats.items():
        for l in lines:
            v = l.get("primaryValue") or 0
            if v <= 0:
                continue
            name = l.get("name") or ""
            if not name:
                continue
            b.add(name, v * ex_rate, "ninja_st:" + category, "unique",
                  listings=l.get("listingCount"),
                  aliases=[],
                  meta={"corrupted": l.get("corrupted"), "baseType": l.get("baseType"),
                        "unit": "Divine"})
            rows += 1
    b.status("poe_ninja_stash", True, rows)


def collect_scout(b: SnapshotBuilder, league: str, offline: bool):
    rows = 0
    if offline:
        data = read_probe("poe2scout_items.json")
    else:
        u = f"https://api.poe2scout.com/poe2/Leagues/{urllib.parse.quote(league)}/Items"
        data, _ = fetch_json(u)
    for x in data:
        v = x.get("CurrentPrice") or 0
        if v <= 0:
            continue
        aliases = [x.get(k) for k in ("Text", "Name", "ApiId") if x.get(k)]
        primary = x.get("Text") or x.get("Name") or x.get("ApiId")
        b.add(primary, v, "poe2scout", "exchange", aliases=aliases,
              meta={"CategoryApiId": x.get("CategoryApiId"), "ItemId": x.get("ItemId"),
                    "Type": x.get("Type")})
        rows += 1
    b.status("poe2scout", True, rows)


def parse_poe2way_initial(html: str, require_items: bool = False):
    """从 Next.js RSC self.__next_f.push 载荷中解出 {"initial": {...}}。"""
    chunks = re.findall(r'self\.__next_f\.push\(\[1,"(.*?)"\]\)', html, re.S)
    for c in chunks:
        try:
            d = json.loads('"' + c + '"')
        except Exception:
            continue
        i = d.find('"initial":{')
        if i < 0:
            continue
        try:
            obj, _ = json.JSONDecoder().raw_decode(d[i + len('"initial":'):])
        except Exception:
            continue
        if require_items and not isinstance(obj.get("items"), list):
            continue
        return obj
    return None


def collect_poe2way_bases(b: SnapshotBuilder, league: str, offline: bool, min_listings: int):
    rows = 0
    files = {"normal": "p2w_bases.json", "exceptional_normal": "p2w_exc.json"}
    for kind, fname in files.items():
        if offline:
            obj = read_probe(fname)
        else:
            u = (f"https://www.poe2way.com/market/bases?league={urllib.parse.quote(league)}"
                 f"&kind={kind}")
            req = urllib.request.Request(u, headers={"User-Agent": UA})
            html = urllib.request.urlopen(req, timeout=35).read().decode("utf-8", "ignore")
            obj = parse_poe2way_initial(html, require_items=True)
            if obj is None:
                b.status("poe2way:" + kind, False, 0, "no initial payload")
                continue
        as_of = obj.get("asOfDay", "")
        for x in obj.get("items", []):
            base_key = x.get("baseKey") or ""
            bands = x.get("bands") or {}
            variant_map = {}
            chosen = None
            for band_name, band in bands.items():
                vs = [v for v in (band.get("variants") or [])
                      if (v.get("p25Ex") or 0) > 0
                      and (v.get("priceListings") or 0) >= min_listings]
                if not vs:
                    vs = [v for v in (band.get("variants") or []) if (v.get("p25Ex") or 0) > 0]
                if not vs:
                    continue
                v = min(vs, key=lambda y: y.get("p25Ex", 0))  # 同档取保守低价（孔数/品质）
                variant_map[band_name] = {
                    "p10Ex": v.get("p10Ex"), "p25Ex": v.get("p25Ex"),
                    "medianEx": v.get("medianEx"),
                    "priceListings": v.get("priceListings"),
                    "sockets": v.get("sockets"), "maxQuality": v.get("maxQuality"),
                }
                if band_name in BAND_PRIORITY:
                    prio = BAND_PRIORITY.index(band_name)
                    if chosen is None or prio < chosen[0]:
                        chosen = (prio, v.get("p25Ex"), v.get("priceListings"))
            if chosen and chosen[1]:
                aliases = [base_key] + list((x.get("names") or {}).values())
                b.add(base_key, chosen[1], "poe2way:" + kind, "base:" + kind,
                      listings=chosen[2], as_of=as_of, aliases=aliases,
                      variants=variant_map,
                      meta={"baseKind": x.get("baseKind"), "cls": x.get("cls"),
                            "exPerDiv": obj.get("exPerDiv"), "price_field": "p25Ex"})
                rows += 1
        b.status("poe2way:" + kind, True, rows, f"asOfDay={as_of}")
    any_ok = any(b.source_status.get("poe2way:" + k, {}).get("ok") for k in files)
    b.status("poe2way_bases", any_ok and rows > 0, rows)


def collect_poe2way_uniques(b: SnapshotBuilder, league: str, offline: bool):
    rows = 0
    if offline:
        obj = read_probe("p2w_uniques.json")
    else:
        u = f"https://www.poe2way.com/market/uniques?league={urllib.parse.quote(league)}"
        req = urllib.request.Request(u, headers={"User-Agent": UA})
        html = urllib.request.urlopen(req, timeout=35).read().decode("utf-8", "ignore")
        obj = parse_poe2way_initial(html, require_items=True)
        if obj is None:
            b.status("poe2way_uniques", False, 0, "no initial payload")
            return
    as_of = obj.get("asOfDay", "")
    for x in obj.get("items", []):
        v = x.get("medianEx") or 0
        name = x.get("nameEn") or ""
        if v > 0 and name:
            b.add(name, v, "poe2way_uniques", "unique",
                  listings=x.get("priceListings"), as_of=as_of,
                  aliases=[x.get("uniqueKey")],
                  meta={"variant": x.get("variant"), "baseEn": x.get("baseEn")})
            rows += 1
    b.status("poe2way_uniques", True, rows, f"asOfDay={as_of}")


def collect_poe2box(b: SnapshotBuilder, league: str, offline: bool):
    rows = 0
    if offline:
        cats = read_probe("poe2box_market.json")
    else:
        cat_url = "https://poe2box.com/data/exchange-catalog.json"
        cat, _ = fetch_json(cat_url)
        cats = {}
        for c in (cat.get("slugsByCategory") or {}):
            u = (f"https://poe2box.com/api/exchange/market?league={urllib.parse.quote(league)}"
                 f"&category={urllib.parse.quote(c)}")
            try:
                d, _ = fetch_json(u)
                cats[c] = d.get("items", [])
            except Exception as e:
                b.status("poe2box:" + c, False, 0, str(e)[:120])
    for c, items in cats.items():
        for it in items:
            v = it.get("valueExalted") or 0
            name = it.get("nameEn") or ""
            if v > 0 and name:
                b.add(name, v, "poe2box", "exchange",
                      aliases=[it.get("id"), it.get("nameZh")],
                      meta={"category": c, "volumeDiv": it.get("volumeDiv"),
                            "change7d": it.get("change7d")})
                rows += 1
    b.status("poe2box", True, rows)


def _rate_gap(headers: dict, floor: float, pending: int = 0) -> float:
    """按 GGG X-Rate-Limit-Ip / -State 响应头推算下一次请求的最小安全间隔（秒）。"""
    def hget(key):
        for k, v in headers.items():
            if str(k).lower() == key.lower():
                return str(v)
        return ""
    rules, states = hget("X-Rate-Limit-Ip"), hget("X-Rate-Limit-Ip-State")
    if not rules or not states:
        return floor

    def parse(s):
        out = []
        for part in s.split(","):
            nums = part.strip().split(":")
            if len(nums) >= 3:
                try:
                    out.append(tuple(int(x) for x in nums[:3]))
                except ValueError:
                    pass
        return out

    rl, st = parse(rules), parse(states)
    gap = floor
    for i, (lim, win, ban) in enumerate(rl):
        used = st[i][0] if i < len(st) else 0
        remain = lim - used
        if remain <= 0:
            gap = max(gap, float(ban or win))
        elif win <= 3600:
            steady = float(win) / float(lim)
            gap = max(gap, min(float(win) / remain, 2.0 * steady))
        elif remain < pending + 20:
            # 6h 长窗口只在剩余额度不足以覆盖待查量 + 余量时降速
            gap = max(gap, float(win) / max(1, remain - 20))
    return min(gap, 1800.0)


def trade2_fill(snapshot: dict, cfg: dict, offline: bool = False):
    """官网 trade2 匿名慢速补洞（云端每日一次，严格按 IP 滑动窗口节流）。

    不依赖 GGG 账号或 OAuth：只请求公开匿名 API。
    目标来自 data/trade2_targets.json（本地按最新试算生成），每天全量重查；
    断点存 data/trade2_queue.json，连续 429 直接熔断，保留进度与上一版快照。
    """
    tc = cfg.get("trade2_fill", {})
    league = cfg.get("league", "Conquerors of Wraeclast")
    targets_path = DATA / "trade2_targets.json"
    if targets_path.exists():
        tdoc = load_json_file(targets_path)
        targets = tdoc["targets"] if isinstance(tdoc, dict) else tdoc
        cat_of = ({norm(t["base"]): t.get("category", "") for t in targets}
                  if isinstance(tdoc, dict) else {})
    else:
        targets = read_probe("trade2_remaining.json")["rem"] if (PROBE / "trade2_remaining.json").exists() else []
        cat_of = {}
    meta = read_probe("trade2_items_meta.json") if offline else fetch_json(
        "https://www.pathofexile.com/api/trade2/data/items")[0]
    valid = {}
    for cat in meta["result"]:
        for e in cat["entries"]:
            nm = e.get("type") or e.get("name")
            if nm:
                valid[norm(nm)] = nm
    today = dt.date.today().isoformat()
    queue_path = DATA / "trade2_queue.json"
    q = load_json_file(queue_path) if queue_path.exists() else {}
    if q.get("day") != today:
        q = {"day": today, "done": {}, "pending": [], "skipped_invalid": []}
    out_path = DATA / "trade2_prices.json"
    out = load_json_file(out_path) if out_path.exists() else {"day": today, "items": {}}
    out["day"] = today
    out.setdefault("items", {})
    # 超过 48h 的旧价清掉，避免陈旧价被合并进新快照（引擎侧也有 max_age_hours 兜底）
    out["items"] = {k: v for k, v in out["items"].items()
                    if (dt.date.today() - dt.date.fromisoformat(v.get("as_of", today))).days <= 2}
    if not q["pending"]:
        names = [x["base"] if isinstance(x, dict) else x for x in targets]
        q["pending"] = list(dict.fromkeys(valid[norm(x)] for x in names if norm(x) in valid))
        q["skipped_invalid"] = [x for x in names if norm(x) not in valid]
    url = f"https://www.pathofexile.com/api/trade2/search/poe2/{urllib.parse.quote(league)}"
    limit = int(tc.get("max_queries_per_run", 260))
    floor = float(tc.get("rate_bucket_seconds", 10.5))
    min_listings = int(tc.get("min_listings", 3))
    pct = float(tc.get("percentile", 0.25))
    cap = int(tc.get("retry_after_cap_seconds", 600))
    m = re.search(r"ex_rate=([\d.]+)", str((snapshot.get("sources") or {})
                                          .get("poe_ninja_exchange", {}).get("note", "")))
    divine_rate = float(m.group(1)) if m else 378.7
    gap = floor
    hits = 0
    consecutive_429 = 0
    aborted = False
    while q["pending"] and hits < limit:
        if gap > 120.0:
            # 共享 IP 配额已被大量占用，本轮直接熔断，保留断点与上一版快照
            aborted = True
            break
        name = q["pending"][0]
        body = {"query": {"status": {"option": "online"}, "type": name}, "sort": {"price": "asc"}}
        try:
            d, headers = fetch_json(url, post=body, retries=0)
            gap = _rate_gap(headers, floor, len(q["pending"]))
            consecutive_429 = 0
            ids = (d.get("result") or [])[:int(tc.get("listings_per_query", 10))]
            if not ids:
                q["done"][name] = {"ok": True, "listings": 0, "price_ex": None}
            else:
                fu = ("https://www.pathofexile.com/api/trade2/fetch/"
                      + ",".join(ids) + f"?league={urllib.parse.quote(league)}")
                fd, fheaders = fetch_json(fu, retries=0)
                gap = max(gap, _rate_gap(fheaders, floor, len(q["pending"])))
                prices = []
                for row in fd.get("result", []):
                    p = row["listing"]["price"]
                    if p.get("type") != "~price":
                        continue
                    amount = float(p.get("amount") or 0)
                    cur = str(p.get("currency") or "").lower()
                    rate = 1.0 if cur in ("exalted", "exalted_orb") else (
                        divine_rate if cur in ("divine", "divine_orb") else None)
                    if rate and amount > 0:
                        prices.append(amount * rate)
                if len(prices) >= min_listings:
                    prices.sort()
                    price = prices[min(len(prices) - 1, int(len(prices) * pct))]
                    key = norm(name)
                    cat = cat_of.get(key, "")
                    mm = dict((out["items"].get(key) or {}).get("meta") or {})
                    if cat == "装备底子":
                        # 底子按物等/孔数分档，trade2 仅作参考价，不直接驱动 Hide
                        mm["trade2_reference"] = price
                        mm["variant_agnostic"] = True
                        q["done"][name] = {"ok": True, "listings": d.get("total", len(prices)),
                                           "price_ex": price, "applied": False}
                    else:
                        mm["variant_agnostic"] = False
                        mm["trade2_verified"] = True
                        out["items"][key] = {
                            "key": key, "display": name, "price_ex": price,
                            "source": "trade2", "sources": ["trade2"],
                            "source_conflict": False, "listings": len(prices),
                            "as_of": today, "meta": mm,
                        }
                        q["done"][name] = {"ok": True, "listings": d.get("total", len(prices)),
                                           "price_ex": price, "applied": True}
                else:
                    q["done"][name] = {"ok": True, "listings": len(prices), "price_ex": None}
            q["pending"].pop(0)
            hits += 1
        except urllib.error.HTTPError as e:
            ra = int(e.headers.get("Retry-After") or 60)
            if e.code == 429 and tc.get("pause_on_429", True):
                consecutive_429 += 1
                gap = max(gap * 1.5, min(ra, cap))
                if consecutive_429 >= int(tc.get("max_consecutive_429", 3)):
                    aborted = True
                    break
                time.sleep(min(ra, cap))
                continue
            q["done"][name] = {"ok": False, "code": e.code}
            q["pending"].pop(0)
            hits += 1
        except Exception as e:
            q["done"][name] = {"ok": False, "error": str(e)[:120]}
            q["pending"].pop(0)
            hits += 1
        time.sleep(max(floor, gap))
    atomic_write(queue_path, json.dumps(q, ensure_ascii=False, indent=2))
    atomic_write(out_path, json.dumps(out, ensure_ascii=False, indent=2))
    q["queries"] = hits
    q["aborted"] = aborted
    q["gap_seconds"] = round(gap, 2)
    return q


def merge_trade2(snapshot: dict, cfg: dict) -> dict:
    """把 data/trade2_prices.json 的官网查价结果合并进当日快照。"""
    out_path = DATA / "trade2_prices.json"
    if not out_path.exists():
        return {"merged": 0, "references": 0}
    doc = load_json_file(out_path)
    tdoc = load_json_file(DATA / "trade2_targets.json") if (DATA / "trade2_targets.json").exists() else {}
    cat_of = ({norm(t["base"]): t.get("category", "") for t in tdoc.get("targets", [])}
              if isinstance(tdoc, dict) else {})
    merged = refs = 0
    for key, v in (doc.get("items") or {}).items():
        rec = snapshot["items"].get(key)
        if rec is None:
            snapshot["items"][key] = dict(v, aliases=[], variants={})
            merged += 1
            continue
        if cat_of.get(key) == "装备底子":
            mm = dict(rec.get("meta") or {})
            mm["trade2_reference"] = v.get("price_ex")
            mm["variant_agnostic"] = True
            rec["meta"] = mm
            refs += 1
        else:
            rec.update({"price_ex": v["price_ex"], "source": "trade2",
                        "sources": list(dict.fromkeys((rec.get("sources") or []) + ["trade2"])),
                        "source_conflict": False, "listings": v.get("listings"),
                        "as_of": v.get("as_of", dt.date.today().isoformat())})
            mm = dict(rec.get("meta") or {})
            mm["variant_agnostic"] = False
            mm["trade2_verified"] = True
            rec["meta"] = mm
            merged += 1
    return {"merged": merged, "references": refs}


def collect(cfg: dict, offline: bool = False) -> dict:
    b = SnapshotBuilder()
    league = cfg.get("league", "Conquerors of Wraeclast")
    src = cfg.get("sources", {})
    # 动态取 poe.ninja 核心汇率（1 Divine = ? Exalted）
    ex_rate = 378.7
    if not offline and src.get("poe_ninja_exchange", True):
        try:
            d, _ = fetch_json(
                "https://poe.ninja/poe2/api/economy/exchange/current/overview"
                f"?league={urllib.parse.quote(league)}&type=Currency")
            ex_rate = float((d.get("core") or {}).get("rates", {}).get("exalted") or ex_rate)
        except Exception:
            pass
    min_listings = int(cfg.get("safety", {}).get("min_listings", 2))

    tasks = [
        ("poe_ninja_exchange", lambda: collect_ninja_exchange(b, league, offline, ex_rate)),
        ("poe_ninja_stash", lambda: collect_ninja_stash(b, league, offline, ex_rate)),
        ("poe2scout", lambda: collect_scout(b, league, offline)),
        ("poe2way_bases", lambda: collect_poe2way_bases(b, league, offline, min_listings)),
        ("poe2way_uniques", lambda: collect_poe2way_uniques(b, league, offline)),
        ("poe2box", lambda: collect_poe2box(b, league, offline)),
    ]
    for name, fn in tasks:
        if not src.get(name, True):
            continue
        try:
            fn()
        except Exception as e:
            b.status(name, False, 0, str(e)[:160])
    snap = b.finalize(league, offline)
    if src.get("trade2_fill", False):
        st = merge_trade2(snap, cfg)
        snap["count"] = len(snap["items"])
        qp = DATA / "trade2_queue.json"
        q = load_json_file(qp) if qp.exists() else {}
        snap["sources"]["trade2_fill"] = {
            "ok": not q.get("aborted", False), "rows": st["merged"],
            "at": now_iso(),
            "note": (f"merged={st['merged']} ref_only={st['references']} "
                     f"queue_day={q.get('day', '')} aborted={q.get('aborted', False)}"),
        }
    return snap


def slim_snapshot(snap: dict) -> dict:
    """只保留引擎与面板必需字段，把云端快照压到 1MB 以内（适配 GitHub Contents API）。"""
    keep = {"key", "display", "price_ex", "source", "listings", "as_of",
            "source_conflict", "aliases", "meta"}
    items = {}
    for k, v in snap.get("items", {}).items():
        nv = {ik: iv for ik, iv in v.items() if ik in keep}
        m = nv.get("meta") or {}
        nv["meta"] = {kk: vv for kk, vv in m.items() if kk == "variant_agnostic"}
        items[k] = nv
    out = dict(snap)
    out["items"] = items
    out["slim"] = True
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--offline", action="store_true", help="使用 probe/ 已采集数据快速构建快照")
    ap.add_argument("--config", default=str(ROOT / "config.json"))
    ap.add_argument("--out", default=str(DATA / "prices.json"))
    ap.add_argument("--slim", action="store_true", help="输出精简快照（<1MB，适配 GitHub Contents API）")
    ap.add_argument("--trade2-only", action="store_true", help="只跑官网 trade2 匿名补洞，写 data/trade2_prices.json")
    args = ap.parse_args()
    cfg = load_json_file(Path(args.config))
    if args.trade2_only:
        base = load_json_file(DATA / "prices.json") if (DATA / "prices.json").exists() else {}
        q = trade2_fill({"sources": base.get("sources", {})}, cfg, offline=args.offline)
        print(f"trade2 done: queries={q['queries']} done={len(q['done'])} "
              f"pending={len(q['pending'])} gap={q['gap_seconds']}s aborted={q['aborted']}")
        return
    snap = collect(cfg, offline=args.offline)
    if args.slim:
        snap = slim_snapshot(snap)
    atomic_write(Path(args.out), json.dumps(snap, ensure_ascii=False, separators=(",", ":")))
    print(f"saved {args.out}: {snap['count']} priced items, {len(snap['sources'])} sources")
    for k, v in snap["sources"].items():
        print(f"  {k:24s} ok={v['ok']} rows={v['rows']} {v.get('note','')[:70]}")


if __name__ == "__main__":
    main()
