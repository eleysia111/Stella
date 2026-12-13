from __future__ import annotations

import io
import json
import zipfile

import httpx
import pytest
import yaml

from app.role_registry import RoleRegistryStore
from test_role_drafts import avatar, create, persona
from test_role_notebook import env  # noqa: F401
from test_role_ai_stream import activate


BANDS = ("stranger", "acquaintance", "close", "romantic_interest", "confirmed_romance")
V1_VOICE = {
    "voice_schema": 1,
    "appearance": "蓝灰色长发，穿深蓝色裙子。",
    "band_reminders": {"stranger": "礼貌一些。", "acquaintance": "自然接话。", "close": "像熟人聊天。"},
    "limits": {"stranger": [25, 2], "acquaintance": [50, 3], "close": [100, 5]},
    "tone_examples": {"stranger": ["你好", "我看看", "嗯", "收到"],
                      "acquaintance": ["刚忙完", "今天还行", "我想想", "先这样"],
                      "close": ["你吃了吗", "我刚想起来", "今天挺冷", "等我一下"]},
    "avoid_prefer": [], "blacklist_extra": [], "common_rules": "wechat-common-v1",
}
V2_STYLE = {
    "sentence_length": "短句为主", "tone": "平实自然", "punctuation": "少用感叹号",
    "catchphrases": ["算了"], "address": ["叫名字"], "forbidden_expressions": ["亲爱的"],
    "limits": {band: [15, 2] for band in BANDS}, "blacklist_extra": [],
}
V2_TONE = {
    "band_reminders": {"stranger": "礼貌自然，先听对方说什么。",
                        "acquaintance": "像平常熟人一样轻松接话。",
                        "close": "亲近随意，想到什么就自然说。",
                        "romantic_interest": "动心时会慌，但愿意接住对方。",
                        "confirmed_romance": "和恋人坦率自然地表达亲近。"},
    "tone_examples": {
        "stranger": ["你好，我看看", "这件事我记下了", "今天有点忙", "等我确认一下"],
        "acquaintance": ["刚忙完，怎么了", "今天还挺平常", "我想想再告诉你", "先把这个弄完"],
        "close": ["你吃饭了吗", "我刚想起一件事", "今天外面挺冷", "等我忙完找你"],
        "romantic_interest": ["你怎么突然说这个", "我才没有一直等你", "今天风好像大了", "你还没回答我"],
        "confirmed_romance": ["嗯，我也想你", "今天想多陪你一会", "下次一起吃饭", "你在就行"]},
    "tense": {"reminder": "还在别扭，别把人推开。", "limits": [40, 3]},
    "avoid_prefer": [{"avoid": "用客服语气开场", "prefer": "直接接住对方的话"},
                     {"avoid": "编造没有发生的回忆", "prefer": "只说确定的事情"},
                     {"avoid": "播报工具状态", "prefer": "先回应正在聊的内容"}],
}


def _create_v1_role(runtime, client):
    create(client)
    assert persona(client).status_code == 200
    assert avatar(client).status_code == 201
    registry = RoleRegistryStore(runtime)
    files = registry.package_files("wizard")
    files["persona/rules.yaml"] = yaml.safe_dump(
        {"rules": "句长：短句。\n语气：平实。\n标点：少用感叹号。"},
        allow_unicode=True, sort_keys=False).encode("utf-8")
    files["persona/voice.yaml"] = yaml.safe_dump(V1_VOICE, allow_unicode=True, sort_keys=False).encode("utf-8")
    with registry._transaction() as tx:
        registry._commit_files(tx, registry._read(tx, "wizard"), files)
    finalized = client.post("/api/v1/roles/wizard/finalize")
    assert finalized.status_code == 200, finalized.text
    return registry


def _mock_upgrade_provider(app):
    calls = []

    def respond(request):
        body = json.loads(request.content)
        system = body["messages"][0]["content"]
        calls.append(body)
        value = V2_TONE if "只生成 tone 候选" in system else V2_STYLE
        return httpx.Response(200, json={"choices": [{
            "message": {"content": json.dumps(value, ensure_ascii=False)}, "finish_reason": "stop"}]})

    app.state.role_ai_transport = httpx.MockTransport(respond)
    return calls


