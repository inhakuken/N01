"""把导出的按天记录上传到阿里云 AgentStudio 的 memory store。

用法：
    python tools/upload_memories.py --store memstore_xxx [--dry-run]
    python tools/upload_memories.py --store memstore_xxx --workspace ws_xxx --region cn-beijing
    python tools/upload_memories.py --store memstore_xxx --base-url https://.../api/v1/agentstudio

接口（DashScope AgentStudio 记忆库 API）说明：
    GET  {base}/memory_stores/{store}/memories?path_prefix=/dialogs/&view=basic
    POST {base}/memory_stores/{store}/memories   {"path": "/dialogs/2026-11-27.md", "content": "..."}

- 一天一条记忆，path 固定 /dialogs/YYYY-MM-DD.md（重跑幂等：409 视为已存在）
- 单条 content 上限 100KB（接口限制），导出文件都远小于此
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

DEFAULT_BASE = "https://{workspace}.{region}.maas.aliyuncs.com/api/v1/agentstudio"


def load_api_key() -> str:
    """默认复用配置里的百炼 key（embedding_api_key 那把）。"""
    try:
        from cryptography.fernet import Fernet

        data = ROOT / "data"
        key = (data / ".secret.key").read_bytes().strip()
        cfg = json.loads(Fernet(key).decrypt((data / "config.enc").read_bytes()))
        return (cfg.get("llm", {}).get("embedding_api_key") or "").strip()
    except Exception:
        return ""


def resolve_base(args) -> str:
    if args.base_url:
        return args.base_url.rstrip("/")
    if args.workspace:
        return DEFAULT_BASE.format(workspace=args.workspace, region=args.region).rstrip("/")
    raise SystemExit("要么给 --base-url，要么给 --workspace（和可选 --region，默认 cn-beijing）")


def _envelope_error(payload: dict) -> str:
    """百炼的 openapi 会用 HTTP 200 包一层错误体，必须自己看 Success/Code。"""
    if not isinstance(payload, dict):
        return ""
    if payload.get("Success") is False:
        return f"{payload.get('Code')}: {payload.get('Message')}"
    code = payload.get("Code") or payload.get("code")
    if code and not payload.get("Data") and not payload.get("data"):
        return f"{code}: {payload.get('Message') or payload.get('message') or ''}"
    return ""


def list_paths(client: httpx.Client, base: str, store: str) -> set[str]:
    try:
        resp = client.get(
            f"{base}/memory_stores/{store}/memories",
            params={"path_prefix": "/dialogs/", "view": "basic", "limit": 100},
        )
    except httpx.HTTPError as exc:
        raise SystemExit(f"列目录失败：{exc}") from exc
    if resp.status_code != 200:
        raise SystemExit(f"列目录失败：HTTP {resp.status_code} {resp.text[:300]}")
    payload = resp.json()
    err = _envelope_error(payload)
    if err:
        raise SystemExit(f"列目录被拒：{err}")
    items = payload.get("items") or payload.get("data") or []
    if isinstance(items, dict):
        items = items.get("items") or []
    return {str(item.get("path")) for item in items if isinstance(item, dict)}


def main() -> None:
    parser = argparse.ArgumentParser(description="上传按天聊天记录到 AgentStudio memory store")
    parser.add_argument("--store", required=True, help="memstore_xxx")
    parser.add_argument("--workspace", default="", help="ws_xxx（和 --base-url 二选一）")
    parser.add_argument("--region", default="cn-beijing")
    parser.add_argument("--base-url", default="")
    parser.add_argument("--dir", default=str(ROOT / "data" / "exports"))
    parser.add_argument("--api-key", default="")
    parser.add_argument("--dry-run", action="store_true", help="只列目标文件，不发任何请求")
    args = parser.parse_args()

    files = sorted(Path(args.dir).glob("*.md"))
    if not files:
        raise SystemExit(f"{args.dir} 里没有 .md，先跑 tools/export_history.py")

    rows = []
    for path in files:
        body = path.read_text(encoding="utf-8")
        rows.append((f"/dialogs/{path.name}", body, len(body.encode("utf-8"))))
    total = sum(r[2] for r in rows)
    print(f"待上传 {len(rows)} 条，共 {total / 1024:.1f} KB：")
    for remote, _, size in rows:
        print(f"  {remote}  {size / 1024:.1f} KB")
    if args.dry_run:
        print("dry-run：未发送任何请求")
        return

    api_key = (args.api_key or load_api_key()).strip()
    if not api_key:
        raise SystemExit("没有 API key（用 --api-key 指定，或先配置 data/config.enc）")
    base = resolve_base(args)

    with httpx.Client(
        base_url=base,
        headers={"Authorization": f"Bearer {api_key}"},
        timeout=httpx.Timeout(60, connect=15),
        trust_env=False,
    ) as client:
        existing = list_paths(client, base, args.store)
        if existing:
            print(f"库里已有 {len(existing)} 条 /dialogs/ 记录，同名会跳过")
        for remote, body, _ in rows:
            if remote in existing:
                print(f"  skip  {remote}（已存在）")
                continue
            resp = client.post(
                f"{base}/memory_stores/{args.store}/memories",
                json={"path": remote, "content": body},
            )
            if resp.status_code in (200, 201):
                payload = resp.json() if resp.content else {}
                err = _envelope_error(payload)
                if err:
                    print(f"  FAIL  {remote}  HTTP {resp.status_code} {err}")
                    return
                print(f"  ok    {remote}")
            elif resp.status_code == 409:
                print(f"  skip  {remote}（409 已存在）")
            else:
                print(f"  FAIL  {remote}  HTTP {resp.status_code} {resp.text[:200]}")
                return


if __name__ == "__main__":
    main()
