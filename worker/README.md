# 更新代理服务（Cloudflare Worker）

仓库转私有后，客户端不再能匿名访问 GitHub API（返回 404），自动更新会失效。
本 Worker 持有 PAT 代替客户端访问 GitHub，并提供版本查询 + 下载。

## 线上地址（已在用）

```
https://at.tingjiabaobao.de5.net
```

- Worker 名：`amazon-translator-update`（与 ModelLookup 的 `modelookup-auth` **分开部署**，
  互不影响 —— 那台机器上还跑着 ModelLookup 的库存/文档业务）
- 绑定方式：Cloudflare **自定义域名**（`tingjiabaobao.de5.net` zone 下的 `at` 子域）
- ⚠ `workers.dev` 子域在本账号**未启用**（`PUT /workers/scripts/{name}/subdomain`
  返回 `10405 Method not allowed for this authentication scheme`），且已有 Worker 的
  `*.workers.dev` 地址也不通 —— 所以必须走自定义域名。

客户端**已内置这个地址**（`amazon_translator/config.py` 的 `DEFAULT_UPDATE_SOURCE`），
同事装上就能查更新，不需要去设置里手填。

## 三个路由

| 路由 | 作用 | 返回 |
|---|---|---|
| `GET /health` | 健康检查（不需要 key） | `{"ok":true,"latest":"2.10.0"}` |
| `GET /version` | 最新版本号 + 安装包清单 | `{"version":"2.10.1","assets":{"windows":{...},"macos":{...}}}` |
| `GET /download?asset=文件名` | 下载安装包 | 302 签名直链 **或** 200 二进制流（见下） |

`/download` 有两条路径，**两种 GitHub 行为都要支持**：

- **302**：GitHub 返回签名直链 → Worker 直接重定向，**不转发安装包流量**
- **200**：GitHub 直接返回二进制流（2026-10 实测已是这种）→ Worker 流式转发，
  不占 Worker 内存

早期版本只认 302，遇到 200 就返回 `502 no signed url` —— 客户端下载直接失败。

## 部署步骤

```bash
npm i -g wrangler
cd worker
wrangler secret put GH_TOKEN      # 粘贴 PAT（不要带仓库以外的权限）
wrangler secret put ACCESS_KEY    # 可选：随机串，防别人白嫖你的代理
wrangler deploy
```

本项目实际用的是 Cloudflare API 直传（不依赖 wrangler 登录态）：

```bash
python _tools/deploy_worker.py      # 上传代码 + GH_TOKEN secret binding
python _tools/bind_domain.py        # 绑自定义域名
```

### GH_TOKEN 需要什么权限

**推荐 fine-grained token**（GitHub 右上角头像 → Settings → Developer settings
→ Personal access tokens → Fine-grained tokens）：

- Resource owner：`BAO-Ww`
- Repository access：Only select repositories → `amazon-translator`
- Repository permissions → **Contents: Read-only**

Classic PAT 的话勾 `repo` 也行，但权限大得多。

> ⚠️ 不要用带 `delete_repo` / `admin:org` 的 PAT。Worker 里的 PAT 一旦泄露，
> 泄露范围等同于你的 GitHub 账号。

## 密钥一律从 env 读

Worker 里**不能**写 `const GH_TOKEN = "..."` 这种全局变量 —— 真实 Workers 运行时
它根本不存在 → `ReferenceError` → 整个 Worker 500。必须用 `env.GH_TOKEN`
（`wrangler secret put` 注入的 secret binding）。本地测试同理，要显式传
`worker.fetch(request, { GH_TOKEN: "..." })`。

## 客户端怎么用

默认值已内置在 `config.py`：

```python
DEFAULT_UPDATE_SOURCE = "https://at.tingjiabaobao.de5.net"
```

`get_update_source()` 的语义（**空值也回落默认**）：

- 没有 `update_source` 键，或值为空串 → 用内置默认代理
- 有非空地址 → 用它（用户自建代理）

⚠ 老版本（v2.10.0）往 `config.json` 里写的 `update_source` 就是空串。
若按"空 = 禁用代理"处理，升级后的同事仍会走 GitHub 直连，仓库一转私有就静默失效 ——
正是要避免的情况。

## 验证

```bash
curl https://at.tingjiabaobao.de5.net/health
# {"ok":true,"repo":"BAO-Ww/amazon-translator","latest":"2.10.0"}

curl https://at.tingjiabaobao.de5.net/version
# {"version":"2.10.1","tag":"v2.10.1","assets":{...}}

curl -I "https://at.tingjiabaobao.de5.net/download?asset=AmazonTranslator-Setup-2.10.1.exe"
# HTTP/2 200 或 302
```

本地逻辑测试（mock GitHub，不打真网络）：

```bash
node worker/worker_test.js    # 17/17
```

## 安全说明

- Worker 里的 PAT 只存在 Cloudflare 的加密环境变量中，客户端 exe 里没有
- `/version` 和 `/download` 可用 `ACCESS_KEY` 保护（客户端会在请求里带上）
- Worker 是公开 HTTPS 地址，谁拿到地址都能查版本——这是设计如此，
  版本号本身不是秘密；安装包本身在公开仓时期也是任何人可下的

