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
 *   GET  /download?asset=xxx  → 302 到 GitHub 签名直链（客户端内部用）
 *   GET  /download?platform=win|mac        → 自动选该平台最新安装包（同事下载用，链接永久有效）
 *   GET  /download?platform=win&version=2.10.1 → 指定版本的安装包
 *   GET  /latest?platform=win  → 同上（短链）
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
// ⚠ 所有密钥一律从 env 读（wrangler secret）。曾经写成裸全局变量 GH_TOKEN，
//   真实 Workers 运行时它是 undefined → ReferenceError，整个 Worker 500。
//   （本地测试靠 global.GH_TOKEN 蒙混过关，才没暴露。）
const DEFAULT_REPO = "BAO-Ww/amazon-translator";

function repoOf(env) {
  return (env && env.REPO) || DEFAULT_REPO;
}
function tokenOf(env) {
  return (env && env.GH_TOKEN) || "";
}
function accessKeyOf(env) {
  return (env && env.ACCESS_KEY) || "";
}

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

async function gh(env, path, accept = "application/vnd.github+json") {
  const url = `https://api.github.com${path}`;
  const res = await fetch(url, {
    headers: {
      "Authorization": `Bearer ${tokenOf(env)}`,
      "Accept": accept,
      "User-Agent": "amazon-translator-update-proxy",
      "X-GitHub-Api-Version": "2022-11-28",
    },
  });
  return res;
}

/** 校验访问密钥：优先 X-Access-Key 头，其次 ?key= 查询参数 */
function checkKey(env, url, request) {
  const need = accessKeyOf(env);
  if (!need) return true;
  const provided = request.headers.get("X-Access-Key") || url.searchParams.get("key");
  return provided === need;
}

/** 取 latest release 对象 */
async function fetchLatestRelease(env) {
  const res = await gh(env, `/repos/${repoOf(env)}/releases/latest`);
  if (!res.ok) {
    return { ok: false, status: res.status, body: await res.text() };
  }
  return { ok: true, data: await res.json() };
}

