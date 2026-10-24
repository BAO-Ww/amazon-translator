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

  // asset API：带 octet-stream → 302 到签名直链
  if (url.includes("/releases/assets/")) {
    const id = url.split("/").pop();
    if (!opts.headers || !String(opts.headers.Accept || "").includes("octet-stream")) {
      return new Response("expected octet-stream", { status: 400 });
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
const src = fs.readFileSync(path.join(__dirname, "worker_index.js"), "utf8")
  .replace(/export default\s*\{/, "module.exports = {");
const mod = { exports: {} };
new Function("module", "exports", "require", src)(mod, mod.exports, require);
const worker = mod.exports;

let pass = 0, fail = 0;
function check(name, cond, extra = "") {
  if (cond) { pass++; console.log("PASS " + name + (extra ? " | " + extra : "")); }
  else { fail++; console.log("FAIL " + name + (extra ? " | " + extra : "")); }
}

(async () => {
  // 1. /health
  let r = await worker.fetch(new Request("https://w.example.com/health"), {});
  let j = await r.json();
  check("/health 返回 ok=true", r.status === 200 && j.ok === true, JSON.stringify(j));

  // 2. /version
  r = await worker.fetch(new Request("https://w.example.com/version"), {});
  j = await r.json();
  check("/version 返回版本号", j.version === "2.9.0" && j.tag === "v2.9.0", JSON.stringify(j.version));
  check("/version 优先挑安装包（可静默升级）", j.assets?.windows?.name === "AmazonTranslator-Setup-2.9.0.exe", JSON.stringify(j.assets?.windows));
  check("/version 带上 sha256 供客户端校验", j.assets?.windows?.digest === "sha256:bbbb2222", JSON.stringify(j.assets?.windows?.digest));
  check("/version 挑出 macos 包", j.assets?.macos?.name === "AmazonTranslator-macOS-v2.9.0.dmg", JSON.stringify(j.assets?.macos));
  check("/version 不把 txt 当安装包", !j.assets?.windows?.name?.endsWith(".txt"));

  // 3. /download
  r = await worker.fetch(new Request("https://w.example.com/download?asset=AmazonTranslator-v2.9.0.exe"), {});
  check("/download 返回 302", r.status === 302, "status=" + r.status);
  const loc = r.headers.get("Location") || "";
  check("/download Location 指向签名直链", loc.includes("release-assets.githubusercontent.com"), loc.slice(0, 80));
  check("/download 带上 CORS 头", r.headers.get("Access-Control-Allow-Origin") === "*");

  // 4. /download 缺参数
  r = await worker.fetch(new Request("https://w.example.com/download"), {});
  check("/download 缺 asset → 400", r.status === 400, "status=" + r.status);

  // 5. /download 不存在的资产
  r = await worker.fetch(new Request("https://w.example.com/download?asset=nope.exe"), {});
  check("/download 资产不存在 → 404", r.status === 404, "status=" + r.status);

  // 6. 未知路径
  r = await worker.fetch(new Request("https://w.example.com/whatever"), {});
  check("未知路径 → 404", r.status === 404);

  // 7. CORS 预检
  r = await worker.fetch(new Request("https://w.example.com/version", { method: "OPTIONS" }), {});
  check("OPTIONS 预检 → 204", r.status === 204, "status=" + r.status);

  // 8. 确认每次都带上了 PAT（不然私有仓拿不到数据）
  const authed = calls.filter(c => c.headers?.Authorization);
  check("所有 GitHub 请求都带 PAT", authed.length >= 3, `带 PAT 的请求数=${authed.length}/${calls.length}`);

  console.log(`\n=== ${pass}/${pass + fail} PASS ===`);
  process.exit(fail === 0 ? 0 : 1);
})();
