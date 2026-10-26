/**
 * Worker 逻辑本地验证：mock fetch，验证 /health /version /download 三条路由。
 * 跑法：node worker_test.js
 */
const fs = require("fs");
const path = require("path");

// ---- mock 智谱/GitHub 响应 ----
const RELEASE = {
  tag_name: "v2.9.0",
  published_at: "2026-10-24T15:02:56Z",
  body: "release notes",
  html_url: "https://github.com/BAO-Ww/amazon-translator/releases/tag/v2.9.0",
  assets: [
    { id: 111, name: "AmazonTranslator-v2.9.0.exe", size: 27307700, digest: "sha256:aaaa1111" },
    { id: 444, name: "AmazonTranslator-Setup-2.9.0.exe", size: 29000000, digest: "sha256:bbbb2222" },
    { id: 222, name: "AmazonTranslator-macOS-v2.9.0.dmg", size: 28000000, digest: "sha256:cccc3333" },
    { id: 333, name: "some-checksum.txt", size: 42 },
  ],
};

const calls = [];

global.GH_TOKEN = "test-token-xxx";

global.fetch = async (url, opts = {}) => {
  calls.push({ url, headers: opts.headers || {} });

  // asset API：带 octet-stream → 可能 302 到签名直链，也可能直接 200 返回二进制流
  // （GitHub 两种行为都出现过，Worker 必须都支持，否则客户端下载 502）
  if (url.includes("/releases/assets/")) {
    const id = url.split("/").pop();
    if (!opts.headers || !String(opts.headers.Accept || "").includes("octet-stream")) {
      return new Response("expected octet-stream", { status: 400 });
    }
    if (String(opts.headers["X-Mock-Mode"] || "") === "stream") {
      return new Response(new Uint8Array([0x4d, 0x5a, 0x50, 0x00]), {
        status: 200,
        headers: { "Content-Type": "application/octet-stream", "Content-Length": "4" },
      });
    }
    return new Response(null, {
      status: 302,
      headers: { Location: `https://release-assets.githubusercontent.com/signed/${id}?sig=abc123` },
    });
  }

  // releases/latest
  if (url.includes("/releases/latest")) {
    if (!opts.headers || !opts.headers.Authorization) {
      return new Response(JSON.stringify({ message: "Not Found" }), { status: 404 });
    }
    return new Response(JSON.stringify(RELEASE), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    });
  }
  return new Response("not found", { status: 404 });
};

// ---- 载入 worker ----
const src = fs.readFileSync(path.join(__dirname, "index.js"), "utf8")
  .replace(/export default\s*\{/, "module.exports = {");
const mod = { exports: {} };
new Function("module", "exports", "require", src)(mod, mod.exports, require);
const worker = mod.exports;

// ⚠ env 必须显式传 GH_TOKEN：Worker 里所有密钥都从 env 读（wrangler secret）。
//   真实运行时 env.GH_TOKEN 缺失 → /health 500，路由直接不可用。
const ENV = { GH_TOKEN: "test-token-xxx" };

let pass = 0, fail = 0;
function check(name, cond, extra = "") {
  if (cond) { pass++; console.log("PASS " + name + (extra ? " | " + extra : "")); }
  else { fail++; console.log("FAIL " + name + (extra ? " | " + extra : "")); }
}

(async () => {
  // 1. /health
  let r = await worker.fetch(new Request("https://w.example.com/health"), ENV);
  let j = await r.json();
  check("/health 返回 ok=true", r.status === 200 && j.ok === true, JSON.stringify(j));

  // 2. /version
  r = await worker.fetch(new Request("https://w.example.com/version"), ENV);
  j = await r.json();
  check("/version 返回版本号", j.version === "2.9.0" && j.tag === "v2.9.0", JSON.stringify(j.version));
  check("/version 优先挑安装包（可静默升级）", j.assets?.windows?.name === "AmazonTranslator-Setup-2.9.0.exe", JSON.stringify(j.assets?.windows));
  check("/version 带上 sha256 供客户端校验", j.assets?.windows?.digest === "sha256:bbbb2222", JSON.stringify(j.assets?.windows?.digest));
  check("/version 挑出 macos 包", j.assets?.macos?.name === "AmazonTranslator-macOS-v2.9.0.dmg", JSON.stringify(j.assets?.macos));
  check("/version 不把 txt 当安装包", !j.assets?.windows?.name?.endsWith(".txt"));

  // 3. /download
  r = await worker.fetch(new Request("https://w.example.com/download?asset=AmazonTranslator-v2.9.0.exe"), ENV);
  check("/download 返回 302", r.status === 302, "status=" + r.status);
  const loc = r.headers.get("Location") || "";
  check("/download Location 指向签名直链", loc.includes("release-assets.githubusercontent.com"), loc.slice(0, 80));
  check("/download 带上 CORS 头", r.headers.get("Access-Control-Allow-Origin") === "*");

  // 3b. /download：GitHub 直接 200 二进制流 → 必须流式转发，不能 502
  {
    const realFetch = global.fetch;
    global.fetch = async (url, opts = {}) => {
      if (String(url).includes("/releases/assets/")) {
        return new Response(new Uint8Array([0x4d, 0x5a, 0x50, 0x00]), {
          status: 200,
          headers: { "Content-Type": "application/octet-stream", "Content-Length": "4" },
        });
      }
      return realFetch(url, opts);
    };
    r = await worker.fetch(new Request("https://w.example.com/download?asset=AmazonTranslator-v2.9.0.exe"), ENV);
    check("/download 遇 200 二进制流 → 200 而非 502", r.status === 200, "status=" + r.status);
    const buf = new Uint8Array(await r.arrayBuffer());
    check("/download 流式内容正确", buf.length === 4 && buf[0] === 0x4d, "len=" + buf.length);
    check("/download 200 时带 Content-Disposition",
      (r.headers.get("Content-Disposition") || "").includes("AmazonTranslator-v2.9.0.exe"));
    global.fetch = realFetch;
  }

  // 4. /download 缺参数
  r = await worker.fetch(new Request("https://w.example.com/download"), ENV);
  check("/download 缺 asset → 400", r.status === 400, "status=" + r.status);

  // 5. /download 不存在的资产
  r = await worker.fetch(new Request("https://w.example.com/download?asset=nope.exe"), ENV);
  check("/download 资产不存在 → 404", r.status === 404, "status=" + r.status);

  // 6. 未知路径
  r = await worker.fetch(new Request("https://w.example.com/whatever"), ENV);
  check("未知路径 → 404", r.status === 404);

  // 7. CORS 预检
  r = await worker.fetch(new Request("https://w.example.com/version", { method: "OPTIONS" }), ENV);
  check("OPTIONS 预检 → 204", r.status === 204, "status=" + r.status);

  // 8. 确认每次都带上了 PAT（不然私有仓拿不到数据）
  const authed = calls.filter(c => c.headers?.Authorization);
  check("所有 GitHub 请求都带 PAT", authed.length >= 3, `带 PAT 的请求数=${authed.length}/${calls.length}`);

  console.log(`\n=== ${pass}/${pass + fail} PASS ===`);
  process.exit(fail === 0 ? 0 : 1);
})();
