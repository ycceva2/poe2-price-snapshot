"""云端查价快照的下发与校验（本地侧）。

两种用法：
  1) GitHub Actions 云端校验：python cloud_sync.py --check data/prices.json
  2) 本机每日拉取：           python cloud_sync.py
     从 config.json 的 cloud.prices_url 下载云端 prices.json → 闸门校验 →
     原子写入本地 data/prices.json → 交给 runner 做规则试算 / 审批 / 落盘。
     下载或校验失败时 fail-open：保留本地上一版快照，不因坏数据 Hide 任何物品。
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import sys
import traceback
import urllib.request
from pathlib import Path

from collector import atomic_write, load_json_file, now_iso

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"
CLOUD_STATUS = DATA / "cloud_status.json"


def validate_snapshot(snap: dict, cfg: dict) -> tuple[bool, list[str]]:
    """校验云端快照结构、规模、新鲜度与可用源数量。"""
    reasons: list[str] = []
    if not isinstance(snap, dict):
        return False, ["快照不是 JSON 对象"]
    c = cfg.get("cloud", {})
    min_rows = int(c.get("min_rows", 1500))
    min_ok = int(c.get("min_ok_sources", 2))
    max_age = float(c.get("max_age_hours", 36))

    items = snap.get("items")
    if not isinstance(items, dict) or not items:
        return False, ["快照缺少 items 字段"]
    count = int(snap.get("count") or len(items))
    if count < min_rows:
        reasons.append(f"有价条目 {count} < 下限 {min_rows}")

    sources = snap.get("sources") or {}
    ok_src = [k for k, v in sources.items() if isinstance(v, dict) and v.get("ok")]
    if len(ok_src) < min_ok:
        reasons.append(f"正常数据源 {len(ok_src)} < 下限 {min_ok}")
    for name in c.get("required_sources", []):
        if not (sources.get(name) or {}).get("ok"):
            reasons.append(f"关键源 {name} 不可用（可能丢失底子价）")

    ts = snap.get("generated_at") or ""
    try:
        t = dt.datetime.fromisoformat(ts)
        if t.tzinfo is None:
            t = t.astimezone()
        age_h = (dt.datetime.now().astimezone() - t).total_seconds() / 3600
        if age_h > max_age:
            reasons.append(f"快照已过期 {age_h:.1f}h > {max_age}h")
        elif age_h < -1:
            reasons.append("快照时间戳在未来")
    except Exception:
        reasons.append("generated_at 缺失或格式错误")

    return (not reasons), reasons


def fetch_bytes(url: str, timeout: int = 30, token: str = "", retries: int = 2) -> bytes:
    headers = {"User-Agent": UA, "Accept": "application/json,text/plain"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    import time
    last = None
    for i in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:
            last = e
            if i < retries:
                time.sleep(1.0 * (i + 1))
    raise last


def decode_github_contents(raw: bytes, token: str = "", timeout: int = 30) -> bytes:
    """api.github.com /contents/... 返回 base64 content；>1MB 时回退到 Git Blob API。"""
    import base64
    obj = json.loads(raw.decode("utf-8"))
    if obj.get("encoding") == "base64" and obj.get("content"):
        return base64.b64decode(obj["content"])
    blob_url = obj.get("git_url") or ""
    if "/git/blobs/" not in blob_url and "/git/blobs/" in (obj.get("url") or ""):
        blob_url = obj["url"]
    if "/git/blobs/" in blob_url:
        b = json.loads(fetch_bytes(blob_url, timeout, token).decode("utf-8"))
        return base64.b64decode(b["content"])
    raise ValueError("GitHub Contents 响应无 content 且无 blob url（文件可能过大）")


def load_deploy_token() -> str:
    p = ROOT / "cloud_deploy.json"
    if not p.exists():
        return ""
    try:
        return str(json.loads(p.read_text(encoding="utf-8")).get("token") or "").strip()
    except Exception:
        return ""


def pull(cfg_path: Path, dry_run: bool = False) -> dict:
    cfg = load_json_file(cfg_path)
    cloud = cfg.get("cloud", {})
    url = str(cloud.get("prices_url") or "").strip()
    timeout = int(cloud.get("timeout", 30))
    token = str(cloud.get("token") or "").strip() or load_deploy_token()
    status = {"at": now_iso(), "url": url, "ok": False, "reasons": [], "downloaded": False}

    if not url or "<YOUR_" in url:
        status["reasons"] = ["未配置 cloud.prices_url（云端仓库 raw 或 API 链接）"]
    else:
        try:
            raw = fetch_bytes(url, timeout, token)
            if "api.github.com" in url and "/contents/" in url:
                raw = decode_github_contents(raw, token, timeout)
            sha_url = str(cloud.get("sha256_url") or "").strip()
            if sha_url:
                want = fetch_bytes(sha_url, timeout, token).decode("utf-8").strip().split()[0].lower()
                got = hashlib.sha256(raw).hexdigest()
                if want != got:
                    raise ValueError(f"SHA256 不匹配: expected {want[:12]}, got {got[:12]}")
            snap = json.loads(raw.decode("utf-8"))
            ok, reasons = validate_snapshot(snap, cfg)
            status["count"] = int(snap.get("count") or len(snap.get("items", {})))
            status["snapshot_at"] = snap.get("generated_at")
            status["downloaded"] = True
            if ok:
                status["ok"] = True
                if not dry_run:
                    atomic_write(DATA / "prices.json", raw.decode("utf-8"))
                    status["written"] = True
                    # 一并拉取云端参考过滤器共识快照；失败保留本地上一版，不影响价格链路
                    ref_url = url.replace("/contents/data/prices.json",
                                          "/contents/data/reference_filters.json")
                    if ref_url != url:
                        try:
                            ref_raw = fetch_bytes(ref_url, timeout, token)
                            if "api.github.com" in ref_url and "/contents/" in ref_url:
                                ref_raw = decode_github_contents(ref_raw, token, timeout)
                            ref_doc = json.loads(ref_raw.decode("utf-8"))
                            if isinstance(ref_doc, dict) and ref_doc.get("verdicts"):
                                # 纯在线参考快照：云端每日更新，本地直接采用，不再叠加本机文件
                                atomic_write(DATA / "reference_filters.json",
                                             json.dumps(ref_doc, ensure_ascii=False, separators=(",", ":")))
                                status["reference_ok_sources"] = sum(
                                    1 for v in (ref_doc.get("sources") or {}).values()
                                    if v.get("ok") and not v.get("stale"))
                                status["reference_families"] = len({
                                    v.get("family") for v in (ref_doc.get("sources") or {}).values()
                                    if v.get("ok") and not v.get("stale")})
                        except Exception:
                            pass
            else:
                status["reasons"] = reasons
        except Exception as e:
            status["reasons"] = [f"下载/解析失败: {str(e)[:180]}"]

    atomic_write(CLOUD_STATUS, json.dumps(status, ensure_ascii=False, indent=2))

    if dry_run or not cloud.get("enabled", False):
        return status

    # 用刚拉取（或沿用本地）的快照做试算与闸门，不再本机重复打六源
    import runner
    report = runner.run(cfg_path, snap=load_json_file(DATA / "prices.json"))
    report["cloud"] = status
    atomic_write(runner.REPORT, json.dumps(report, ensure_ascii=False, indent=2))
    print(json.dumps(report, ensure_ascii=False))
    return status


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", metavar="FILE", help="校验本地快照文件（供 GitHub Actions 使用）")
    ap.add_argument("--config", default=str(ROOT / "config.json"))
    ap.add_argument("--dry-run", action="store_true", help="仅检查云端快照，不写入本地")
    args = ap.parse_args()
    cfg = load_json_file(Path(args.config))
    if args.check:
        snap = load_json_file(Path(args.check))
        ok, reasons = validate_snapshot(snap, cfg)
        print(f"snapshot check: {'OK' if ok else 'FAILED'} count={snap.get('count')} "
              f"sources={len([v for v in (snap.get('sources') or {}).values() if v.get('ok')])}")
        if reasons:
            print("  reasons: " + "; ".join(reasons))
        sys.exit(0 if ok else 1)
    try:
        st = pull(Path(args.config), dry_run=args.dry_run)
        print(json.dumps(st, ensure_ascii=False))
        if not st["ok"]:
            print("cloud pull failed, kept local snapshot (fail-open)", file=sys.stderr)
    except Exception:
        traceback.print_exc()
        raise


if __name__ == "__main__":
    main()