/** 取指定 tag 的 release（用于按版本号下载历史安装包） */
async function fetchReleaseByTag(env, tag) {
  const t = String(tag || "").trim().replace(/^v/, "");
  if (!t) return { ok: false, status: 400, body: "missing version" };
  const res = await gh(env, `/repos/${repoOf(env)}/releases/tags/v${t}`);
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

/**
 * 按平台挑单个安装包。
 *   platform: "win" | "windows" | "mac" | "macos" | "darwin"
 * 选包规则与 pickAssets 保持一致（Windows 优先 Setup 安装包）。
 */
function pickForPlatform(release, platform) {
  const p = String(platform || "").toLowerCase();
  const assets = release.assets || [];
  const exes = assets.filter((a) => (a.name || "").toLowerCase().endsWith(".exe"));

  if (p === "win" || p === "windows" || p === "exe" || p === "") {
    const setup = exes.find((a) => (a.name || "").toLowerCase().includes("-setup-"));
    if (setup) return setup;
    if (exes[0]) return exes[0];
    return null;
  }
  if (p === "mac" || p === "macos" || p === "darwin" || p === "dmg") {
    return assets.find((a) => (a.name || "").toLowerCase().endsWith(".dmg")) || null;
  }
  return null;
}

/**
 * 把一个 release 资产交给客户端。
 * asset API + octet-stream：
 *   GitHub 有两种行为 —— 老行为 302 到带签名的临时直链（省 Worker 流量），
 *   新行为直接 200 返回二进制流（实测 2026-10 已是这种）。
 * 两种都要支持，否则客户端下载 502。
 */
async function serveAsset(env, asset) {
  const assetRes = await gh(
    env,
    `/repos/${repoOf(env)}/releases/assets/${asset.id}`,
    "application/octet-stream"
  );

  // 情况一：302 签名直链 → 把客户端交给 GitHub CDN，Worker 不搬运流量
  if (assetRes.status === 302) {
    const location = assetRes.headers.get("Location") || "";
    if (!location) return json({ error: "empty location" }, 502);
    return new Response(null, {
      status: 302,
      headers: {
        Location: location,
        "Access-Control-Allow-Origin": "*",
        "Cache-Control": "no-store",
        "X-Asset-Name": asset.name,
        "X-Asset-Size": String(asset.size || 0),
        "X-Asset-Digest": asset.digest || "",
      },
    });
  }

  // 情况二：200 二进制流 → 流式转发（不占 Worker 内存）
  if (assetRes.status === 200) {
    const h = {
      "Content-Type": "application/octet-stream",
      "Content-Disposition": `attachment; filename="${asset.name}"`,
      "Access-Control-Allow-Origin": "*",
      "Cache-Control": "no-store",
      "X-Asset-Name": asset.name,
      "X-Asset-Digest": asset.digest || "",
    };
    const len = assetRes.headers.get("Content-Length") || asset.size || 0;
    if (len) h["Content-Length"] = String(len);
    return new Response(assetRes.body, { status: 200, headers: h });
  }

  return json(
    { error: "asset fetch failed", status: assetRes.status, detail: (await assetRes.text()).slice(0, 200) },
    502
  );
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
      if (!tokenOf(env)) return json({ ok: false, error: "GH_TOKEN not configured" }, 500);
      const r = await fetchLatestRelease(env);
      return json({
        ok: r.ok,
        repo: repoOf(env),
        latest: r.ok ? (r.data.tag_name || "") : null,
        status: r.status,
      });
    }

    if (path === "/version") {
      if (!checkKey(env, url, request)) return json({ error: "forbidden" }, 403);
      if (!tokenOf(env)) return json({ error: "GH_TOKEN not configured" }, 500);

      const r = await fetchLatestRelease(env);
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

    if (path === "/download" || path === "/latest") {
      if (!checkKey(env, url, request)) return json({ error: "forbidden" }, 403);
      if (!tokenOf(env)) return json({ error: "GH_TOKEN not configured" }, 500);

      const assetName = url.searchParams.get("asset");
      const platform = url.searchParams.get("platform") || url.searchParams.get("plat");
      const version = url.searchParams.get("version") || url.searchParams.get("v");

      // ── 情况一：显式给了 asset 名（客户端内部调用） ──
      if (assetName) {
        // 指定了版本号就用那个 tag 的 release，否则用 latest
        const rel = version
          ? await fetchReleaseByTag(env, version)
          : await fetchLatestRelease(env);
        if (!rel.ok) return json({ error: "github error", status: rel.status }, 502);

        const asset = (rel.data.assets || []).find(
          (a) => a.name === assetName || a.id === Number(assetName)
        );
        if (!asset) {
          return json({
            error: "asset not found",
            hint: "指定 asset 名只在该版本内有效；同事下载请用 ?platform=win",
            available: (rel.data.assets || []).map((a) => a.name),
          }, 404);
        }
        return await serveAsset(env, asset);
      }

      // ── 情况二：按平台取（同事下载用） ──
      // 不带 platform 时，从 User-Agent 猜；猜不出按 Windows（主用平台）
      let plat = platform;
      if (!plat) {
        const ua = (request.headers.get("User-Agent") || "").toLowerCase();
        plat = /mac|darwin|iphone/.test(ua) ? "mac" : "win";
      }

      // 带 version 就取指定 tag，否则取 latest
      const rel = version
        ? await fetchReleaseByTag(env, version)
        : await fetchLatestRelease(env);
      if (!rel.ok) {
        return json({ error: "github error", status: rel.status, detail: String(rel.body || "").slice(0, 200) }, 502);
      }

      const asset = pickForPlatform(rel.data, plat);
      if (!asset) {
        return json({
          error: "no asset for platform",
          platform: plat,
          version: rel.data.tag_name,
          available: (rel.data.assets || []).map((a) => a.name),
        }, 404);
      }
      return await serveAsset(env, asset);
    }

    return json({ error: "not found", paths: ["/health", "/version", "/download"] }, 404);
  },
};
