// Cloudflare Pages Function: 校验并更新移动云盘 Authorization
// 同步范围：当前浏览器（前端 localStorage）、Cloudflare Pages Secret、GitHub Actions Secret
// 可选环境变量: CF_API_TOKEN, CF_ACCOUNT_ID, CF_PAGES_PROJECT, GITHUB_PAT, GITHUB_REPO

import nacl from "tweetnacl";
import { blake2b } from "blakejs";

const JSON_HEADERS = { "Content-Type": "application/json; charset=utf-8" };

function json(data, status = 200) {
  return new Response(JSON.stringify(data), { status, headers: JSON_HEADERS });
}

function decodeBase64Utf8(value) {
  const binary = atob(value);
  const bytes = Uint8Array.from(binary, (c) => c.charCodeAt(0));
  return new TextDecoder("utf-8").decode(bytes);
}

function base64ToBytes(value) {
  return Uint8Array.from(atob(value), (c) => c.charCodeAt(0));
}

function bytesToBase64(bytes) {
  let binary = "";
  for (let i = 0; i < bytes.length; i++) binary += String.fromCharCode(bytes[i]);
  return btoa(binary);
}

async function syncPagesSecret(env, raw) {
  if (!env.CF_API_TOKEN || !env.CF_ACCOUNT_ID || !env.CF_PAGES_PROJECT) return "skip";
  const projectUrl = `https://api.cloudflare.com/client/v4/accounts/${env.CF_ACCOUNT_ID}/pages/projects/${env.CF_PAGES_PROJECT}`;
  // 注意：Cloudflare API 读取 secret_text 时 value 为空，不能整体回写 env_vars，
  // 否则会把其他 Secrets 清空；这里只提交 MOBILE_AUTH 一项。
  const patchRes = await fetch(projectUrl, {
    method: "PATCH",
    headers: {
      Authorization: `Bearer ${env.CF_API_TOKEN}`,
      "Content-Type": "application/json",
    },
    body: JSON.stringify({
      deployment_configs: {
        production: {
          env_vars: { MOBILE_AUTH: { type: "secret_text", value: raw } },
        },
      },
    }),
  });
  return patchRes.ok ? "ok" : `PATCH ${patchRes.status}`;
}

async function syncGithubSecret(env, raw) {
  if (!env.GITHUB_PAT || !env.GITHUB_REPO) return "skip";
  const headers = {
    Authorization: `Bearer ${env.GITHUB_PAT}`,
    Accept: "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
    "User-Agent": "cmcc-offline-download",
  };
  const keyRes = await fetch(
    `https://api.github.com/repos/${env.GITHUB_REPO}/actions/secrets/public-key`,
    { headers }
  );
  if (!keyRes.ok) return `KEY ${keyRes.status}`;
  // key_id 为 19 位数字，必须按字符串提取，避免 JSON.parse 精度丢失导致 422
  const keyText = await keyRes.text();
  const keyIdMatch = keyText.match(/"key_id"\s*:\s*"?(\d+)"?/);
  const keyMatch = keyText.match(/"key"\s*:\s*"([^"]+)"/);
  if (!keyIdMatch || !keyMatch) return "KEY parse";
  const key_id = keyIdMatch[1];
  const recipientPk = base64ToBytes(keyMatch[1]);
  // libsodium crypto_box_seal: ephemeral_pk || crypto_box(msg, blake2b(ephemeral_pk || pk, 24), pk, ephemeral_sk)
  const ephemeral = nacl.box.keyPair();
  const nonceInput = new Uint8Array(ephemeral.publicKey.length + recipientPk.length);
  nonceInput.set(ephemeral.publicKey, 0);
  nonceInput.set(recipientPk, ephemeral.publicKey.length);
  const nonce = blake2b(nonceInput, null, 24);
  const box = nacl.box(
    new TextEncoder().encode(raw),
    nonce,
    recipientPk,
    ephemeral.secretKey
  );
  const sealed = new Uint8Array(ephemeral.publicKey.length + box.length);
  sealed.set(ephemeral.publicKey, 0);
  sealed.set(box, ephemeral.publicKey.length);
  const putRes = await fetch(
    `https://api.github.com/repos/${env.GITHUB_REPO}/actions/secrets/MOBILE_AUTH`,
    {
      method: "PUT",
      headers: { ...headers, "Content-Type": "application/json" },
      body: JSON.stringify({ encrypted_value: bytesToBase64(sealed), key_id }),
    }
  );
  return putRes.ok ? "ok" : `PUT ${putRes.status}`;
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

  let pagesSync = "error";
  let githubSync = "error";
  try { pagesSync = await syncPagesSecret(env, raw); } catch (_) {}
  try { githubSync = await syncGithubSecret(env, raw); } catch (_) {}
  const pagesSynced = pagesSync === "ok";
  const githubSynced = githubSync === "ok";

  const masked = account.length >= 7 ? account.slice(0, 3) + "****" + account.slice(-4) : "****";
  const targets = [];
  if (pagesSynced) targets.push("后端默认配置");
  if (githubSynced) targets.push("GitHub Secrets");
  return json({
    ok: true,
    auth: raw,
    account_masked: masked,
    backend_synced: pagesSynced,
    github_synced: githubSynced,
    sync_status: { pages: pagesSync, github: githubSync },
    message: targets.length
      ? `授权已更新并同步到${targets.join("、")}（账号 ${masked}）`
      : `授权已更新并保存在当前浏览器（账号 ${masked}）`,
  });
}
