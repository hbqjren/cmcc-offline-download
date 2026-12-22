// Cloudflare Pages Function: GitHub Actions 实时进度上报与查询
// 依赖 Pages 绑定: PROGRESS_KV (KV namespace), PROGRESS_TOKEN (secret)

const JSON_HEADERS = {
  "Content-Type": "application/json; charset=utf-8",
  "Cache-Control": "no-store, max-age=0",
};

function json(data, status = 200) {
  return new Response(JSON.stringify(data), { status, headers: JSON_HEADERS });
}

function safeEqual(a, b) {
  if (typeof a !== "string" || typeof b !== "string" || a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i++) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return diff === 0;
}

function clampNumber(value, max = Number.MAX_SAFE_INTEGER) {
  const n = Number(value);
  if (!Number.isFinite(n) || n < 0) return 0;
  return Math.min(n, max);
}

function normalizeDownload(item) {
  if (!item || typeof item !== "object") return null;
  const completed = clampNumber(item.completed);
  const total = clampNumber(item.total);
  return {
    name: String(item.name || "未命名").slice(0, 240),
    url: String(item.url || "").slice(0, 2048),
    status: String(item.status || "waiting").slice(0, 24),
    completed,
    total,
    percent: total > 0 ? Math.min(100, Math.round((completed / total) * 1000) / 10) : 0,
    speed: clampNumber(item.speed),
    connections: Math.min(64, Math.floor(clampNumber(item.connections))),
    eta: clampNumber(item.eta, 86400 * 365),
    error: String(item.error || "").slice(0, 400),
  };
}

function normalizeUpload(item) {
  if (!item || typeof item !== "object") return null;
  const size = clampNumber(item.size);
  const uploadedBytes = Math.min(size || Number.MAX_SAFE_INTEGER, clampNumber(item.uploaded_bytes));
  const totalParts = Math.min(20000, Math.floor(clampNumber(item.total_parts)));
  return {
    name: String(item.name || "未命名").slice(0, 240),
    status: String(item.status || "pending").slice(0, 24),
    size,
    uploaded_bytes: uploadedBytes,
    total_parts: totalParts,
    uploaded_parts: Math.min(totalParts, Math.floor(clampNumber(item.uploaded_parts))),
    part_size: clampNumber(item.part_size),
    speed: clampNumber(item.speed),
    elapsed: clampNumber(item.elapsed, 86400 * 365),
    eta: clampNumber(item.eta, 86400 * 365),
    error: String(item.error || "").slice(0, 400),
  };
}

export async function onRequestPost({ request, env }) {
  const kv = env.PROGRESS_KV;
  const secret = env.PROGRESS_TOKEN;
  if (!kv || !secret) {
    return json({ ok: false, error: "后端未配置 PROGRESS_KV 或 PROGRESS_TOKEN" }, 500);
  }
  const token = request.headers.get("x-progress-token") || "";
  if (!safeEqual(token, secret)) {
    return json({ ok: false, error: "无权上报进度" }, 403);
  }

  let body;
  try {
    body = await request.json();
  } catch (_) {
    return json({ ok: false, error: "请求体不是合法 JSON" }, 400);
  }
  const runId = String(body?.run_id || "").trim();
  if (!/^\d{1,20}$/.test(runId)) {
    return json({ ok: false, error: "run_id 无效" }, 400);
  }

  const downloads = (Array.isArray(body.downloads) ? body.downloads : []).slice(0, 50)
    .map(normalizeDownload).filter(Boolean);
  const uploads = (Array.isArray(body.uploads) ? body.uploads : []).slice(0, 50)
    .map(normalizeUpload).filter(Boolean);

  const record = {
    run_id: runId,
    updated_at: new Date().toISOString(),
    phase: String(body.phase || "download").slice(0, 32),
    stage_text: String(body.stage_text || "").slice(0, 200),
    message: String(body.message || "").slice(0, 500),
    downloads,
    uploads,
    totals: {
      download_bytes: clampNumber(body?.totals?.download_bytes),
      download_total: clampNumber(body?.totals?.download_total),
      download_speed: clampNumber(body?.totals?.download_speed),
      upload_bytes: clampNumber(body?.totals?.upload_bytes),
      upload_total: clampNumber(body?.totals?.upload_total),
      upload_speed: clampNumber(body?.totals?.upload_speed),
    },
  };

  try {
    const ttl = 86400; // 24 小时
    await kv.put(`run:${runId}`, JSON.stringify(record), { expirationTtl: ttl });
    await kv.put("latest_run", runId, { expirationTtl: ttl });
    return json({ ok: true });
  } catch (err) {
    return json({ ok: false, error: String(err) }, 500);
  }
}

export async function onRequestGet({ request, env }) {
  const kv = env.PROGRESS_KV;
  if (!kv) {
    return json({ ok: false, error: "后端未配置 PROGRESS_KV" }, 500);
  }
  const url = new URL(request.url);
  const runId = String(url.searchParams.get("run_id") || "").trim();
  const key = /^\d{1,20}$/.test(runId) ? `run:${runId}` : "latest_run";
  try {
    const raw = await kv.get(key);
    return json({ ok: true, progress: raw ? JSON.parse(raw) : null });
  } catch (err) {
    return json({ ok: false, error: String(err) }, 500);
  }
}
