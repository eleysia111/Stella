"""Step 10 (B5 §7, §8): adopted content becomes package files directly.

No model call and no B4 evidence conversion: the user's adoption is the fact
source. Every file is still checked structurally, cross-referenced, written to
a temporary directory, loaded by the real Core readers and smoke-tested.
"""
from __future__ import annotations

import json
import tempfile
from copy import deepcopy
from datetime import date, datetime, timedelta
from pathlib import Path

import yaml
from fastapi import HTTPException

from app import generation_schema as schema
from app.notebook_conversion import EMPTY_HISTORY, NEUTRAL_RULES, TEMPLATE, neutral_world, yaml_bytes
from app.role_notebook import digest, encode, source_revision
from app.role_registry import SHANGHAI, role_error
from stella.roles.notebook import CHAPTERS

MANAGED_CHAPTERS = ["home_world", "customs_festivals", "daily_life", "relationships"]
RUNTIME_FILES = ("manifest.json", "persona/prompt.txt", "persona/rules.yaml", "persona/voice.yaml",
                 "world/world.yaml", "world/activities.yaml", "world/festivals.yaml", "world/mates.yaml",
                 "world/culture_festival.yaml", "world/schedule.yaml", "world/places.yaml", "notebook.json")
DEFAULT_REMINDERS = {"stranger": "不熟。轻轻的，短，别交底。", "acquaintance": "熟人。能接话，别一下子太近。",
                     "close": "很亲近。可以多问一句，别冷淡。"}
FILE_STEPS = {"persona/prompt.txt": "personality", "persona/rules.yaml": "speaking_style", "persona/voice.yaml": "tone",
              "world/world.yaml": "places", "world/activities.yaml": "rhythm", "world/festivals.yaml": "festivals",
              "world/culture_festival.yaml": "festivals", "world/mates.yaml": "people"}


def failure(issues):
    return role_error(422, "GENERATION_ASSEMBLY_INVALID", issues=issues)


def normalized_steps(session):
    """Re-validate every accepted step against its accepted dependencies."""
    result = {}
    for step in schema.STEPS:
        row = session["steps"].get(step)
        if not row or row["status"] == "empty":
            continue
        deps = {d: result[d] for d in schema.DEPENDS[step] if d in result}
        result[step] = schema.validate(step, row["content"], deps)
    return result


def _lines(label, values):
    values = [v for v in values if v]
    return f"{label}：" + "；".join(values) if values else ""


def persona_texts(record, session, steps, defaults):
    appearance = steps.get("appearance")
    source = session["source"]
    given = [source.get("text") or "", "、".join(source.get("keywords") or [])]
    identity = [f"她叫{record['name']}。"]
    if appearance:
        identity.append(appearance["summary"])
    else:
        defaults.append("appearance")
    user = "；".join(x for x in given if x)
    if user:
        identity.append("用户最初给出的设定：" + user)
    parts = []
    p, h = steps.get("personality"), steps.get("history")
    if p:
        parts += [_lines("性格（用户明确）", p["stated"]), _lines("性格（推测）", p["inferred"]), _lines("在意的事", p["cares"]),
                  _lines("边界", p["boundaries"]), _lines("脾气", [p["temper"]]), _lines("行为倾向", p["tendencies"])]
    if h:
        parts += [_lines("背景", [h["background"]]), _lines("过去", h["past"]), _lines("动机", [h["motivation"]]),
                  _lines("尚未确定（不要替她编造）", h["undetermined"])]
    history = "\n".join(x for x in parts if x)
    if not history:
        history = EMPTY_HISTORY
        defaults.append("personality")
    return "\n".join(identity), history


def rules_text(style, defaults):
    if not style:
        defaults.append("speaking_style")
        return NEUTRAL_RULES
    lines = [_lines("句长", [style["sentence_length"]]), _lines("语气", [style["tone"]]), _lines("标点", [style["punctuation"]]),
             _lines("口癖", style["catchphrases"]), _lines("称呼", style["address"]), _lines("不说", style["forbidden_expressions"])]
    return "\n".join(x for x in lines if x)


