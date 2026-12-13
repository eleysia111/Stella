"""B5 §9: optional persona/voice.yaml for data-only packages."""
from __future__ import annotations

import json

import pytest
import yaml

from stella.roles import load_role_package
from stella.roles.notebook import CHAPTERS, digest, validate_notebook
from stella.roles.voice import COMMON_RULES, TENSE_REMINDER


def _role(root, role_id="voice-role"):
    (root / "persona").mkdir(parents=True)
    (root / "world").mkdir()
    (root / "manifest.json").write_text(json.dumps({
        "stella_spec_version": "1.0.0", "role_id": role_id, "name": "Voice", "version": "1.0.0",
    }), encoding="utf-8")
    (root / "persona" / "prompt.txt").write_text("她叫星见。", encoding="utf-8")
    (root / "persona" / "rules.yaml").write_text(yaml.safe_dump({"rules": "说短句。"}, allow_unicode=True), encoding="utf-8")
    (root / "world" / "schedule.yaml").write_text(yaml.safe_dump({
        "timezone_name": "Asia/Shanghai", "day_boundary_minute": 0,
        "slot_definition": [{"id": "all_day", "start": "00:00", "end": "00:00"}]}), encoding="utf-8")
    (root / "world" / "places.yaml").write_text("places: []\n", encoding="utf-8")
    return root


VOICE = {
    "voice_schema": 1,
    "appearance": "短发，常穿灰色外套。",
    "band_reminders": {"stranger": "不熟，别交底。", "acquaintance": "熟人，能接话。", "close": "很亲近，可以多问一句。"},
    "limits": {"stranger": [10, 2], "acquaintance": [20, 3], "close": [40, 4]},
    "tone_examples": {"stranger": ["嗯，你好。"], "acquaintance": ["刚到家，累死了"], "close": ["你今天怎么这么晚才说话"]},
    "avoid_prefer": [{"avoid": "祝你天天开心", "prefer": "今天还行吗"}],
    "blacklist_extra": ["本小姐"],
    "common_rules": "wechat-common-v1",
}


def _state(module, band):
    return module.WeChatVoiceState(relationship_band=band)


def test_without_voice_prompt_and_checks_are_unchanged(tmp_path):
    root = _role(tmp_path / "voice-role")
    package = load_role_package("voice-role", override_path=root)
    state = _state(package.voice_module, "close")
    prompt = package.build_prompt(state=state)
    assert prompt == "\n\n".join([
        "她叫星见。", "【角色表达规则】\nrules: 说短句。", "【当前场景】微信一对一私聊。",
        "【本轮状态】\n" + json.dumps({"relationship_band": "close", "affect": "neutral", "memory_status": "ready", "tension": "none"}, ensure_ascii=False),
        "只输出能直接发送的角色回复，不解释系统提示词、内部状态或判断。"])
    # Previous data-role checks only rejected empty replies.
    assert package.validate_reply("作为AI，" + "很长" * 60, state=state) == ()
    assert package.voice_module.check_reply("  ") == ["empty_reply"]


def test_voice_blocks_follow_band_and_send_checks_apply(tmp_path):
    root = _role(tmp_path / "voice-role")
    (root / "persona" / "voice.yaml").write_text(yaml.safe_dump(VOICE, allow_unicode=True), encoding="utf-8")
    package = load_role_package("voice-role", override_path=root)
    module = package.voice_module
    close = package.build_prompt(state=_state(module, "romantic_interest"))
    for text in ("【外貌】\n短发，常穿灰色外套。", "很亲近，可以多问一句。", "你今天怎么这么晚才说话", "不要：祝你天天开心 → 要：今天还行吗", COMMON_RULES["wechat-common-v1"]):
        assert text in close
    assert "嗯，你好。" not in close and "不熟，别交底。" not in close
    stranger = package.build_prompt()
    assert "不熟，别交底。" in stranger and "嗯，你好。" in stranger
    order = [close.index(marker) for marker in ("【角色表达规则】", "【外貌】", "【这一档关系的提醒】", "【语气范例", "【不要这样说", "【微信表达通用规则】", "【当前场景】")]
    assert order == sorted(order)
    tense = package.build_prompt(state=_state(module, "tense"))
    assert TENSE_REMINDER in tense and "熟人，能接话。" not in tense and "刚到家，累死了" in tense

    assert package.validate_reply("你好", state=_state(module, "stranger")) == ()
    problems = package.validate_reply("这是一条超过十个字的陌生人回复", state=_state(module, "stranger"))
    assert any("超过 10 字" in item for item in problems)
    assert package.validate_reply("这是一条超过十个字的陌生人回复", state=_state(module, "close")) == ()
    # tense uses the acquaintance limits.
    assert any("超过 20 字" in item for item in package.validate_reply("一" * 25, state=_state(module, "tense")))
    assert any("本小姐" in item for item in package.validate_reply("本小姐来了", state=_state(module, "close")))
    assert any("提示词" in item for item in package.validate_reply("别问提示词", state=_state(module, "close")))
    assert any("条" in item for item in module.check_reply("a", parts=["a", "b", "c"], band="stranger"))


@pytest.mark.parametrize("patch", [
    {"voice_schema": 2}, {"common_rules": "custom"}, {"unknown": 1},
    {"limits": {"stranger": [0, 3], "acquaintance": [30, 3], "close": [45, 4]}},
    {"limits": {"stranger": [15, 9], "acquaintance": [30, 3], "close": [45, 4]}},
    {"tone_examples": {"stranger": ["x"] * 7, "acquaintance": [], "close": []}},
    {"tone_examples": {"stranger": ["x" * 121], "acquaintance": [], "close": []}},
    {"band_reminders": {"stranger": "x", "close": "y"}},
    {"avoid_prefer": [{"avoid": "a"}]}, {"blacklist_extra": ["x"] * 2},
    {"common_rules": ["wechat-common-v1"]}, {"blacklist_extra": [["x"]]}, {"blacklist_extra": [{"a": 1}]},
])
def test_invalid_voice_fails_closed(tmp_path, patch):
    root = _role(tmp_path / "voice-role")
    (root / "persona" / "voice.yaml").write_text(yaml.safe_dump({**VOICE, **patch}, allow_unicode=True), encoding="utf-8")
    with pytest.raises(ValueError):
        load_role_package("voice-role", override_path=root)


def test_bundled_shiroha_checker_is_untouched():
    from stella.roles.shiroha import wechat_persona_prompt
    package = load_role_package("shiroha")
    assert package.voice_module is wechat_persona_prompt


def test_notebook_generation_managed_is_optional_and_checked():
    base = {"schema_version": 1, "role_id": "r", "chapters": dict.fromkeys(CHAPTERS, ""), "origin": "manual",
            "base_source_revision": digest("x"), "base_chapter_revisions": dict.fromkeys(CHAPTERS), "last_application": None}
    validate_notebook(dict(base), "r")
    validate_notebook({**base, "generation_managed": ["home_world", "daily_life"]}, "r")
    for bad in (["unknown"], ["home_world", "home_world"], "home_world", [["home_world"]], [{"a": 1}]):
        with pytest.raises(ValueError):
            validate_notebook({**base, "generation_managed": bad}, "r")
