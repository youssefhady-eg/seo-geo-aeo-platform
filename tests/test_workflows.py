"""Static checks on the n8n workflow JSON and the files that must stay in step with it.

These cannot run n8n, but they catch the mistakes that silently break a workflow: a connection to a
node that does not exist, a branch that never returns to its loop, a credential the guide never
tells anyone to create, a migration that compose does not mount.
"""
import glob
import json
import pathlib
import re

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
FILES = sorted(glob.glob(str(ROOT / "n8n-workflows" / "*.json")))


def load(name):
    return json.loads((ROOT / "n8n-workflows" / name).read_text(encoding="utf-8"))


def _wf09_is_legacy():
    wf = load("09_telegram_site_brain_chat.json")
    return any(n.get("name") == "Load Site Brain Q&A Context" for n in wf.get("nodes", []))


def nodes_by_name(wf):
    return {n["name"]: n for n in wf["nodes"]}


def targets(wf, source, output=None):
    outs = wf["connections"].get(source, {}).get("main", [])
    if output is not None:
        outs = [outs[output]] if output < len(outs) else []
    return [c["node"] for branch in outs for c in branch]


@pytest.mark.parametrize("path", FILES, ids=[pathlib.Path(p).name for p in FILES])
def test_workflow_is_internally_consistent(path):
    wf = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
    names = [n["name"] for n in wf["nodes"]]
    ids = [n["id"] for n in wf["nodes"]]
    assert len(names) == len(set(names)), "duplicate node names"
    assert len(ids) == len(set(ids)), "duplicate node ids"
    for source, conn in wf["connections"].items():
        assert source in names, f"connection from unknown node {source}"
        for branch in conn.get("main", []):
            for c in branch:
                assert c["node"] in names, f"{source} connects to unknown node {c['node']}"


def test_wf09_failed_clicks_are_answered_not_swallowed():
    if not _wf09_is_legacy():
        pytest.skip("WF09 legacy 87-node internals archived at commit 214dd04; active WF 09 is thin relay")
    wf = load("09_telegram_site_brain_chat.json")
    nodes = nodes_by_name(wf)
    for name in ("Publish via Worker", "Rollback via Worker"):
        # without neverError, a 403/409/502 stops the workflow and the user gets no reply
        assert nodes[name]["parameters"]["options"]["response"]["response"]["neverError"] is True
    assert nodes["Mark Draft Rejected"].get("alwaysOutputData") is True   # zero rows must still produce an item
    for worker, check, ok, fail in [
        ("Publish via Worker", "Publish OK?", "Notify Published with Undo", "Notify Publish Failed"),
        ("Rollback via Worker", "Rollback OK?", "Notify Rolled Back", "Notify Undo Failed"),
        ("Mark Draft Rejected", "Rejected?", "Notify Rejected", "Notify Reject Failed"),
    ]:
        assert targets(wf, worker) == [check]
        assert targets(wf, check, 0) == [ok] and targets(wf, check, 1) == [fail]


def test_wf03_one_failing_site_does_not_stop_the_audit():
    nodes = nodes_by_name(load("03_weekly_audit_cwv_geo_aeo.json"))
    for name in ("Run Worker AEO/GEO Audit", "PageSpeed Insights v5 Check", "Save Weekly Audit", "Send Weekly Audit Summary"):
        assert nodes[name].get("onError") == "continueRegularOutput", name


def test_wf06_failed_drafts_are_capped_and_always_return_to_the_loop():
    wf = load("06_high_volume_blog_pipeline.json")
    nodes = nodes_by_name(wf)
    reset = nodes["Reset Stuck Item to Queued"]["parameters"]["query"]
    assert "draft_attempts" in reset and "draft_failed" in reset
    assert "draft_attempts = 0" in nodes["Save Draft & Log Tokens"]["parameters"]["query"]
    assert targets(wf, "Reset Stuck Item to Queued") == ["Draft Gave Up?"]
    # both branches must end back at the loop, or the batch stalls after one failed item
    assert targets(wf, "Draft Gave Up?", 0) == ["Alert Draft Failed"]
    assert targets(wf, "Draft Gave Up?", 1) == ["Loop Over Items"]
    assert targets(wf, "Alert Draft Failed") == ["Loop Over Items"]
    assert nodes["Alert Draft Failed"].get("onError") == "continueRegularOutput"


def test_extractor_calls_use_the_extractor_credential():
    node = nodes_by_name(load("07_research_calendar_decay.json"))["Clean Competitor Content Extractor"]
    assert node["credentials"]["httpHeaderAuth"]["name"] == "Extractor Auth"
    assert node["parameters"]["authentication"] == "genericCredentialType"


