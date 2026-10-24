/**
 * 亚马逊翻译 · 更新代理（Cloudflare Worker）
 *
 * 用途：让客户端在 GitHub 仓库转私有后，仍能在软件内自动检查更新 + 下载安装包。
 *
 * 原理：
 *   - 仓库私有时，GitHub API 对匿名请求返回 404（不泄露仓库是否存在）。
 *   - 本 Worker 持有 PAT（只存在服务端 secrets），代替客户端去问 GitHub。
 *   - 下载走 GitHub asset API 的 302 签名直链：Worker 不转发 26MB 流量，
 *     只做一次 302 重定向，客户端从 GitHub CDN 直下，几乎不耗 Worker 配额。
 *
 * 路由：
 *   GET  /health              → {"ok":true,"repo":"...","latest":"2.8.9"}
 *   GET  /version             → {"version":"2.8.9","tag":"v2.8.9","assets":{...}}
 *   GET  /download?asset=xxx  → 302 到 GitHub 签名直链
 *
 * 环境变量（wrangler secret put）：
 *   GH_TOKEN   必需。PAT（fine-grained 最佳，只需这个仓的 Contents:Read）
 *   REPO       可选。默认 BAO-Ww/amazon-translator
 *   ACCESS_KEY 可选。设置后客户端必须带 ?key= 或 X-Access-Key 头，防被人白嫖
 *
 * 部署（见 README_DEPLOY.md）：
 *   npm i -g wrangler
 *   wrangler secret put GH_TOKEN
 *   wrangler deploy
 */

// ---------- 配置 ----------
const REPO = "BAO-Ww/amazon-translator";
const ACCESS_KEY = "";   // 留空 = 不鉴权（任何人都能查版本/下载）；建议填一串随机串

// ---------- 工具 ----------
function json(data, status = 200, headers = {}) {
  return new Response(JSON.stringify(data), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      "Access-Control-Allow-Origin": "*",
      "Cache-Control": "no-store",
      ...headers,
    },
  });
}

async function gh(path, accept = "application/vnd.github+json") {
  const url = `https://api.github.com${path}`;
  const res = await fetch(url, {
    headers: {
      "Authorization": `Bearer ${GH_TOKEN}`,
      "Accept": accept,
      "User-Agent": "amazon-translator-update-proxy",
      "X-GitHub-Api-Version": "2022-11-28",
    },
  });
  return res;
}

/** 校验访问密钥：优先 X-Access-Key 头，其次 ?key= 查询参数 */
function checkKey(url, request) {
  if (!ACCESS_KEY) return true;
  const provided = request.headers.get("X-Access-Key") || url.searchParams.get("key");
  return provided === ACCESS_KEY;
}

/** 取 latest release 对象 */
async function fetchLatestRelease() {
  const res = await gh(`/repos/${REPO}/releases/latest`);
  if (!res.ok) {
    return { ok: false, status: res.status, body: await res.text() };
  }
  return { ok: true, data: await res.json() };
}

/** 资产打包成统一结构（带 digest = sha256，客户端下载后校验完整性） */
function packAsset(a) {
  return {
    name: a.name,
    size: a.size || 0,
    id: a.id,
    digest: a.digest || "",
  };
}

/**
 * 从 release 里挑出各平台安装包。
 * 选包规则必须与客户端 amazon_translator/updater.py 一致：
 *   Windows 优先 AmazonTranslator-Setup-*.exe（安装包，能静默升级），
 *   回退 AmazonTranslator-v*.exe（裸 exe，只能手动替换）。
 */
function pickAssets(release) {
  const out = {};
  const assets = release.assets || [];
  const exes = assets.filter((a) => (a.name || "").toLowerCase().endsWith(".exe"));
  const setup = exes.find((a) => (a.name || "").toLowerCase().includes("-setup-"));
  if (setup) {
    out.windows = packAsset(setup);
  } else if (exes[0]) {
    out.windows = packAsset(exes[0]);
  }
  const mac = assets.find((a) => (a.name || "").toLowerCase().endsWith(".dmg"));
  if (mac) {
    out.macos = packAsset(mac);
  }
  return out;
}

// ---------- 路由 ----------
export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const path = url.pathname.replace(/\/+$/, "") || "/";

    // CORS 预检
    if (request.method === "OPTIONS") {
      return new Response(null, {
        status: 204,
        headers: {
          "Access-Control-Allow-Origin": "*",
          "Access-Control-Allow-Methods": "GET, OPTIONS",
          "Access-Control-Allow-Headers": "X-Access-Key",
          "Access-Control-Max-Age": "86400",
        },
      });
    }

    if (path === "/health") {
      if (!GH_TOKEN) return json({ ok: false, error: "GH_TOKEN not configured" }, 500);
      const r = await fetchLatestRelease();
      return json({
        ok: r.ok,
        repo: REPO,
        latest: r.ok ? (r.data.tag_name || "") : null,
        status: r.status,
      });
    }

    if (path === "/version") {
      if (!checkKey(url, request)) return json({ error: "forbidden" }, 403);
      if (!GH_TOKEN) return json({ error: "GH_TOKEN not configured" }, 500);

      const r = await fetchLatestRelease();
      if (!r.ok) {
        return json({ error: "github error", status: r.status, detail: r.body.slice(0, 200) }, 502);
      }
      const rel = r.data;
      const tag = rel.tag_name || "";
      return json({
        version: tag.replace(/^v/, ""),
        tag,
        published_at: rel.published_at,
        notes: (rel.body || "").slice(0, 4000),
        assets: pickAssets(rel),
        url: rel.html_url,
      });
    }

    if (path === "/download") {
      if (!checkKey(url, request)) return json({ error: "forbidden" }, 403);
      if (!GH_TOKEN) return json({ error: "GH_TOKEN not configured" }, 500);

      const assetName = url.searchParams.get("asset");
      if (!assetName) return json({ error: "missing asset param" }, 400);

      const r = await fetchLatestRelease();
      if (!r.ok) return json({ error: "github error", status: r.status }, 502);

      const asset = (r.data.assets || []).find(
        (a) => a.name === assetName || a.id === Number(assetName)
      );
      if (!asset) return json({ error: "asset not found" }, 404);

      // asset API + octet-stream → GitHub 返回 302 到带签名的临时直链
      const assetRes = await gh(
        `/repos/${REPO}/releases/assets/${asset.id}`,
        "application/octet-stream"
      );
      if (assetRes.status !== 302) {
        return json(
          { error: "no signed url", status: assetRes.status, detail: (await assetRes.text()).slice(0, 200) },
          502
        );
      }
      const location = assetRes.headers.get("Location") || "";
      if (!location) return json({ error: "empty location" }, 502);

      // 直接 302 把客户端交给 GitHub CDN，Worker 不搬运 26MB 流量
      return new Response(null, {
        status: 302,
        headers: {
          Location: location,
          "Access-Control-Allow-Origin": "*",
          "Cache-Control": "no-store",
          "X-Asset-Name": asset.name,
          "X-Asset-Size": String(asset.size || 0),
        },
      });
    }

    return json({ error: "not found", paths: ["/health", "/version", "/download"] }, 404);
  },
};
