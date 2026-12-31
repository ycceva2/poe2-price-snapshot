"""参考过滤器共识校验：每日拉取持续更新的公开在线过滤器，本地比对 Hide 风险。

通过 jsDelivr CDN 直连 GitHub 仓库文件（https://cdn.jsdelivr.net/gh/<repo>@<branch>/<file>），
不占 GitHub API 配额、不依赖 raw.githubusercontent.com，跟随仓库更新（CDN s-maxage=12h）。
活跃度：云端 Actions 用 GITHUB_TOKEN 查各仓库 pushed_at（约 10 次），超过 stale_days 未更新的源
标记 stale 并默认不计入共识票数；本地无 token 时沿用云端快照的 pushed_at，不误判。
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import json
import os
import re
import urllib.parse
import urllib.request
from pathlib import Path

from collector import atomic_write, load_json_file, norm, now_iso

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"


def cdn_source(repo: str, filename: str, family: str, label: str | None = None,
               branch: str = "main") -> dict:
    return {
        "name": label or f"{family}:{filename}",
        "family": family,
        "repo": repo,
        "kind": "text",
        "url": f"https://cdn.jsdelivr.net/gh/{repo}@{branch}/" + urllib.parse.quote(filename),
    }


# ---- 公开在线参考源：10 个独立作者/项目，共 41 份严格度档位 ----
# 活跃度由仓库 pushed_at 每日自动判定，不写死在代码里
# 其中 NeverSink / fpsthirty / poe2filters.com / xx 为全量经济调权型，
# Jack-mi / jellyxjl / Sebdevar 为 1.0 版本轻量预设型（覆盖 BaseType 较少）
ONLINE_SOURCES = [
    cdn_source("NeverSinkDev/NeverSink-Filter-for-PoE2", "NeverSink's filter 2 - 0-SOFT.filter", "NeverSink", "NeverSink 0-SOFT"),
    cdn_source("NeverSinkDev/NeverSink-Filter-for-PoE2", "NeverSink's filter 2 - 1-REGULAR.filter", "NeverSink", "NeverSink 1-REGULAR"),
    cdn_source("NeverSinkDev/NeverSink-Filter-for-PoE2", "NeverSink's filter 2 - 2-SEMI-STRICT.filter", "NeverSink", "NeverSink 2-SEMI-STRICT"),
    cdn_source("NeverSinkDev/NeverSink-Filter-for-PoE2", "NeverSink's filter 2 - 3-STRICT.filter", "NeverSink", "NeverSink 3-STRICT"),
    cdn_source("NeverSinkDev/NeverSink-Filter-for-PoE2", "NeverSink's filter 2 - 4-VERY-STRICT.filter", "NeverSink", "NeverSink 4-VERY-STRICT"),
    cdn_source("NeverSinkDev/NeverSink-Filter-for-PoE2", "NeverSink's filter 2 - 5-UBER-STRICT.filter", "NeverSink", "NeverSink 5-UBER-STRICT"),
    cdn_source("NeverSinkDev/NeverSink-Filter-for-PoE2", "NeverSink's filter 2 - 6-UBER-PLUS-STRICT.filter", "NeverSink", "NeverSink 6-UBER-PLUS"),
    cdn_source("cdrg/cdr-poe2filter", "cdr-endgame.filter", "cdr", "cdr Endgame"),
    cdn_source("cdrg/cdr-poe2filter", "cdr-end-uber.filter", "cdr", "cdr End-Uber"),
    cdn_source("RetroCro/PoE2-Filter", "SCplebs.filter", "SCplebs", "SCplebs"),
    cdn_source("RetroCro/PoE2-Filter", "SCplebs-strict.filter", "SCplebs", "SCplebs Strict"),
    cdn_source("RetroCro/PoE2-Filter", "SCplebs-verystrict.filter", "SCplebs", "SCplebs VeryStrict"),
    cdn_source("RetroCro/PoE2-Filter", "SCplebs-uberstrict.filter", "SCplebs", "SCplebs UberStrict"),
    cdn_source("Shudrum/poe2-shudrum-filter", "ShudrumFilterStandard.filter", "Shudrum", "Shudrum Standard", branch="master"),
    cdn_source("Shudrum/poe2-shudrum-filter", "ShudrumFilterIntermediate.filter", "Shudrum", "Shudrum Intermediate", branch="master"),
    cdn_source("Shudrum/poe2-shudrum-filter", "ShudrumFilterExpert.filter", "Shudrum", "Shudrum Expert", branch="master"),
    cdn_source("xiongxianzhu/poe2-item-filter", "xx-1.0.0c.filter", "xx", "xx 1.0.0c"),
    # fpsthirty：按赛季/经济周更新，随交易联盟物价调权（2026-12-17）
    cdn_source("fpsthirty/poe2-lootfilter", "lootfilters/fps30_trade-mage.filter", "fpsthirty", "fpsthirty Trade Mage"),
    cdn_source("fpsthirty/poe2-lootfilter", "lootfilters/fps30_trade-summoner.filter", "fpsthirty", "fpsthirty Trade Summoner"),
    cdn_source("fpsthirty/poe2-lootfilter", "lootfilters/fps30_ssf-mage.filter", "fpsthirty", "fpsthirty SSF Mage"),
    cdn_source("fpsthirty/poe2-lootfilter", "lootfilters/fps30_ssf-summoner.filter", "fpsthirty", "fpsthirty SSF Summoner"),
    cdn_source("fpsthirty/poe2-lootfilter", "lootfilters/fps30_rarity.filter", "fpsthirty", "fpsthirty Rarity"),
    # poe2filters.com：305 套外观/严格度生成器，仓库持续更新（2026-12-30）
    cdn_source("mohamedmoheyeldin/poe2filters.com",
               "src-tauri/adaptive/tests/fixtures/look-regular.filter",
               "poe2filters", "poe2filters Regular"),
    cdn_source("mohamedmoheyeldin/poe2filters.com",
               "src-tauri/adaptive/tests/fixtures/look-starfall-strict.filter",
               "poe2filters", "poe2filters Starfall Strict"),
    cdn_source("mohamedmoheyeldin/poe2filters.com",
               "src-tauri/adaptive/tests/fixtures/look-uber-plus.filter",
               "poe2filters", "poe2filters Uber Plus"),
    # 以下为 1.0 版本轻量预设源（BaseType 覆盖较少，但在线持续维护）
    cdn_source("Jack-mi/poe2-loot-filter-presets", "presets/poe2-campaign.filter", "Jack-mi", "PoE2LootFilter Campaign"),
    cdn_source("Jack-mi/poe2-loot-filter-presets", "presets/poe2-semi-strict.filter", "Jack-mi", "PoE2LootFilter SemiStrict"),
    cdn_source("Jack-mi/poe2-loot-filter-presets", "presets/poe2-strict.filter", "Jack-mi", "PoE2LootFilter Strict"),
    cdn_source("Jack-mi/poe2-loot-filter-presets", "presets/poe2-very-strict.filter", "Jack-mi", "PoE2LootFilter VeryStrict"),
    cdn_source("Jack-mi/poe2-loot-filter-presets", "presets/poe2-uber-strict.filter", "Jack-mi", "PoE2LootFilter UberStrict"),
    cdn_source("jellyxjl/poe2-1.0-loot-filters", "filters/01_duelist_acts1_3_soft.filter", "jellyxjl", "jellyxjl Acts1-3 Soft"),
    cdn_source("jellyxjl/poe2-1.0-loot-filters", "filters/02_duelist_acts4_6_regular.filter", "jellyxjl", "jellyxjl Acts4-6 Regular"),
    cdn_source("jellyxjl/poe2-1.0-loot-filters", "filters/03_shadow_acts4_6_regular.filter", "jellyxjl", "jellyxjl Shadow Regular"),
    cdn_source("jellyxjl/poe2-1.0-loot-filters", "filters/04_early_maps_t1_t5_semi.filter", "jellyxjl", "jellyxjl T1-T5 Semi"),
    cdn_source("jellyxjl/poe2-1.0-loot-filters", "filters/05_high_maps_t6_t14_strict.filter", "jellyxjl", "jellyxjl T6-T14 Strict"),
    cdn_source("jellyxjl/poe2-1.0-loot-filters", "filters/06_endgame_t15_uber_strict.filter", "jellyxjl", "jellyxjl T15 UberStrict"),
    cdn_source("Sebdevar/poe2-loot-filter", "filters/duelist/10-currency.filter", "Sebdevar", "Sebdevar Currency"),
    cdn_source("Sebdevar/poe2-loot-filter", "filters/duelist/20-uniques-gems-quest.filter", "Sebdevar", "Sebdevar Uniques"),
    cdn_source("Sebdevar/poe2-loot-filter", "filters/duelist/30-rares.filter", "Sebdevar", "Sebdevar Rares"),
    cdn_source("Sebdevar/poe2-loot-filter", "filters/duelist/40-plain-gear.filter", "Sebdevar", "Sebdevar Plain Gear"),
    cdn_source("Sebdevar/poe2-loot-filter", "filters/duelist/90-everything-else.filter", "Sebdevar", "Sebdevar Everything Else"),
]

DEFAULT_SOURCES = ONLINE_SOURCES


def _headers() -> dict:
    h = {"User-Agent": UA, "Accept": "application/json,text/plain"}
    tok = os.environ.get("GITHUB_TOKEN") or ""
    if tok:
        h["Authorization"] = f"Bearer {tok}"
    return h


def fetch_text(url: str, kind: str = "text", timeout: int = 30, retries: int = 3) -> str:
    last = None
    for _ in range(retries):
        try:
            req = urllib.request.Request(url, headers=_headers())
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
            if kind == "github_contents":
                obj = json.loads(raw.decode("utf-8"))
                if obj.get("encoding") == "base64" and obj.get("content"):
                    return base64.b64decode(obj["content"]).decode("utf-8", "ignore")
                if obj.get("download_url"):
                    return fetch_text(obj["download_url"], "text", timeout, 1)
                raise ValueError("Contents API 未返回内联内容")
            return raw.decode("utf-8", "ignore")
        except Exception as e:
            last = e
    raise last


def repo_freshness(repos: set[str], stale_days: int) -> dict:
    """查各仓库 pushed_at，返回 {repo: {'pushed_at':..., 'stale': bool}}。"""
    out = {}
    for repo in sorted(repos):
        u = f"https://api.github.com/repos/{repo}"
        try:
            req = urllib.request.Request(u, headers=_headers())
            with urllib.request.urlopen(req, timeout=20) as r:
                info = json.load(r)
            pushed = str(info.get("pushed_at") or "")
            d = dt.date.fromisoformat(pushed[:10]) if pushed else None
            stale = bool(d and (dt.date.today() - d).days > stale_days)
            out[repo] = {"pushed_at": pushed, "stale": stale}
        except Exception as e:
            out[repo] = {"pushed_at": "", "stale": False, "unknown": True,
                         "error": str(e)[:100]}
    return out


def parse_verdicts(text: str) -> dict:
    """解析 .filter 文本，返回 {norm(base): 'Show'|'Hide'}（后出现的规则覆盖先出现的）。"""
    out = {}
    for blk in re.split(r"(?m)^(?=(?:Show|Hide)\b)", text):
        if not blk.strip():
            continue
        head = blk.splitlines()[0].strip()
        op = "Show" if head.startswith("Show") else ("Hide" if head.startswith("Hide") else "")
        if not op:
            continue
        for m in re.finditer(r'(?m)^\s*BaseType\s+(!=|==|=)?\s*(.+)$', blk):
            if m.group(1) == "!=":
                continue
            for b in re.findall(r'"([^"]+)"', m.group(2)):
                k = norm(b)
                if k:
                    out[k] = op
    return out


def recompute_counts(doc: dict, include_stale: bool = False):
    doc["show_counts"] = {}
    doc["hide_counts"] = {}
    doc["show_families"] = {}
    src = doc.get("sources") or {}
    fam_of = {n: (s.get("family") or n) for n, s in src.items()}
    active = {n for n, s in src.items()
              if s.get("ok") and (include_stale or not s.get("stale"))}
    for k, votes in (doc.get("verdicts") or {}).items():
        v = {n: op for n, op in votes.items() if n in active}
        doc["show_counts"][k] = sum(1 for op in v.values() if op == "Show")
        doc["hide_counts"][k] = sum(1 for op in v.values() if op == "Hide")
        doc["show_families"][k] = len({fam_of.get(n, n) for n, op in v.items() if op == "Show"})


def collect_references(cfg: dict, offline: bool = False) -> dict:
    """拉取全部在线参考过滤器并生成共识快照 data/reference_filters.json。"""
    rc = cfg.get("reference_check", {})
    sources = rc.get("sources") or DEFAULT_SOURCES
    stale_days = int(rc.get("stale_days", 180))
    include_stale = bool(rc.get("include_stale", False))
    doc = {"generated_at": now_iso(), "sources": {}, "verdicts": {},
           "show_counts": {}, "hide_counts": {}, "show_families": {},
           "stale_days": stale_days, "include_stale": include_stale}
    cache = load_json_file(DATA / "reference_filters.json") if (DATA / "reference_filters.json").exists() else {}
    cached_verdicts = cache.get("verdicts") or {}

    # 活跃度检查：仅云端 Actions（有 GITHUB_TOKEN）查 GitHub API，10 次请求；
    # 本机无令牌则沿用云端快照里的 repos 元数据，不占匿名配额、不误判 stale
    if offline or not os.environ.get("GITHUB_TOKEN"):
        fresh = dict(cache.get("repos") or {})
    else:
        fresh = repo_freshness(
            {s.get("repo") for s in sources if s.get("repo")}, stale_days)
    doc["repos"] = fresh

    for s in sources:
        name = s["name"]
        repo = s.get("repo") or ""
        info = fresh.get(repo, {})
        stale = bool(info.get("stale", False))
        try:
            if offline:
                prev = cached_verdicts.get(name)
                if prev is None:
                    raise RuntimeError("离线且无本地缓存")
                verdicts = prev
            else:
                text = fetch_text(s["url"], s.get("kind", "text"))
                verdicts = parse_verdicts(text)
            doc["sources"][name] = {"ok": True, "bases": len(verdicts),
                                    "family": s.get("family") or name,
                                    "repo": repo, "stale": stale,
                                    "pushed_at": info.get("pushed_at", ""),
                                    "kind": s.get("kind", "text"),
                                    "at": now_iso(), "url": s["url"]}
            for k, op in verdicts.items():
                doc["verdicts"].setdefault(k, {})[name] = op
        except Exception as e:
            doc["sources"][name] = {"ok": False, "error": str(e)[:140],
                                    "family": s.get("family") or name,
                                    "repo": repo, "stale": stale,
                                    "pushed_at": info.get("pushed_at", ""),
                                    "kind": s.get("kind", "text"),
                                    "at": now_iso(), "url": s["url"]}
    recompute_counts(doc, include_stale)
    return doc


def compare(cfg: dict, cur: dict, doc: dict | None) -> dict:
    """对比本地决策与参考共识，返回风险项（仅统计正常且未停更的源）。"""
    rc = cfg.get("reference_check", {})
    min_show = int(rc.get("min_show_votes", 3))
    min_families = int(rc.get("min_show_families", 2))
    min_ok = int(rc.get("min_ok_sources", 3))
    include_stale = bool(rc.get("include_stale", False))
    doc = doc or {}
    src = doc.get("sources") or {}
    active = [n for n, s in src.items()
              if s.get("ok") and (include_stale or not s.get("stale"))]
    stale = [n for n, s in src.items() if s.get("ok") and s.get("stale")]
    risks, info = [], []
    if len(active) < min_ok:
        return {"ok_sources": active, "stale_sources": stale, "ok_families": [],
                "min_show_votes": min_show, "min_show_families": min_families,
                "degraded": True, "risks": [], "info": [],
                "generated_at": doc.get("generated_at"),
                "note": f"活跃参考源 {len(active)} < {min_ok}，跳过共识比对"}
    fam_of = {n: (s.get("family") or n) for n, s in src.items()}
    verdicts = doc.get("verdicts") or {}
    show_counts = doc.get("show_counts") or {}
    hide_counts = doc.get("hide_counts") or {}
    show_families = doc.get("show_families") or {}
    for bt, d in cur["decisions"].items():
        k = norm(bt)
        sv = show_counts.get(k, 0)
        hv = hide_counts.get(k, 0)
        voters = [n for n, op in (verdicts.get(k) or {}).items() if n in set(active) and op == "Show"]
        fams = sorted({fam_of.get(n, n) for n in voters})
        if d["decision"] == "Hide" and sv >= min_show and len(fams) >= min_families:
            risks.append({"base": bt, "zh": d["zh"], "category": d["category"],
                          "price_ex": d["price_ex"], "source": d["source"],
                          "listings": d["listings"], "reason": d["reason"],
                          "show_votes": sv, "hide_votes": hv,
                          "show_families": len(fams), "families": fams,
                          "show_sources": voters})
        elif d["decision"] == "Show" and hv >= min_show:
            info.append({"base": bt, "zh": d["zh"],
                         "show_votes": sv, "hide_votes": hv})
    risks.sort(key=lambda x: (-x["show_families"], -x["show_votes"], x["base"]))
    return {"ok_sources": active, "stale_sources": stale,
            "ok_families": sorted({fam_of.get(n, n) for n in active}),
            "min_show_votes": min_show, "min_show_families": min_families,
            "degraded": False, "risks": risks, "info": info,
            "generated_at": doc.get("generated_at"), "note": ""}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=str(ROOT / "config.json"))
    ap.add_argument("--out", default=str(DATA / "reference_filters.json"))
    ap.add_argument("--offline", action="store_true")
    args = ap.parse_args()
    cfg = load_json_file(Path(args.config))
    doc = collect_references(cfg, offline=args.offline)
    atomic_write(Path(args.out), json.dumps(doc, ensure_ascii=False, separators=(",", ":")))
    ok = [n for n, s in doc["sources"].items() if s["ok"]]
    act = [n for n in ok if not doc["sources"][n].get("stale")]
    fams = {doc["sources"][n].get("family", n) for n in act}
    print(f"参考过滤器: {len(ok)}/{len(doc['sources'])} 拉取成功, "
          f"活跃 {len(act)} 份 / {len(fams)} 族, 覆盖 {len(doc['verdicts'])} 个 BaseType")
    for n, s in doc["sources"].items():
        flag = "STALE" if s.get("stale") else "ACTIVE"
        print(f"  {flag:6s} {n:30s} ok={s['ok']} bases={s.get('bases', 0)} "
              f"pushed={str(s.get('pushed_at',''))[:10]} {s.get('error', '')[:60]}")


if __name__ == "__main__":
    main()