def voice_document(steps, defaults, *, voice_schema=1):
    style, tone = steps.get("speaking_style"), steps.get("tone")
    if not tone:
        defaults.append("tone")
    voice_v2 = voice_schema == 2 or bool(tone and set(tone["band_reminders"]) == set(schema.VOICE_BANDS_V2))
    if voice_v2:
        reminders = tone["band_reminders"] if tone else {
            "stranger": "客气自然，先听对方说什么。",
            "acquaintance": "像平常熟人一样轻松接话。",
            "close": "亲近随意，想到什么就自然说。",
            "romantic_interest": "动心时会慌，但愿意接住对方。",
            "confirmed_romance": "和恋人坦率自然地表达亲近。",
        }
        examples = tone["tone_examples"] if tone else {
            band: ["嗯，听到了", "今天还挺平常", "你刚才说到哪了", "我想想再告诉你"]
            for band in schema.VOICE_BANDS_V2
        }
        return {"voice_schema": 2,
                "band_reminders": reminders,
                "limits": style["limits"] if style else {b: [15, 2] for b in schema.VOICE_BANDS_V2},
                "tense": tone["tense"] if tone else {"reminder": "还在别扭时坦率一些，不要把人推开。", "limits": [40, 3]},
                "tone_examples": examples,
                "avoid_prefer": tone["avoid_prefer"] if tone else [],
                "blacklist_extra": style["blacklist_extra"] if style else [],
                "common_rules": "wechat-common-v2",
                "checks": {
                    "punctuation": {"enabled": True, "minimum_parts": 5, "maximum_mark_ratio": 0.8},
                    "ellipsis": {"enabled": True, "minimum_parts": 5, "maximum_leading_ratio": 0.8, "maximum_per_part": 2},
                    "intimacy_warmth": {"enabled": True, "minimum_band": "close", "short_reply_chars": 2},
                }}
    return {"voice_schema": 1, "appearance": steps["appearance"]["summary"] if steps.get("appearance") else "",
            "band_reminders": tone["band_reminders"] if tone else dict(DEFAULT_REMINDERS),
            "limits": style["limits"] if style else deepcopy(schema.DEFAULT_LIMITS),
            "tone_examples": tone["tone_examples"] if tone else {b: [] for b in schema.BANDS},
            "avoid_prefer": tone["avoid_prefer"] if tone else [],
            "blacklist_extra": style["blacklist_extra"] if style else [],
            "common_rules": "wechat-common-v1"}


def _activity_row(row):
    result = deepcopy(row)
    if not result.get("followups"):
        result.pop("followups", None)
    return result


