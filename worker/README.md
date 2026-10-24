# 更新代理服务（Cloudflare Worker）

仓库转私有后，客户端不再能匿名访问 GitHub API（返回 404），自动更新会失效。
本 Worker 持有 PAT 代替客户端访问 GitHub，并提供版本查询 + 下载重定向。

## 三个路由

| 路由 | 作用 | 返回 |
|---|---|---|
| `GET /health` | 健康检查（不需要 key） | `{"ok":true,"latest":"2.8.9"}` |
| `GET /version` | 最新版本号 + 安装包清单 | `{"version":"2.8.9","assets":{"windows":{...},"macos":{...}}}` |
| `GET /download?asset=文件名` | 302 跳到 GitHub 签名直链 | 302 重定向 |

`/download` 只做 302，**不转发安装包流量**——客户端直接从 GitHub CDN 下载，
Worker 侧几乎零消耗，免费额度足够。

## 部署步骤

```bash
npm i -g wrangler
cd worker
wrangler secret put GH_TOKEN      # 粘贴 PAT（不要带仓库以外的权限）
wrangler secret put ACCESS_KEY    # 可选：随机串，防别人白嫖你的代理
wrangler deploy
```

部署完会拿到一个地址，形如：

```
https://amazon-translator-update.<你的子域>.workers.dev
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

## 客户端怎么用

在软件「设置」里填入 Worker 地址即可（留空则回退到直连 GitHub，公开仓时仍可用）：

```
更新源：https://amazon-translator-update.<你的子域>.workers.dev
```

配置写在 `%APPDATA%\AmazonTranslator\config.json` 的 `update_source` 字段。

## 验证

```bash
curl https://<你的地址>/health
# {"ok":true,"repo":"BAO-Ww/amazon-translator","latest":"2.8.9"}

curl https://<你的地址>/version
# {"version":"2.8.9","tag":"v2.8.9","assets":{...}}

curl -I "https://<你的地址>/download?asset=AmazonTranslator-v2.8.9.exe"
# HTTP/2 302
# location: https://release-assets.githubusercontent.com/...
```

## 安全说明

- Worker 里的 PAT 只存在 Cloudflare 的加密环境变量中，客户端 exe 里没有
- `/version` 和 `/download` 可用 `ACCESS_KEY` 保护（客户端会在请求里带上）
- Worker 是公开 HTTPS 地址，谁拿到地址都能查版本——这是设计如此，
  版本号本身不是秘密；安装包本身在公开仓时期也是任何人可下的
