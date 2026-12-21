#!/usr/bin/env bash
set -euo pipefail

# 用法：
#   CLOUDFLARE_API_TOKEN=cfut_xxx \
#   CLOUDFLARE_ACCOUNT_ID=账号ID \
#   ./deploy.sh
# 可选：CF_PAGES_PROJECT=cmcc-offline-download

: "${CLOUDFLARE_API_TOKEN:?请先设置 CLOUDFLARE_API_TOKEN}"
: "${CLOUDFLARE_ACCOUNT_ID:?请先设置 CLOUDFLARE_ACCOUNT_ID}"
PROJECT="${CF_PAGES_PROJECT:-cmcc-offline-download}"

cd "$(dirname "$0")"
rm -rf .cf-dist
mkdir -p .cf-dist
cp index.html .cf-dist/
cp -r functions .cf-dist/

echo "==> 准备 Functions 依赖"
npm install --omit=dev --registry=https://registry.npmjs.org --no-audit --no-fund >/dev/null

echo "==> 部署 Cloudflare Pages 项目: $PROJECT"
CLOUDFLARE_API_TOKEN="$CLOUDFLARE_API_TOKEN" \
CLOUDFLARE_ACCOUNT_ID="$CLOUDFLARE_ACCOUNT_ID" \
npm --registry=https://registry.npmjs.org exec --yes -- wrangler@latest \
  pages deploy .cf-dist --project-name="$PROJECT" --branch=main

rm -rf .cf-dist
echo "==> 部署完成"