def world_documents(record, steps, defaults, flags):
    role_id = record["role_id"]
    world = neutral_world(role_id)
    places, rhythm, fest, people = (steps.get(k) for k in ("places", "rhythm", "festivals", "people"))
    if places:
        world["places"] = []
        for row in places["places"]:
            place = {"id": row["id"], "name": row["name"], "provenance": row["provenance"], "tags": row["tags"]}
            if row["description"]:
                place["note"] = row["description"]
            if row["kind"] in {"nature", "public"}:
                place["weather_exposed"] = True
            elif row["kind"] == "home":
                place["weather_exposed"] = False
            world["places"].append(place)
        world["geography"] = places["geography"] if places["geography"]["description"] else {}
        if not world["geography"]:
            world.pop("geography")
        world["seasons"] = {"list": deepcopy(places["seasons"])}
        world["weather"] = deepcopy(places["weather"])
        if places["weather_events"]:
            world["weather_events"] = [{k: v for k, v in row.items()} for row in places["weather_events"]]
        if places["physics"]:
            world["physics"] = {"rules": [{k: v for k, v in row.items() if v or k == "fact"} for row in places["physics"]]}
        world["constraints"] = list(places["constraints"])
    else:
        defaults.append("places")
    activities, used_flags = [], set()
    if rhythm:
        world["day_boundary_minute"] = rhythm["day_boundary_minute"]
        world["slot_definition"] = deepcopy(rhythm["slots"])
        if rhythm["holidays"]:
            world["school"] = {"calendar": [{k: v for k, v in row.items()} for row in rhythm["holidays"]]}
        activities = [_activity_row(row) for row in rhythm["activities"]]
        schema.apply_flags(activities, flags, used_flags)
    elif places:
        defaults.append("rhythm")
    festivals, culture = [], None
    if fest:
        for row in fest["festivals"]:
            festival = deepcopy(row)
            festival["inject"] = [_activity_row(a) for a in festival["inject"]]
            schema.apply_flags(festival["inject"], flags, used_flags)
            festivals.append(festival)
        if fest["special_periods"]:
            periods, rows = [], []
            for period in fest["special_periods"]:
                item = {k: deepcopy(v) for k, v in period.items() if k != "activities"}
                periods.append(item)
                for act in period["activities"]:
                    rows.append({**_activity_row(act), "period": period["id"]})
            schema.apply_flags(rows, flags, used_flags)
            first = next((p["calendar"]["start"] for p in periods if "calendar" in p), None)
            culture = {"anchor": deepcopy(fest.get("anchor") or first), "periods": periods, "activities": rows}
            world["special_periods"] = [{"id": p["id"], "name": p["name"], "file": "culture_festival.yaml"} for p in periods]
    if set(flags) - used_flags:
        raise failure([schema.issue("assembly", "scheduling_flags", "GENERATION_REFERENCE_UNKNOWN")])
    referenced = set()
    for row in [*(rhythm["day_kinds"] if rhythm else [])]:
        referenced.add(row["id"])
    kinds = list(rhythm["day_kinds"]) if rhythm else []
    used = {p["day_kind"] for p in (fest["special_periods"] if fest else [])}
    for row in activities + [a for f in festivals for a in f["inject"]] + (culture["activities"] if culture else []):
        used.update(row.get("when", {}).get("day_kinds", []))
        used.update(row.get("when", {}).get("exclude_day_kinds", []))
    # Core validates `when` against declared day kinds; declare referenced
    # vocabulary kinds with neutral modifiers so they are never dangling.
    for kind in sorted(used - referenced - {"weekday", "weekend", "holiday", "exam"}):
        kinds.append({"id": kind, "restricted_slots": [], "weight_multiplier": 1, "mood_bonus": 0})
    if kinds:
        world["weekly_rhythm"] = {"enabled": True, "anchor": "calendar", "day_kind": kinds}
    mates = []
    for row in (people["people"] if people else []):
        mate = {"id": row["id"], "name": row["name"], "relation": row["relation"], "anchors": row["anchors"],
                "encounterable": row["encounterable"], "traits": row["traits"], "do_not_say": row["do_not_say"],
                "provenance": "declared", "reviewed": True}
        if "residence" in row:
            mate["residence"] = row["residence"]
        if "school" in row:
            mate["school"] = row["school"]
        mates.append(mate)
    return world, activities, festivals, culture, mates


def _summary_places(places):
    if not places:
        return ""
    lines = ["地点：" + "；".join(f"{p['name']}（{p['description'] or p['kind']}{'，推测' if p['provenance'] == 'inferred' else ''}）" for p in places["places"])]
    if places["geography"]["description"]:
        lines.append("地理：" + places["geography"]["description"])
    lines.append("季节：" + "；".join(f"{s['name']}（{'、'.join(map(str, s['months']))}月）" for s in places["seasons"]))
    lines.append("天气：" + "、".join(places["weather"]["kinds"]))
    if places["physics"]:
        lines.append("约束：" + "；".join(r["fact"] for r in places["physics"]))
    if places["constraints"]:
        lines.append("其他限制：" + "；".join(places["constraints"]))
    return "\n".join(lines)


def _summary_rhythm(rhythm, places):
    if not rhythm:
        return ""
    names = {p["id"]: p["name"] for p in places["places"]} if places else {}
    slots = {s["id"]: s.get("name", s["id"]) for s in rhythm["slots"]}
    lines = [f"一天从 {rhythm['day_boundary_minute'] // 60:02d}:{rhythm['day_boundary_minute'] % 60:02d} 开始。",
             "时段：" + "；".join(f"{s.get('name', s['id'])} {s['start']}–{s['end']}" for s in rhythm["slots"])]
    if rhythm["holidays"]:
        lines.append("假期：" + "、".join(h["name"] for h in rhythm["holidays"]))
    lines += [f"- {a['material']}（{names.get(a['place'], a['place'])}，{'、'.join(slots.get(s, s) for s in a['slots'])}）" for a in rhythm["activities"]]
    return "\n".join(lines)


