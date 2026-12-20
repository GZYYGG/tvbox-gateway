#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
候选源批量预检（check_candidates.py）
=========================================================
discover.py 产出的 candidates.json 只是「候选池」，本脚本批量验证后给出
推荐入池清单（人工确认后才挪进 config/sources.yaml）。

每个候选：拉取（走多线路镜像）→ 按 kind 解析 → 抽样实播探测 → 打分
  打分 = 存活率(0-1) × 0.7 + 规模分(0-1) × 0.3
输出：
  candidates_checked.json（全量明细）
  推荐入池清单.md（可入池的 top 候选，已排除与现有源池重复的）
用法：python check_candidates.py [--timeout 8] [--concurrency 16] [--sample 2]
=========================================================
"""
import argparse
import concurrent.futures as cf
import json
import time
import urllib.parse
from pathlib import Path

import yaml

from sync import (fetch_with_mirrors, text_of, strip_json_comments, parse_tvbox,
                  parse_m3u, parse_txt_live, probe_live_stream, probe_live_list)


def load_sources_urls(path: Path) -> set[str]:
    cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return {str(s.get("url", "")).strip() for s in cfg.get("sources", [])}


def check_one(cand: dict, timeout: float, sample: int) -> dict:
    url = cand["url"]
    out = {"url": url, "kind": cand.get("kind"), "stars": cand.get("stars", 0),
           "repos": cand.get("repos", []), "status": "unknown", "entries": 0,
           "alive": 0, "probed": 0, "score": 0.0, "note": ""}
    # 关键修复：候选 URL 可能含中文未编码，urllib 会拒绝 → 先百分号编码再请求
    req_url = urllib.parse.quote(url, safe=":/?&=#%+@[]!$&'()*,;~") if any(ord(ch) > 127 for ch in url) else url
    ok, body, final, err = fetch_with_mirrors(req_url, timeout)
    if not ok:
        out["status"] = "fetch-fail"
        out["note"] = err[:60]
        return out
    text = text_of(body)
    kind = cand.get("kind") or ("m3u" if ".m3u" in url else "")

    if kind == "tvbox" or text.lstrip().startswith("{"):
        try:
            payload = json.loads(strip_json_comments(text))
        except json.JSONDecodeError:
            out["status"] = "invalid-json"
            return out
        sites, parses, lives, spider = parse_tvbox(payload)
        out["entries"] = len(sites) + len(lives)
        out["note"] = f"sites={len(sites)} lives={len(lives)}"
        if not sites and not lives:
            out["status"] = "empty"
            return out
        out["status"] = "parsed"
        # 抽样直播探测
        probed = 0
        items = lives[:sample] if lives else []
        if items:
            h = probe_live_list(lives, timeout, sample)
            out["alive"] = int(h.get("alive", 0) or 0)
            out["probed"] = int(h.get("checked", 0) or 0)
        out["score"] = round((out["alive"] / max(out["probed"], 1)) * 0.7 +
                             min(out["entries"] / 200, 1) * 0.3, 3)
        return out

    # m3u / txt 直播列表
    items = parse_m3u(text) if ("#EXTM3U" in text or ".m3u" in url.lower()) else parse_txt_live(text)
    out["entries"] = len(items)
    if not items:
        out["status"] = "empty"
        return out
    http_items = [it for it in items if str(it.get("url", "")).startswith("http")][:sample]
    alive = 0
    for it in http_items:
        if probe_live_stream(it["url"], timeout):
            alive += 1
    out["alive"], out["probed"] = alive, len(http_items)
    out["status"] = "parsed"
    out["score"] = round((alive / max(len(http_items), 1)) * 0.7 +
                         min(out["entries"] / 200, 1) * 0.3, 3)
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="候选源批量预检")
    ap.add_argument("--in", dest="inp", default="candidates.json")
    ap.add_argument("--out", default="candidates_checked.json")
    ap.add_argument("--sources", default="config/sources.yaml")
    ap.add_argument("--timeout", type=float, default=8.0)
    ap.add_argument("--concurrency", type=int, default=16)
    ap.add_argument("--sample", type=int, default=2)
    ap.add_argument("--fast-recheck", action="store_true", help="对高分候选再做测速")
    args = ap.parse_args()

    cands = json.load(open(args.inp, encoding="utf-8")).get("candidates", [])
    have = load_sources_urls(Path(args.sources))
    print(f"== 候选池预检：{len(cands)} 候选，并发 {args.concurrency} ==")

    t0 = time.monotonic()
    results = []
    with cf.ThreadPoolExecutor(max_workers=args.concurrency) as ex:
        futs = [ex.submit(check_one, c, args.timeout, args.sample) for c in cands]
        done = 0
        for f in cf.as_completed(futs):
            results.append(f.result())
            done += 1
            if done % 20 == 0 or done == len(futs):
                ok_n = sum(1 for r in results if r["status"] == "parsed")
                print(f"   ... 已检 {done}/{len(futs)}  parsed={ok_n}")

    for r in results:
        r["dup_of_pool"] = r["url"] in have

    results.sort(key=lambda r: -r["score"])
    Path(args.out).write_text(json.dumps({
        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "total": len(results),
        "parsed": sum(1 for r in results if r["status"] == "parsed"),
        "candidates": results,
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    # 推荐清单 markdown
    seen_repo = set()
    recs = []
    for r in results:
        if r["status"] != "parsed" or r["dup_of_pool"]:
            continue
        if r["probed"] < 1 or r["alive"] <= 0 or r["entries"] < 10:
            continue
        repo = (r["repos"] or [""])[0]
        if repo in seen_repo:
            continue
        seen_repo.add(repo)
        recs.append(r)

    print(f"\n== 预检完成（{time.monotonic() - t0:.0f}s）==")
    print(f"   解析成功 {sum(1 for r in results if r['status'] == 'parsed')}/{len(results)}")
    print(f"   推荐入池 {len(recs)} 个（已去重、排除现有池） → {args.out}")
    for r in recs[:15]:
        print(f"   [{r['score']:.2f}] {r['alive']}/{r['probed']} 存活  {r['entries']:>4} 条  {r['url'][:78]}")

    # 写 markdown
    lines = ["# 候选源推荐入池清单", "",
             f"> 预检时间：{time.strftime('%Y-%m-%d %H:%M')}　预检 {len(results)} 个候选，解析成功 "
             f"{sum(1 for r in results if r['status'] == 'parsed')}，推荐入池 {len(recs)}",
             "> 口径：存活率×0.7 + 规模×0.3；每条候选抽样 2 条实播探测。确认后复制 `url` 到 `config/sources.yaml`。", "",
             "| 评分 | 存活 | 条数 | 地址 |", "|---|---|---|---|"]
    for r in recs[:30]:
        lines.append(f"| {r['score']:.2f} | {r['alive']}/{r['probed']} | {r['entries']} | `{r['url']}` |")
    lines += ["", "## 需留意（未通过但解析成功）", "", "见 `candidates_checked.json` 明细。"]
    Path("推荐入池清单.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())