#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
TVBox 源聚合网关 · 主程序
=========================================================
职责：
  1. 多线路拉取源池（raw -> gh-proxy -> jsdelivr -> 直连）
  2. 解析 TVBox 配置 / M3U / TXT 三种格式
  3. 三级验活：L1 连通 -> L2 结构 -> L3 实播抽检
  4. 合并去重，生成 TVBox 可直接订阅的单一配置
  5. 输出 dist/tvbox.json、dist/live.json、dist/live.m3u、dist/status.json

用法：
  python sync.py                       # 默认读 config/sources.yaml，输出到 dist/
  python sync.py --no-site-probe       # 跳过站点级验活（快速构建）
  python sync.py --max-sites 120       # 限制聚合后的站点总量
=========================================================
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Iterable

try:
    import yaml
except ImportError:  # 允许无 pyyaml 时读取 JSON 配置
    yaml = None

UA = "okhttp/3.15"
MAX_BYTES_DEFAULT = 6 * 1024 * 1024
CST = timezone(timedelta(hours=8))

# raw.githubusercontent.com 的镜像前缀（按可靠性排序，空串表示直连）
MIRROR_PREFIXES = [
    "",
    "https://gh-proxy.com/",
    "https://ghproxy.net/",
    "https://gh-proxy.org/",
]


# ----------------------------- 基础工具 -----------------------------

def log(msg: str, verbose: bool = True) -> None:
    if verbose:
        print(msg, flush=True)


def http_get(url: str, timeout: float, max_bytes: int = MAX_BYTES_DEFAULT) -> tuple[bool, bytes, str, str]:
    """返回 (ok, body, final_url, err)。只读取前 max_bytes 字节。"""
    if not isinstance(url, str) or not url.startswith("http"):
        return False, b"", str(url), "not-http-url"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            if status >= 400:
                return False, b"", url, f"HTTP {status}"
            body = resp.read(max_bytes)
            return True, body, resp.geturl() or url, ""
    except urllib.error.HTTPError as e:
        return False, b"", url, f"HTTP {e.code}"
    except Exception as e:  # 超时、DNS、连接重置等
        return False, b"", url, type(e).__name__


def candidate_urls(url: str) -> list[str]:
    """为 raw.githubusercontent.com 链接生成多线路候选；其他域名原样返回。"""
    if url.startswith("https://raw.githubusercontent.com/"):
        out = [url]
        for prefix in MIRROR_PREFIXES[1:]:
            out.append(prefix + url)
        # 追加 jsdelivr: raw.githubusercontent.com/{owner}/{repo}/{ref}/{path}
        m = re.match(r"https://raw\.githubusercontent\.com/([^/]+)/([^/]+)/([^/]+)/(.+)", url)
        if m:
            owner, repo, ref, path = m.groups()
            out.append(f"https://fastly.jsdelivr.net/gh/{owner}/{repo}@{ref}/{path}")
        return out
    return [url]


def fetch_with_mirrors(url: str, timeout: float, max_bytes: int = MAX_BYTES_DEFAULT) -> tuple[bool, bytes, str, str]:
    """依次尝试直连与镜像，返回第一个成功结果。"""
    last_err = ""
    for cand in candidate_urls(url):
        ok, body, final, err = http_get(cand, timeout, max_bytes)
        if ok and body:
            return True, body, final, ""
        last_err = f"{cand} -> {err}"
    return False, b"", url, last_err


