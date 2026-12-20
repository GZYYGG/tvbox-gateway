#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
分片测速（speedtest.py）
=========================================================
目的：区分"源服务器慢"与"用户网络慢"，并产出只含快源的 tvbox-fast.json。

方法（对 verify_report 中通过预验收的 CMS 站点）：
  1. S1 列表 → S2 详情 → 解析真实播放地址（m3u8 优先）
  2. 下载 m3u8 索引 → 解析第一个媒体分片（master playlist 递归一层）
  3. 分片 ranged 下载（≤1MB / ≤8s）→ 计算吞吐 KB/s
  4. 分级：fast ≥300KB/s / mid 100-300 / slow <100 / unreachable

直播：对 live.json 每个 live 组拉列表 → 测第一个频道分片吞吐。
输出：dist/speed_report.json + dist/tvbox-fast.json + dist/live-fast.json
用法：python speedtest.py [--timeout 8] [--concurrency 8]
=========================================================
"""
import argparse
import concurrent.futures as cf
import json
import re
import time
import urllib.parse
from pathlib import Path

from verify_dist import http_get, parse_first_play

SPEED_FAST = 300      # KB/s
SPEED_MIN = 100       # KB/s，低于此不进 fast 版
PIECE_LIMIT = 1 * 1024 * 1024       # 分片最多下载 1MB
MAX_LIVE_GROUPS = 0                 # 0 = 全量测速（1270+ 组）；>0 时只测前 N 组
M3U_LIST_LIMIT = 256 * 1024         # 直播列表文件下载上限


def grade(kbps: float) -> str:
    if kbps >= SPEED_FAST:
        return "fast"
    if kbps >= SPEED_MIN:
        return "mid"
    return "slow"


def measure_url(url: str, timeout: float) -> dict:
    """对单个媒体 URL 测吞吐。返回 {'kbps': float, 'status': str, 'detail': str}。"""
    # 1) m3u8 索引（可能是 master playlist，递归一层）
    target = url
    for _ in range(2):
        st, hd, body = http_get(target, timeout, max_bytes=256 * 1024)
        if st not in (200, 206):
            return {"kbps": 0.0, "status": "unreachable", "detail": f"http {st}"}
        text = body.decode("utf-8", "replace")
        if "#EXTM3U" not in text and not target.lower().endswith((".ts", ".mp4", ".flv")):
            return {"kbps": 0.0, "status": "unreachable", "detail": "非 m3u8/媒体"}
        if "#EXTM3U" in text:
            lines = [l.strip() for l in text.splitlines() if l.strip() and not l.startswith("#")]
            if not lines:
                return {"kbps": 0.0, "status": "unreachable", "detail": "m3u8 无分片"}
            nxt = lines[0]
            if nxt.lower().endswith(".m3u8"):
                target = urllib.parse.urljoin(target, nxt)
                continue  # master → media playlist
            target = urllib.parse.urljoin(target, nxt)
            break
        else:
            target = urllib.parse.urljoin(target, lines[0] if (lines := [l.strip() for l in text.splitlines() if l.strip()]) else target)
            break

    # 2) 分片测速：ranged 下载，计时
    t0 = time.monotonic()
    st, hd, body = http_get(target, timeout, max_bytes=PIECE_LIMIT)
    dt = time.monotonic() - t0
    if st not in (200, 206) or not body:
        return {"kbps": 0.0, "status": "unreachable", "detail": f"分片 http {st}"}
    kbps = len(body) / 1024.0 / max(dt, 0.001)
    return {"kbps": round(kbps, 1), "status": grade(kbps), "detail": f"{len(body)//1024}KB/{dt:.2f}s"}


def speed_cms(site: dict, timeout: float) -> dict:
    """对一个通过预验收的 CMS 站点做分片测速。"""
    api = str(site.get("api") or "")
    key = str(site.get("key") or "")
    name = str(site.get("name") or "")
    base = api.split("?")[0].rstrip("?&/")

    def result(kbps, status, detail):
        return {"key": key, "name": name[:24], "api": api[:80], "kbps": kbps, "status": status, "detail": detail}

    st, _, body = http_get(f"{base}?ac=videolist&pg=1", timeout, max_bytes=512 * 1024)
    if st not in (200, 206):
        return result(0.0, "unreachable", f"S1 http {st}")
    try:
        items = json.loads(body.decode("utf-8", "replace")).get("list") or []
    except json.JSONDecodeError:
        return result(0.0, "unreachable", "S1 JSON 失败")
    if not items:
        return result(0.0, "unreachable", "S1 空")
    vid = items[0].get("vod_id")
    st, _, body = http_get(f"{base}?ac=videolist&ids={vid}", timeout, max_bytes=1024 * 1024)
    play = None
    if st in (200, 206):
        try:
            v = (json.loads(body.decode("utf-8", "replace")).get("list") or [{}])[0]
            play = parse_first_play(str(v.get("vod_play_url") or ""))
        except Exception:
            play = None
    if not play:
        return result(0.0, "noplay", "详情未取到播放地址")
    if not play.lower().startswith("http"):
        return result(0.0, "noplay", f"非 http 播放地址: {play[:30]}")
    m = measure_url(play, timeout)
    return result(m["kbps"], m["status"], m["detail"])


def speed_live_group(group: dict, timeout: float) -> dict:
    """对一个直播组：拉列表 → 测第一个频道分片吞吐。"""
    name = str(group.get("name") or "")[:24]
    url = str(group.get("url") or "")
    if not url.startswith("http"):
        return {"name": name, "url": url[:80], "kbps": 0.0, "status": "skip", "detail": "非 http"}
    st, _, body = http_get(url, timeout, max_bytes=M3U_LIST_LIMIT)
    if st not in (200, 206):
        return {"name": name, "url": url[:80], "kbps": 0.0, "status": "dead", "detail": f"列表 http {st}"}
    text = body.decode("utf-8", "replace")
    # 取第一个 http 频道地址（m3u: #EXTINF 后的行；txt: 名称,url）
    cand = None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#") or not line:
            continue
        if "," in line and not line.startswith("#"):
            tail = line.split(",")[-1].strip()
            if tail.startswith("http"):
                cand = tail
                break
        elif line.startswith("http"):
            cand = line
            break
    if not cand:
        return {"name": name, "url": url[:80], "kbps": 0.0, "status": "dead", "detail": "列表无频道"}
    m = measure_url(cand, timeout)
    return {"name": name, "url": url[:80], "kbps": m["kbps"], "status": m["status"], "detail": m["detail"]}


def main() -> int:
    ap = argparse.ArgumentParser(description="分片测速")
    ap.add_argument("--timeout", type=float, default=8.0)
    ap.add_argument("--concurrency", type=int, default=8)
    ap.add_argument("--max-live-groups", type=int, default=0, help="0=全量直播组测速")
    ap.add_argument("--report", default="dist/verify_report.json")
    ap.add_argument("--verified", default="dist/tvbox-verified.json")
    ap.add_argument("--live", default="dist/live.json")
    ap.add_argument("--out", default="dist")
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    t_start = time.monotonic()
    print("== 分片测速 ==")

    # ---------- 点播 ----------
    rep = json.load(open(args.report, encoding="utf-8"))
    ok_sites_map = {c["key"]: c for c in rep["cms_results"] if c["status"].startswith("ok")}
    verified = json.load(open(args.verified, encoding="utf-8"))
    cms_sites = [s for s in verified["sites"] if not (str(s.get("type")) == "3" or str(s.get("api", "")).startswith("csp_"))]
    print(f"   待测 CMS 站点 {len(cms_sites)}（预验收通过者）")

    cms_results = []
    with cf.ThreadPoolExecutor(max_workers=args.concurrency) as ex:
        futs = {ex.submit(speed_cms, s, args.timeout): s for s in cms_sites}
        done = 0
        for fut in cf.as_completed(futs):
            cms_results.append(fut.result())
            done += 1
            if done % 10 == 0 or done == len(futs):
                fast_n = sum(1 for r in cms_results if r["status"] == "fast")
                print(f"   ... 已测 {done}/{len(futs)}  fast={fast_n}")

    fast_keys = {r["key"] for r in cms_results if r["status"] in ("fast", "mid")}
    fast_only = {r["key"] for r in cms_results if r["status"] == "fast"}

    # ---------- 直播 ----------
    lives = json.load(open(args.live, encoding="utf-8"))["lives"]
    sample = lives[:args.max_live_groups] if args.max_live_groups > 0 else lives
    print(f"   待测直播组 {len(sample)}/{len(lives)}")
    live_results = []
    with cf.ThreadPoolExecutor(max_workers=args.concurrency) as ex:
        futs = {ex.submit(speed_live_group, g, args.timeout): g for g in sample}
        done = 0
        for fut in cf.as_completed(futs):
            live_results.append(fut.result())
            done += 1
            if done % 50 == 0 or done == len(futs):
                ok_n = sum(1 for r in live_results if r["status"] in ("fast", "mid"))
                print(f"   ... 已测 {done}/{len(futs)}  fast/mid={ok_n}")

    live_keep = {r["url"] for r in live_results if r["status"] in ("fast", "mid")}

    # ---------- 产出 ----------
    fast_sites = [s for s in verified["sites"]
                  if (str(s.get("type")) == "3" or str(s.get("api", "")).startswith("csp_"))
                  or str(s.get("key")) in fast_keys]
    fast_lives = [g for g in lives if str(g.get("url", "")) in live_keep]
    fast_doc = {"sites": fast_sites, "parses": verified.get("parses", []),
                "lives": fast_lives, "flags": verified.get("flags", [])}

    (out / "tvbox-fast.json").write_text(json.dumps(fast_doc, ensure_ascii=False, indent=2), encoding="utf-8")
    (out / "speed_report.json").write_text(json.dumps({
        "measured_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "thresholds": {"fast": SPEED_FAST, "min": SPEED_MIN},
        "cms": sorted(cms_results, key=lambda r: -r["kbps"]),
        "live": sorted(live_results, key=lambda r: -r["kbps"]),
        "summary": {
            "cms_total": len(cms_results),
            "cms_fast": len(fast_only),
            "cms_keep": len(fast_keys),
            "live_total": len(live_results),
            "live_keep": len(fast_lives),
        },
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    s = json.load(open(out / "speed_report.json", encoding="utf-8"))["summary"]
    print(f"\n== 测速完成（{time.monotonic() - t_start:.0f}s）==")
    print(f"   CMS: {s['cms_total']} 测速，fast {s['cms_fast']}，进 fast 版 {s['cms_keep']}")
    print(f"   直播: {s['live_total']} 测速，进 fast 版 {s['live_keep']} 组")
    print(f"   产物: dist/tvbox-fast.json（{len(fast_sites)} 站点 + {len(fast_lives)} 直播组）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
