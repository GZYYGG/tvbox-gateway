#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
GitHub 源自动发现（对应需求中的「自动扒 GitHub 源」）
=========================================================
思路：
  1. 用 GitHub Search API 按关键词/主题搜索仓库（按更新时间排序）
  2. 拉取仓库 README，提取其中的订阅链接（raw json / m3u / txt）
  3. 记录来源仓库的 star 数与更新时间作为信誉分
  4. 输出 candidates.json —— 只作为「候选池」，不直接进入线上源池

安全设计：
  自动发现的结果不会自动并入 config/sources.yaml，
  必须人工确认后挪进去。避免被恶意/垃圾仓库污染线上订阅。
=========================================================
用法：
  python discover.py                       # 默认输出 candidates.json
  python discover.py --queries tvbox,iptv  # 自定义搜索词
  GITHUB_TOKEN=ghp_xxx python discover.py  # 提高 API 限额（推荐）
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta
from pathlib import Path

UA = "tvbox-gateway-discover/1.0"
CST = timezone(timedelta(hours=8))

DEFAULT_QUERIES = [
    "tvbox 配置",
    "tvbox config",
    "tvbox 接口",
    "iptv 直播源",
    "iptv m3u8 直播源",
    "drpy 源",
]

# 提取订阅链接的正则（README 中的行内代码、代码块、裸链接都能覆盖）
LINK_RE = re.compile(
    r"https://(?:raw\.githubusercontent\.com|gh-proxy\.com|ghproxy\.net|cdn\.jsdelivr\.net|"
    r"fastly\.jsdelivr\.net|github\.com/[^/\s]+/[^/\s]+/(?:blob|raw)/)"
    r"[^\s\"'<>)\]]+?\.(?:json|m3u|m3u8|txt)"
)