def _summary_festivals(fest):
    if not fest:
        return ""
    lines = [f"- {f['name']}：" + "；".join(a["material"] for a in f["inject"]) for f in fest["festivals"]]
    lines += [f"- 特殊时期 {p['name']}：" + "；".join(a["material"] for a in p["activities"]) for p in fest["special_periods"]]
    return "\n".join(lines)


def _summary_people(people):
    if not people:
        return ""
    return "\n".join(f"- {p['name']}：{p['relation']}" + (f"（{'、'.join(p['traits'])}）" if p["traits"] else "") for p in people["people"])


def build(record, current_files, session, flags=None):
    """Return (files, defaults, steps). Pure function of its inputs."""
    if any(row["status"] == "stale" for row in session["steps"].values()):
        stale = [s for s in schema.STEPS if session["steps"].get(s, {}).get("status") == "stale"]
        raise role_error(409, "GENERATION_STEP_STALE", issues=[schema.issue(s, "$", "GENERATION_STEP_STALE") for s in stale])
    people_row = session["steps"].get("people")
    if people_row and people_row["status"] == "accepted" and people_row["origin"] == "llm":
        field = schema.invented_people(people_row["content"], people_row.get("input_text", ""))
        if field:
            raise role_error(422, "GENERATION_PERSON_INVENTED", issues=[schema.issue("people", field, "GENERATION_PERSON_INVENTED")])
    steps = normalized_steps(session)
    defaults = []
    identity, history = persona_texts(record, session, steps, defaults)
    rules = rules_text(steps.get("speaking_style"), defaults)
    voice = voice_document(steps, defaults, voice_schema=2 if session.get("prompt_version") == "role-generation-v6" else 1)
    world, activities, festivals, culture, mates = world_documents(record, steps, defaults, flags or {})
    manifest = json.loads(current_files["manifest.json"]) if "manifest.json" in current_files else {}
    manifest = {"stella_spec_version": "1.1.0", "minimum_reader_version": "1.1.0", "world_validation_profile": "generic-v1",
                "role_id": record["role_id"], "name": record["name"], "version": record["version"],
                "author": record.get("author", "") or "", "description": record.get("description", "") or "",
                "created_at": manifest.get("created_at") or record.get("created_at") or "2026-01-01T00:00:00+08:00"}
    files = {k: v for k, v in current_files.items() if k not in RUNTIME_FILES}
    files.update({
        "manifest.json": encode(manifest),
        "persona/prompt.txt": TEMPLATE.format(name=record["name"], identity=identity, history=history).encode("utf-8"),
        "persona/rules.yaml": yaml_bytes({"rules": rules}),
        "persona/voice.yaml": yaml_bytes(voice),
        "world/world.yaml": yaml_bytes(world),
        "world/activities.yaml": yaml_bytes({"activities": activities}),
        "world/festivals.yaml": yaml_bytes({"festivals": festivals}),
        "world/mates.yaml": yaml_bytes({"mates": mates}),
        "world/schedule.yaml": yaml_bytes({k: world[k] for k in ("timezone_name", "day_boundary_minute", "slot_definition", "school", "seasons", "weather") if k in world}),
        "world/places.yaml": yaml_bytes({"places": world["places"]}),
    })
    if culture:
        files["world/culture_festival.yaml"] = yaml_bytes(culture)
    chapters = {"identity": identity, "personality_history": history, "speaking_style": rules,
                "home_world": _summary_places(steps.get("places")),
                "customs_festivals": _summary_festivals(steps.get("festivals")),
                "daily_life": _summary_rhythm(steps.get("rhythm"), steps.get("places")),
                "relationships": _summary_people(steps.get("people"))}
    if any(len(t) > 20000 for t in chapters.values()):
        raise failure([schema.issue("assembly", "notebook", "GENERATION_ASSEMBLY_INVALID", "notebook.json")])
    notebook = {"schema_version": 1, "role_id": record["role_id"], "chapters": chapters, "origin": "manual",
                "base_source_revision": source_revision(files, record),
                "base_chapter_revisions": {c: digest(chapters[c]) for c in CHAPTERS},
                "last_application": None, "generation_managed": list(MANAGED_CHAPTERS)}
    files["notebook.json"] = encode(notebook)
    return files, defaults, steps


