"""B5 role generation chain: real API + real Core loaders, fake upstream only."""
from __future__ import annotations

import base64
import io
import json
import re
import zipfile
from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient as Client

from app.main import create_app
from app.role_notebook import CHAPTERS
from app.role_registry import RoleRegistryStore
from test_role_ai_stream import activate
from test_role_drafts import avatar, create
from test_role_notebook import env, get as notebook, save as save_notebook  # noqa: F401  (fixture reuse)
from test_role_registry_api import API_KEY

SHIROHA_FACTS = ("白羽", "鸣濑", "小鸠", "鸟白", "shiroha", "防波堤", "西瓜冰棒")

CONTENT = {
    "appearance": {"summary": "齐肩黑色短发，常穿一件灰色外套，个子不高。", "age_range": "二十岁出头",
                   "hair": "黑色短发", "features": ["左手戴一块旧表"]},
    "personality": {"stated": ["话少"], "inferred": ["慢热"], "cares": ["家里那只猫"], "boundaries": ["不聊前任"],
                    "temper": "不太发火", "tendencies": ["先观察再开口"]},
    "history": {"background": "在海边小城长大，现在在书店打工。", "past": ["高中时搬过一次家"],
                "motivation": "想攒钱开一家自己的小店", "undetermined": ["家里人的情况"]},
    "speaking_style": {"sentence_length": "短句", "tone": "平淡，偶尔吐槽", "punctuation": "很少用感叹号",
                       "catchphrases": ["行吧"], "address": ["叫对方名字"], "forbidden_expressions": ["亲爱的"],
                       "limits": {"stranger": [12, 2], "acquaintance": [30, 3], "close": [45, 4],
                                  "romantic_interest": [45, 5], "confirmed_romance": [45, 4]}, "blacklist_extra": ["宝宝"]},
    "tone": {"band_reminders": {"stranger": "不熟，少说两句。", "acquaintance": "熟了，可以吐槽。", "close": "很亲近，会主动问一句。",
                                "romantic_interest": "动心时会害羞，但愿意接住对方。", "confirmed_romance": "和恋人坦率地表达亲近。"},
             "tone_examples": {"stranger": ["嗯", "你好", "有事吗", "我看看"], "acquaintance": ["刚下班", "行吧", "明天再说", "今天有点忙"],
                               "close": ["你吃了没", "今天书店好冷", "猫又踩我键盘了", "我刚想起一件事"],
                               "romantic_interest": ["你怎么突然说这个", "我才没有等你", "今天风挺大的", "你还没回我"],
                               "confirmed_romance": ["嗯，我也想你", "今天想多陪你一会", "下次一起吃饭", "你在就行"]},
             "tense": {"reminder": "还在别扭，别把人推开。", "limits": [40, 3]},
             "avoid_prefer": [{"avoid": "祝你开心", "prefer": "今天还行吗"}, {"avoid": "多喝热水", "prefer": "要不要早点睡"},
                              {"avoid": "我理解你", "prefer": "嗯，换我也烦"}, {"avoid": "加油哦", "prefer": "慢慢来"},
                              {"avoid": "亲爱的", "prefer": "喂"}]},
    "places": {"places": [{"name": "书店", "kind": "public", "description": "打工的地方", "tags": ["书"], "provenance": "declared"},
                          {"name": "家", "kind": "home", "description": "一个人住的小公寓", "provenance": "inferred"},
                          {"name": "海边", "kind": "nature", "description": "下班会去走走", "tags": ["海"], "provenance": "declared"}],
               "geography": {"description": "书店离海边走路十分钟"},
               "seasons": [{"name": "春", "months": [3, 4, 5], "warmth": 0.5}, {"name": "夏", "months": [6, 7, 8], "warmth": 0.9},
                           {"name": "初秋", "months": [9, 10]}, {"name": "深秋", "months": [11], "note": "海风变冷"},
                           {"name": "冬", "months": [12, 1, 2], "warmth": 0.2}],
               "weather": {"kinds": ["clear", "rain", "wind"],
                           "seasonal_weights": {"春": {"clear": 3, "rain": 2, "wind": 1}, "夏": {"clear": 4, "rain": 2},
                                                "初秋": {"clear": 3, "wind": 2}, "深秋": {"clear": 2, "wind": 3},
                                                "冬": {"clear": 2, "wind": 3, "rain": 1}},
                           "blocks": {"rain": ["sea"], "wind": ["sea"]}},
               "weather_events": [{"name": "台风", "weather": "wind", "season": "初秋", "place": "家",
                                   "material": "台风天书店关门，在家待着", "provenance": "inferred"}],
               "physics": [{"fact": "深秋海边不卖冰棒", "seasons": ["深秋"], "forbid": ["买冰棒"]}],
               "constraints": ["下雨不去海边"]},
    "rhythm": {"day_boundary": "06:00",
               "day_kinds": [{"kind": "weekday", "restricted_slots": ["forenoon", "afternoon"], "restricted_label": "在书店上班"}],
               "holidays": [{"name": "店休日", "month": 3, "day": 18}],
               "activities": [
                   {"material": "在书店整理新到的书", "place": "书店", "slots": ["noon"], "share_value": 0.5, "tier_floor": "acquaintance", "provenance": "declared", "tags": ["work"]},
                   {"material": "没什么事，在家发呆", "place": "家", "slots": ["night"], "share_value": 0.2, "tier_floor": "stranger", "provenance": "inferred", "tags": ["plain"]},
                   {"material": "下班去海边走了走", "place": "海边", "slots": ["evening"], "weather_block": ["rain", "wind"], "tags": ["sea"],
                    "share_value": 0.6, "tier_floor": "acquaintance", "provenance": "declared", "when": {"weekdays": [1, 2, 3, 4, 5]}},
                   {"material": "周末早上去书店帮忙开门", "place": "书店", "slots": ["early"], "share_value": 0.4, "tier_floor": "acquaintance",
                    "provenance": "declared", "when": {"weekdays": [6, 7], "at_minute": 480},
                    "followups": [{"after": "在书店整理新到的书", "add_weight": 1, "within_days": 3}]}]},
    "festivals": {"festivals": [{"name": "书店周年", "calendar": {"type": "fixed_gregorian", "month": 5, "day": 20},
                                 "window": {"pre": 1, "during": 1, "post": 0}, "provenance": "declared",
                                 "inject": [{"material": "书店周年，店里很忙", "place": "书店", "slots": ["noon"], "share_value": 0.7, "tier_floor": "stranger", "provenance": "declared"}]}],
                  "special_periods": [{"name": "盘点周", "calendar": {"start": {"month": 12, "day": 26}, "end": {"month": 12, "day": 28}},
                                       "day_kind": "event_prep",
                                       "activities": [{"material": "在书店盘点库存到很晚", "place": "书店", "slots": ["evening"], "share_value": 0.5, "tier_floor": "acquaintance", "provenance": "declared"}]},
                                      # D12 replay: the second period runs over New Year.
                                      {"name": "寒假", "calendar": {"start": {"month": 12, "day": 20}, "end": {"month": 2, "day": 15}},
                                       "day_kind": "holiday",
                                       "activities": [{"material": "放假在家，把书店的旧书一本本擦干净", "place": "家", "slots": ["afternoon"], "share_value": 0.3, "tier_floor": "acquaintance", "provenance": "declared"}]}]},
    "people": {"people": [{"name": "阿青", "relation": "书店同事", "anchors": ["书店"], "encounterable": True, "traits": ["话多"]}],
               "missing": ["阿青住在哪里"], "questions": []},
}
STEPS = list(CONTENT)
PEOPLE_INPUT = "我有个朋友叫阿青，是书店同事，常在书店。"


