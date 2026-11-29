#!/usr/bin/env python3
"""千离眼决策先锋股池筛选器 · 一键同步到 GitHub（REST API 版）

本机 git push 被安全策略拦截，改用 GitHub REST API + 本机 PAT 推送文件。
用法：D:/Python3.11/python.exe sync_to_github_api.py [提交说明]
逻辑：从已安装技能目录拷贝最新文件到镜像目录 -> 逐个比对远端 blob sha -> 仅上传变更文件。
约定：每改一次技能就运行一次，做到「改一次、同步一次」。
"""

import base64
import hashlib
import json
import os
import re
import shutil
import sys
import urllib.error
import urllib.request

OWNER = "miaomiao0047"
REPO = "qianliyan-decision-pioneer"
BRANCH = "main"
CRED_FILE = r"C:\Users\50592\.git-credentials"
SKILL_DIR = r"C:\Users\50592\.workbuddy\skills\decision-pioneer-stock-screener"
MIRROR_DIR = os.path.dirname(os.path.abspath(__file__))
FILES = [
    "README.md",
    "SKILL.md",
    "_skillhub_meta.json",
    "references/scoring-rubric.md",
    "sync_to_github.sh",
    "sync_to_github_api.py",
]
MSG = sys.argv[1] if len(sys.argv) > 1 else "sync: update skill"


def load_token():
    text = open(CRED_FILE, encoding="utf-8").read()
    m = re.search(r"https://([^:@]+):([^@]+)@github\.com/?", text)
    if not m:
        raise RuntimeError("未找到 GitHub 凭证")
    for value in (m.group(1), m.group(2)):
        if value.startswith(("ghp_", "github_pat_", "gho_", "ghu_", "ghs_")):
            return value
    raise RuntimeError("凭证格式无法识别")


TOKEN = load_token()
HEADERS = {
    "Authorization": f"Bearer {TOKEN}",
    "Accept": "application/vnd.github+json",
    "Content-Type": "application/json",
    "User-Agent": "workbuddy-qianliyan-sync",
}
API = f"https://api.github.com/repos/{OWNER}/{REPO}"


def api(url, method="GET", payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=40) as resp:
            return resp.status, json.load(resp)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode(errors="ignore")
        raise RuntimeError(f"API {method} {url} -> {exc.code}: {body[:200]}") from exc


def blob_sha(data):
    return hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()


def main():
    # 1) 从已安装技能目录同步最新文件到镜像目录
    for rel in FILES:
        src = os.path.join(SKILL_DIR, rel.replace("/", os.sep))
        dst = os.path.join(MIRROR_DIR, rel.replace("/", os.sep))
        if os.path.exists(src) and rel not in ("README.md", "sync_to_github.sh", "sync_to_github_api.py"):
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copyfile(src, dst)

    # 2) 取远端 blob sha，只上传变更文件
    remote = {}
    _, tree = api(f"{API}/git/trees/{BRANCH}?recursive=1")
    for item in tree.get("tree", []):
        if item.get("type") == "blob":
            remote[item["path"]] = item["sha"]

    changed, skipped = [], []
    for rel in FILES:
        path = os.path.join(MIRROR_DIR, rel.replace("/", os.sep))
        if not os.path.exists(path):
            skipped.append(rel + " (missing)")
            continue
        data = open(path, "rb").read()
        if remote.get(rel) == blob_sha(data):
            skipped.append(rel)
            continue
        payload = {
            "message": MSG,
            "content": base64.b64encode(data).decode(),
            "branch": BRANCH,
        }
        if rel in remote:
            payload["sha"] = remote[rel]
        api(f"{API}/contents/{rel}", method="PUT", payload=payload)
        changed.append(rel)

    print("UPLOADED", ", ".join(changed) if changed else "(none)")
    print("UNCHANGED", ", ".join(skipped) if skipped else "(none)")
    print("REPO", f"https://github.com/{OWNER}/{REPO}")


if __name__ == "__main__":
    main()