def api_get(url: str, token: str | None, timeout: float = 20) -> tuple[int, bytes]:
    headers = {"User-Agent": UA, "Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, b""
    except Exception:
        return 0, b""


def search_repos(query: str, token: str | None, per_page: int = 30, sort: str = "stars") -> list[dict]:
    q = urllib.parse.quote(f"{query} in:name,description,readme")
    url = f"https://api.github.com/search/repositories?q={q}&sort={sort}&order=desc&per_page={per_page}"
    status, body = api_get(url, token)
    if status != 200:
        print(f"  ! 搜索失败 [{query}] HTTP {status}", file=sys.stderr)
        return []
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        return []
    items = []
    for it in data.get("items") or []:
        items.append({
            "full_name": it.get("full_name"),
            "stars": it.get("stargazers_count", 0),
            "pushed_at": it.get("pushed_at"),
            "default_branch": it.get("default_branch", "main"),
            "description": (it.get("description") or "")[:120],
            "archived": it.get("archived", False),
        })
    return items


def fetch_raw(url: str, token: str | None, timeout: float = 20) -> bytes:
    """拉取 raw 文件，带镜像回退（国内 raw 直连不稳定）。"""
    candidates = [url]
    if url.startswith("https://raw.githubusercontent.com/"):
        for p in ("https://gh-proxy.com/", "https://ghproxy.net/", "https://gh-proxy.org/"):
            candidates.append(p + url)
        m = re.match(r"https://raw\.githubusercontent\.com/([^/]+)/([^/]+)/([^/]+)/(.+)", url)
        if m:
            candidates.append(f"https://fastly.jsdelivr.net/gh/{m.group(1)}/{m.group(2)}@{m.group(3)}/{m.group(4)}")
    for cand in candidates:
        status, body = api_get(cand, token, timeout)
        if status == 200 and body:
            return body
    return b""


def readme_links(repo: dict, token: str | None) -> list[str]:
    """读取 README 并提取订阅链接。"""
    branch = repo.get("default_branch") or "main"
    candidates = [f"README.md", "README.MD", "readme.md"]
    found: list[str] = []
    for name in candidates:
        url = f"https://api.github.com/repos/{repo['full_name']}/contents/{name}?ref={branch}"
        status, body = api_get(url, token)
        if status != 200:
            continue
        try:
            meta = json.loads(body)
        except json.JSONDecodeError:
            continue
        raw_url = meta.get("download_url")
        if not raw_url:
            continue
        status2, rb = 200, fetch_raw(raw_url, token)
        if not rb:
            continue
        text = rb.decode("utf-8", errors="replace")
        for m in LINK_RE.findall(text):
            link = m.rstrip(".,;")
            found.append(link)
        break
    # 去重保序
    seen, out = set(), []
    for l in found:
        if l not in seen:
            seen.add(l)
            out.append(l)
    return out


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

    ap = argparse.ArgumentParser(description="GitHub 源自动发现")
    ap.add_argument("--queries", help="逗号分隔的搜索词")
    ap.add_argument("--seeds", help="逗号分隔的种子仓库（如 qist/tvbox），直接扫 README")
    ap.add_argument("--out", default="candidates.json")
    ap.add_argument("--per-page", type=int, default=30)
    ap.add_argument("--max-repos", type=int, default=60)
    ap.add_argument("--min-stars", type=int, default=200, help="低于该星数的仓库不采集，降低噪音")
    args = ap.parse_args()

    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    queries = [q.strip() for q in (args.queries.split(",") if args.queries else DEFAULT_QUERIES) if q.strip()]

    print(f"== GitHub 源发现 · {len(queries)} 个查询 · token={'是' if token else '否(限速 10 次/分钟)'} ==")

    # 1) 搜索并合并仓库（stars + updated 两种排序互补：权威 vs 新鲜）
    repos: dict[str, dict] = {}
    for q in queries:
        for sort in ("stars", "updated"):
            items = search_repos(q, token, args.per_page, sort)
            for it in items:
                if not it["full_name"] or it["archived"]:
                    continue
                if it["stars"] < args.min_stars:
                    continue
                repos.setdefault(it["full_name"], it)
        print(f"  · {q:<22} 累计 {len(repos):>2} 个候选仓库")
        time.sleep(1.2)  # 温和限速

    # 1.5) 种子仓库（人工指定，优先级最高）
    for seed in (args.seeds.split(",") if args.seeds else []):
        seed = seed.strip()
        if not seed or seed in repos:
            continue
        status, body = api_get(f"https://api.github.com/repos/{seed}", token)
        if status == 200:
            d = json.loads(body)
            repos[seed] = {
                "full_name": seed,
                "stars": d.get("stargazers_count", 0),
                "pushed_at": d.get("pushed_at"),
                "default_branch": d.get("default_branch", "main"),
                "description": (d.get("description") or "")[:120],
                "archived": d.get("archived", False),
            }
        else:
            print(f"  ! 种子仓库不可达: {seed} HTTP {status}", file=sys.stderr)

    ranked = sorted(repos.values(), key=lambda r: (-r["stars"], r["full_name"]))[: args.max_repos]
    print(f"  待扫描仓库: {len(ranked)}")

    # 2) 提取 README 中的订阅链接
    entries: dict[str, dict] = {}
    for repo in ranked:
        links = readme_links(repo, token)
        if not links:
            continue
        print(f"  + {repo['full_name']:<40} {repo['stars']:>6}★  -> {len(links)} 个链接")
        for link in links:
            kind = "m3u" if link.endswith((".m3u", ".m3u8")) else ("txt" if link.endswith(".txt") else "tvbox")
            item = entries.setdefault(link, {
                "url": link,
                "kind": kind,
                "repos": [],
                "stars": 0,
                "last_pushed": "",
            })
            if repo["full_name"] not in item["repos"]:
                item["repos"].append(repo["full_name"])
            item["stars"] = max(item["stars"], repo["stars"])
            item["last_pushed"] = max(item["last_pushed"], repo.get("pushed_at") or "")
        time.sleep(0.4)

    output = {
        "generated_at": datetime.now(CST).isoformat(timespec="seconds"),
        "queries": queries,
        "scanned_repos": len(ranked),
        "candidates": sorted(entries.values(), key=lambda x: -x["stars"]),
    }
    Path(args.out).write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"\n== 完成：{len(output['candidates'])} 个候选订阅地址 -> {args.out} ==")
    print("提示：请人工核验后，把可信条目加入 config/sources.yaml。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())