def upstream(app, calls, overrides=None, status=200):
    def handler(request):
        body = json.loads(request.content)
        calls.append(body)
        if status != 200:
            return httpx.Response(status, json={"error": {"message": "secret upstream text"}})
        step = re.search(r"【步骤:(\w+)】", body["messages"][0]["content"])[1]
        value = (overrides or {}).get(step, CONTENT[step])
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(value, ensure_ascii=False)}, "finish_reason": "stop"}]})
    app.state.role_ai_transport = httpx.MockTransport(handler)


def op():
    return str(uuid4())


def session(client, role="wizard"):
    response = client.get(f"/api/v1/roles/{role}/generation")
    assert response.status_code == 200, response.text
    return response.json()["data"]


def step_row(view, step):
    return next(row for row in view["steps"] if row["step"] == step)


def start(client, role="wizard", **body):
    payload = {"operation_id": op(), "source_kind": "text", "text": "一个在海边书店打工、话很少的女生"} | body
    payload = {k: v for k, v in payload.items() if v is not None}
    response = client.post(f"/api/v1/roles/{role}/generation", json=payload)
    assert response.status_code == 201, response.text
    return response.json()["data"]


def generate(client, step, role="wizard", **extra):
    row = step_row(session(client, role), step)
    payload = {"operation_id": op(), "depends_on": row["required_depends_on"] or {}} | extra
    return client.post(f"/api/v1/roles/{role}/generation/steps/{step}/generate", json=payload)


def accept(client, step, role="wizard", **body):
    row = step_row(session(client, role), step)
    payload = {"operation_id": op(), "expected_revision": row["revision"]} | body
    return client.post(f"/api/v1/roles/{role}/generation/steps/{step}/accept", json=payload)


def accept_user(client, step, content=None, role="wizard"):
    response = accept(client, step, role, content=deepcopy(content or CONTENT[step]))
    assert response.status_code == 200, response.text
    return response.json()["data"]


def runtime_bytes(runtime, role="wizard"):
    files = RoleRegistryStore(runtime).package_files(role)
    return {k: v for k, v in files.items() if k not in {"generation.json", "generation-image.bin"}}


def test_k65_voice_document_uses_v2_defaults_and_single_appearance_source():
    from app.generation_assembly import voice_document

    voice = voice_document({"appearance": CONTENT["appearance"],
                            "speaking_style": CONTENT["speaking_style"],
                            "tone": CONTENT["tone"]}, [])

    assert voice["voice_schema"] == 2
    assert "appearance" not in voice
    assert set(voice["band_reminders"]) == {"stranger", "acquaintance", "close", "romantic_interest", "confirmed_romance"}
    assert voice["checks"]["intimacy_warmth"]["short_reply_chars"] == 2


def test_k65_tone_generation_uses_4096_tokens_and_retries_truncation_once(env):
    _runtime, app, client = env
    create(client); avatar(client); activate(app)
    start(client)
    for step in ("appearance", "personality", "history", "speaking_style"):
        accept_user(client, step)
    calls = []

    def handler(request):
        body = json.loads(request.content)
        calls.append(body)
        if len(calls) == 1:
            return httpx.Response(200, json={"choices": [{"message": {"content": "{"}, "finish_reason": "length"}]})
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(CONTENT["tone"], ensure_ascii=False)},
                                                         "finish_reason": "stop"}]})

    app.state.role_ai_transport = httpx.MockTransport(handler)
    result = generate(client, "tone")

    assert result.status_code == 200, result.text
    assert len(calls) == 2
    assert all(call["max_tokens"] == 4096 for call in calls)
    assert "上次输出因长度限制被截断" in calls[1]["messages"][-1]["content"]
    system = calls[0]["messages"][0]["content"]
    assert "平句也可以成立" in system and "不播报工具、程序" in system
    assert "romantic_interest" in system and "confirmed_romance" in system