def _preview(client, revision):
    return client.post("/api/v1/roles/wizard/voice-upgrade/preview", json={"source_revision": revision})


def _confirm(client, data):
    return client.post("/api/v1/roles/wizard/voice-upgrade/confirm", json={
        "source_revision": data["source_revision"], "preview_token": data["preview_token"]})


def test_voice_upgrade_preview_is_read_only_and_confirm_commits_exact_scope(env):
    runtime, app, client = env
    registry = _create_v1_role(runtime, client)
    activate(app)
    calls = _mock_upgrade_provider(app)
    before = registry.package_files("wizard")
    from app.role_notebook import source_revision
    revision = source_revision(before, registry.require_role("wizard"))
    assert json.loads(before["manifest.json"])["stella_spec_version"] in {"1.0.0", "1.1.0"}
    from stella.roles.voice import validate_voice
    assert validate_voice(yaml.safe_load(before["persona/voice.yaml"]))["voice_schema"] == 1
    from app.role_voice_upgrade import _role_files
    _record, fresh, _voice, _rules = _role_files(registry, "wizard")
    assert source_revision(fresh, _record) == revision

    response = _preview(client, revision)

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["saved"] is False and len(calls) == 2
    assert calls[0]["max_tokens"] == 4096 and calls[1]["max_tokens"] == 4096
    assert registry.package_files("wizard") == before
    preview = data["preview"]
    assert preview["old"]["voice"]["voice_schema"] == 1
    assert preview["new"]["voice"]["voice_schema"] == 2
    assert "appearance" not in preview["new"]["voice"]
    assert "蓝灰色长发" in preview["old"]["assembled_prompt_sample"]
    assert "蓝灰色长发" not in preview["new"]["assembled_prompt_sample"]
    assert "【别扭时的提醒】" in preview["new"]["assembled_prompt_sample"]

    confirmed = _confirm(client, data)

    assert confirmed.status_code == 200, confirmed.text
    result = confirmed.json()["data"]
    after = registry.package_files("wizard")
    assert after["persona/prompt.txt"] == before["persona/prompt.txt"]
    assert after["world/schedule.yaml"] == before["world/schedule.yaml"]
    assert yaml.safe_load(after["persona/voice.yaml"])["voice_schema"] == 2
    with zipfile.ZipFile(result["backup_path"]) as archive:
        assert archive.read("persona/voice.yaml") == before["persona/voice.yaml"]
        assert archive.read("persona/rules.yaml") == before["persona/rules.yaml"]
    assert result["upgraded"] is True and result["backup_id"] in result["backup_path"]


def test_voice_upgrade_stale_preview_does_not_write(env):
    runtime, app, client = env
    registry = _create_v1_role(runtime, client)
    activate(app)
    _mock_upgrade_provider(app)
    from app.role_notebook import source_revision
    before = registry.package_files("wizard")
    revision = source_revision(before, registry.require_role("wizard"))
    data = _preview(client, revision).json()["data"]
    changed = dict(before)
    changed["persona/prompt.txt"] += "\n用户后来补充的内容。".encode("utf-8")
    with registry._transaction() as tx:
        registry._commit_files(tx, registry._read(tx, "wizard"), changed)
    current = registry.package_files("wizard")

    response = _confirm(client, data)

    assert response.status_code == 409 and response.json()["error"]["code"] == "NOTEBOOK_SOURCE_CHANGED"
    assert registry.package_files("wizard") == current
    assert not list((runtime.data_dir / "backups" / "role-voice-v2").glob("*.zip"))


def test_voice_upgrade_commit_failure_restores_files_and_keeps_backup(env, monkeypatch):
    runtime, app, client = env
    registry = _create_v1_role(runtime, client)
    activate(app)
    _mock_upgrade_provider(app)
    from app.role_notebook import source_revision
    before = registry.package_files("wizard")
    revision = source_revision(before, registry.require_role("wizard"))
    data = _preview(client, revision).json()["data"]
    original = RoleRegistryStore._commit_files

    def fail_after_stage(self, tx, value, files):
        original(self, tx, value, files)
        raise OSError("injected package commit failure")

    monkeypatch.setattr(RoleRegistryStore, "_commit_files", fail_after_stage)
    from fastapi.testclient import TestClient
    with TestClient(app, base_url="http://127.0.0.1", headers=dict(client.headers),
                    raise_server_exceptions=False) as failing_client:
        response = _confirm(failing_client, data)

    assert response.status_code == 500
    assert registry.package_files("wizard") == before
    backups = list((runtime.data_dir / "backups" / "role-voice-v2").glob("*.zip"))
    assert len(backups) == 1
    with zipfile.ZipFile(backups[0]) as archive:
        assert archive.read("persona/voice.yaml") == before["persona/voice.yaml"]


