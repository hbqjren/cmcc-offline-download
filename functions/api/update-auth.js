// Cloudflare Pages Function: 校验并更新移动云盘 Authorization
// 可选环境变量: CF_API_TOKEN, CF_ACCOUNT_ID, CF_PAGES_PROJECT（用于同步后端默认 Secret）

const JSON_HEADERS = { "Content-Type": "application/json; charset=utf-8" };

function json(data, status = 200) {
  return new Response(JSON.stringify(data), { status, headers: JSON_HEADERS });
}

function decodeBase64Utf8(value) {
  const binary = atob(value);
  const bytes = Uint8Array.from(binary, (c) => c.charCodeAt(0));
  return new TextDecoder("utf-8").decode(bytes);
}

export async function onRequestPost({ request, env }) {
  let body;
  try {
    body = await request.json();
  } catch (_) {
    return json({ ok: false, error: "请求体不是合法 JSON" }, 400);
  }

  const raw = String(body.auth || "").trim().replace(/^Basic\s+/i, "");
  if (!raw) {
    return json({ ok: false, error: "Authorization 不能为空" }, 400);
  }
  let account = "";
  try {
    const decoded = decodeBase64Utf8(raw);
    const parts = decoded.split(":");
    if (parts.length < 3 || !parts[1] || !parts[2]) {
      return json({ ok: false, error: "Authorization 格式不正确，应包含 mobile:账号:令牌" }, 400);
    }
    account = parts[1];
  } catch (_) {
    return json({ ok: false, error: "Authorization 不是合法的 Base64 编码" }, 400);
  }

  let synced = false;
  if (env.CF_API_TOKEN && env.CF_ACCOUNT_ID && env.CF_PAGES_PROJECT) {
    try {
      const projectUrl = `https://api.cloudflare.com/client/v4/accounts/${env.CF_ACCOUNT_ID}/pages/projects/${env.CF_PAGES_PROJECT}`;
      const getRes = await fetch(projectUrl, {
        headers: { Authorization: `Bearer ${env.CF_API_TOKEN}` },
      });
      if (getRes.ok) {
        const project = (await getRes.json()).result || {};
        const prod = project.deployment_configs?.production || {};
        const envVars = { ...(prod.env_vars || {}) };
        envVars.MOBILE_AUTH = { type: "secret_text", value: raw };
        const patchRes = await fetch(projectUrl, {
          method: "PATCH",
          headers: {
            Authorization: `Bearer ${env.CF_API_TOKEN}`,
            "Content-Type": "application/json",
          },
          body: JSON.stringify({
            deployment_configs: {
              production: {
                env_vars: envVars,
                ...(prod.compatibility_date ? { compatibility_date: prod.compatibility_date } : {}),
                ...(prod.compatibility_flags ? { compatibility_flags: prod.compatibility_flags } : {}),
                ...(prod.wrangler_config_hash ? { wrangler_config_hash: prod.wrangler_config_hash } : {}),
              },
            },
          }),
        });
        synced = patchRes.ok;
      }
    } catch (_) {}
  }

  const masked = account.length >= 7 ? account.slice(0, 3) + "****" + account.slice(-4) : "****";
  return json({
    ok: true,
    auth: raw,
    account_masked: masked,
    backend_synced: synced,
    message: synced
      ? `授权已更新并同步到后端默认配置（账号 ${masked}）`
      : `授权已更新并保存在当前浏览器（账号 ${masked}）`,
  });
}
