// Cloudflare Pages Function：代理触发 GitHub Actions
// Cloudflare 环境变量：GITHUB_PAT（仅授权目标仓库 Actions: Read and write）
const CORS = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "POST, OPTIONS",
  "Access-Control-Allow-Headers": "Content-Type"
};

const json = (data, status = 200) => new Response(JSON.stringify(data), {
  status,
  headers: { ...CORS, "Content-Type": "application/json; charset=utf-8" }
});

export async function onRequestOptions() {
  return new Response(null, { status: 204, headers: CORS });
}

export async function onRequestPost({ request, env }) {
  const pat = env.GITHUB_PAT;
  if (!pat) return json({ ok: false, error: "Cloudflare 未配置 GITHUB_PAT 环境变量" }, 500);

  let body;
  try { body = await request.json(); } catch (_) {
    return json({ ok: false, error: "请求体不是合法 JSON" }, 400);
  }
  const url = String(body.url || body.urls || "").trim().split(/\s+/)[0];
  if (!url) return json({ ok: false, error: "缺少下载地址" }, 400);

  const repo = env.GITHUB_REPO || "hbqjren/cmcc-offline-download";
  const targetDir = String(body.target_dir || "/离线下载").trim() || "/离线下载";
  const filename = String(body.filename || "").trim();

  const res = await fetch(
    `https://api.github.com/repos/${repo}/actions/workflows/offline-download.yml/dispatches`,
    {
      method: "POST",
      headers: {
        "Authorization": `Bearer ${pat}`,
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "Content-Type": "application/json",
        "User-Agent": "cmcc-offline-download"
      },
      body: JSON.stringify({
        ref: "main",
        inputs: { url, target_dir: targetDir, filename }
      })
    }
  );

  if (res.status !== 204) {
    const detail = await res.text();
    return json({ ok: false, error: `GitHub API ${res.status}: ${detail.slice(0, 300)}` }, 502);
  }
  return json({ ok: true });
}