def test_ten_steps_write_loadable_package_and_b4_wiring(env):
    runtime, app, client = env
    create(client); avatar(client); activate(app)
    calls = []
    upstream(app, calls)
    start(client)
    before = runtime_bytes(runtime)
    for step in STEPS:
        extra = {"instruction": PEOPLE_INPUT} if step == "people" else {}
        response = generate(client, step, **extra)
        assert response.status_code == 200, response.text
        candidate = response.json()["data"]
        assert candidate["saved"] is False and candidate["prompt_version"] == "role-generation-v6"
        body = {"candidate_id": candidate["candidate_id"]}
        if step == "personality":
            body["content"] = {**candidate["content"], "temper": "很少发火，被催会烦"}
        accepted = accept(client, step, **body)
        assert accepted.status_code == 200, accepted.text
        assert step_row(accepted.json()["data"], step)["origin"] == ("user_edited" if step == "personality" else "llm")
    # Candidates and adoption never touch runtime files.
    assert runtime_bytes(runtime) == before and len(calls) == 9
    for call in calls:
        system, context = call["messages"][0]["content"], call["messages"][1]["content"]
        assert "这是候选，不是已保存设定" in system and "反例" in system and "stranger/acquaintance/close" in system
        if "【步骤:tone】" in system:
            assert call["max_tokens"] == 4096
        else:
            assert "max_tokens" not in call
        assert not any(fact in system + context for fact in SHIROHA_FACTS)
    preview = client.post("/api/v1/roles/wizard/generation/assemble", json={})
    assert preview.status_code == 200, preview.text
    data = preview.json()["data"]
    assert data["valid"] and {row["kind"] for row in data["smoke"]} == {"weekday", "weekend", "special"}
    assert data["smoke"][2]["day"] == "2028-12-26" and data["smoke"][2]["day_kind"] == "event_prep"
    assert "persona/voice.yaml" in data["files"] and "world/culture_festival.yaml" in data["files"]
    assert runtime_bytes(runtime) == before and not app.state.desktop.pending_restarts()
    payload = {"operation_id": op(), "preview_revision": data["preview_revision"]}
    applied = client.post("/api/v1/roles/wizard/generation/apply", json=payload)
    assert applied.status_code == 200, applied.text
    result = applied.json()["data"]
    assert result["runtime_applied"] is False and result["requires_restart"] is False and not result["unchanged"]
    replay = client.post("/api/v1/roles/wizard/generation/apply", json=payload)
    assert replay.status_code == 200 and replay.json()["data"]["replayed"] and len(calls) == 9

    root = runtime.data_dir / "roles/wizard"
    voice = yaml.safe_load((root / "persona" / "voice.yaml").read_text(encoding="utf-8"))
    assert voice["voice_schema"] == 2 and "appearance" not in voice
    from stella.proactive.world import RoleWorld
    from stella.roles import load_role_package
    package = load_role_package("wizard", override_path=root)
    state = package.voice_module.WeChatVoiceState
    close = package.build_prompt(state=state(relationship_band="confirmed_romance"))
    assert "嗯，我也想你" in close and "和恋人坦率地表达亲近。" in close and "齐肩黑色短发" in close
    assert "不要：多喝热水 → 要：要不要早点睡" in close and "【微信表达通用规则】" in close
    assert "嗯，换我也烦" in close and "你好" not in close.split("【语气范例")[1].split("【")[0]
    assert any("超过 12 字" in p for p in package.validate_reply("这条回复对陌生人来说太长了一些", state=state(relationship_band="stranger")))
    assert any("宝宝" in p for p in package.validate_reply("宝宝", state=state(relationship_band="close")))
    world = RoleWorld.load("wizard", root=root)
    weekday, weekend = world.plan_day("2026-03-04"), world.plan_day("2026-03-07")
    assert weekday.day_kind == "weekday" and all(e.slot not in {"forenoon", "afternoon"} for e in weekday.entries)
    opening = [e for e in weekend.entries if e.material == "周末早上去书店帮忙开门"]
    assert opening and opening[0].at_minute == 480
    assert not any(e.material == "周末早上去书店帮忙开门" for e in weekday.entries)
    assert world.plan_day("2026-03-18").day_kind == "holiday" and world.plan_day("2026-12-27").day_kind == "event_prep"

    view = notebook(client)
    assert view["exists"] and not view["out_of_sync"] and not view["unapplied_changes"]
    managed = {row["id"] for row in view["chapter_definitions"] if row["managed_by"] == "generation"}
    assert managed == {"home_world", "customs_festivals", "daily_life", "relationships"}
    # B4: a managed world chapter cannot be re-converted from its summary.
    chapters = dict(view["chapters"])
    applied_files = runtime_bytes(runtime)
    save_notebook(client, {**chapters, "daily_life": chapters["daily_life"] + "\n周末去爬山"})
    current = notebook(client)
    refused = client.post("/api/v1/roles/wizard/notebook/apply", json={k: current[k] for k in ("notebook_version", "source_revision")} | {"operation_id": op()})
    assert refused.status_code == 422, refused.text
    assert [i["code"] for i in refused.json()["error"]["details"]["issues"]] == ["SOURCE_SECTION_UNMAPPABLE"]
    assert {k: v for k, v in runtime_bytes(runtime).items() if k != "notebook.json"} == {k: v for k, v in applied_files.items() if k != "notebook.json"}
    # B4: a text chapter changes only its prompt section.
    save_notebook(client, {**chapters, "identity": chapters["identity"] + "\n她左撇子。"})
    current = notebook(client)
    edited = client.post("/api/v1/roles/wizard/notebook/apply", json={k: current[k] for k in ("notebook_version", "source_revision")} | {"operation_id": op()})
    assert edited.status_code == 200, edited.text
    assert edited.json()["data"]["changed_files"] == ["persona/prompt.txt"]
    after = runtime_bytes(runtime)
    assert all(after[k] == applied_files[k] for k in applied_files if k not in {"persona/prompt.txt", "notebook.json"})
    assert "她左撇子。" in after["persona/prompt.txt"].decode("utf-8")
    # voice.yaml is exported; the generation draft stays on this machine.
    assert client.post("/api/v1/roles/wizard/finalize").status_code == 200
    exported = client.get("/api/v1/roles/wizard/export")
    with zipfile.ZipFile(io.BytesIO(exported.content)) as archive:
        names = set(archive.namelist())
    assert "persona/voice.yaml" in names and "generation.json" not in names
    assert (root / "generation.json").is_file()

    # 已有内容作参考: a finalized 1.1.0 role is eligible; its valid package,
    # including the B4-edited identity line, goes into every step's context.
    assert client.delete(f"/api/v1/roles/wizard/generation?operation_id={op()}").status_code == 200
    assert start(client)["existing_reference"] == "included"
    assert generate(client, "appearance").status_code == 200
    context = calls[-1]["messages"][1]["content"]
    assert "已有设定（供参考，可沿用或改写）" in context and "她左撇子。" in context and "猫又踩我键盘了" in context
    assert "书店离海边走路十分钟" in context and "已有设定" in calls[-1]["messages"][0]["content"]
    # Active role: whole-package rewrite is announced, then marks a pending restart.
    registry = RoleRegistryStore(runtime)
    with runtime.store.transaction() as tx:
        for role_id, status in (("shiroha", "inactive"), ("wizard", "active")):
            record = registry._read(tx, role_id); record["status"] = status; registry._save(tx, record)
    rewrite = client.post("/api/v1/roles/wizard/generation/assemble", json={}).json()["data"]
    assert "将整体改写现有角色包" in rewrite["warnings"] and rewrite["rewrite"]["reference"] == "included"
    assert {"persona/prompt.txt", "persona/voice.yaml", "world/world.yaml", "world/culture_festival.yaml"} <= set(rewrite["rewrite"]["replaced_files"])
    active = client.post("/api/v1/roles/wizard/generation/apply", json={"operation_id": op(), "preview_revision": rewrite["preview_revision"]})
    assert active.status_code == 200, active.text
    status = registry.require_role("wizard")["status"]
    assert active.json()["data"]["requires_restart"] is (status == "active") is True
    pending = next(item for item in app.state.desktop.pending_restarts() if item["kind"] == "generation" and item["role_id"] == "wizard")
    assert pending["revision"] == active.json()["data"]["pending_revision"]
    assert "world/culture_festival.yaml" not in runtime_bytes(runtime)  # rebuilt as a whole from the new session
    # An invalid package is not used as reference; the session says so, no error.
    assert client.delete(f"/api/v1/roles/wizard/generation?operation_id={op()}").status_code == 200
    (root / "world/world.yaml").write_text("unknown_field: 1\n", encoding="utf-8")
    assert start(client)["existing_reference"] == "unavailable"
    assert generate(client, "appearance").status_code == 200
    assert "已有设定" not in calls[-1]["messages"][1]["content"] + calls[-1]["messages"][0]["content"]


