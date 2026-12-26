// Cloudflare Pages Function：通过 GitHub Actions 搜索移动云盘文件并取回直链
// 复用 Pages 环境变量 GITHUB_PAT / GITHUB_REPO，无需额外绑定或密钥

const JSON_HEADERS = { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store" };
const json = (data, status = 200) => new Response(JSON.stringify(data), { status, headers: JSON_HEADERS });

function ghHeaders(env) {
  return {
    Authorization: `Bearer ${env.GITHUB_PAT}`,
    Accept: "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
    "Content-Type": "application/json",
    "User-Agent": "cmcc-offline-download",
  };
}

function apiBase(env) {
  return `https://api.github.com/repos/${env.GITHUB_REPO}`;
}

export async function onRequestPost({ request, env }) {
  if (!env.GITHUB_PAT || !env.GITHUB_REPO) {
    return json({ ok: false, error: "后端未配置 GITHUB_PAT 或 GITHUB_REPO" }, 500);
  }
  let body;
  try { body = await request.json(); } catch (_) {
    return json({ ok: false, error: "请求体不是合法 JSON" }, 400);
  }
  const keyword = String(body.keyword || "").trim().slice(0, 100);
  if (!keyword) return json({ ok: false, error: "请输入搜索关键词" }, 400);
  const getUrl = Boolean(body.get_url);
  const path = String(body.path || "/").trim() || "/";

  const headers = ghHeaders(env);
  const since = new Date(Date.now() - 5000);
  const res = await fetch(`${apiBase(env)}/actions/workflows/cloud139-search.yml/dispatches`, {
    method: "POST",
    headers,
    body: JSON.stringify({ ref: "main", inputs: { keyword, path, get_url: getUrl ? "true" : "false" } }),
  });
  if (res.status !== 204) {
    const detail = await res.text();
    return json({ ok: false, error: `GitHub API ${res.status}: ${detail.slice(0, 300)}` }, 502);
  }
  for (let i = 0; i < 4; i++) {
    const r = await fetch(`${apiBase(env)}/actions/workflows/cloud139-search.yml/runs?per_page=5&event=workflow_dispatch`, { headers });
    if (r.ok) {
      const data = await r.json();
      const run = (data.workflow_runs || []).find(x => new Date(x.created_at) >= since);
      if (run) return json({ ok: true, run_id: run.id, html_url: run.html_url });
    }
    await new Promise(resolve => setTimeout(resolve, 1000));
  }
  return json({ ok: true, run_id: null });
}

export async function onRequestGet({ request, env }) {
  if (!env.GITHUB_PAT || !env.GITHUB_REPO) {
    return json({ ok: false, error: "后端未配置 GITHUB_PAT 或 GITHUB_REPO" }, 500);
  }
  const runId = String(new URL(request.url).searchParams.get("run_id") || "").trim();
  if (!/^\d{1,20}$/.test(runId)) return json({ ok: false, error: "run_id 无效" }, 400);

  try {
    const res = await fetch(`${apiBase(env)}/actions/runs/${runId}/jobs`, { headers: ghHeaders(env) });
    if (!res.ok) return json({ ok: false, error: `GitHub API ${res.status}` }, 502);
    const data = await res.json();
    const job = (data.jobs || [])[0];
    if (!job) return json({ ok: true, status: "queued" });
    const decode = (s) => JSON.parse(new TextDecoder().decode(Uint8Array.from(atob(s), c => c.charCodeAt(0))));
    const encoded = job.outputs && job.outputs.result;
    let result = encoded ? decode(encoded) : null;
    if (!result && job.status === "completed" && job.conclusion === "success") {
      const logRes = await fetch(`${apiBase(env)}/actions/jobs/${job.id}/logs`, { headers: ghHeaders(env) });
      if (logRes.ok) {
        const match = (await logRes.text()).match(/result=([A-Za-z0-9+/=]{8,})/);
        if (match) result = decode(match[1]);
      }
    }
    return json({ ok: true, status: job.status, conclusion: job.conclusion, result });
  } catch (err) {
    return json({ ok: false, error: String(err) }, 502);
  }
}
