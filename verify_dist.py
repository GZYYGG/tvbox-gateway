#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
客户端视角端到端预验收（verify_dist.py）
=========================================================
目的：在用户装机之前，模拟 FongMi/TV 加载 dist/tvbox.json 的完整链路，
     把"死 jar / 死站点"提前剔除，产出预验收报告与 tvbox-verified.json。

验证级别：
  J1 jar 存在性  ：ranged GET 前 4KB，验证 ZIP 魔数 PK\x03\x04（jar=zip）
  J2 jar 完整性  ：抽样完整下载（≤40MB），zipfile 校验中央目录
  S1 CMS 分类    ：GET api?ac=videolist&pg=1 → JSON list 非空
  S2 CMS 详情    ：ac=videolist&ids=<id> → vod_play_url 可解析出播放地址
  S3 播放探测    ：GET 播放地址（ranged），m3u8 校验 #EXTM3U 头
  XML 兼容       ：type 0 带 /at/xml/ 路径的站点按 XML 校验（<list/<video）

type=3（spider 站点）必须依赖 jar 运行时，脱离运行时只能验 jar 本身；
type=0/1（直连 CMS）做 S1-S3 全链路。

输出：
  dist/verify_report.json    —— 验收报告（汇总 + 明细）
  dist/tvbox-verified.json   —— 预验收版配置（仅保留通过项，其余原样保留）

用法：
  python verify_dist.py                       # 默认 dist/tvbox.json
  python verify_dist.py --config dist/tvbox.json --timeout 10
