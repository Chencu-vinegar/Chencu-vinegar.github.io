#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
个人主页 · 用 Management API 执行 SQL 文件
==========================================

    py -3 tools\\run_sql.py --file sql/profile.sql
    py -3 tools\\run_sql.py --file sql/setup.sql --project-ref <ref>
    py -3 tools\\run_sql.py --sql "select 1"

令牌来源（按顺序找，不会打印出来）：
    1. 环境变量 SUPABASE_ACCESS_TOKEN
    2. Windows 用户环境变量（注册表 HKCU\\Environment）——
       这一条很重要：用 SetEnvironmentVariable(...,'User') 设过之后，
       **已经开着的终端/进程读不到**，但脚本从注册表能直接读到。
    3. ~/.supabase/access-token（supabase login 的缓存）

项目 ref 默认读 supabase/config.toml，也可用 --project-ref 覆盖。
"""

import argparse
import json
import os
import pathlib
import re
import sys
import urllib.error
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
API = "https://api.supabase.com/v1"

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


def user_env(name: str) -> str:
    """读 Windows 用户级环境变量（注册表），补上进程环境变量的滞后。"""
    if os.name != "nt":
        return ""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            value, _ = winreg.QueryValueEx(key, name)
            return str(value).strip()
    except Exception:
        return ""


def access_token() -> str:
    tok = (os.environ.get("SUPABASE_ACCESS_TOKEN") or "").strip()
    if tok:
        return tok
    tok = user_env("SUPABASE_ACCESS_TOKEN")
    if tok:
        return tok
    cache = pathlib.Path(os.environ.get("USERPROFILE", "")) / ".supabase" / "access-token"
    try:
        if cache.exists():
            return cache.read_text(encoding="utf-8").strip()
    except OSError:
        pass
    return ""


def project_ref() -> str:
    cfg = ROOT / "supabase" / "config.toml"
    if cfg.exists():
        m = re.search(r'project_id\s*=\s*"([^"]+)"', cfg.read_text(encoding="utf-8"))
        if m and m.group(1) != "REPLACE_WITH_PROJECT_REF":
            return m.group(1)
    return ""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--file", default="")
    ap.add_argument("--sql", default="")
    ap.add_argument("--project-ref", default="")
    args = ap.parse_args()

    if args.file:
        path = pathlib.Path(args.file)
        if not path.is_absolute():
            path = ROOT / path
        if not path.exists():
            print(f"[错误] 找不到文件 {path}")
            return 1
        sql = path.read_text(encoding="utf-8")
    elif args.sql:
        sql = args.sql
    else:
        print("[错误] 需要 --file 或 --sql")
        return 1

    token = access_token()
    if not token:
        print("[错误] 找不到 SUPABASE_ACCESS_TOKEN。")
        print("       在 PowerShell 里执行（然后**不用重启**，本脚本会直接读注册表）：")
        print("       [Environment]::SetEnvironmentVariable('SUPABASE_ACCESS_TOKEN','sbp_xxx','User')")
        return 1

    ref = (args.project_ref or project_ref()).strip()
    if not ref:
        print("[错误] 不知道项目 ref：用 --project-ref 指定，或先跑 reconfigure_supabase.py")
        return 1

    print(f"项目 {ref} ← 执行 {len(sql)} 字节 SQL ……", end=" ", flush=True)
    body = json.dumps({"query": sql}).encode("utf-8")
    req = urllib.request.Request(
        f"{API}/projects/{ref}/database/query", data=body, method="POST",
        headers={"Authorization": f"Bearer {token}",
                 "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=90) as resp:
            raw = resp.read().decode("utf-8", "replace")
            print(f"HTTP {resp.status}")
    except urllib.error.HTTPError as exc:
        print(f"失败 HTTP {exc.code}")
        print(exc.read().decode("utf-8", "replace")[:800])
        return 1
    except Exception as exc:
        print(f"失败 {type(exc).__name__}: {exc}")
        return 1

    try:
        data = json.loads(raw) if raw.strip() else []
        if isinstance(data, list) and data:
            print(f"返回 {len(data)} 行：")
            print(json.dumps(data[:20], ensure_ascii=False, indent=2)[:1500])
        else:
            print("成功（无返回行）")
    except Exception:
        print(raw[:500])
    return 0


if __name__ == "__main__":
    sys.exit(main())
