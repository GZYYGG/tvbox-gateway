#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
当 git 直连 github.com 被阻断时，用 GitHub REST API（api.github.com 可达）推送本地提交。
读取本地 git 凭据（GCM）中的 token，把 HEAD 与远端 parent 之间的变更做成新 commit。
"""
import base64
import json
import os
import subprocess
import urllib.request
from pathlib import Path

OWNER, REPO = "GZYYGG", "tvbox-gateway"
REPO_DIR = Path(__file__).resolve().parent


def cred() -> tuple[str, str]:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    r = subprocess.run(["git", "credential", "fill"], input="protocol=https\nhost=github.com\n\n",
                       capture_output=True, text=True, env=env, cwd=str(REPO_DIR))
    d = dict(l.split("=", 1) for l in r.stdout.splitlines() if "=" in l)
    return d["username"], d["password"]


def api(method: str, path: str, body: dict | None, token: str) -> dict:
    req = urllib.request.Request(
        f"https://api.github.com{path}", method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"token {token}", "Accept": "application/vnd.github+json",
                 "User-Agent": "okhttp/3.15", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode())


def git(*args: str) -> str:
    return subprocess.run(["git", "-C", str(REPO_DIR), *args], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", check=True).stdout.strip()


def main() -> None:
    user, token = cred()
    print("credential user:", user, "token len:", len(token))

    # 1) 远端当前 main 指向
    ref = api("GET", f"/repos/{OWNER}/{REPO}/git/ref/heads/main", None, token)
    parent = ref["object"]["sha"]
    print("remote main:", parent[:12])

    local_head = git("rev-parse", "HEAD")
    base = git("rev-parse", "HEAD~1")
    print("local HEAD:", local_head[:12], "| base:", base[:12])
    if parent != base:
        print(f"⚠️ 远端 {parent[:12]} != 本地父提交 {base[:12]}，中止（需要先 git rebase）")
        return 2

    # 2) 变更文件
    out = git("-c", "core.quotepath=false", "diff", "--name-only", base, local_head)
    files = [f for f in out.splitlines() if f.strip()]
    print("files:", len(files))

    # 3) blobs
    entries = []
    for f in files:
        p = REPO_DIR / f
        content = p.read_bytes()
        blob = api("POST", f"/repos/{OWNER}/{REPO}/git/blobs",
                   {"content": base64.b64encode(content).decode(), "encoding": "base64"}, token)
        entries.append({"path": f, "mode": "100644", "type": "blob", "sha": blob["sha"]})

    # 4) tree（基于 parent commit 的 tree）
    parent_commit = api("GET", f"/repos/{OWNER}/{REPO}/git/commits/{parent}", None, token)
    tree = api("POST", f"/repos/{OWNER}/{REPO}/git/trees",
               {"base_tree": parent_commit["tree"]["sha"], "tree": entries}, token)
    print("new tree:", tree["sha"][:12])

    # 5) commit
    message = git("log", "-1", "--format=%B", local_head)
    commit = api("POST", f"/repos/{OWNER}/{REPO}/git/commits", {
        "message": message, "tree": tree["sha"], "parents": [parent],
        "author": {"name": user, "email": f"{user}@users.noreply.github.com", "date": git("log", "-1", "--format=%aI", local_head)},
        "committer": {"name": user, "email": f"{user}@users.noreply.github.com", "date": git("log", "-1", "--format=%cI", local_head)},
    }, token)
    print("new commit:", commit["sha"])

    # 6) 更新 ref
    upd = api("PATCH", f"/repos/{OWNER}/{REPO}/git/refs/heads/main",
              {"sha": commit["sha"], "force": False}, token)
    print("ref updated ->", upd["object"]["sha"][:12])

    # 7) 本地对齐：让本地 main 指向同一 commit（后续 git fetch 也能对上）
    git("update-ref", "refs/remotes/origin/main", commit["sha"])
    print("done ✅")
    return 0


if __name__ == "__main__":
    raise SystemExit(main() or 0)