def test_stale_keep_idempotency_and_rejections(env):
    runtime, app, client = env
    create(client); avatar(client)
    start(client, source_kind="keywords", text=None, keywords=["书店", "话少"])
    assert client.post("/api/v1/roles/wizard/generation", json={"operation_id": op(), "source_kind": "text", "text": "x"}).json()["error"]["code"] == "GENERATION_SESSION_EXISTS"
    assert generate(client, "personality").json()["error"]["code"] == "GENERATION_STEP_NOT_READY"
    for step in STEPS[:7]:
        accept_user(client, step)
    # Idempotent replay and conflicting reuse of an operation ID.
    row = step_row(session(client), "festivals")
    body = {"operation_id": op(), "expected_revision": 0, "content": CONTENT["festivals"]}
    first = client.post("/api/v1/roles/wizard/generation/steps/festivals/accept", json=body)
    again = client.post("/api/v1/roles/wizard/generation/steps/festivals/accept", json=body)
    assert first.status_code == again.status_code == 200 and again.json()["data"]["replayed"]
    assert step_row(session(client), "festivals")["revision"] == 1 and row["revision"] == 0
    conflict = client.post("/api/v1/roles/wizard/generation/steps/festivals/accept", json=body | {"expected_revision": 1})
    assert conflict.json()["error"]["code"] == "GENERATION_OPERATION_CONFLICT"
    assert accept(client, "festivals", expected_revision=0, content=CONTENT["festivals"]).json()["error"]["code"] == "GENERATION_REVISION_CONFLICT"
    # Whitelists: unknown keys, scheduling flags, dangling references, text/slot mismatch.
    bad = deepcopy(CONTENT["rhythm"]); bad["activities"][0]["id"] = "chosen_by_model"
    rejected = accept(client, "rhythm", content=bad)
    assert rejected.status_code == 422 and rejected.json()["error"]["code"] == "GENERATION_CANDIDATE_INVALID"
    assert rejected.json()["error"]["details"]["issues"][0] == {"step": "rhythm", "field": "activities[0]", "code": "GENERATION_CANDIDATE_INVALID", "message": "候选内容不符合该步骤的字段要求，请修改或重新生成"}
    for patch, code in (({"pinned": True}, "GENERATION_CANDIDATE_INVALID"), ({"place": "不存在的地方"}, "GENERATION_CANDIDATE_INVALID"),
                        ({"share_value": float("inf")}, "INVALID_INPUT"), ({"material": "在书店待了一整天"}, "ACTIVITY_TEXT_SLOT_MISMATCH"),
                        ({"material": "{{ system }}"}, "GENERATION_CANDIDATE_INVALID")):
        bad = deepcopy(CONTENT["rhythm"]); bad["activities"][0].update(patch)
        try:
            response = accept(client, "rhythm", content=bad)
        except ValueError:  # the test client itself refuses non-finite JSON
            continue
        assert response.json()["error"]["code"] == code, (patch, response.text)
    assert accept(client, "people", content={"people": [{"name": "阿青", "relation": "同事", "encounterable": True, "speech": "你好"}]}).status_code == 422

    # Re-adopting step 2 makes its direct dependents stale; assembly refuses them.
    changed = accept_user(client, "personality", {**CONTENT["personality"], "temper": "急脾气"})
    assert changed["stale_steps"] == ["history", "speaking_style", "tone", "rhythm"]
    stale = client.post("/api/v1/roles/wizard/generation/assemble", json={})
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "GENERATION_STEP_STALE"
    assert {i["step"] for i in stale.json()["error"]["details"]["issues"]} == {"history", "speaking_style", "tone", "rhythm"}
    assert {i["field"] for i in stale.json()["error"]["details"]["issues"]} == {"$"}
    assert generate(client, "festivals").json()["error"]["code"] == "GENERATION_STEP_NOT_READY"
    for step in ("history", "speaking_style", "tone", "rhythm"):
        response = client.post(f"/api/v1/roles/wizard/generation/steps/{step}/keep", json={"operation_id": op(), "expected_revision": 1})
        assert response.status_code == 200, response.text
    assert client.post("/api/v1/roles/wizard/generation/steps/tone/keep", json={"operation_id": op(), "expected_revision": 1}).json()["error"]["code"] == "GENERATION_REVISION_CONFLICT"
    # Activity IDs are unique across rhythm, festival inject and period lists.
    duplicate = deepcopy(CONTENT["festivals"]); duplicate["festivals"][0]["inject"].append(deepcopy(CONTENT["rhythm"]["activities"][0]))
    clash = accept(client, "festivals", content=duplicate)
    assert clash.status_code == 422 and clash.json()["error"]["details"]["issues"][0]["code"] == "GENERATION_ID_CONFLICT"
    assert clash.json()["error"]["details"]["issues"][0]["field"] == "festivals[0].inject[1]"
    # Festival followups resolve to activity IDs; a valid 2月29日 festival assembles.
    leap = {"festivals": [{"name": "闰日", "calendar": {"type": "fixed_gregorian", "month": 2, "day": 29}, "provenance": "declared",
                           "inject": [{"material": "闰日去书店看看", "place": "书店", "slots": ["noon"], "share_value": 0.5, "tier_floor": "stranger", "provenance": "declared"},
                                      {"material": "闰日晚上在家记账", "place": "家", "slots": ["night"], "share_value": 0.3, "tier_floor": "stranger", "provenance": "declared",
                                       "followups": [{"after": "闰日去书店看看", "add_weight": 1, "within_days": 2}]}]}]}
    accept_user(client, "festivals", leap)
    # No avatar → assembly fails atomically: package, draft and pending unchanged.
    create(client, "second"); start(client, "second")
    before, draft, pending = runtime_bytes(runtime, "second"), session(client, "second"), app.state.desktop.pending_restarts()
    missing = client.post("/api/v1/roles/second/generation/assemble", json={})
    assert missing.status_code == 422 and missing.json()["error"]["details"]["issues"][0]["code"] == "AVATAR_REQUIRED"
    failed = client.post("/api/v1/roles/second/generation/apply", json={"operation_id": op(), "preview_revision": "sha256:" + "0" * 64})
    assert failed.status_code == 422 and failed.json()["error"]["code"] == "GENERATION_ASSEMBLY_INVALID"
    assert runtime_bytes(runtime, "second") == before and session(client, "second") == draft
    assert app.state.desktop.pending_restarts() == pending
    preview = client.post("/api/v1/roles/wizard/generation/assemble", json={"scheduling_flags": {"activity_unknown": {"pinned": True}}})
    assert preview.status_code == 422
    preview = client.post("/api/v1/roles/wizard/generation/assemble", json={})
    assert preview.status_code == 200, preview.text
    assert preview.json()["data"]["defaults_used"] == []
    assert preview.json()["data"]["warnings"] == ["没有填写身边的人，角色的世界里不会出现其他人物"]
    assert preview.json()["data"]["rewrite"] is None and preview.json()["data"]["smoke"][2]["day"] == "2028-02-29"
    festivals_yaml = preview.json()["data"]["files"]["world/festivals.yaml"]
    assert "after: activity_" in festivals_yaml and "after: 闰日" not in festivals_yaml
    stale_preview = client.post("/api/v1/roles/wizard/generation/apply", json={"operation_id": op(), "preview_revision": "sha256:" + "1" * 64})
    assert stale_preview.json()["error"]["code"] == "GENERATION_REVISION_CONFLICT"
    # Scheduling fields are only user-ticked in step 10, by server activity ID.
    activity_id = preview.json()["data"]["activity_ids"]["rhythm"][0]
    flagged = client.post("/api/v1/roles/wizard/generation/assemble", json={"scheduling_flags": {activity_id: {"pinned": True}}})
    assert "pinned: true" in flagged.json()["data"]["files"]["world/activities.yaml"]
    for wrong in ({"pinned": "abc"}, {"variant_group": True}):
        mistyped = client.post("/api/v1/roles/wizard/generation/assemble", json={"scheduling_flags": {activity_id: wrong}})
        assert mistyped.status_code == 422 and mistyped.json()["error"]["details"]["issues"][0]["field"] == f"scheduling_flags.{activity_id}.{next(iter(wrong))}"
    # A run interrupted before commit (restart) is terminal for its ID.
    from app import notebook_operations as ops, role_generation
    from app.schemas import GenerationApply
    registry = RoleRegistryStore(runtime)
    payload = GenerationApply(operation_id=op(), preview_revision=flagged.json()["data"]["preview_revision"])
    record = {**role_generation._operation(registry, "wizard", payload.operation_id, "generation.apply", role_generation._hash("generation.apply", payload)), "status": "in_progress"}
    with runtime.store.transaction() as tx:
        ops.put(tx, record)
    ops.receipt(registry, record)
    ops.recover(registry)
    interrupted = client.post("/api/v1/roles/wizard/generation/apply", json=payload.model_dump())
    assert interrupted.status_code == 409 and interrupted.json()["error"]["code"] == "GENERATION_INTERRUPTED"
    assert interrupted.json()["error"]["details"]["replayed"]
    # Discard removes only the draft.
    assert client.delete(f"/api/v1/roles/second/generation?operation_id={op()}").status_code == 200
    assert client.get("/api/v1/roles/second/generation").json()["error"]["code"] == "GENERATION_SESSION_NOT_FOUND"
    assert runtime_bytes(runtime, "second") == before