# Festival/period days are taken in a leap year so a valid 2月29日 resolves.
SPECIAL_YEAR = 2028


def existing_reference(record, files):
    """Current package as a creative reference, or None when it is not valid.

    Validation mirrors a write: N4 documents plus the real Core loaders in a
    temporary directory. The persona and rules text already contain chapters
    the user changed and applied in the B4 notebook; unapplied notebook text
    is included separately.
    """
    from app.api.v1.routes.roles import STELLA_OPTIONAL_FILES, STELLA_REQUIRED_FILES
    from app.role_studio import _validate_document
    from stella.proactive.world import RoleWorld
    from stella.roles import load_role_package
    try:
        persona = files["persona/prompt.txt"].decode("utf-8")
        rules_raw = files["persona/rules.yaml"].decode("utf-8")
        if not _validate_document("persona", persona)["valid"] or not _validate_document("speaking-style", rules_raw)["valid"]:
            return None
        with tempfile.TemporaryDirectory(prefix="stella-generation-ref-") as temporary:
            root = Path(temporary) / record["role_id"]
            for name, content in files.items():
                if name in STELLA_REQUIRED_FILES | STELLA_OPTIONAL_FILES and not name.startswith("assets/"):
                    target = root / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(content)
            load_role_package(record["role_id"], override_path=root)
            RoleWorld.load(record["role_id"], root=root, allow_proposed=False)
        voice = yaml.safe_load(files["persona/voice.yaml"].decode("utf-8")) if "persona/voice.yaml" in files else None
        chapters = json.loads(files["notebook.json"])["chapters"] if "notebook.json" in files else {}
        return {"persona": persona, "speaking_style": yaml.safe_load(rules_raw)["rules"], "voice": voice,
                "world": {c: chapters.get(c, "") for c in MANAGED_CHAPTERS},
                "notebook_text": {c: chapters.get(c, "") for c in ("identity", "personality_history", "speaking_style")}}
    except (ValueError, LookupError, ArithmeticError, TypeError, OSError, RecursionError, AttributeError,
            UnicodeError, yaml.YAMLError, HTTPException):
        return None


def representative_days(steps):
    """A weekday, a weekend day and a festival or special-period day."""
    days = [("weekday", "2026-03-04"), ("weekend", "2026-03-07")]
    fest = steps.get("festivals")
    year = SPECIAL_YEAR
    special = None
    if fest:
        if fest["special_periods"]:
            period = fest["special_periods"][0]
            if "calendar" in period:
                special = date(year, **period["calendar"]["start"])
            else:
                special = date(year, **fest["anchor"]) + timedelta(days=period["offset"][0])
        elif fest["festivals"]:
            calendar = fest["festivals"][0]["calendar"]
            if calendar["type"] == "fixed_gregorian":
                special = date(year, calendar["month"], calendar["day"])
            elif calendar["type"] == "explicit_dates":
                special = date.fromisoformat(calendar["dates"][0])
            elif calendar["type"] == "date_range":
                special = date(year, calendar["month"], calendar["day_from"])
            else:
                special = date(year, calendar["month"], 1)
                weekday = list(schema.WEEKDAY_NAMES.values()).index(calendar["weekday"])
                special += timedelta(days=(weekday - special.weekday()) % 7 + 7 * (calendar["nth"] - 1))
                if special.month != calendar["month"]:
                    special -= timedelta(days=7)  # a 5th weekday that does not exist this month
    if special is None and steps.get("rhythm") and steps["rhythm"]["holidays"]:
        row = steps["rhythm"]["holidays"][0]
        special = date(year, row["month"], row["day"]) if "day" in row else date(year, row["months"][0], 1)
    days.append(("special", (special or date(2026, 7, 15)).isoformat()))
    return days


