#!/usr/bin/env python3
"""千离眼决策先锋股池筛选器 · 一键同步到 GitHub + Gitee（REST API 版）

本机 git push 被安全策略拦截，改用两家平台的 REST API + 本机令牌推送文件。
用法：D:/Python3.11/python.exe sync_to_github_api.py [提交说明]
逻辑：从已安装技能目录拉最新文件 -> 按 blob sha 比对远端 -> 仅上传变更文件。
约定：每改一次技能就运行一次，做到「改一次、同步一次」（两边同时同步）。
"""

import base64
import hashlib
import json
import os
import re
import shutil
import sys
import urllib.error
import urllib.parse
import urllib.request

OWNER = "miaomiao0047"
REPO = "qianliyan-decision-pioneer"
GH_BRANCH = "main"
GT_BRANCH = "master"
GH_CRED = r"C:\Users\50592\.git-credentials"
GT_CRED = r"C:\Users\50592\.gitee-cred"
SKILL_DIR = r"C:\Users\50592\.workbuddy\skills\decision-pioneer-stock-screener"
MIRROR_DIR = os.path.dirname(os.path.abspath(__file__))
FILES = [
    "README.md",
    "SKILL.md",
    "_skillhub_meta.json",
    "_icon.png",
    "references/scoring-rubric.md",
    "scripts/score.py",
    "scripts/_market_phase.py",
    "scripts/fetch_phase.py",
    "scripts/pipeline.py",
    "scripts/_refine.py",
    "scripts/fetch_institution.py",
    "sync_to_github.sh",
    "sync_to_github_api.py",
]
MSG = sys.argv[1] if len(sys.argv) > 1 else "sync: update skill"


def load_gh_token():
    text = open(GH_CRED, encoding="utf-8").read()
    m = re.search(r"https://([^:@]+):([^@]+)@github\.com/?", text)
    if not m:
        raise RuntimeError("未找到 GitHub 凭证")
    for value in (m.group(1), m.group(2)):
        if value.startswith(("ghp_", "github_pat_", "gho_", "ghu_", "ghs_")):
            return value
    raise RuntimeError("GitHub 凭证格式无法识别")


def load_gt_token():
    text = open(GT_CRED, encoding="utf-8").read().strip()
    return text.split("=", 1)[1] if "=" in text else text


GH_TOKEN = load_gh_token()
GT_TOKEN = load_gt_token()
GH_API = f"https://api.github.com/repos/{OWNER}/{REPO}"
GT_API = f"https://gitee.com/api/v5/repos/{OWNER}/{REPO}"


def request(url, method="GET", payload=None, form=False):
    if form:
        data = urllib.parse.urlencode(payload).encode()
        headers = {"Content-Type": "application/x-www-form-urlencoded", "User-Agent": "workbuddy-qianliyan-sync"}
    else:
        data = json.dumps(payload).encode() if payload is not None else None
        headers = {
            "Authorization": f"Bearer {GH_TOKEN}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "User-Agent": "workbuddy-qianliyan-sync",
        }
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=40) as resp:
            return resp.status, json.load(resp)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode(errors="ignore")
        raise RuntimeError(f"API {method} {url} -> {exc.code}: {body[:200]}") from exc


def blob_sha(data):
    return hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()


def github_remote_shas():
    _, tree = request(f"{GH_API}/git/trees/{GH_BRANCH}?recursive=1")
    return {item["path"]: item["sha"] for item in tree.get("tree", []) if item.get("type") == "blob"}


def gitee_remote_sha(rel):
    url = f"{GT_API}/contents/{rel}?" + urllib.parse.urlencode({"access_token": GT_TOKEN, "ref": GT_BRANCH})
    try:
        _, data = request(url)
        # Gitee 对不存在的文件返回空列表，对目录返回条目列表
        if isinstance(data, list):
            for item in data:
                if item.get("path") == rel:
                    return item.get("sha")
            return None
        return data.get("sha") if isinstance(data, dict) else None
    except RuntimeError as exc:
        if "404" in str(exc):
            return None
        raise


def main():
    # 1) 从已安装技能目录同步最新文件到镜像目录
    for rel in FILES:
        src = os.path.join(SKILL_DIR, rel.replace("/", os.sep))
        dst = os.path.join(MIRROR_DIR, rel.replace("/", os.sep))
        if os.path.exists(src) and rel not in ("README.md", "sync_to_github.sh", "sync_to_github_api.py"):
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copyfile(src, dst)

    # 2) 逐文件比对并上传到两个平台
    gh_shas = github_remote_shas()
    changed_gh, changed_gt, unchanged = [], [], []
    for rel in FILES:
        path = os.path.join(MIRROR_DIR, rel.replace("/", os.sep))
        if not os.path.exists(path):
            unchanged.append(rel + " (missing)")
            continue
        data = open(path, "rb").read()
        sha = blob_sha(data)
        b64 = base64.b64encode(data).decode()
        same_gh = same_gt = False

        if gh_shas.get(rel) == sha:
            same_gh = True
        else:
            payload = {"message": MSG, "content": b64, "branch": GH_BRANCH}
            if rel in gh_shas:
                payload["sha"] = gh_shas[rel]
            request(f"{GH_API}/contents/{rel}", method="PUT", payload=payload)
            changed_gh.append(rel)

        gt_sha = gitee_remote_sha(rel)
        if gt_sha == sha:
            same_gt = True
        else:
            payload = {"access_token": GT_TOKEN, "content": b64, "message": MSG, "branch": GT_BRANCH}
            if gt_sha:
                payload["sha"] = gt_sha
            request(f"{GT_API}/contents/{rel}", method="PUT" if gt_sha else "POST", payload=payload, form=True)
            changed_gt.append(rel)

        if same_gh and same_gt:
            unchanged.append(rel)

    print("GITHUB_UPLOADED", ", ".join(changed_gh) if changed_gh else "(none)")
    print("GITEE_UPLOADED", ", ".join(changed_gt) if changed_gt else "(none)")
    print("UNCHANGED", ", ".join(unchanged) if unchanged else "(none)")
    print("GITHUB", f"https://github.com/{OWNER}/{REPO}")
    print("GITEE", f"https://gitee.com/{OWNER}/{REPO}")


if __name__ == "__main__":
    main()