def test_wf10_runs_reconcile_with_worker_auth():
    wf = load("10_reconcile_stuck_items.json")
    nodes = nodes_by_name(wf)
    call = nodes["Reconcile via Worker"]
    assert call["parameters"]["url"] == "http://worker:8000/reconcile"
    assert call["credentials"]["httpHeaderAuth"]["name"] == "Worker Auth"
    assert nodes["Every 10 Minutes"]["parameters"]["rule"]["interval"][0]["minutesInterval"] == 10
    assert targets(wf, "Reconcile via Worker") == ["Needs a Human?"]
    assert targets(wf, "Needs a Human?") == ["Resolve Admin Chat"]
    assert targets(wf, "Resolve Admin Chat") == ["Has Admin Chat?"]
    assert targets(wf, "Has Admin Chat?") == ["Alert Admin"]
    needs = nodes["Needs a Human?"]["parameters"]["jsCode"]
    assert "telegram_outbox_failed_recent" in needs and "outbox_failed_recent" in needs


def test_guide_tells_you_to_create_every_credential_the_workflows_use():
    guide = (ROOT / "DEPLOYMENT_GUIDE.md").read_text(encoding="utf-8")
    used = {c["name"].split(" (")[0] for p in FILES for n in json.loads(pathlib.Path(p).read_text(encoding="utf-8"))["nodes"]
            for c in (n.get("credentials") or {}).values()}
    missing = sorted(u for u in used if u not in guide)
    assert not missing, f"guide does not mention credentials: {missing}"


def test_guide_lists_every_workflow_it_needs_you_to_import():
    guide = (ROOT / "DEPLOYMENT_GUIDE.md").read_text(encoding="utf-8")
    for name in ("06_high_volume_blog_pipeline.json", "09_telegram_site_brain_chat.json", "10_reconcile_stuck_items.json"):
        assert name in guide


def test_wf09_gateway_send_nodes_surface_http_errors_without_redundant_retry():
    wf = load("09_telegram_site_brain_chat.json")
    nodes = nodes_by_name(wf)
    webhook = next(n for n in wf["nodes"] if n["type"] == "n8n-nodes-base.webhook")
    assert webhook["parameters"]["responseMode"] == "responseNode"
    respond = nodes["Respond 200"]
    assert respond["type"] == "n8n-nodes-base.respondToWebhook"
    assert respond["typeVersion"] == 1.5
    assert respond["parameters"]["respondWith"] == "json"
    assert respond["parameters"]["options"]["responseCode"] == 200
    assert targets(wf, "Normalize Update") == ["Respond 200"]
    assert targets(wf, "Respond 200") == ["Call Worker /bot/handle"]
    assert not any(n["type"] == "n8n-nodes-base.postgres" for n in wf["nodes"])
    for name in ("Answer Callback Query", "Send Reply Chunks", "Send Continuation Chunks"):
        node = nodes[name]
        params = node["parameters"]
        assert params["options"]["response"]["response"]["neverError"] is False, name
        assert node.get("onError") == "continueRegularOutput", name
        assert not node.get("retryOnFail"), name
        assert "maxTries" not in node and "waitBetweenTries" not in node, name


def test_wf10_needs_a_human_surfaces_telegram_inbox_counts():
    wf = load("10_reconcile_stuck_items.json")
    js = nodes_by_name(wf)["Needs a Human?"]["parameters"]["jsCode"]
    assert "telegram_inbox_failed_recent" in js
    assert "telegram_inbox_stale" in js
    assert "payload" not in js.lower()
    assert "chat_id" not in js.lower()


def test_compose_mounts_every_migration_and_isolates_the_extractor_token():
    compose = (ROOT / "infra" / "docker-compose.yml").read_text(encoding="utf-8")
    for m in sorted((ROOT / "db" / "migrations").glob("*.sql")):
        assert m.name in compose, f"{m.name} is not mounted for first boot"
    extractor = compose[compose.index("  extractor:"):compose.index("  searxng:")]
    assert re.search(r"^\s+EXTRACTOR_TOKEN:", extractor, re.M)
    assert not re.search(r"^\s+WORKER_TOKEN:", extractor, re.M)   # comments may mention it; the env key must not exist


def test_the_guide_never_re_grants_seo_app_blanket_access():
    """The old guide ran GRANT ... ON ALL TABLES ... TO seo_app, which re-opened site_credentials."""
    guide = (ROOT / "DEPLOYMENT_GUIDE.md").read_text(encoding="utf-8")
    code = "\n".join(re.findall(r"```.*?\n(.*?)```", guide, re.S))   # prose may warn about it; commands must not run it
    assert not re.search(r"GRANT[^;]*ON ALL TABLES[^;]*TO seo_app", code, re.I)