def test_candidates_expire_restart_people_image_busy_and_eligibility(env):
    runtime, app, client = env
    create(client); avatar(client); activate(app)
    calls = []
    upstream(app, calls, overrides={"people": {"people": [{"name": "阿青", "relation": "同事", "encounterable": False}, {"name": "小林", "relation": "邻居", "encounterable": False}]}})
    assert client.post("/api/v1/roles/shiroha/generation", json={"operation_id": op(), "source_kind": "text", "text": "x"}).json()["error"]["code"] == "GENERATION_ROLE_NOT_ELIGIBLE"
    start(client)
    for step in ("appearance", "personality", "history", "places"):
        accept_user(client, step)
    # The model may only organize people the user wrote down.
    before = runtime_bytes(runtime), session(client)["revision"]
    invented = generate(client, "people", instruction=PEOPLE_INPUT)
    assert invented.status_code == 422 and invented.json()["error"]["code"] == "GENERATION_PERSON_INVENTED"
    assert (runtime_bytes(runtime), session(client)["revision"]) == before
    replayed = client.post("/api/v1/roles/wizard/generation/steps/people/generate", json={"operation_id": op(), "depends_on": {"places": 99}, "instruction": PEOPLE_INPUT})
    assert replayed.json()["error"]["code"] == "GENERATION_INPUT_CONFLICT"
    # Busy role and same-ID replay never call the model again.
    app.state.generation_busy["generate"].add("wizard")
    assert generate(client, "speaking_style").json()["error"]["code"] == "GENERATION_BUSY"
    app.state.generation_busy["generate"].discard("wizard")
    count = len(calls)
    payload = {"operation_id": op(), "depends_on": step_row(session(client), "speaking_style")["required_depends_on"]}
    first = client.post("/api/v1/roles/wizard/generation/steps/speaking_style/generate", json=payload)
    second = client.post("/api/v1/roles/wizard/generation/steps/speaking_style/generate", json=payload)
    assert first.status_code == second.status_code == 200 and second.json()["data"]["replayed"] and len(calls) == count + 1
    candidate = first.json()["data"]
    assert step_row(session(client), "speaking_style")["candidate"]["candidate_id"] == candidate["candidate_id"]
    # Cross-step and expired candidates are refused.
    assert accept(client, "tone", candidate_id=candidate["candidate_id"]).status_code in {409, 410}
    app.state.generation_candidates[candidate["candidate_id"]]["expires"] = 0
    assert accept(client, "speaking_style", candidate_id=candidate["candidate_id"]).json()["error"]["code"] == "GENERATION_CANDIDATE_EXPIRED"
    fresh = generate(client, "speaking_style").json()["data"]
    # Client disconnect during the model call: 409, terminal for the ID, busy cleared.
    import asyncio
    from starlette.requests import Request
    from test_role_ai_stream import AsyncChunks
    from app.role_generation import generate as run_generate
    from app.schemas import GenerationGenerate
    stream = AsyncChunks([], hang=True)
    app.state.role_ai_transport = httpx.MockTransport(lambda _: httpx.Response(200, stream=stream))
    cancelled = GenerationGenerate(operation_id=op(), depends_on=step_row(session(client), "speaking_style")["required_depends_on"])

    async def scenario():
        async def receive():
            while not stream.started:
                await asyncio.sleep(0.001)
            return {"type": "http.disconnect"}
        request = Request({"type": "http", "app": app, "method": "POST", "path": "/", "headers": []}, receive)
        with pytest.raises(Exception) as exc:
            await run_generate(request, "wizard", "speaking_style", cancelled)
        assert exc.value.status_code == 409
    asyncio.run(scenario())
    assert stream.closed and "wizard" not in app.state.generation_busy["generate"]
    replay = client.post("/api/v1/roles/wizard/generation/steps/speaking_style/generate", json=cancelled.model_dump(exclude_none=True))
    assert replay.status_code == 409 and replay.json()["error"]["code"] == "GENERATION_INTERRUPTED"
    # Restart: adopted steps survive, pending candidates do not.
    restarted = create_app(stella_service=SimpleNamespace(runtime=runtime), api_key=API_KEY, desktop_encryption_key=base64.urlsafe_b64encode(b"R" * 32))
    with Client(restarted, base_url="http://127.0.0.1", headers={"X-API-Key": API_KEY}) as other:
        view = session(other)
        assert step_row(view, "places")["status"] == "accepted" and step_row(view, "speaking_style")["candidate"] is None
        expired = accept(other, "speaking_style", candidate_id=fresh["candidate_id"])
        assert expired.status_code == 410 and expired.json()["error"]["code"] == "GENERATION_CANDIDATE_EXPIRED"
    # Image input goes out as an image block; a provider 4xx becomes a clear 422.
    create(client, "picture"); avatar(client, "picture")
    image = io.BytesIO()
    from PIL import Image
    # Incompressible ~2 MB PNG: above the 1 MiB text bound, inside the 8 MB image bound.
    import os
    Image.frombytes("RGB", (1000, 700), os.urandom(2_100_000)).save(image, format="PNG")
    assert 2_000_000 < len(image.getvalue()) < 5 * 1024 * 1024
    encoded = base64.b64encode(image.getvalue()).decode()
    start(client, "picture", source_kind="mixed", image={"media_type": "image/png", "data": encoded})
    upstream(app, calls, status=400)
    refused = generate(client, "appearance", "picture")
    assert refused.status_code == 422 and refused.json()["error"]["code"] == "GENERATION_IMAGE_UNSUPPORTED"
    assert calls[-1]["messages"][1]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")
    assert len(calls[-1]["messages"][1]["content"][1]["image_url"]["url"]) > 2_000_000  # reached upstream, not 413
    assert "secret upstream text" not in refused.text
    # Eligibility: a 1.0.0 data package is refused (a finalized 1.1.0 role is covered in the ten-step test).
    from test_role_registry_api import archive
    assert client.post("/api/v1/roles/import", content=archive("legacy-data"), headers={"Content-Type": "application/zip"}).status_code == 201
    legacy = client.post("/api/v1/roles/legacy-data/generation", json={"operation_id": op(), "source_kind": "text", "text": "x"})
    assert legacy.json()["error"]["code"] == "GENERATION_ROLE_NOT_ELIGIBLE"
    create(client, "large")
    oversized = client.post("/api/v1/roles/large/generation", json={"operation_id": op(), "source_kind": "text", "text": "长" * 5001})
    assert oversized.status_code == 413
    mismatch = client.post("/api/v1/roles/large/generation", json={"operation_id": op(), "source_kind": "image", "image": {"media_type": "image/jpeg", "data": encoded}})
    assert mismatch.status_code == 415


