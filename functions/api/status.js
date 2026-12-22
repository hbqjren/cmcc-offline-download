// Cloudflare Pages Function: 查询最近离线下载任务状态

const JSON_HEADERS = { "Content-Type": "application/json; charset=utf-8" };

function json(data, status = 200) {
  return new Response(JSON.stringify(data), { status, headers: JSON_HEADERS });
}

// 固定按北京时间（UTC+8）格式化 GitHub Actions 的 UTC 时间
function toBeijingTime(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  const bj = new Date(d.getTime() + 8 * 60 * 60 * 1000);
  const p = (n) => String(n).padStart(2, "0");
  return `${bj.getUTCFullYear()}-${p(bj.getUTCMonth() + 1)}-${p(bj.getUTCDate())} ` +
    `${p(bj.getUTCHours())}:${p(bj.getUTCMinutes())}:${p(bj.getUTCSeconds())}`;
}

export async function onRequestGet({ env, request }) {
  const pat = env.GITHUB_PAT;
  const repo = env.GITHUB_REPO;
  if (!pat || !repo) {
    return json({ ok: false, error: "后端未配置 GITHUB_PAT 或 GITHUB_REPO" }, 500);
  }

  const url = new URL(request.url);
  const runId = url.searchParams.get("run_id");
  const headers = {
    Authorization: `Bearer ${pat}`,
    Accept: "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
    "User-Agent": "cmcc-offline-download",
  };

  try {
    const endpoint = runId
      ? `https://api.github.com/repos/${repo}/actions/runs/${encodeURIComponent(runId)}`
      : `https://api.github.com/repos/${repo}/actions/workflows/offline-download.yml/runs?per_page=5`;
    const res = await fetch(endpoint, { headers });
    if (!res.ok) {
      const text = await res.text();
      return json({ ok: false, error: `GitHub API HTTP ${res.status}: ${text.slice(0, 200)}` }, 502);
    }
    const data = await res.json();
    const normalize = (r) => ({
      id: r.id,
      status: r.status,
      conclusion: r.conclusion,
      created_at: r.created_at,
      created_at_bj: toBeijingTime(r.created_at),
      html_url: r.html_url,
      display_title: r.display_title,
    });
    const runs = (runId ? [data] : data.workflow_runs || []).map(normalize);
    return json({ ok: true, runs });
  } catch (err) {
    return json({ ok: false, error: String(err) }, 502);
  }
}