def test_wf06_blocks_jsonld_leak_and_spares_transient_rate_limits():
    wf = load("06_high_volume_blog_pipeline.json")
    nodes = nodes_by_name(wf)
    parse_js = nodes["Parse Draft & Tokens"]["parameters"]["jsCode"]
    reset_sql = nodes["Reset Stuck Item to Queued"]["parameters"]["query"]
    assert "@context" in parse_js
    assert "transient_error" in parse_js
    assert "$2::boolean" in reset_sql


def _transient_regex():
    """Pulls the JS regex out of WF 06's Parse node and compiles it as a Python regex."""
    js = nodes_by_name(load("06_high_volume_blog_pipeline.json"))["Parse Draft & Tokens"]["parameters"]["jsCode"]
    literal = re.search(r"const transient = /(.*)/i\.test", js).group(1)
    return re.compile(literal, re.I)


@pytest.mark.parametrize("msg", [
    '429 - {"error":{"message":"Rate limit exceeded"}}',
    '{"message":"Provider returned error","code":503}',
    "The service is receiving too many requests from you",
    "timeout of 120000ms exceeded (ETIMEDOUT)",
    "Request failed with status code 502",
])
def test_wf06_provider_trouble_counts_as_transient(msg):
    assert _transient_regex().search(msg)


@pytest.mark.parametrize("msg", [
    "Unexpected non-whitespace character after JSON at position 503 (line 1 column 504)",
    "Missing body_html", "Empty LLM response", "Raw JSON-LD leaked into body_html",
    '{"error":{"code":400,"message":"bad request"}}',
])
def test_wf06_bad_model_output_is_not_mistaken_for_a_rate_limit(msg):
    assert not _transient_regex().search(msg)


def test_wf06_requests_json_ld_and_wires_it_through_validation_and_storage():
    wf = load("06_high_volume_blog_pipeline.json")
    nodes = nodes_by_name(wf)
    build_js = nodes["Build OpenRouter Request"]["parameters"]["jsCode"]
    assert "json_ld" in build_js
    assert "separate json_ld key" in build_js
    parse_js = nodes["Parse Draft & Tokens"]["parameters"]["jsCode"]
    assert "raw_json_ld: draft.json_ld || null" in parse_js
    validate_body = nodes["Validate Blog JSON-LD via Worker"]["parameters"]["jsonBody"]
    assert "json_ld: $json.raw_json_ld" in validate_body
    save_sql = nodes["Save Draft & Log Tokens"]["parameters"]["query"]
    assert "draft_json_ld" in save_sql
    assert "raw_json_ld" in nodes["Save Draft & Log Tokens"]["parameters"]["options"]["queryReplacement"]


def test_blog_drafting_never_loads_the_openaeo_agent_playbook():
    text = (ROOT / "skills" / "skill_openaeo_readiness.md").read_text(encoding="utf-8")
    front = text.split("---")[1]
    assert "agent_step: research" in front
    assert "From the makers of this skill" not in text and "spreadjam.com" not in text


def test_vendored_mit_code_ships_its_license_notices():
    notice = (ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    assert notice.count("Permission is hereby granted") == 2
    assert "openaeo contributors" in notice and "GooseWorks" in notice


def test_wf06_approval_message_and_buttons_carry_draft_version():
    wf = load("06_high_volume_blog_pipeline.json")
    node = nodes_by_name(wf)["Send Telegram Approval"]["parameters"]
    assert "draft_version" in node["text"]
    buttons = node["inlineKeyboard"]["rows"][0]["row"]["buttons"]
    approve = next(b for b in buttons if b["text"].startswith("✅"))
    reject = next(b for b in buttons if b["text"].startswith("❌"))
    assert approve["additionalFields"]["callback_data"].endswith(
        ":v{{ $('Save Draft & Log Tokens').item.json.draft_version }}"
    )
    assert reject["additionalFields"]["callback_data"].endswith(
        ":v{{ $('Save Draft & Log Tokens').item.json.draft_version }}"
    )


def test_wf08_approval_card_and_buttons_carry_draft_version():
    wf = load("08_onpage_pdp_meta_refresh.json")
    nodes = nodes_by_name(wf)
    js = nodes["Format HTML Approval Card"]["parameters"]["jsCode"]
    assert "v${esc(saved.draft_version)}" in js
    assert "approve:${saved.calendar_id}:v${saved.draft_version}" in js
    assert "reject:${saved.calendar_id}:v${saved.draft_version}" in js
    buttons = nodes["Send Optimization Approval Card"]["parameters"]["inlineKeyboard"]["rows"][0]["row"]["buttons"]
    approve = next(b for b in buttons if b["text"].startswith("✅"))
    reject = next(b for b in buttons if b["text"].startswith("❌"))
    assert approve["additionalFields"]["callback_data"] == "={{ $json.approve_cb }}"
    assert reject["additionalFields"]["callback_data"] == "={{ $json.reject_cb }}"
