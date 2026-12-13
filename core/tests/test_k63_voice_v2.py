from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
import yaml

from stella.roles import load_role_package
from stella.roles.voice import COMMON_RULES, VOICE_SCHEMA_V2, check_reply, limits_for, validate_voice


BANDS = ("stranger", "acquaintance", "close", "romantic_interest", "confirmed_romance")
TENSET_SAMPLE_BAND = "close"
V2_VOICE = {
    "voice_schema": 2,
    "band_reminders": {
        "stranger": "客气随和，话短，不打听也不主动多聊",
        "acquaintance": "轻快自然，像平常朋友接话，多聊日常琐碎",
        "close": "亲近随意，想到什么就发，会催饭和闹小别扭",
        "romantic_interest": "动心时会慌，会说不完整，但仍愿意接住对方",
        "confirmed_romance": "关系已经确认，可以自然接住直球和亲近表达",
    },
    "limits": {
        "stranger": [15, 2], "acquaintance": [30, 3], "close": [45, 4],
        "romantic_interest": [45, 5], "confirmed_romance": [45, 4],
    },
    "tense": {"reminder": "还在别扭。别装作没事，但也不用把人彻底推开。", "limits": [40, 3]},
    "tone_examples": {
        "stranger": ["在的，找我有什么事吗", "这个我不太清楚", "好喔，等我看一下", "嗯，你说，我听着呢", "是需要找什么文件吗"],
        "acquaintance": ["今天忙完了没？", "好喔，那待会儿再弄", "话说你中午吃的什么", "对啦，刚才那个整理好了", "外面天阴了，你带伞没有"],
        "close": ["怎么又熬夜，快去睡", "对啦，今天买的米煮出来特别香", "你理我一下嘛", "晚饭不许光吃零食", "好无聊，你什么时候忙完呀"],
        "romantic_interest": ["我、我才没有一直等你", "你怎么突然说这个", "今天的风好像有点大", "我没有不高兴", "你再说一遍"],
        "confirmed_romance": ["嗯，我也想你了", "今天想和你多待一会儿", "好啦，先听你的", "下次一起去吃饭", "你在就行"],
    },
    "avoid_prefer": [
        {"avoid": "把一句话说成客服回复", "prefer": "像平常聊天那样直接接话"},
        {"avoid": "把没有发生过的事当成回忆", "prefer": "只说已经确定的事"},
        {"avoid": "用工具播报代替回应", "prefer": "先回应对方正在说的内容"},
    ],
    "blacklist_extra": ["亲爱的用户"],
    "common_rules": "wechat-common-v2",
    "checks": {
        "punctuation": {"enabled": True, "minimum_parts": 5, "maximum_mark_ratio": 0.8},
        "ellipsis": {"enabled": True, "minimum_parts": 5, "maximum_leading_ratio": 0.8,
                     "maximum_per_part": 2},
        "intimacy_warmth": {"enabled": True, "minimum_band": "close", "short_reply_chars": 2},
    },
}

def _deepseek_root() -> Path:
    appdata = Path(os.environ.get("APPDATA", ""))
    return appdata / "com.stella.desktop" / "stella" / "roles" / "deepseek"