def text_of(body: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return body.decode(enc)
        except UnicodeDecodeError:
            continue
    return body.decode("utf-8", errors="replace")


def strip_json_comments(text: str) -> str:
    """剥离 JSONC 的行首 // 注释（TVBox 配置常见写法）。"""
    return "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("//"))


def is_probably_json(text: str) -> bool:
    s = strip_json_comments(text).lstrip()
    return s.startswith("{") or s.startswith("[")


# ----------------------------- 数据模型 -----------------------------

@dataclass
class SourceResult:
    id: str
    kind: str
    url: str
    weight: int
    ok: bool = False
    final_url: str = ""
    err: str = ""
    latency_ms: int = 0
    sites: list[dict] = field(default_factory=list)
    parses: list[dict] = field(default_factory=list)
    lives: list[dict] = field(default_factory=list)
    spider: str = ""
    note: str = ""
    health: dict = field(default_factory=dict)


@dataclass
class Settings:
    timeout: float = 15.0
    concurrency: int = 16
    max_sites_per_source: int = 40
    max_total_sites: int = 300
    site_probe: bool = True
    m3u_probe_sample: int = 2
    min_tvbox_sites: int = 3
    min_live_entries: int = 5
    epg_url: str = ""
    wallpaper: str = ""          # 首页背景壁纸 URL（FongMi 读配置顶层 wallpaper 字段）


# ----------------------------- 解析器 -----------------------------

def parse_tvbox(payload: Any, depth: int = 0) -> tuple[list[dict], list[dict], list[dict], str]:
    """解析 TVBox/FongMi 配置。支持单仓与多仓（urls 数组）。"""
    if not isinstance(payload, dict):
        return [], [], [], ""
    # 多仓格式：{"urls":[{"url":..,"name":..}, ...]} —— 只展开一层
    urls = payload.get("urls")
    if isinstance(urls, list) and depth == 0 and not payload.get("sites"):
        return [], [], [], ""
    sites = [s for s in payload.get("sites") or [] if isinstance(s, dict) and s.get("name")]
    parses = [p for p in payload.get("parses") or [] if isinstance(p, dict) and p.get("name")]
    lives = [l for l in payload.get("lives") or [] if isinstance(l, dict) and l.get("name")]
    spider = payload.get("spider") or ""
    return sites, parses, lives, spider if isinstance(spider, str) else ""


def parse_m3u(text: str) -> list[dict]:
    """解析 M3U/M3U8 直播列表。"""
    items: list[dict] = []
    cur_name, cur_group, cur_logo = "", "", ""
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#EXTINF"):
            m = re.search(r'tvg-logo="([^"]*)"', line)
            cur_logo = m.group(1) if m else ""
            m = re.search(r'group-title="([^"]*)"', line)
            cur_group = m.group(1) if m else ""
            cur_name = line.split(",", 1)[-1].strip() if "," in line else ""
        elif line.startswith("#"):
            continue
        else:
            if not cur_name:
                cur_name = line.split("/")[-1][:32] or "未命名"
            items.append({
                "name": cur_name,
                "group": cur_group or "其他",
                "logo": cur_logo,
                "url": line,
            })
            cur_name, cur_group, cur_logo = "", "", ""
    return items


def parse_txt_live(text: str) -> list[dict]:
    """解析 TXT 直播列表：'名称,地址'，分隔符兼容 , 和 #。"""
    items: list[dict] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        # 组名,名称,地址 或 名称,地址
        parts = re.split(r"[,，]", line, maxsplit=2)
        if len(parts) < 2:
            continue
        name, url = parts[0].strip(), parts[-1].strip()
        group = parts[0].strip() if len(parts) == 3 else "其他"
        if len(parts) == 3:
            name = parts[1].strip()
        if not url.startswith("http"):
            continue
        items.append({"name": name, "group": group, "logo": "", "url": url})
    return items


# ----------------------------- 路径归一 -----------------------------

def absolutize_jar(value: str, base_url: str, prefix: str = "") -> str:
    """把 './deps/x.jar;md5;abc' 这类相对路径转为绝对 URL（源仓库多仓依赖）。"""
    if not isinstance(value, str) or not base_url:
        return value
    head, sep, tail = value.partition(";")
    head = head.strip()
    if head.startswith("./") or head.startswith("../"):
        abs_url = urllib.parse.urljoin(base_url, head)
        return (prefix + abs_url if prefix else abs_url) + (sep + tail if sep else "")
    return value


def resolve_base(final_url: str, original_url: str) -> tuple[str, str]:
    """决定相对路径的基准 URL 与镜像前缀。

    - 直连      : base=原始，prefix=""
    - gh-proxy  : base=原始，prefix="https://gh-proxy.com/"（urljoin 不会把 // 折叠）
    - jsdelivr  : base=命中地址（同域相对即可）
    """
    if not final_url or final_url == original_url:
        return original_url, ""
    if final_url.endswith(original_url):
        return original_url, final_url[: -len(original_url)]
    return final_url, ""


def absolutize_sites(sites: list[dict], base_url: str, prefix: str = "") -> None:
    for s in sites:
        if isinstance(s, dict) and isinstance(s.get("jar"), str):
            s["jar"] = absolutize_jar(s["jar"], base_url, prefix)


# ----------------------------- jar 存活预检 -----------------------------

JAR_MAGIC = b"PK\x03\x04"


def probe_jar(url: str, timeout: float) -> bool:
    """J1：读取前 8KB 验证 ZIP 魔数（jar=zip）。死 jar 会导致其站点在客户端加载失败。"""
    ok, body, _, _ = http_get(url, timeout, max_bytes=8192)
    return ok and body[:4] == JAR_MAGIC


def jar_preflight(sites: list[dict], settings: Settings, concurrency: int) -> dict:
    """聚合后对唯一 jar 做存活预检，剔除死 jar 站点。

    背景：上游多仓产物里的 ./deps/ 相对 jar 在单文件订阅下必然 404
    （真实客户端同样解析失败），必须在网关侧剔除而不是透传。
    """
    urls = sorted({str(s["jar"]) for s in sites if s.get("jar")})
    if not urls:
        return {"checked": 0, "ok": 0, "dead": 0, "dropped_sites": 0}
    alive: set[str] = set()
    with ThreadPoolExecutor(max_workers=min(concurrency, len(urls))) as ex:
        for url, ok in zip(urls, ex.map(lambda u: probe_jar(u, settings.timeout), urls)):
            if ok:
                alive.add(url)
    before = len(sites)
    kept = []
    for s in sites:
        jar = str(s.get("jar") or "")
        t = str(s.get("type"))
        is_spider = t == "3" or str(s.get("api") or "").startswith("csp_")
        if is_spider:
            # spider 站点必须依赖 jar；无 jar（源级 spider 为空且站点未带）同样无法运行
            if jar and jar in alive:
                kept.append(s)
        else:
            # 直连 CMS：jar 仅作可选增强，jar 死了也能播
            kept.append(s)
    stats = {"checked": len(urls), "ok": len(alive), "dead": len(urls) - len(alive), "dropped_sites": before - len(kept)}
    sites[:] = kept
    return stats


# ----------------------------- 三级验活 -----------------------------

def probe_cms_site(site: dict, timeout: float) -> dict:
    """L2/L3：探测 CMS 站点。返回 {'status': ok|degraded|unknown|dead, ...}"""
    api = str(site.get("api") or "")
    stype = site.get("type", 0)
    if not api.startswith("http"):
        # spider 类源（type 3 / csp_*）无法用 HTTP 直接验活
        return {"status": "unknown", "reason": "spider"}
    sep = "&" if "?" in api else "?"
    list_url = f"{api}{sep}ac=list"
    t0 = time.time()
    ok, body, final, err = http_get(list_url, timeout, max_bytes=1_500_000)
    latency = int((time.time() - t0) * 1000)
    if not ok:
        return {"status": "dead", "reason": err, "latency_ms": latency}

    text = text_of(body)
    count = 0
    first_id = ""
    if is_probably_json(text):
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            return {"status": "degraded", "reason": "bad-json", "latency_ms": latency}
        if not isinstance(data, dict):
            return {"status": "degraded", "reason": "json-not-object", "latency_ms": latency}
        lst = data.get("list") or []
        if not isinstance(lst, list):
            return {"status": "degraded", "reason": "no-list", "latency_ms": latency}
        count = len(lst)
        if lst and isinstance(lst[0], dict):
            first_id = str(lst[0].get("vod_id") or "")
    elif "<list" in text or "<rss" in text:
        # type 0 ：XML CMS
        count = len(re.findall(r"<vod>|<video>", text)) or text.count("<name>")
        m = re.search(r"<id>\s*([^<]+?)\s*</id>", text)
        first_id = m.group(1) if m else ""
    else:
        return {"status": "degraded", "reason": "unknown-format", "latency_ms": latency}

    if count <= 0:
        return {"status": "dead", "reason": "empty-list", "latency_ms": latency}

    # L3：拿第一条详情，确认能取到播放地址
    if first_id:
        detail_url = f"{api}{sep}ac=detail&ids={urllib.parse.quote(first_id)}"
        ok2, body2, _, err2 = http_get(detail_url, timeout, max_bytes=2_500_000)
        if ok2:
            t2 = text_of(body2)
            has_play = ('"vod_play_url"' in t2 and t2.count("m3u8") > 0) or ("<dd>" in t2 and "m3u8" in t2)
            if has_play:
                return {"status": "ok", "count": count, "latency_ms": latency, "detail": True}
            return {"status": "degraded", "count": count, "reason": "no-play-url", "latency_ms": latency}
        return {"status": "degraded", "count": count, "reason": err2, "latency_ms": latency}

    return {"status": "ok", "count": count, "latency_ms": latency, "detail": False}


def probe_live_stream(url: str, timeout: float) -> bool:
    """L3：拉取直播流前 32KB，确认是 HLS 清单。"""
    ok, body, _, _ = http_get(url, timeout, max_bytes=32 * 1024)
    if not ok:
        return False
    head = body[:2000].lstrip()
    return head.startswith(b"#EXTM3U") or b"#EXTM3U" in head or body[:4] in (b"FLV\x01", b"\x00\x00\x00")


def probe_live_list(items: list[dict], timeout: float, sample: int) -> dict:
    """对直播列表抽样 N 条，判断整体可用性。非 http 条目（仓库内相对引用）跳过。"""
    items = [it for it in items if str(it.get("url", "")).startswith("http")]
    if not items:
        return {"status": "degraded", "reason": "relative-only", "total": 0}
    alive = 0
    checked = 0
    budget = max(sample * 4, sample)
    for it in items[:budget]:
        checked += 1
        if probe_live_stream(it["url"], timeout):
            alive += 1
            if checked >= sample:
                break
        if checked >= budget:
            break
    if alive > 0:
        return {"status": "ok", "alive": alive, "checked": checked, "total": len(items)}
    return {"status": "degraded", "alive": 0, "checked": checked, "total": len(items),
            "reason": "samples-failed"}


# ----------------------------- 拉取与解析 -----------------------------

def load_settings(raw: dict) -> Settings:
    s = Settings()
    cfg = raw.get("settings") or {}
    for k, v in cfg.items():
        if hasattr(s, k):
            setattr(s, k, v)
    return s


def process_source(src: dict, settings: Settings, verbose: bool) -> SourceResult:
    res = SourceResult(
        id=src.get("id", "?"), kind=src.get("kind", "tvbox"), url=src.get("url", ""),
        weight=int(src.get("weight", 50)), note=src.get("note", ""),
    )
    t0 = time.time()
    ok, body, final, err = fetch_with_mirrors(res.url, settings.timeout)
    res.latency_ms = int((time.time() - t0) * 1000)
    res.final_url = final
    if not ok:
        res.err = err
        res.health = {"status": "dead", "reason": "fetch-failed"}
        log(f"  ✗ {res.id:<20} 拉取失败: {err}")
        return res

    text = text_of(body)
    if res.kind == "tvbox":
        if text.lstrip().startswith("<"):
            res.err = "bad-html"
            res.health = {"status": "dead", "reason": "bad-html"}
            log(f"  ✗ {res.id:<20} 返回 HTML 而非 JSON")
            return res
        try:
            payload = json.loads(strip_json_comments(text))
        except json.JSONDecodeError:
            res.err = "invalid-json"
            res.health = {"status": "dead", "reason": "invalid-json"}
            log(f"  ✗ {res.id:<20} JSON 解析失败")
            return res
        sites, parses, lives, spider = parse_tvbox(payload)
        base, prefix = resolve_base(res.final_url, res.url)
        absolutize_sites(sites, base, prefix)
        if spider:
            spider = absolutize_jar(spider, base, prefix)
        if not sites:
            # 可能是多仓索引，尝试展开一层
            urls = (payload or {}).get("urls") if isinstance(payload, dict) else None
            if isinstance(urls, list) and urls:
                for sub in urls[:8]:
                    sub_url = sub.get("url") if isinstance(sub, dict) else None
                    if not sub_url:
                        continue
                    ok2, body2, final2, _ = fetch_with_mirrors(sub_url, settings.timeout)
                    if ok2:
                        try:
                            s2, p2, l2, sp2 = parse_tvbox(json.loads(text_of(body2)))
                            sub_base, sub_prefix = resolve_base(final2, sub_url)
                            absolutize_sites(s2, sub_base, sub_prefix)
                            if sp2:
                                sp2 = absolutize_jar(sp2, sub_base, sub_prefix)
                            sites += s2
                            parses += p2
                            lives += l2
                            spider = spider or sp2
                        except json.JSONDecodeError:
                            continue
        if len(sites) < settings.min_tvbox_sites:
            res.err = f"only {len(sites)} sites"
            res.health = {"status": "dead", "reason": "too-few-sites", "sites": len(sites)}
            log(f"  ✗ {res.id:<20} 站点过少 ({len(sites)})")
            return res
        res.sites, res.parses, res.lives, res.spider = sites, parses, lives, spider
        log(f"  ✓ {res.id:<20} sites={len(sites):>4} parses={len(parses):>3} lives={len(lives):>3}")

    elif res.kind == "m3u":
        res.lives = parse_m3u(text)
        if len(res.lives) < settings.min_live_entries:
            res.err = f"only {len(res.lives)} entries"
            res.health = {"status": "dead", "reason": "too-few-entries"}
            log(f"  ✗ {res.id:<20} 频道过少 ({len(res.lives)})")
            return res
        log(f"  ✓ {res.id:<20} lives={len(res.lives):>5}")

    elif res.kind == "txt":
        res.lives = parse_txt_live(text)
        if len(res.lives) < settings.min_live_entries:
            res.err = f"only {len(res.lives)} entries"
            res.health = {"status": "dead", "reason": "too-few-entries"}
            log(f"  ✗ {res.id:<20} 频道过少 ({len(res.lives)})")
            return res
        log(f"  ✓ {res.id:<20} lives={len(res.lives):>5}")
    else:
        res.err = f"unknown kind {res.kind}"
        res.health = {"status": "dead", "reason": "bad-kind"}
        return res

    res.ok = True
    return res


# ----------------------------- 合并 -----------------------------

def normalize_key(s: str) -> str:
    return re.sub(r"[^0-9a-zA-Z\u4e00-\u9fff]+", "", s or "").lower()


def merge_sites(results: list[SourceResult], settings: Settings) -> tuple[list[dict], dict]:
    """按权重降序合并站点，key/name 唯一化。"""
    ordered = sorted([r for r in results if r.ok], key=lambda r: -r.weight)
    seen_keys: set[str] = set()
    seen_names: set[str] = set()
    merged: list[dict] = []
    stats = {"duplicated": 0, "kept": 0, "dropped_spider_placeholder": 0}

    for res in ordered:
        taken = 0  # 每源配额：避免高权重源带大量站点时垄断全局配额，把其它源挤出局
        for site in res.sites:
            if len(merged) >= settings.max_total_sites or taken >= settings.max_sites_per_source:
                break
            if not isinstance(site, dict):
                continue
            name = str(site.get("name") or "").strip()
            if not name:
                continue
            key = str(site.get("key") or normalize_key(name)) or normalize_key(name)
            nk, nn = normalize_key(key), normalize_key(name)
            if nk in seen_keys or nn in seen_names:
                stats["duplicated"] += 1
                continue
            item = dict(site)
            item["key"] = key
            item["name"] = name
            # 多源合并时，把源级 spider 下沉到站点级 jar，避免全局 jar 冲突
            if res.spider and not item.get("jar"):
                item["jar"] = res.spider
            seen_keys.add(nk)
            seen_names.add(nn)
            merged.append(item)
            taken += 1
            stats["kept"] += 1
    return merged, stats


def merge_parses(results: list[SourceResult]) -> list[dict]:
    seen: set[str] = set()
    out: list[dict] = []
    for res in sorted([r for r in results if r.ok], key=lambda r: -r.weight):
        for p in res.parses:
            nk = normalize_key(str(p.get("name") or ""))
            if not nk or nk in seen:
                continue
            seen.add(nk)
            out.append(dict(p))
    return out


def merge_lives(results: list[SourceResult], settings: Settings) -> tuple[list[dict], list[dict]]:
    """按 (name, url) 去重合并直播；返回 (lives, m3u_items)。"""
    seen: set[tuple[str, str]] = set()
    lives: list[dict] = []
    m3u_items: list[dict] = []
    for res in sorted([r for r in results if r.ok], key=lambda r: -r.weight):
        for it in res.lives:
            name = str(it.get("name") or "").strip()
            url = str(it.get("url") or "").strip()
            if not name or not url.startswith("http"):
                continue
            sig = (normalize_key(name), url)
            if sig in seen:
                continue
            seen.add(sig)
            lives.append({
                "name": name,
                "type": 0,
                "url": url,
                "playerType": "",
            })
            m3u_items.append({
                "name": name,
                "group": str(it.get("group") or "其他"),
                "logo": str(it.get("logo") or ""),
                "url": url,
            })
            if len(lives) >= 6000:  # 防爆量
                break
    return lives, m3u_items


# ----------------------------- 输出 -----------------------------

def build_m3u(items: list[dict], epg_url: str = "") -> str:
    header = "#EXTM3U" + (f' x-tvg-url="{epg_url}"' if epg_url else "")
    lines = [header]
    for it in items:
        logo = f' tvg-logo="{it["logo"]}"' if it.get("logo") else ""
        group = f' group-title="{it["group"]}"' if it.get("group") else ""
        lines.append(f'#EXTINF:-1{logo}{group},{it["name"]}')
        lines.append(it["url"])
    return "\n".join(lines) + "\n"


def write_outputs(out_dir: Path, sites: list[dict], parses: list[dict], lives: list[dict],
                  m3u_items: list[dict], status: dict, settings: Settings) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    tvbox = {
        "sites": sites,
        "parses": parses,
        "lives": lives,
        "flags": ["youku", "qq", "iqiyi", "qiyi", "letv", "sohu", "tudou", "pptv", "mgtv", "wasu", "bilibili"],
    }
    if settings.wallpaper:
        tvbox["wallpaper"] = settings.wallpaper
    files = {
        "tvbox.json": json.dumps(tvbox, ensure_ascii=False, indent=1),
        "live.json": json.dumps({"lives": lives}, ensure_ascii=False, indent=1),
        "status.json": json.dumps(status, ensure_ascii=False, indent=2),
        "live.m3u": build_m3u(m3u_items, settings.epg_url),
    }
    for name, content in files.items():
        (out_dir / name).write_text(content, encoding="utf-8")
    return {k: len(v.encode("utf-8")) for k, v in files.items()}


# ----------------------------- 主流程 -----------------------------

def load_config(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() in (".yaml", ".yml"):
        if yaml is None:
            raise SystemExit("需要 pyyaml：pip install pyyaml")
        return yaml.safe_load(text) or {}
    return json.loads(text)


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

    ap = argparse.ArgumentParser(description="TVBox 源聚合网关")
    ap.add_argument("--config", default="config/sources.yaml")
    ap.add_argument("--out", default="dist")
    ap.add_argument("--timeout", type=float)
    ap.add_argument("--concurrency", type=int)
    ap.add_argument("--max-sites", type=int)
    ap.add_argument("--max-sites-per-source", type=int)
    ap.add_argument("--no-site-probe", action="store_true")
    ap.add_argument("--no-live-probe", action="store_true")
    ap.add_argument("--no-jar-probe", action="store_true", help="跳过 jar 存活性预检（不推荐）")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    verbose = not args.quiet
    cfg = load_config(Path(args.config))
    settings = load_settings(cfg)
    if args.timeout:
        settings.timeout = args.timeout
    if args.concurrency:
        settings.concurrency = args.concurrency
    if args.max_sites:
        settings.max_total_sites = args.max_sites
    if args.max_sites_per_source:
        settings.max_sites_per_source = args.max_sites_per_source
    if args.no_site_probe:
        settings.site_probe = False

    sources = cfg.get("sources") or []
    if not sources:
        print("配置中没有 sources", file=sys.stderr)
        return 2

    started = time.time()
    log(f"== TVBox 源聚合网关 · {len(sources)} 个源 · 并发 {settings.concurrency} · 超时 {settings.timeout}s ==")

    # 1) 拉取 + 结构解析（并发）
    results: list[SourceResult] = []
    with ThreadPoolExecutor(max_workers=min(8, len(sources))) as pool:
        futs = {pool.submit(process_source, s, settings, verbose): s for s in sources}
        for fut in as_completed(futs):
            try:
                results.append(fut.result())
            except Exception as e:  # 单源异常不影响整体
                src = futs[fut]
                results.append(SourceResult(id=src.get("id", "?"), kind=src.get("kind", "?"),
                                            url=src.get("url", ""), weight=0,
                                            err=f"exception:{e}", health={"status": "dead"}))
    results.sort(key=lambda r: -r.weight)

    # 2) 站点级验活（L2/L3，并发）
    if settings.site_probe:
        probe_targets: list[tuple[SourceResult, dict]] = []
        for r in results:
            if not r.ok:
                continue
            for site in r.sites[: settings.max_sites_per_source]:
                probe_targets.append((r, site))
        log(f"-- 站点验活：共 {len(probe_targets)} 个待检站点 --")

        def _probe(pair):
            r, site = pair
            h = probe_cms_site(site, settings.timeout)
            return r, site, h

        health_counts = {"ok": 0, "degraded": 0, "unknown": 0, "dead": 0}
        with ThreadPoolExecutor(max_workers=settings.concurrency) as pool:
            futs = [pool.submit(_probe, t) for t in probe_targets]
            done = 0
            for fut in as_completed(futs):
                try:
                    r, site, h = fut.result()
                except Exception:
                    continue
                site["_health"] = h["status"]
                if h["status"] == "dead":
                    r.sites = [s for s in r.sites if s is not site]
                    health_counts["dead"] += 1
                else:
                    health_counts[h["status"]] = health_counts.get(h["status"], 0) + 1
                done += 1
                if verbose and done % 25 == 0:
                    log(f"   ... 已检 {done}/{len(probe_targets)}  健康={health_counts}")
        log(f"   站点验活完成: {health_counts}")

        # 基于站点验活汇总源级健康度（与直播健康分开统计）
        for r in results:
            if not r.ok:
                continue
            hs = [s.get("_health", "unknown") for s in r.sites if "_health" in s]
            if not hs:
                continue
            ok_n, deg_n, unk_n, dead_n = hs.count("ok"), hs.count("degraded"), hs.count("unknown"), hs.count("dead")
            if ok_n:
                status = "ok"
            elif deg_n:
                status = "degraded"
            elif unk_n:
                status = "unknown"
            else:
                status = "dead"
            r.health = {"status": status, "sites_ok": ok_n, "sites_degraded": deg_n,
                        "sites_unknown": unk_n, "sites_dead": dead_n}

    # 3) 直播抽样探测
    if not args.no_live_probe:
        for r in results:
            if r.ok and r.lives:
                h = probe_live_list(r.lives, settings.timeout, settings.m3u_probe_sample)
                r.health = {**(r.health or {}), "live": h}
                if not (r.health or {}).get("status"):
                    r.health["status"] = h.get("status", "unknown")

    # 4) 合并
    sites, site_stats = merge_sites(results, settings)
    parses = merge_parses(results)
    lives, m3u_items = merge_lives(results, settings)

    # 4.5) jar 存活预检（上游 ./deps 相对 jar 在单文件订阅下必然 404，必须剔除）
    jar_stats = {"checked": 0, "ok": 0, "dead": 0, "dropped_sites": 0}
    if not args.no_jar_probe and sites:
        log("-- jar 存活预检 --")
        jar_stats = jar_preflight(sites, settings, settings.concurrency)
        log(f"   jar：唯一 {jar_stats['checked']}，存活 {jar_stats['ok']}，死亡 {jar_stats['dead']}；剔除站点 {jar_stats['dropped_sites']}")

    # 5) 状态报告
    src_report = []
    for r in results:
        src_report.append({
            "id": r.id, "kind": r.kind, "url": r.url, "weight": r.weight,
            "ok": r.ok, "final_url": r.final_url, "err": r.err,
            "latency_ms": r.latency_ms,
            "sites": len(r.sites), "parses": len(r.parses), "lives": len(r.lives),
            "health": r.health or ({"status": "ok"} if r.ok else {"status": "dead"}),
            "note": r.note,
        })
    ok_count = sum(1 for r in results if r.ok)
    status = {
        "updated_at": datetime.now(CST).isoformat(timespec="seconds"),
        "elapsed_sec": round(time.time() - started, 1),
        "sources": src_report,
        "sources_ok": ok_count,
        "sources_total": len(results),
        "totals": {"sites": len(sites), "parses": len(parses), "lives": len(lives)},
        "site_merge": site_stats,
        "jar_preflight": jar_stats,
        "settings": {
            "site_probe": settings.site_probe,
            "jar_probe": not args.no_jar_probe,
            "max_total_sites": settings.max_total_sites,
            "max_sites_per_source": settings.max_sites_per_source,
        },
    }

    sizes = write_outputs(Path(args.out), sites, parses, lives, m3u_items, status, settings)

    # 6) 汇总打印
    log("")
    log("== 构建完成 ==")
    log(f"  源:      {ok_count}/{len(results)} 可用")
    log(f"  站点:    {len(sites)}")
    log(f"  解析:    {len(parses)}")
    log(f"  直播:    {len(lives)}")
    for name, size in sizes.items():
        log(f"  产物:    {Path(args.out) / name}  ({size/1024:.1f} KB)")
    log(f"  耗时:    {time.time() - started:.1f}s")

    # 失败退出码：全部失败时返回 1，便于 CI 告警
    return 0 if ok_count > 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())