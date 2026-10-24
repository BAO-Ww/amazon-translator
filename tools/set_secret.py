# -*- coding: utf-8 -*-
"""把 LLM API Key 写入 GitHub Actions Secret（LLM_API_KEY）。

背景：源码里不存明文 key，构建时由 CI 从这个 secret 注入到 config.py。
智谱控制台轮换 key 后，用本脚本更新 secret，再跑一次构建即可让新 exe 带上新 key。

用法（Windows / macOS / Linux 通用）：
    # 1) 准备新 key（二选一）
    set LLM_NEW_KEY=你的新key            # Windows PowerShell: $env:LLM_NEW_KEY="..."
    # 或写进同目录 key.txt（别提交到 git）

    # 2) 设置 GitHub token（二选一）
    set GH_TOKEN=ghp_xxx                 # 或直接用已登录的 gh CLI
    # 或 export GH_TOKEN=ghp_xxx

    # 3) 跑
    python tools/set_secret.py

依赖：PyNaCl（pip install pynacl）、已授权的 token（repo 权限）。
"""
import base64
import json
import os
import subprocess
import sys

REPO = os.environ.get("GH_REPO", "BAO-Ww/amazon-translator")
SECRET_NAME = os.environ.get("GH_SECRET_NAME", "LLM_API_KEY")
API = f"https://api.github.com/repos/{REPO}"


def get_token() -> str:
    tok = (os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or "").strip()
    if tok:
        return tok
    # 退路：已登录的 gh CLI
    try:
        out = subprocess.run(["gh", "auth", "token"], capture_output=True)
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.decode("utf-8", "replace").strip()
    except Exception:
        pass
    print("!! 找不到 GitHub token：请设置 GH_TOKEN 环境变量或登录 gh CLI")
    sys.exit(1)


def get_key() -> str:
    key = (os.environ.get("LLM_NEW_KEY") or "").strip()
    if key:
        return key
    here = os.path.dirname(os.path.abspath(__file__))
    for name in ("key.txt", "llm_key.txt"):
        p = os.path.join(here, name)
        if os.path.exists(p):
            # utf-8-sig：自动吃掉 BOM（Windows PowerShell 5.1 写文件默认带 BOM，
            # 带 BOM 的 key 注入进源码会导致鉴权失败）
            v = open(p, encoding="utf-8-sig").read().strip().lstrip("\ufeff").strip()
            if v:
                return v
    print("!! 找不到新 key：设置 LLM_NEW_KEY 环境变量，或把 key 写进 tools/key.txt")
    sys.exit(1)


def api(method, url, token, body=None):
    cmd = ["curl", "-s", "-w", "\n%{http_code}", "-X", method,
           "-H", "Authorization: Bearer " + token,
           "-H", "Accept: application/vnd.github+json",
           "-H", "Content-Type: application/json"]
    if body is not None:
        tmp = os.path.join(os.environ.get("TEMP", "."), "_gh_secret_body.json")
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(json.dumps(body, ensure_ascii=False))
        cmd += ["--data-binary", "@" + tmp]
    cmd.append(url)
    out = subprocess.run(cmd, capture_output=True)
    s = out.stdout.decode("utf-8", "replace")
    body_txt, _, code = s.rpartition("\n")
    try:
        obj = json.loads(body_txt) if body_txt.strip() else {}
    except Exception:
        obj = {"_raw": body_txt[:200]}
    return code, obj


def main():
    token = get_token()
    key = get_key()

    code, pk = api("GET", f"{API}/actions/secrets/public-key", token)
    if code != "200" or "key" not in pk:
        print("!! 取仓库公钥失败：", code, str(pk)[:200])
        sys.exit(1)

    try:
        from nacl.public import PublicKey, SealedBox
    except ImportError:
        print("!! 缺少依赖：pip install pynacl")
        sys.exit(1)
    pub = PublicKey(base64.b64decode(pk["key"]))
    enc = base64.b64encode(SealedBox(pub).encrypt(key.encode())).decode()

    code, res = api("PUT", f"{API}/actions/secrets/{SECRET_NAME}", token, {
        "encrypted_value": enc, "key_id": pk.get("key_id")})
    if code not in ("201", "204"):
        print("!! 写入失败：", code, str(res)[:200])
        sys.exit(1)
    print(f"OK: secret {SECRET_NAME} 已更新（HTTP {code}）")

    code, lst = api("GET", f"{API}/actions/secrets", token)
    for s in (lst.get("secrets") or []):
        print(f"  - {s.get('name')}  updated={s.get('updated_at')}")
    print("下一步：跑一次构建（Actions 里 workflow_dispatch，或打新 tag）即可用新 key 打包。")


if __name__ == "__main__":
    main()