def test_voice_upgrade_swaps_only_the_legacy_opener(env):
    # D29 §10.2: a role written with the old third-person template gets the v6 opener on
    # upgrade; both sections stay byte for byte, and the backup keeps the original prompt.
    from app.notebook_conversion import LEGACY_TEMPLATE
    from app.role_notebook import source_revision

    runtime, app, client = env
    registry = _create_v1_role(runtime, client)
    files = registry.package_files("wizard")
    legacy = LEGACY_TEMPLATE.format(identity="她叫测试。蓝灰色长发。", history="背景：在海边长大")
    files["persona/prompt.txt"] = legacy.encode("utf-8")
    with registry._transaction() as tx:
        registry._commit_files(tx, registry._read(tx, "wizard"), files)
    activate(app)
    _mock_upgrade_provider(app)
    before = registry.package_files("wizard")
    record = registry.require_role("wizard")

    response = _preview(client, source_revision(before, record))

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["preview"]["new"]["prompt_opener_replaced"] is True
    assert "你扮演下面笔记描述的角色" not in data["preview"]["new"]["assembled_prompt_sample"]
    assert registry.package_files("wizard") == before

    confirmed = _confirm(client, data)

    assert confirmed.status_code == 200, confirmed.text
    prompt = registry.package_files("wizard")["persona/prompt.txt"].decode("utf-8")
    assert prompt.startswith(f"你是{record['name']}。这里是微信，你在跟人聊天，不是在写东西。\n\n# 你的角色设定\n\n## 她是谁\n")
    assert "你扮演下面笔记描述的角色" not in prompt
    assert prompt.endswith(legacy.split("## 她是谁\n", 1)[1])
    with zipfile.ZipFile(confirmed.json()["data"]["backup_path"]) as archive:
        assert archive.read("persona/prompt.txt") == legacy.encode("utf-8")


def test_voice_upgrade_leaves_an_unknown_opener_alone():
    from app.role_voice_upgrade import upgraded_prompt

    hand_written = "我自己写的角色正文。\n".encode("utf-8")
    assert upgraded_prompt({"role_id": "x", "name": "某某"}, hand_written) == hand_written


def test_role_detail_reports_voice_schema_for_the_upgrade_entry(env):
    # G40 (D29 §5): the studio only offers the upgrade to a schema 1 data role.
    runtime, app, client = env
    registry = _create_v1_role(runtime, client)
    assert registry.role_detail("wizard")["voice_schema"] == 1
    activate(app)
    _mock_upgrade_provider(app)
    from app.role_notebook import source_revision
    before = registry.package_files("wizard")
    data = _preview(client, source_revision(before, registry.require_role("wizard"))).json()["data"]
    assert _confirm(client, data).status_code == 200
    assert registry.role_detail("wizard")["voice_schema"] == 2
    # The codes reach the client as-is (registered in DOMAIN_ERROR_MESSAGES), so the studio can explain them.
    again = _confirm(client, data)
    assert again.status_code == 409 and again.json()["error"]["code"] == "ROLE_VOICE_UPGRADE_PREVIEW_EXPIRED"
    from app.role_notebook import source_revision as revision_of
    upgraded = _preview(client, revision_of(registry.package_files("wizard"), registry.require_role("wizard")))
    assert upgraded.status_code == 409 and upgraded.json()["error"]["code"] == "ROLE_VOICE_UPGRADE_NOT_ELIGIBLE"

    files = registry.package_files("wizard")
    files["persona/voice.yaml"] = b"voice_schema: [unclosed"
    with registry._transaction() as tx:
        registry._commit_files(tx, registry._read(tx, "wizard"), files)
    assert registry.role_detail("wizard")["voice_schema"] is None
