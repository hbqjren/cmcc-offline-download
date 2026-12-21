// Cloudflare Pages Function: 提交离线下载任务到 GitHub Actions
// 环境变量（Pages Secrets）: GITHUB_PAT, GITHUB_REPO, MOBILE_AUTH, GITHUB_REF(可选)

const JSON_HEADERS = { "Content-Type": "application/json; charset=utf-8" };

function json(data, status = 200) {
  return new Response(JSON.stringify(data), { status, headers: JSON_HEADERS });
}

function validateAuth(auth) {
  const raw = String(auth || "").trim().replace(/^Basic\s+/i, "");
  if (!raw) return null;
  try {
    const atobText = atob(raw);
    const decoded = decodeURIComponent(
      Array.from(atobText, (c) => "%" + c.charCodeAt(0).toString(16).padStart(2, "0")).join("")
    );
    const parts = decoded.split(":");
    if (parts.length >= 3 && parts[1] && parts[2]) return raw;
  } catch (_) {}
  return null;
}

function parseUrls(raw) {
  let list = [];
  if (Array.isArray(raw)) {
    list = raw;
  } else if (typeof raw === "string") {
    const text = raw.trim();
    if (text.startsWith("[")) {
      try {
        const parsed = JSON.parse(text);
        if (Array.isArray(parsed)) list = parsed;
      } catch (_) {}
    }
    if (!list.length) list = text.split(/\r?\n/);
  }
  return list
    .map((u) => String(u || "").trim())
    .filter((u) => /^https?:\/\/\S+$/i.test(u))
    .slice(0, 20);
}

export async function onRequestPost({ request, env }) {
  const pat = env.GITHUB_PAT;
  const repo = env.GITHUB_REPO;
  if (!pat || !repo) {
    return json({ ok: false, error: "后端未配置 GITHUB_PAT 或 GITHUB_REPO" }, 500);
  }

  let body;
  try {
    body = await request.json();
  } catch (_) {
    return json({ ok: false, error: "请求体不是合法 JSON" }, 400);
  }

  const urls = parseUrls(body.urls);
  if (!urls.length) {
    return json({ ok: false, error: "请填写至少一个 http/https 下载链接" }, 400);
  }

  const auth = validateAuth(body.auth) || validateAuth(env.MOBILE_AUTH);
  if (!auth) {
    return json({ ok: false, error: "移动云盘 Authorization 无效，请在下方输入框更新" }, 400);
  }

  const parentFileId = String(body.parent_file_id || "/").trim() || "/";
  const apiBase = `https://api.github.com/repos/${repo}`;
  const ghHeaders = {
    Authorization: `Bearer ${pat}`,
    Accept: "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
    "User-Agent": "cmcc-offline-download",
    "Content-Type": "application/json",
  };

  let ref = env.GITHUB_REF || "main";
  try {
    const repoRes = await fetch(apiBase, { headers: ghHeaders });
    if (repoRes.ok) {
      const info = await repoRes.json();
      if (info && info.default_branch) ref = info.default_branch;
    }
  } catch (_) {}

  const dispatch = await fetch(`${apiBase}/actions/workflows/offline-download.yml/dispatches`, {
    method: "POST",
    headers: ghHeaders,
    body: JSON.stringify({
      ref,
      inputs: {
        urls: JSON.stringify(urls),
        auth,
        parent_file_id: parentFileId,
      },
    }),
  });

  if (!dispatch.ok) {
    const detail = await dispatch.text().catch(() => "");
    let message = `GitHub Actions 触发失败（HTTP ${dispatch.status}）`;
    try {
      const err = JSON.parse(detail);
      if (err.message) message += `: ${err.message}`;
    } catch (_) {}
    return json({ ok: false, error: message }, 502);
  }

  // 获取刚创建的 run ID（用于前端轮询）
  let runId = null;
  try {
    const runsRes = await fetch(`${apiBase}/actions/workflows/offline-download.yml/runs?per_page=1`, {
      headers: ghHeaders,
    });
    if (runsRes.ok) {
      const runs = await runsRes.json();
      runId = runs.workflow_runs?.[0]?.id || null;
    }
  } catch (_) {}

  return json({
    ok: true,
    message: `已提交 ${urls.length} 个下载任务`,
    run_id: runId,
    count: urls.length,
  });
}