def test_regenerate_keeps_newest_three_candidates_and_adopted_does_not_count(env):
    """B5 third draft D5: 再抽一次 keeps the newest three pending candidates per step."""
    _runtime, app, client = env
    create(client); avatar(client); activate(app)
    upstream(app, [])
    start(client)
    accept_user(client, "appearance")

    def draw():
        response = generate(client, "personality")
        assert response.status_code == 200, response.text
        return response.json()["data"]["candidate_id"]

    def pending():
        row = step_row(session(client), "personality")
        ids = [item["candidate_id"] for item in row["candidates"]]
        assert (row["candidate"] or {}).get("candidate_id") == (ids[0] if ids else None)
        return ids

    c1, c2, c3, c4 = draw(), draw(), draw(), draw()
    assert pending() == [c4, c3, c2]  # newest first; the oldest one is dropped
    assert accept(client, "personality", candidate_id=c1).json()["error"]["code"] == "GENERATION_CANDIDATE_EXPIRED"
    # Adopting an older candidate keeps the others and leaves the adopted one out of the history.
    adopted = accept(client, "personality", candidate_id=c3)
    assert adopted.status_code == 200, adopted.text
    row = step_row(adopted.json()["data"], "personality")
    assert row["status"] == "accepted" and row["origin"] == "llm" and row["revision"] == 1
    assert [item["candidate_id"] for item in row["candidates"]] == [c4, c2] == pending()
    c5 = draw()
    assert pending() == [c5, c4, c2]
    c6 = draw()
    assert pending() == [c6, c5, c4]
    assert accept(client, "personality", candidate_id=c2).json()["error"]["code"] == "GENERATION_CANDIDATE_EXPIRED"
    # Switching to another kept candidate is a normal adoption.
    switched = accept(client, "personality", candidate_id=c5)
    assert switched.status_code == 200 and step_row(switched.json()["data"], "personality")["revision"] == 2
    assert pending() == [c6, c4]
    # Candidates drawn from an older upstream revision cannot be adopted after it changes.
    accept_user(client, "appearance", {**CONTENT["appearance"], "hair": "黑色长发"})
    assert accept(client, "personality", candidate_id=c6).json()["error"]["code"] == "GENERATION_INPUT_CONFLICT"