def verify(registry, record, files, steps):
    """Temporary-directory load with the real Core readers; never writes the package."""
    from app.api.v1.routes.roles import (STELLA_OPTIONAL_FILES, STELLA_REQUIRED_FILES, _archive_bytes, _asset_png,
                                         _read_stella_archive, _strict_world_directory)
    from app.role_studio import _validate_document
    from stella.proactive.world import RoleWorld
    from stella.roles import load_role_package
    avatar = _asset_png(registry.runtime, record["role_id"], "avatar")
    if avatar is None:
        raise failure([schema.issue("assembly", "avatar", "AVATAR_REQUIRED", "assets/avatar.png")])
    issues = []
    for kind, path in (("persona", "persona/prompt.txt"), ("speaking-style", "persona/rules.yaml")):
        if not _validate_document(kind, files[path].decode("utf-8"))["valid"]:
            issues.append(schema.issue(FILE_STEPS[path], "$", "GENERATION_ASSEMBLY_INVALID", path))
    if issues:
        raise failure(issues)
    checked = {k: v for k, v in files.items() if k in STELLA_REQUIRED_FILES | STELLA_OPTIONAL_FILES}
    checked["assets/avatar.png"] = avatar
    smoke = []
    try:
        _read_stella_archive(_archive_bytes(checked))
        with tempfile.TemporaryDirectory(prefix="stella-generation-") as temporary:
            root = Path(temporary) / record["role_id"]
            for name, content in checked.items():
                target = root / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
            strict = _strict_world_directory(root / "world")
            if not strict.get("valid"):
                raise ValueError("world_strict_invalid")
            package = load_role_package(record["role_id"], override_path=root)
            module = package.voice_module
            for band in ("stranger", "acquaintance", "close"):
                package.build_prompt(state=module.WeChatVoiceState(relationship_band=band))
            world = RoleWorld.load(record["role_id"], root=root, allow_proposed=False)
            for label, day in representative_days(steps):
                plan = world.plan_day(day, persist=False)
                # A moment safely inside the logical day, whatever its boundary.
                local = datetime.fromisoformat(day).replace(tzinfo=SHANGHAI) + timedelta(minutes=world.day_boundary_minute, hours=5)
                state = world.state_at(local, plan=plan)
                smoke.append({"kind": label, "day": day, "day_kind": plan.day_kind, "season": plan.season,
                              "weather": plan.weather, "entries": len(plan.entries),
                              "current": state.current_entry.material if state.current_entry else None})
    except HTTPException as exc:
        if exc.status_code == 503:
            raise
        raise failure([schema.issue("assembly", "$", "GENERATION_ASSEMBLY_INVALID")]) from None
    except (ValueError, LookupError, ArithmeticError, TypeError, OSError, RecursionError, AttributeError, yaml.YAMLError):
        raise failure([schema.issue("assembly", "$", "GENERATION_ASSEMBLY_INVALID")]) from None
    return smoke


def preview_revision(files, flags):
    return digest({"files": {k: digest(v.hex()) for k, v in sorted(files.items()) if k in RUNTIME_FILES}, "flags": flags or {}})


def preview(registry, record, current_files, session, flags=None):
    files, defaults, steps = build(record, current_files, session, flags)
    smoke = verify(registry, record, files, steps)
    pending = []
    if steps.get("people"):
        pending += [f"身边的人：{q}" for q in steps["people"]["questions"]]
        pending += [f"身边的人缺：{m}" for m in steps["people"]["missing"]]
    if steps.get("history"):
        pending += [f"来历未定：{u}" for u in steps["history"]["undetermined"]]
    warnings = []
    rewrite = None
    if session.get("existing_package"):
        # B5 补充裁决: choosing the chain means a whole-package AI rewrite.
        rewrite = {"replaced_files": sorted(k for k in current_files if k in RUNTIME_FILES),
                   "reference": "included" if isinstance(session.get("existing_reference"), dict) else "unavailable"}
        warnings.append("将整体改写现有角色包")
    if not steps.get("people"):
        warnings.append("没有填写身边的人，角色的世界里不会出现其他人物")
    return {"preview_revision": preview_revision(files, flags), "valid": True,
            "files": {k: files[k].decode("utf-8") for k in RUNTIME_FILES if k in files},
            "defaults_used": defaults, "warnings": warnings, "pending_confirmations": pending,
            "smoke": smoke, "issues": [], "scheduling_flags": flags or {}, "rewrite": rewrite,
            "activity_ids": {"rhythm": [a["id"] for a in steps.get("rhythm", {}).get("activities", [])]}}, files
