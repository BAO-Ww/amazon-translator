# -*- coding: utf-8 -*-
"""代理源连通性自查：部署完 Worker 后跑一下，确认三条链路都通。

用法：
    python tools/check_proxy.py https://your-worker.workers.dev [访问密钥]

检查项：
    1. /health      → Worker 活着、PAT 有效、能读到 release
    2. /version     → 能拿到最新版本号和安装包清单
    3. /download    → 302 到 GitHub 签名直链，且该直链真能下到文件
"""
import json
import sys
import urllib.error
import urllib.request


def req(url, key=None, method="GET", redirect=False):
    """返回 (状态码, body文本, 最终URL)。"""
    h = {"Accept": "application/json", "User-Agent": "check-proxy"}
    if key:
        h["X-Access-Key"] = key

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **kw):
            return None

    opener = urllib.request.build_opener() if redirect else urllib.request.build_opener(NoRedirect)
    r = urllib.request.Request(url, headers=h, method=method)
    try:
        with opener.open(r, timeout=20) as resp:
            return resp.status, resp.read().decode("utf-8", "replace"), resp.geturl()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")[:300], url
    except Exception as e:
        return 0, f"{type(e).__name__}: {e}", url


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)
    base = sys.argv[1].rstrip("/")
    key = sys.argv[2] if len(sys.argv) > 2 else None
    print(f"检查目标: {base}\n")

    ok = True

    # 1. health
    code, body, _ = req(f"{base}/health")
    print(f"1) /health    -> HTTP {code}")
    if code == 200:
        try:
            d = json.loads(body)
            print(f"   ok={d.get('ok')} latest={d.get('latest')}")
        except Exception:
            print("   " + body[:120])
    else:
        ok = False
        print("   ✗ " + body[:120])

    # 2. version
    code, body, _ = req(f"{base}/version", key)
    print(f"\n2) /version   -> HTTP {code}")
    version = None
    assets = {}
    if code == 200:
        try:
            d = json.loads(body)
            version = d.get("version")
            assets = d.get("assets") or {}
            print(f"   version={version}  tag={d.get('tag')}")
            print(f"   assets={json.dumps(assets, ensure_ascii=False)}")
            if not version:
                ok = False
                print("   ✗ 没拿到版本号")
        except Exception as e:
            ok = False
            print("   ✗ 解析失败", e)
    else:
        ok = False
        print("   ✗ " + body[:120])

    # 3. download（挑一个资产，验证 302 + 签名链真能下）
    if assets:
        info = next(iter(assets.values()))
        name = info.get("name")
        url = f"{base}/download?asset={urllib.parse.quote(name)}"
        if key:
            url += f"&key={urllib.parse.quote(key)}"
        code, body, final = req(url, key)
        print(f"\n3) /download  -> HTTP {code}")
        if code == 302:
            loc = ""
            try:
                loc = json.loads(body).get("location", "")
            except Exception:
                pass
            # 302 时 body 可能是空，取最终 URL
            if not loc:
                code2, body2, final2 = req(url, key, redirect=True)
                print(f"   跟随重定向 -> HTTP {code2}  最终 URL 前 80 字: {final2[:80]}")
                print(f"   下载字节数: {len(body2)}")
                ok = ok and code2 == 200 and len(body2) > 0
            else:
                print("   location:", loc[:80])
        else:
            ok = False
            print("   ✗ 期望 302，实际", code, body[:120])

    print("\n" + ("=" * 46))
    print("结论: " + ("✓ 代理源工作正常，软件可以走它" if ok else "✗ 有问题，见上面 ✗ 标记"))
    print("把地址填进软件「设置 → 更新源」即可")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    import urllib.parse
    main()