def _make_role(root: Path, *, role_id: str, source: Path, voice: dict) -> Path:
    persona = root / "persona"
    world = root / "world"
    persona.mkdir(parents=True)
    world.mkdir()
    (root / "manifest.json").write_text(json.dumps({
        "stella_spec_version": "1.0.0", "role_id": role_id, "name": "DeepSeek", "version": "1.0.0",
    }), encoding="utf-8")
    (persona / "prompt.txt").write_text((source / "persona" / "prompt.txt").read_text(encoding="utf-8"), encoding="utf-8")
    (persona / "rules.yaml").write_text((source / "persona" / "rules.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    (persona / "voice.yaml").write_text(yaml.safe_dump(voice, allow_unicode=True, sort_keys=False), encoding="utf-8")
    (world / "schedule.yaml").write_text(yaml.safe_dump({
        "timezone_name": "Asia/Shanghai", "day_boundary_minute": 0,
        "slot_definition": [{"id": "all_day", "start": "00:00", "end": "00:00"}],
    }), encoding="utf-8")
    (world / "places.yaml").write_text("places: []\n", encoding="utf-8")
    return root


def _state(package, band: str, tension: str = "none"):
    return package.voice_module.WeChatVoiceState(
        relationship_band=band, affect="neutral", memory_status="ready", tension=tension,
    )


@pytest.fixture
def packages(tmp_path):
    source = _deepseek_root()
    if not (source / "persona" / "voice.yaml").is_file():
        pytest.skip("local DeepSeek v1 sample is unavailable")
    v1 = load_role_package("deepseek", override_path=source)
    v2_root = _make_role(tmp_path / "deepseek-v2", role_id="deepseek-v2", source=source, voice=V2_VOICE)
    return load_role_package("deepseek-v2", override_path=v2_root), v1


def test_v2_schema_is_strict_and_excludes_appearance():
    validated = validate_voice(dict(V2_VOICE))

    assert validated["voice_schema"] == VOICE_SCHEMA_V2
    assert "appearance" not in validated
    for invalid in (
        {**V2_VOICE, "appearance": "重复外貌"},
        {**V2_VOICE, "checks": {**V2_VOICE["checks"], "unknown": True}},
        {**V2_VOICE, "checks": {**V2_VOICE["checks"], "punctuation": {**V2_VOICE["checks"]["punctuation"], "minimum_parts": 2}}},
    ):
        with pytest.raises(ValueError):
            validate_voice(invalid)


def test_v2_prompt_is_plain_text_and_obeys_block_order(packages):
    v2, _v1 = packages
    state = _state(v2, "close", "tense")
    prompt = v2.build_prompt(state=state)

    markers = [
        "【角色表达规则】", "【这一档关系的提醒】", "【语气范例", "【不要这样说 → 要这样说】",
        "【别扭时的提醒】", "【本轮】", "这次每条不超过 40 字，最多发 3 条。",
        COMMON_RULES["wechat-common-v2"], "【当前场景】", "直接回复对方，按语义和情绪自然分条。",
    ]
    positions = [prompt.index(marker) for marker in markers]
    assert positions == sorted(positions)
    assert "【外貌】" not in prompt
    assert "rules:" not in prompt
    assert "relationship_band" not in prompt
    assert "memory_status" not in prompt
    assert "只输出能直接发送" not in prompt
    assert limits_for(V2_VOICE, "romantic_interest", tension="tense") == (40, 3)
    rules_block = prompt.split("【角色表达规则】\n", 1)[1].split("\n\n", 1)[0]
    assert rules_block.startswith("句长：")
    assert not rules_block.startswith("rules:")


def test_v2_checks_follow_role_configuration_and_thresholds(packages):
    v2, v1 = packages
    close = _state(v2, "close")
    acquaintance = _state(v2, "acquaintance")

    assert any("亲近关系下回复过短" in item for item in v2.validate_reply("嗯", state=close))
    assert not any("亲近关系下回复过短" in item for item in v2.validate_reply("嗯", state=acquaintance))
    assert not any("亲近关系下回复过短" in item for item in v2.validate_reply("嗯？", state=close))
    assert v1.validate_reply("嗯", state=_state(v1, "close")) == ()

    configured = {**V2_VOICE, "checks": {
        **V2_VOICE["checks"],
        "punctuation": {**V2_VOICE["checks"]["punctuation"], "enabled": False},
    }}
    assert not any("标点密度过高" in item for item in check_reply(
        configured, "\n".join(["好！"] * 5), parts=["好！"] * 5, band="close"))


def test_v2_checks_detect_ellipsis_overuse(packages):
    problems = check_reply(V2_VOICE, "等…… …… ……", parts=["等…… …… ……"], band="close")
    assert any("省略号出现 3 次" in item for item in problems)
    leading = ["……等"] * 5
    problems = check_reply(V2_VOICE, "\n".join(leading), parts=leading, band="close")
    assert any("以省略号开头" in item for item in problems)


@pytest.mark.parametrize("band", BANDS)
def test_v1_tension_none_is_unchanged_and_tense_adds_reminder(packages, band):
    _v2, v1 = packages
    plain = v1.build_prompt(state=_state(v1, band))
    tense = v1.build_prompt(state=_state(v1, band, "tense"))

    assert "还在别扭。别装作没事，但也不用把人彻底推开。" not in plain
    assert "还在别扭。别装作没事，但也不用把人彻底推开。" in tense
    assert len(tense) > len(plain)


def test_v1_tension_limits_are_the_smaller_pair(packages):
    _v2, v1 = packages
    plain = _state(v1, "close")
    tense = _state(v1, "close", "tense")

    assert v1.validate_reply("一" * 45, state=plain) == ()
    assert any("超过 40 字" in item for item in v1.validate_reply("一" * 45, state=tense))


def test_default_checks_have_no_false_positives_on_61_offline_replies(packages):
    v2, _v1 = packages
    # D29 §10.3: the 61 replies live in the repo so this check never silently skips.
    fixture = Path(__file__).parent / "fixtures" / "deepseek_v6_offline_replies.json"
    records = json.loads(fixture.read_text(encoding="utf-8"))["records"]
    assert len(records) == 61
    from stella.outbound import split_outbound_text
    from stella.roles.voice import _check_v2_style

    for record in records:
        band = record.get("band", "close")
        if band == "primary_user":
            band = "close"
        band = band if band in BANDS else "close"
        raw = record.get("raw", "")
        assert not _check_v2_style(V2_VOICE, list(split_outbound_text(raw)), band=band), record["id"]


def test_prompt_gold_samples_cover_all_18_role_band_states(packages):
    v2, v1 = packages
    from stella.roles import load_role_package as load_bundled

    samples = {}
    shiroha = load_bundled("shiroha")
    for band in BANDS:
        samples[f"shiroha:{band}"] = shiroha.build_prompt(state=_state(shiroha, band))
    samples["shiroha:tense"] = shiroha.build_prompt(state=_state(shiroha, TENSET_SAMPLE_BAND, "tense"))
    for prefix, package in (("deepseek-v1", v1), ("deepseek-v2", v2)):
        for band in BANDS:
            samples[f"{prefix}:{band}"] = package.build_prompt(state=_state(package, band))
        samples[f"{prefix}:tense"] = package.build_prompt(state=_state(package, TENSET_SAMPLE_BAND, "tense"))

    gold_path = Path(__file__).parent / "fixtures" / "role_voice_prompt_gold.json"
    assert len(samples) == 18
    assert json.loads(gold_path.read_text(encoding="utf-8")) == samples


def test_v2_state_guidance_reads_mapping_and_object_alike(packages):
    # D29 §10 review: a mapping state must not fall back to the stranger wording.
    from stella.roles.voice import v2_state_guidance

    v2, _v1 = packages
    as_object = _state(v2, "confirmed_romance", "tense")
    as_mapping = {"relationship_band": "confirmed_romance", "affect": "neutral",
                  "memory_status": "degraded", "tension": "tense"}
    object_guidance = v2_state_guidance(as_object)[0]
    assert object_guidance == v2_state_guidance(as_mapping)[0]
    assert object_guidance.startswith("这次是在和恋人聊天。")
    assert v2_state_guidance(as_mapping)[1] == "暂时想不起之前的事，不要声称记得。"