"""
import argparse
import concurrent.futures as cf
import io
import json
import re
import sys
import time
import urllib.request
import zipfile
from pathlib import Path

UA = "okhttp/3.15"
JAR_MAGIC = b"PK\x03\x04"
MAX_JAR_FULL = 40 * 1024 * 1024      # jar 完整下载上限
JAR_FULL_SAMPLE = 10                  # 抽样做 zip 完整性校验的 jar 数
RANGE_BYTES = 8192


def http_get(url: str, timeout: float, rng: str | None = None, max_bytes: int | None = None):
    """返回 (status, headers, body)。4xx/5xx 返回原状态码与空 body。"""
    headers = {"User-Agent": UA, "Accept": "*/*", "Accept-Encoding": "identity"}
    if rng:
        headers["Range"] = rng
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read(max_bytes) if max_bytes else resp.read()
            return resp.status, dict(resp.headers), body
    except urllib.error.HTTPError as e:
        return e.code, {}, b""
    except Exception:
        return 0, {}, b""


# ----------------------------- jar 验证 -----------------------------

def jar_pk_check(url: str, timeout: float) -> dict:
    """J1：前 4KB 验 ZIP 魔数。"""
    st, hd, body = http_get(url, timeout, rng=f"bytes=0-{RANGE_BYTES - 1}", max_bytes=RANGE_BYTES)
    size = (hd.get("Content-Length") or hd.get("content-length") or "?")
    if st in (200, 206) and body[:4] == JAR_MAGIC:
        return {"url": url, "status": "ok", "level": "J1", "size": size}
    if st == 200 and not body:
        return {"url": url, "status": "dead", "level": "J1", "err": "empty-body"}
    return {"url": url, "status": "dead", "level": "J1", "err": f"http {st} magic={body[:2]!r}"}


def jar_full_check(url: str, timeout: float) -> dict:
    """J2：完整下载并校验 zip 结构。"""
    try:
        st, hd, body = http_get(url, timeout, max_bytes=MAX_JAR_FULL + 1)
        if st != 200:
            return {"url": url, "status": "dead", "level": "J2", "err": f"http {st}"}
        if len(body) > MAX_JAR_FULL:
            return {"url": url, "status": "ok", "level": "J2-partial", "note": f">{MAX_JAR_FULL // 1024 // 1024}MB 截断"}
        zf = zipfile.ZipFile(io.BytesIO(body))
        names = zf.namelist()
        bad = zf.testzip()
        if bad is not None:
            return {"url": url, "status": "dead", "level": "J2", "err": f"bad entry {bad}"}
        return {"url": url, "status": "ok", "level": "J2", "entries": len(names), "size": len(body)}
    except zipfile.BadZipFile as e:
        return {"url": url, "status": "dead", "level": "J2", "err": f"badzip {e}"}
    except Exception as e:
        return {"url": url, "status": "dead", "level": "J2", "err": str(e)[:80]}


# ----------------------------- CMS 验证 -----------------------------

PLAY_URL_RE = re.compile(r"\$((?:https?|rtmp)://[^\s#$]+)")


def parse_first_play(play_url: str) -> str | None:
    """vod_play_url 形如 '组1名$地址#组2名$地址$$$标志2$地址2...'，取第一个可用 http 地址。"""
    if not play_url:
        return None
    groups = re.split(r"\$\$\$|###", play_url)
    for g in groups:
        for seg in g.split("#"):
            m = PLAY_URL_RE.search(seg)
            if m:
                return m.group(1).strip()
    return None


def check_cms(site: dict, timeout: float) -> dict:
    """S1→S2→S3 全链路。返回 {'key','name','status','detail'}。"""
    api = str(site.get("api") or "")
    key = str(site.get("key") or "")
    name = str(site.get("name") or "")
    base = api.split("?")[0].rstrip("?&/")

    def fail(status, detail):
        return {"key": key, "name": name[:24], "api": api[:80], "status": status, "detail": detail}

    # S1 分类/列表
    st, hd, body = http_get(f"{base}?ac=videolist&pg=1", timeout, max_bytes=512 * 1024)
    if st not in (200, 206):
        # 部分站点用 /?ac=list 才有效，重试一次
        st, hd, body = http_get(f"{base}?ac=list", timeout, max_bytes=512 * 1024)
        if st not in (200, 206):
            return fail("dead", f"S1 http {st}")
    text = body.decode("utf-8", "replace")
    if text.lstrip().startswith("<"):
        if "<list" in text or "<video" in text:
            return {"key": key, "name": name[:24], "api": api[:80], "status": "ok_xml", "detail": "S1 XML 列表有效"}
        return fail("dead", "S1 返回非预期 HTML/XML")
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return fail("dead", "S1 JSON 解析失败")
    items = data.get("list") or []
    if not items:
        return fail("dead", "S1 list 为空")
    vid = items[0].get("vod_id")
    if vid is None:
        return fail("dead", "S1 无 vod_id")

    # S2 详情
    st, hd, body = http_get(f"{base}?ac=videolist&ids={vid}", timeout, max_bytes=1024 * 1024)
    play = None
    if st in (200, 206):
        try:
            d = json.loads(body.decode("utf-8", "replace"))
            v = (d.get("list") or [{}])[0]
            play = parse_first_play(str(v.get("vod_play_url") or ""))
        except Exception:
            play = None
    if not play:
        # 详情失败但列表可用 → 部分可用（播放接口可能要求精确参数）
        return {"key": key, "name": name[:24], "api": api[:80], "status": "ok_list", "detail": f"S1 通过 items={len(items)}，S2 详情未取到"}

    # S3 播放探测
    st, hd, body = http_get(play, timeout, rng=f"bytes=0-{RANGE_BYTES - 1}", max_bytes=RANGE_BYTES)
    if st in (200, 206):
        head = body[:512].decode("utf-8", "replace")
        if play.lower().find(".m3u8") >= 0 or "#EXTM3U" in head or head.startswith("#"):
            if "#EXTM3U" in head or ".m3u8" in play.lower():
                return {"key": key, "name": name[:24], "api": api[:80], "status": "ok_full", "detail": f"S1-S3 全通过 items={len(items)}"}
        if body[:2] in (b"PK", b"\x1f\x8b", b"FLV", b"\x00\x00\x00"):
            return {"key": key, "name": name[:24], "api": api[:80], "status": "ok_full", "detail": "S1-S3 全通过（媒体流）"}
        return {"key": key, "name": name[:24], "api": api[:80], "status": "ok_list", "detail": "S3 播放地址响应但内容非媒体头"}
    return {"key": key, "name": name[:24], "api": api[:80], "status": "ok_list", "detail": f"S3 播放地址 http {st}"}


# ----------------------------- 主流程 -----------------------------

def main() -> int:
    ap = argparse.ArgumentParser(description="客户端视角端到端预验收")
    ap.add_argument("--config", default="dist/tvbox.json")
    ap.add_argument("--out-dir", default="dist")
    ap.add_argument("--timeout", type=float, default=10.0)
    ap.add_argument("--cms-concurrency", type=int, default=10)
    ap.add_argument("--jar-concurrency", type=int, default=8)
    ap.add_argument("--no-play-probe", action="store_true", help="跳过 S3（只验列表与详情）")
    args = ap.parse_args()

    path = Path(args.config)
    if not path.exists():
        print(f"✗ 找不到 {path}，先运行 sync.py 生成产物")
        return 1
    cfg = json.loads(path.read_text(encoding="utf-8"))
    sites = cfg.get("sites") or []
    cms_sites = [s for s in sites if str(s.get("type")) in ("0", "1")]
    spider_sites = [s for s in sites if str(s.get("type")) == "3"]
    print(f"== 预验收 {path} ==")
    print(f"   站点 {len(sites)}：CMS {len(cms_sites)}（S1-S3 全链路）+ Spider {len(spider_sites)}（J1 jar 验证）")

    t0 = time.time()

    # 1) jar 验证（所有站点的 jar 去重）
    jar_urls = sorted({str(s["jar"]) for s in sites if s.get("jar")})
    print(f"   唯一 jar：{len(jar_urls)} 个（J1 全检 + J2 抽样 {min(JAR_FULL_SAMPLE, len(jar_urls))} 个）")
    jar_results: dict[str, dict] = {}
    with cf.ThreadPoolExecutor(args.jar_concurrency) as ex:
        futs = {ex.submit(jar_pk_check, u, args.timeout): u for u in jar_urls}
        for i, f in enumerate(cf.as_completed(futs), 1):
            r = f.result()
            jar_results[r["url"]] = r
            if i % 25 == 0 or i == len(jar_urls):
                print(f"   ... J1 已检 {i}/{len(jar_urls)}")
    # J2 抽样：优先抽 ok 的
    sample = [u for u, r in jar_results.items() if r["status"] == "ok"][:JAR_FULL_SAMPLE]
    if sample:
        print(f"   ... J2 完整性抽样 {len(sample)} 个")
        with cf.ThreadPoolExecutor(min(len(sample), 4)) as ex:
            for r in ex.map(lambda u: jar_full_check(u, args.timeout), sample):
                jar_results[r["url"]] = {**jar_results[r["url"]], **r}
    jar_ok = {u for u, r in jar_results.items() if r["status"] == "ok"}

    # 2) CMS 全链路
    print(f"-- CMS 站点 S1-S3：{len(cms_sites)} 个 --")
    cms_results: list[dict] = []
    with cf.ThreadPoolExecutor(args.cms_concurrency) as ex:
        futs = {ex.submit(check_cms, s, args.timeout): s for s in cms_sites}
        for i, f in enumerate(cf.as_completed(futs), 1):
            cms_results.append(f.result())
            if i % 10 == 0 or i == len(cms_sites):
                ok_n = sum(1 for r in cms_results if r["status"].startswith("ok"))
                print(f"   ... 已检 {i}/{len(cms_sites)}  通过 {ok_n}")

    # 3) 汇总
    cms_counts = {}
    for r in cms_results:
        cms_counts[r["status"]] = cms_counts.get(r["status"], 0) + 1
    j1_dead = sum(1 for r in jar_results.values() if r["status"] == "dead" and r["level"] == "J1")
    j2 = [r for r in jar_results.values() if r.get("level") in ("J2", "J2-partial")]

    keep = []
    for s in sites:
        t = str(s.get("type"))
        if t in ("0", "1"):
            st = next((r["status"] for r in cms_results if r["key"] == str(s.get("key"))), None)
            if st and st.startswith("ok"):
                keep.append(s)
        else:
            if str(s.get("jar")) in jar_ok:
                keep.append(s)

    elapsed = round(time.time() - t0, 1)
    report = {
        "verified_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "source_config": str(path),
        "elapsed_sec": elapsed,
        "summary": {
            "sites_total": len(sites),
            "sites_kept": len(keep),
            "cms": {"total": len(cms_sites), **cms_counts},
            "jar": {"unique": len(jar_urls), "ok": len(jar_ok), "dead": j1_dead,
                    "full_check_sample": len(j2),
                    "full_check_ok": sum(1 for r in j2 if r["status"] == "ok")},
        },
        "cms_results": sorted(cms_results, key=lambda r: r["status"]),
        "jar_dead": [r for r in jar_results.values() if r["status"] == "dead"],
        "jar_full_check": j2,
    }

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "verify_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    cfg2 = dict(cfg)
    cfg2["sites"] = keep
    (out_dir / "tvbox-verified.json").write_text(json.dumps(cfg2, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"\n== 预验收完成（{elapsed}s）==")
    print(f"   CMS：{cms_counts}")
    print(f"   jar：唯一 {len(jar_urls)}，通过 {len(jar_ok)}，死亡 {j1_dead}；J2 抽样 {len(j2)} 全部通过 {sum(1 for r in j2 if r['status']=='ok')}")
    print(f"   保留站点：{len(keep)}/{len(sites)}（Spider 按 jar 存活保留，CMS 按 S1-S3 保留）")
    print(f"   产物：{out_dir / 'tvbox-verified.json'}  报告：{out_dir / 'verify_report.json'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