def test_k7_prompts_end_with_json_only_rule_and_chain_every_step():
    """K7: every step ends with the fixed JSON-only line, names the accepted steps it
    builds on, and carries a parseable field example; schedule prompt is n9-schedule-v2."""
    from app import generation_prompts as prompts, generation_schema as schema, schedule_prompts
    for index, step in enumerate(schema.STEPS, 1):
        system = prompts.messages(step, index, record={"name": "x"}, source={}, accepted={},
                                  instruction="")[0]["content"]
        assert system.endswith("只返回 JSON 对象，不要代码块，不要说明。")
        assert json.loads(prompts.EXAMPLES[step])
        for dependency in schema.DEPENDS[step]:
            assert f"accepted.{dependency}" in prompts.CONTINUITY[step]
    schedule = schedule_prompts.messages({})[0]["content"]
    assert schedule.startswith("n9-schedule-v2") and schedule.endswith("只返回 JSON 对象，不要代码块，不要说明。")
    assert "「东西」" in schedule and "不写台词" in schedule and schedule.count("」→「") == 3


def test_k9_appearance_generate_accepts_a_one_off_image(env):
    """D7: generate may attach an image for the appearance step only; it is sent as an
    image block for this one call, never changes the session source, and the accepted
    step records source_image."""
    from PIL import Image
    _runtime, app, client = env
    create(client); avatar(client); activate(app)
    calls = []
    upstream(app, calls)
    start(client)  # text-only session: no source image
    picture = io.BytesIO()
    Image.new("RGB", (8, 8), (200, 80, 80)).save(picture, format="PNG")
    encoded = base64.b64encode(picture.getvalue()).decode()
    attached = generate(client, "appearance", image={"media_type": "image/png", "data": encoded})
    assert attached.status_code == 200, attached.text
    candidate = attached.json()["data"]
    assert candidate["source_image"].startswith("sha256:")
    blocks = calls[-1]["messages"][1]["content"]
    assert blocks[1]["image_url"]["url"] == "data:image/png;base64," + encoded
    assert "发色、眼睛、服饰、体态、显著特征" in calls[-1]["messages"][0]["content"]
    view = session(client)
    assert view["source"]["image"] is None and view["source"]["kind"] == "text"
    accepted = accept(client, "appearance", candidate_id=candidate["candidate_id"])
    assert accepted.status_code == 200, accepted.text
    assert step_row(session(client), "appearance")["source_image"] == candidate["source_image"]
    # Without an image the next generation is text only again.
    plain = generate(client, "personality")
    assert plain.status_code == 200 and isinstance(calls[-1]["messages"][1]["content"], str)
    assert "source_image" not in plain.json()["data"]
    # Other steps refuse an image; invalid or mislabeled images are rejected before any call.
    count = len(calls)
    wrong_step = generate(client, "history", image={"media_type": "image/png", "data": encoded})
    assert (wrong_step.status_code, wrong_step.json()["error"]["code"]) == (422, "INVALID_INPUT")
    mislabeled = generate(client, "appearance", image={"media_type": "image/jpeg", "data": encoded})
    assert mislabeled.status_code == 415
    assert len(calls) == count
    # A provider that cannot read images: GENERATION_IMAGE_UNSUPPORTED.
    upstream(app, calls, status=400)
    refused = generate(client, "appearance", image={"media_type": "image/png", "data": encoded})
    assert (refused.status_code, refused.json()["error"]["code"]) == (422, "GENERATION_IMAGE_UNSUPPORTED")


