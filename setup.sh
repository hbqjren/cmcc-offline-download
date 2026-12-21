#!/usr/bin/env bash
set -euo pipefail

# 用法（先自行在 GitHub 创建私有仓库并给 PAT 授权）：
#   GITHUB_PAT=github_pat_xxx \
#   GITHUB_REPO=你的用户名/cmcc-offline-download \
#   MOBILE_AUTH=移动云盘Authorization \
#   ./setup.sh

: "${GITHUB_PAT:?请先设置 GITHUB_PAT 环境变量}"
: "${GITHUB_REPO:?请先设置 GITHUB_REPO 环境变量，例如 hbqjren/cmcc-offline-download}"

cd "$(dirname "$0")"

echo "==> 检查仓库权限"
curl -fsS -H "Authorization: Bearer $GITHUB_PAT" \
  "https://api.github.com/repos/$GITHUB_REPO" >/dev/null

echo "==> 初始化并推送代码"
if [ ! -d .git ]; then
  git init -b main
fi
git remote remove origin 2>/dev/null || true
git remote add origin "https://x-access-token:${GITHUB_PAT}@github.com/${GITHUB_REPO}.git"
git add .github functions scripts index.html setup.sh deploy.sh package.json package-lock.json .gitignore
git -c user.name="cmcc-sync" -c user.email="cmcc-sync@local" commit -m "init: offline download sync to cmcc cloud" || true
git push -u origin main --force

if [ -n "${MOBILE_AUTH:-}" ]; then
  echo "==> 设置仓库 Secret MOBILE_AUTH"
  if command -v gh >/dev/null 2>&1; then
    echo "$GITHUB_PAT" | gh auth login --with-token >/dev/null 2>&1 || true
    if gh secret set MOBILE_AUTH --body "$MOBILE_AUTH" --repo "$GITHUB_REPO" >/dev/null 2>&1; then
      echo "Secret MOBILE_AUTH 已设置"
    else
      echo "PAT 无 Secrets 写权限，请到仓库 Settings -> Secrets -> Actions 手动添加 MOBILE_AUTH"
    fi
  else
    echo "未安装 gh，请到仓库 Settings -> Secrets -> Actions 手动添加 MOBILE_AUTH"
  fi
fi

echo "==> 完成。请运行 ./deploy.sh 更新 Cloudflare Pages 前端"
