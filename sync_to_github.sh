#!/usr/bin/env bash
# 千离眼决策先锋股池筛选器 · 一键同步到 GitHub
# 用法：bash sync_to_github.sh [提交信息]
# 逻辑：从本地已安装技能目录拉取最新文件 -> 写入镜像目录 -> git 提交推送
# 约定：每次修改技能后运行本脚本，做到「改一次、同步一次」

set -e
REPO_DIR="$(cd "$(dirname "$0")" && pwd)"
SKILL_DIR="C:/Users/50592/.workbuddy/skills/decision-pioneer-stock-screener"
MSG="${1:-sync: update skill $(date '+%Y-%m-%d %H:%M')}"

# 1) 从已安装技能目录同步最新文件
cp -f "$SKILL_DIR/SKILL.md" "$REPO_DIR/SKILL.md"
cp -f "$SKILL_DIR/_skillhub_meta.json" "$REPO_DIR/_skillhub_meta.json"
mkdir -p "$REPO_DIR/references"
cp -f "$SKILL_DIR/references/scoring-rubric.md" "$REPO_DIR/references/scoring-rubric.md"

# 2) 提交并推送
cd "$REPO_DIR"
git add -A
if git diff --cached --quiet; then
  echo "NO_CHANGES 本地与仓库一致，无需推送"
  exit 0
fi
git commit -m "$MSG"
git push origin HEAD
echo "PUSHED $MSG"
