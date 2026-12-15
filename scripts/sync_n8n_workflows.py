#!/usr/bin/env python3
"""Sync local n8n workflow JSONs into the live n8n container without polluting Git.

Reads live credential IDs from ``n8n.credentials_entity`` and existing workflow IDs
from ``n8n.workflow_entity`` (matched by workflow name, preferring active rows),
writes mapped temporary JSONs into the n8n container's ``/tmp``, imports and
publishes each workflow, and restarts ``seo_n8n`` only when a synced workflow
contains webhook/trigger nodes (or when ``--restart`` is passed).

Examples:
    uv run python scripts/sync_n8n_workflows.py n8n-workflows/09_telegram_site_brain_chat.json
    uv run python scripts/sync_n8n_workflows.py --all --dry-run
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS_DIR = REPO_ROOT / "n8n-workflows"
ENV_FILE = REPO_ROOT / "infra" / ".env"


def load_env_value(key: str) -> str:
    if os.environ.get(key):
        return os.environ[key].strip()
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() == key:
                return v.strip().strip('"').strip("'")
    return ""


def replace_placeholders(obj: Any, replacements: dict[str, str]) -> Any:
    if isinstance(obj, str):
        for token, val in replacements.items():
            if token in obj and val:
                obj = obj.replace(token, val)
        return obj
    if isinstance(obj, list):
        return [replace_placeholders(item, replacements) for item in obj]
    if isinstance(obj, dict):
        return {k: replace_placeholders(v, replacements) for k, v in obj.items()}
    return obj

# Maps placeholder tokens in repo JSONs to (credential_type, name_substring)
PLACEHOLDER_RULES: dict[str, tuple[str, str | None]] = {
    "<POSTGRES_CREDENTIAL_ID>": ("postgres", None),
    "<TELEGRAM_CREDENTIAL_ID>": ("telegramApi", None),
    "<PAGESPEED_CREDENTIAL_ID>": ("httpQueryAuth", "pagespeed"),
    "<EXTRACTOR_AUTH_CREDENTIAL_ID>": ("httpHeaderAuth", "extractor"),
    "<OPENROUTER_CREDENTIAL_ID>": ("httpHeaderAuth", "openrouter"),
    "<WEBHOOK_AUTH_CREDENTIAL_ID>": ("httpHeaderAuth", "webhook"),
    "<WORKER_AUTH_CREDENTIAL_ID>": ("httpHeaderAuth", "worker"),
}

WEBHOOK_TRIGGER_TYPES = {
    "n8n-nodes-base.webhook",
    "n8n-nodes-base.telegramTrigger",
}


def run_cmd(cmd: list[str], *, input_text: str | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        cmd,
        input=input_text,
        text=True,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
    )
    if check and result.returncode != 0:
        raise RuntimeError(
            f"Command failed ({result.returncode}): {' '.join(cmd)}\n"
            f"STDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
        )
    return result


def psql_json(pg_container: str, db_user: str, db_name: str, sql: str) -> list[dict[str, Any]]:
    wrapped = f"SELECT COALESCE(json_agg(t), '[]'::json) FROM ({sql.rstrip(';')}) t;"
    res = run_cmd(
        ["docker", "exec", "-i", pg_container, "psql", "-U", db_user, "-d", db_name, "-t", "-A"],
        input_text=wrapped,
    )
    raw = res.stdout.strip()
    return json.loads(raw) if raw else []


def load_live_credentials(pg_container: str, db_user: str, db_name: str) -> list[dict[str, Any]]:
    return psql_json(
        pg_container,
        db_user,
        db_name,
        "SELECT id, name, type FROM credentials_entity ORDER BY name",
    )


def load_live_workflows(pg_container: str, db_user: str, db_name: str) -> dict[str, dict[str, Any]]:
    rows = psql_json(
        pg_container,
        db_user,
        db_name,
        'SELECT id, name, active, nodes, "updatedAt" FROM workflow_entity '
        'ORDER BY name, active DESC, "updatedAt" DESC',
    )
    by_name: dict[str, dict[str, Any]] = {}
    for row in rows:
        # First row per name wins (active=true preferred, then most recently updated)
        by_name.setdefault(row["name"], row)
    return by_name


def resolve_credential(
    cred_type: str,
    cred_obj: dict[str, Any],
    live_creds: list[dict[str, Any]],
) -> dict[str, Any] | None:
    cred_id = str(cred_obj.get("id") or "")
    cred_name = str(cred_obj.get("name") or "")

    # 1. Exact placeholder token match
    if cred_id in PLACEHOLDER_RULES:
        expected_type, name_hint = PLACEHOLDER_RULES[cred_id]
        candidates = [c for c in live_creds if c["type"] == expected_type]
        if name_hint:
            hinted = [c for c in candidates if name_hint in c["name"].lower()]
            if hinted:
                return {"id": hinted[0]["id"], "name": hinted[0]["name"]}
        if candidates:
            return {"id": candidates[0]["id"], "name": candidates[0]["name"]}

    # 2. Match by exact name + type
    for c in live_creds:
        if c["type"] == cred_type and c["name"].lower() == cred_name.lower():
            return {"id": c["id"], "name": c["name"]}

    # 3. Single credential of that type (e.g., postgres, telegramApi, httpQueryAuth)
    same_type = [c for c in live_creds if c["type"] == cred_type]
    if len(same_type) == 1:
        return {"id": same_type[0]["id"], "name": same_type[0]["name"]}

    # 4. Partial name token match within same type
    name_tokens = [tok for tok in cred_name.lower().split() if len(tok) > 2]
    for c in same_type:
        low = c["name"].lower()
        if any(tok in low for tok in name_tokens):
            return {"id": c["id"], "name": c["name"]}

    return None


def map_workflow(
    wf_data: dict[str, Any],
    live_creds: list[dict[str, Any]],
    live_wf: dict[str, Any] | None,
    text_replacements: dict[str, str] | None = None,
) -> tuple[dict[str, Any], list[str], bool]:
    mapped = json.loads(json.dumps(wf_data))
    if text_replacements:
        mapped = replace_placeholders(mapped, text_replacements)
    warnings: list[str] = []
    has_webhook_trigger = False

    if live_wf is not None:
        mapped["id"] = live_wf["id"]

    # Build lookup of live telegramTrigger webhookIds so we never rotate Telegram's webhook URL
    live_tg_webhook_ids: dict[str, str] = {}
    if live_wf and isinstance(live_wf.get("nodes"), list):
        for ln in live_wf["nodes"]:
            if ln.get("type") == "n8n-nodes-base.telegramTrigger" and ln.get("webhookId"):
                live_tg_webhook_ids[ln.get("name", "")] = ln["webhookId"]

    for node in mapped.get("nodes", []):
        ntype = node.get("type", "")
        if ntype in WEBHOOK_TRIGGER_TYPES:
            has_webhook_trigger = True
        if ntype == "n8n-nodes-base.telegramTrigger" and not node.get("webhookId"):
            existing_wh_id = live_tg_webhook_ids.get(node.get("name", ""))
            if existing_wh_id:
                node["webhookId"] = existing_wh_id

        creds = node.get("credentials")
        if not isinstance(creds, dict):
            continue
        for cred_type, cred_obj in list(creds.items()):
            if not isinstance(cred_obj, dict):
                continue
            resolved = resolve_credential(cred_type, cred_obj, live_creds)
            if resolved:
                creds[cred_type] = resolved
            else:
                warnings.append(
                    f"Unresolved credential on node '{node.get('name')}': "
                    f"type={cred_type} id={cred_obj.get('id')} name={cred_obj.get('name')}"
                )

    return mapped, warnings, has_webhook_trigger


def resolve_input_files(args: argparse.Namespace) -> list[Path]:
    if args.all:
        return sorted(WORKFLOWS_DIR.glob("*.json"))
    files: list[Path] = []
    for raw in args.files:
        p = Path(raw)
        if not p.exists():
            p = WORKFLOWS_DIR / raw
        if not p.exists():
            raise FileNotFoundError(f"Workflow file not found: {raw}")
        files.append(p.resolve())
    return files


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Sync local n8n-workflows/*.json into live n8n with live credential and workflow IDs."
    )
    parser.add_argument("files", nargs="*", help="Workflow JSON file(s) to sync (path or filename in n8n-workflows/).")
    parser.add_argument("--all", action="store_true", help="Sync all JSON files in n8n-workflows/.")
    parser.add_argument("--dry-run", action="store_true", help="Print resolved IDs/credentials without importing.")
    parser.add_argument("--no-publish", action="store_true", help="Import only; do not run n8n publish:workflow.")
    parser.add_argument("--restart", action="store_true", help="Always restart seo_n8n after sync.")
    parser.add_argument("--no-restart", action="store_true", help="Never restart seo_n8n after sync.")
    parser.add_argument("--postgres-container", default=os.getenv("SEO_POSTGRES_CONTAINER", "seo_postgres"))
    parser.add_argument("--n8n-container", default=os.getenv("SEO_N8N_CONTAINER", "seo_n8n"))
    parser.add_argument("--db-user", default=os.getenv("N8N_DB_USER", "postgres"))
    parser.add_argument("--db-name", default=os.getenv("N8N_DB_NAME", "n8n"))
    args = parser.parse_args()

    if not args.all and not args.files:
        parser.error("Provide one or more workflow files, or pass --all.")

    files = resolve_input_files(args)
    live_creds = load_live_credentials(args.postgres_container, args.db_user, args.db_name)
    live_workflows = load_live_workflows(args.postgres_container, args.db_user, args.db_name)
    admin_chat_id = load_env_value("TELEGRAM_ADMIN_CHAT_ID")
    text_replacements = {"<TELEGRAM_ADMIN_CHAT_ID>": admin_chat_id} if admin_chat_id else {}

    needs_restart = False

    for wf_path in files:
        wf_data = json.loads(wf_path.read_text(encoding="utf-8"))
        wf_name = wf_data.get("name") or wf_path.stem
        live_wf = live_workflows.get(wf_name)
        mapped, warnings, has_webhook = map_workflow(wf_data, live_creds, live_wf, text_replacements)

        target_id = mapped.get("id", "<NEW>")
        print(f"[sync] {wf_path.name} -> '{wf_name}' (id={target_id}, webhook={has_webhook})")
        for w in warnings:
            print(f"  [warn] {w}", file=sys.stderr)

        if args.dry_run:
            continue

        container_tmp = f"/tmp/sync_{wf_path.name}"
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tmp:
            json.dump(mapped, tmp, indent=2, ensure_ascii=False)
            tmp_path = Path(tmp.name)

        try:
            run_cmd(["docker", "cp", str(tmp_path), f"{args.n8n_container}:{container_tmp}"])
            imp = run_cmd(["docker", "exec", "-i", args.n8n_container, "n8n", "import:workflow", f"--input={container_tmp}"])
            print(f"  imported: {imp.stdout.strip().splitlines()[-1] if imp.stdout.strip() else 'ok'}")
        finally:
            tmp_path.unlink(missing_ok=True)
            run_cmd(["docker", "exec", "-i", args.n8n_container, "rm", "-f", container_tmp], check=False)

        # Resolve ID if it was a brand-new workflow
        if target_id == "<NEW>":
            refreshed = load_live_workflows(args.postgres_container, args.db_user, args.db_name)
            if wf_name in refreshed:
                target_id = refreshed[wf_name]["id"]

        if not args.no_publish and target_id != "<NEW>":
            pub = run_cmd(["docker", "exec", "-i", args.n8n_container, "n8n", "publish:workflow", f"--id={target_id}"])
            pub_line = pub.stdout.strip().splitlines()[-1] if pub.stdout.strip() else "published"
            print(f"  published ({target_id}): {pub_line}")

        if has_webhook:
            needs_restart = True

    if not args.dry_run and not args.no_restart and (args.restart or needs_restart):
        print(f"[sync] Restarting {args.n8n_container} to reload webhook/trigger registrations...")
        run_cmd(["docker", "restart", args.n8n_container])
        print(f"[sync] {args.n8n_container} restarted.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