def test_k12_every_step_sees_all_accepted_earlier_steps_and_the_draft(env):
    """D11: later steps see every accepted earlier step (direct deps must be continued,
    the rest kept consistent); an unaccepted draft is sent for this generation only."""
    _runtime, app, client = env
    create(client); avatar(client); activate(app)
    calls = []
    upstream(app, calls)
    start(client)
    for step in ("appearance", "personality", "history", "places"):
        accept_user(client, step)
    assert generate(client, "people", instruction=PEOPLE_INPUT).status_code == 200
    system, user = calls[-1]["messages"][0]["content"], json.loads(calls[-1]["messages"][1]["content"])
    assert set(user["accepted"]) == {"places"}  # the direct dependency: must be continued
    assert set(user["earlier"]) == {"appearance", "personality", "history"}  # kept consistent
    assert user["earlier"]["appearance"]["summary"] == CONTENT["appearance"]["summary"]
    assert system.startswith("role-generation-v6") and "必须承接" in system and "不得矛盾" in system
    assert "用户正在写的草稿" not in user and "草稿优先" not in system
    # A draft goes out with this request only, and names typed in it are the user's own.
    draft = {"people": [{"name": "小林", "relation": "邻居"}]}
    reply = {"people": [{"name": "小林", "relation": "邻居", "encounterable": False}], "missing": [], "questions": []}
    upstream(app, calls, overrides={"people": reply})
    drafted = generate(client, "people", draft=draft)
    assert drafted.status_code == 200, drafted.text
    user = json.loads(calls[-1]["messages"][1]["content"])
    assert user["用户正在写的草稿"] == draft
    assert "保留用户已经写下的设定" in calls[-1]["messages"][0]["content"]
    assert "draft" not in json.dumps(session(client), ensure_ascii=False)  # never stored
    # Lenient check: missing fields are fine; over-long text or unknown fields are 422.
    count = len(calls)
    assert generate(client, "appearance", draft={"hair": "黑色短发"}).status_code == 200
    too_long = generate(client, "appearance", draft={"summary": "长" * 1001})
    assert (too_long.status_code, too_long.json()["error"]["code"]) == (422, "GENERATION_CANDIDATE_INVALID")
    assert too_long.json()["error"]["details"]["issues"][0]["field"] == "draft.summary"
    unknown = generate(client, "appearance", draft={"weapon": "剑"})
    assert unknown.status_code == 422
    assert len(calls) == count + 1


def test_k16_people_polish_needs_user_input_and_never_adds_relations_or_traits(env):
    """D14: 「AI 润色」 tidies only what the user wrote for step 9."""
    _runtime, app, client = env
    create(client); avatar(client); activate(app)
    calls = []
    upstream(app, calls)
    start(client)
    for step in ("appearance", "personality", "history", "places"):
        accept_user(client, step)
    count = len(calls)
    for extra in ({}, {"instruction": "   "}, {"draft": {}}, {"draft": {"people": []}}):
        refused = generate(client, "people", **extra)
        assert (refused.status_code, refused.json()["error"]["code"]) == (422, "GENERATION_PEOPLE_INPUT_REQUIRED"), extra
    assert len(calls) == count  # the original one-line source alone is not step-9 input
    written = "阿姨，做饭很咸。阿青是书店同事，话多。"

    def polish(person):
        upstream(app, calls, overrides={"people": {"people": [person], "missing": [], "questions": []}})
        return generate(client, "people", instruction=written)

    base = {"encounterable": False}
    reworded = polish({**base, "name": "阿姨", "relation": "未说明", "traits": ["做菜偏咸"]})
    assert reworded.status_code == 200, reworded.text
    assert polish({**base, "name": "阿青", "relation": "书店的同事", "traits": ["话很多"]}).status_code == 200
    for person, field in [
        ({**base, "name": "王阿姨", "relation": "未说明"}, "people[0].name"),
        ({**base, "name": "阿姨", "relation": "邻居，退休教师"}, "people[0].relation"),
        ({**base, "name": "阿姨", "relation": "未说明", "traits": ["做饭很咸", "热心肠"]}, "people[0].traits[1]"),
    ]:
        rejected = polish(person)
        assert (rejected.status_code, rejected.json()["error"]["code"]) == (422, "GENERATION_PERSON_INVENTED"), person
        assert rejected.json()["error"]["details"]["issues"][0]["field"] == field


def test_k16b_people_polish_asks_nothing_by_default(env):
    """K16b (role-generation-v6): step 9 no longer turns every empty field into a question.
    The prompt and both examples keep missing/questions empty, the five editable fields are the
    only things it may ask about, and a stray question about places does not block adoption."""
    from app import generation_prompts as prompts
    system = prompts.messages("people", 9, record={"name": "x"}, source={}, accepted={},
                              instruction=PEOPLE_INPUT)[0]["content"]
    assert system.startswith("role-generation-v6")
    assert "其余没写的放进 missing 或 questions" not in system
    assert "missing 和 questions 默认是 []" in system
    assert "名字、关系、特点、不要提的事、能否遇到" in system
    assert "不得追问 anchors、residence、school、地点分区" in system
    assert "提问反例" in system and "常驻在哪个分区" in system
    schema = json.loads(re.sub(r'"[^"]*id 或 null"', "null", prompts.SCHEMAS["people"][0]))
    example = json.loads(prompts.EXAMPLES["people"])
    for shape in (schema, example):
        assert (shape["missing"], shape["questions"]) == ([], []), shape
    # A model that still asks about places is tolerated: the candidate is shown and adoptable.
    _runtime, app, client = env
    create(client); avatar(client); activate(app)
    calls = []
    reply = {"people": [{"name": "阿青", "relation": "书店同事", "traits": [], "encounterable": False}],
             "missing": ["阿青的住所"], "questions": ["阿青平时常驻在哪个分区？"]}
    upstream(app, calls, overrides={"people": reply})
    start(client)
    for step in ("appearance", "personality", "history", "places"):
        accept_user(client, step)
    generated = generate(client, "people", instruction=PEOPLE_INPUT)
    assert generated.status_code == 200, generated.text
    candidate = generated.json()["data"]
    assert candidate["content"]["questions"] == reply["questions"]  # shown as-is, never blocks
    assert candidate["prompt_version"] == "role-generation-v6"
    adopted = accept(client, "people", candidate_id=candidate["candidate_id"])
    assert adopted.status_code == 200, adopted.text


def test_g40_a_v6_tone_draft_may_carry_the_tense_row():
    # D29 §5: the v6 tone step has a tense row; the lenient D11 draft check must not reject it.
    from app import generation_schema as schema
    draft = {"band_reminders": {"stranger": "不熟"}, "tense": {"reminder": "还在别扭", "limits": [40, 3]}}
    assert schema.check_draft("tone", draft) == draft
