"""小世界模板的守卫检查（拟并入 CI）。

模拟大肥龙将来需要实现的校验器，同时用于本次内容自检。

用法：python tools/check_role_world.py [world_dir]
"""

from __future__ import annotations

import contextlib
import io
import re
import sys
from pathlib import Path

import yaml
from .yaml_support import safe_load


# =============================================================================
# 台词的判据
# =============================================================================
#
# 世界模板**可以**记录「有人说话」这个事实，但**不许**写出台词内容。
# 这两件事必须分开——混在一起会把正常的事实陈述也拦下来。
#
# 拦：剧本格式 / 引号台词 / 带内容的转述
# ❌ 苍：「来了啊。」
# ❌ 苍说「你也来钓鱼啊」
# ❌ 苍说她也想去              ← 转述带内容 = 给剪影赋予意图
#
# 放：只记动作与在场
# ✅ 苍打了个招呼就走了
# ✅ 苍说了句什么
# ✅ 苍在路上喊了她一声        ← 喊是动作，不是说话
# ✅ 苍她们班的摊位在招呼一群小孩
_DIALOGUE_VERBS = "说道问答讲"
# 内容留白标记：动词后面接这些，说明没说具体内容，不算台词
_CONTENTLESS = ("什么", "点什么", "句", "声", "了又", "过又")
_OPEN_QUOTES = "「『“"


def scripted_dialogue(name: str | None, text: str) -> str | None:
    """返回违规片段；None 表示通过。

    ``name`` 为 None 时只检查引号台词（用于 cast 这类整体语句）。
    """
    if name is not None and name not in text:
        return None
    if any(quote in text for quote in _OPEN_QUOTES):
        return "引号台词"
    if name is None:
        return None
    for match in re.finditer(re.escape(name), text):
        tail = text[match.end(): match.end() + 5].lstrip()
        if tail[:1] in ("：", ":"):
            return f"{name}：…"
        if tail[:1] and tail[0] in _DIALOGUE_VERBS:
            remainder = tail[1:]
            if not any(marker in remainder for marker in _CONTENTLESS):
                return f"{name}{tail[0]}…"
    return None

TIERS = {"stranger", "acquaintance", "close"}
PROVENANCE = {"declared", "confirmed", "inferred", "proposed"}
CONTENT_KEYS = {
    "material", "name", "tags", "unfinished_hint", "note", "reason", "item", "place", "act",
}

# 只有这些字段会真正进入模型上下文；守卫只扫这些。
# note / reason / decisions 是写给人看的评审注释，不喂给模型，
# 因此允许出现「父母」「原著剧情」这类讨论用词。
MODEL_FACING_KEYS = {"material", "name", "tags"}


def collect_strings(node, *, skip_lexicon: bool = False, keys: set[str] | None = None,
                    _parent_key: str | None = None):
    """递归取出所有字符串；给 keys 时只取**直接挂在**这些键下的值。

    ``_parent_key`` 用来区分「键下的字符串」和「列表里的裸字符串」——
    后者没有自己的键，会继承外层键，因此 ``needs_confirm: [「…」]``
    这类评审注释不会被当成模型文本抓出来。
    """
    if isinstance(node, str):
        if keys is None or _parent_key in keys:
            yield node
    elif isinstance(node, list):
        for item in node:
            yield from collect_strings(item, skip_lexicon=skip_lexicon, keys=keys,
                                       _parent_key=_parent_key)
    elif isinstance(node, dict):
        for key, value in node.items():
            if skip_lexicon and key == "lexicon":
                continue
            yield from collect_strings(value, skip_lexicon=skip_lexicon, keys=keys,
                                       _parent_key=key)


def validate_when(value, *, day_kinds=None):
    """Reject unsupported, ambiguous or out-of-range schedule predicates."""
    from datetime import date
    if not isinstance(value, dict) or set(value) - {"weekdays", "day_kinds", "exclude_day_kinds", "month_day", "date", "at_minute"}:
        raise ValueError("world_when_invalid")
    for key in ("weekdays", "day_kinds", "exclude_day_kinds"):
        if key in value:
            rows = value[key]
            if not isinstance(rows, list) or not rows or any(type(x) is not (int if key == "weekdays" else str) for x in rows) or len(set(rows)) != len(rows):
                raise ValueError("world_when_invalid")
            allowed = set(range(1, 8)) if key == "weekdays" else set(day_kinds or ())
            if not set(rows) <= allowed:
                raise ValueError("world_when_invalid")
    if "date" in value and "month_day" in value:
        raise ValueError("world_when_invalid")
    if "date" in value and (not isinstance(value["date"], str) or date.fromisoformat(value["date"]).isoformat() != value["date"]):
        raise ValueError("world_when_invalid")
    if "month_day" in value:
        md = value["month_day"]
        if not isinstance(md, dict) or set(md) != {"month", "day"} or any(type(x) is not int for x in md.values()):
            raise ValueError("world_when_invalid")
        date(2000, md["month"], md["day"])
    if "at_minute" in value and (type(value["at_minute"]) is not int or not 0 <= value["at_minute"] < 1440):
        raise ValueError("world_when_invalid")


def validate_common_world(base: Path, *, profile="generic-v1", documents=None, require_slot_coverage=True):
    """Shared structural/range safety, independent of any character's canon."""
    import math
    from datetime import date
    def read(name, optional=False):
        if documents is not None:
            data = documents.get(name, {})
        else:
            path = base / name
            if optional and not path.exists():
                return {}
            data = safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("world_mapping_required")
        seen=set();pending=[(data,0)]
        while pending:
            node,depth=pending.pop()
            if depth>100: raise ValueError('world_nesting_invalid')
            if isinstance(node,(dict,list)):
                if id(node) in seen: raise ValueError('world_yaml_alias_unsupported')
                seen.add(id(node))
                pending.extend((v,depth+1) for v in (node.values() if isinstance(node,dict) else node))
        return data
    world = read("world.yaml")
    activities = read("activities.yaml")
    festivals = read("festivals.yaml")
    mates = read("mates.yaml", True)
    culture = read("culture_festival.yaml", True)
    allowed_world = {"world_schema","world_id","role_id","role_version","world_version","timezone_name","day_boundary_minute","allow_proposed","decisions","school","lexicon","slot_definition","places","entities","seasons","season_weight_modifier","weather","weather_events","physics","weekly_rhythm","special_periods","priority","continuity","geography","constraints"}
    def fields(value, allowed):
        if not isinstance(value, dict) or set(value)-allowed:
            raise ValueError("world_field_unknown")
    fields(world, allowed_world)
    fields(activities, {"activity_schema","activities"})
    fields(festivals, {"festival_schema","policy","festivals"})
    fields(mates, {"mates_schema","version","world_line","speaking_rules","do_not_say_categories","mention_budget","mates"})
    fields(culture, {"event_schema","event_id","name","provenance","source","recurrence","anchor","periods","activities","anchor_override","cast","positioning"})
    fields(world.get('school',{}),{'enabled','grade','source','facts','needs_confirm','note','calendar'})
    fields(world.get('seasons',{}),{'use_real_calendar','list'})
    fields(world.get('weather',{}),{'kinds','seasonal_weights','blocks'})
    fields(world.get('weekly_rhythm',{}),{'enabled','anchor','day_kind'})
    fields(world.get('lexicon',{}),{'declared','confirmed','inferred','forbidden'})
    fields(world.get('geography',{}),{'description'})
    for row in world.get('slot_definition',[]): fields(row,{'id','start','end','name','note'})
    for row in world.get('seasons',{}).get('list',[]): fields(row,{'id','months','warmth','note','name'})
    for row in world.get('school',{}).get('calendar',[]): fields(row,{'id','name','month','months','day','year','day_kind','note'})
    for row in world.get('weekly_rhythm',{}).get('day_kind',[]): fields(row,{'id','weight_multiplier','mood_bonus','restricted_slots','restricted_label','note'})
    activity_fields={"duration_slots","exclusive_group","followups","id","material","material_by_season","mood_delta","note","place","provenance","seasons","share_value","slots","tags","tier_floor","unfinished","weather_block","weight","when","period","pinned","pinned_once","once_per_event","once_per_year","variant_group","unfinished_hint"}
    for document,key,allowed in (
        (world,"places",{"id","name","note","provenance","tags","weather_exposed"}),
        (world,"entities",{"full_name","id","kind","name","note","provenance","speech"}),
        (activities,"activities",activity_fields), (culture,"activities",activity_fields),
        (festivals,"festivals",{"calendar","id","inject","name","note","optional","provenance","span_across_year","tier_floor_min","weight_boost","window"}),
        (mates,"mates",{"age","anchors","birthday","cut","do_not_say","encounterable","full_name","grade","id","lifecycle","name","note","provenance","relation","residence","reviewed","school","traits"}),
        (culture,"periods",{"day_kind","id","name","note","offset","calendar"})):
        rows=document.get(key,[])
        if not isinstance(rows,list): raise ValueError("world_list_required")
        ids=[]
        for row in rows:
            fields(row,allowed)
            if not isinstance(row.get("id"),str) or not row["id"].strip(): raise ValueError("world_id_invalid")
            ids.append(row["id"])
        if len(ids)!=len(set(ids)): raise ValueError("world_duplicate_id")
    for festival in festivals.get("festivals",[]):
        fields(festival.get('calendar',{}),{'type','dates','month','day','day_from','day_to','weekday','nth'})
        fields(festival.get('window',{}),{'pre','during','post'})
        for row in festival.get("inject",[]): fields(row,activity_fields)
    all_activities=list(activities.get("activities",[]))+list(culture.get("activities",[]))+[a for f in festivals.get("festivals",[]) for a in f.get("inject",[])]
    for row in all_activities:
        for field,low,high in (("share_value",0,1),("mood_delta",-1,1),("weight",0,None)):
            value=row.get(field,0)
            if type(value) not in {int,float} or not math.isfinite(value) or value<low or (high is not None and value>high): raise ValueError("world_number_invalid")
    for row in world.get("school",{}).get("calendar",[]):
        if not isinstance(row,dict): raise ValueError("world_calendar_invalid")
        if "day" in row:
            if type(row.get("month")) is not int or type(row["day"]) is not int or type(row.get("year",2000)) is not int: raise ValueError("world_calendar_invalid")
            date(row.get("year",2000),row["month"],row["day"])
    if world.get("timezone_name", "Asia/Shanghai") != "Asia/Shanghai" or type(world.get("day_boundary_minute")) is not int or not 0 <= world["day_boundary_minute"] < 1440:
        raise ValueError("world_timezone_invalid")
    slots = world.get("slot_definition")
    covered = [0] * 1440
    ids = set()
    for row in slots or ():
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"] or row["id"] in ids:
            raise ValueError("world_slot_invalid")
        ids.add(row["id"])
        minutes = []
        for key in ("start", "end"):
            if not isinstance(row.get(key), str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", row[key]):
                raise ValueError("world_slot_invalid")
            h, m = map(int, row[key].split(":")); minutes.append(h * 60 + m)
        start, end = minutes
        for minute in range(1440):
            if (start <= minute < end) if start < end else (minute >= start or minute < end):
                covered[minute] += 1
    if (require_slot_coverage and set(covered) != {1}) or max(covered) > 1:
        raise ValueError("world_slot_coverage_invalid")
    months = []
    season_ids = set()
    for row in world.get("seasons", {}).get("list", ()):
        if row["id"] in season_ids:
            raise ValueError("world_season_invalid")
        season_ids.add(row["id"])
        months.extend(row["months"])
        seasonal = world.get("weather", {}).get("seasonal_weights", {})
        if not isinstance(seasonal, dict):
            raise ValueError("world_weather_invalid")
        weights = seasonal.get(row["id"], {})
        if not isinstance(weights, dict) or not weights or any(type(v) not in {int, float} or not math.isfinite(v) or v < 0 for v in weights.values()) or sum(weights.values()) <= 0:
            raise ValueError("world_weather_invalid")
    if any(type(m) is not int for m in months) or sorted(months) != list(range(1, 13)):
        raise ValueError("world_season_invalid")
    kinds = {r["id"] for r in world.get("weekly_rhythm", {}).get("day_kind", ())} | {"weekday", "weekend", "holiday", "exam"}
    seen_nodes=set()
    def walk(node):
        if isinstance(node,(dict,list)):
            if id(node) in seen_nodes: raise ValueError("world_yaml_alias_unsupported")
            seen_nodes.add(id(node))
        if isinstance(node, dict):
            if "when" in node:
                validate_when(node["when"], day_kinds=kinds)
                minute = node["when"].get("at_minute")
                if minute is not None and "slots" in node:
                    slot = next((r["id"] for r in slots if _minute_in_slot(minute, r)), None)
                    if node["slots"] != [slot]:
                        raise ValueError("world_when_slot_mismatch")
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)
    for data in (world, activities, festivals, mates, culture):
        walk(data)
    if culture:
        anchor = culture.get("anchor", {})
        date(2000, anchor["month"], anchor["day"])
        periods = culture.get("periods", [])
        period_ids = []
        for row in periods:
            period_ids.append(row["id"])
            if "calendar" in row:
                calendar = row["calendar"]
                fields(calendar, {"start", "end"})
                if set(calendar) != {"start", "end"}: raise ValueError("world_period_invalid")
                endpoints = []
                for key in ("start", "end"):
                    value = calendar[key]
                    if not isinstance(value, dict) or set(value) != {"month", "day"} or any(type(n) is not int for n in value.values()):
                        raise ValueError("world_period_invalid")
                    endpoints.append(date(2000, value["month"], value["day"]))
                # D12: start after end is a period over New Year (寒假 12/20–2/15), not an error.
                if "offset" in row: raise ValueError("world_period_invalid")
                continue
            offset = row.get("offset")
            if not isinstance(offset, list) or len(offset) != 2 or any(type(x) is not int for x in offset) or offset[0] > offset[1]:
                raise ValueError("world_period_invalid")
        if len(period_ids) != len(set(period_ids)):
            raise ValueError("world_period_invalid")
    for row in festivals.get("festivals", []):
        cal = row.get("calendar", {})
        if cal.get("type") == "fixed_gregorian":
            date(2000, cal["month"], cal["day"])
        elif cal.get("type") == "explicit_dates":
            if not cal.get("dates") and profile == "generic-v1":
                raise ValueError("world_calendar_invalid")
            for d in cal["dates"]:
                date.fromisoformat(d)


def _minute_in_slot(minute, row):
    start, end = (int(row[k][:2]) * 60 + int(row[k][3:]) for k in ("start", "end"))
    return (start <= minute < end) if start < end else (minute >= start or minute < end)


def validate_schedule_world(schedule, places, data):
    """Validate the alternate data-only layout before a 1.1 reader uses it."""
    allowed = {"timezone_name", "day_boundary_minute", "slot_definition",
               "school", "seasons", "weather", "schedule"}
    if (not isinstance(schedule, dict) or set(schedule) - allowed
            or not isinstance(places, dict) or set(places) != {"places"}):
        raise ValueError("world_field_unknown")
    # Historical data-only packages used schedule: [] or partial slot coverage.
    # Saving a notebook promotes only the manifest; those bytes keep their
    # existing empty-plan semantics. A nonempty ignored schedule is not valid.
    if "schedule" in schedule and schedule["schedule"] != []:
        raise ValueError("world_schedule_invalid")
    validate_common_world(Path(), documents={
        "world.yaml": data, "activities.yaml": {"activities": []},
        "festivals.yaml": {"festivals": []},
    }, require_slot_coverage=False)


def main(argv: list[str], *, profile: str = "shiroha-v1", documents=None) -> int:
    if profile not in {"generic-v1", "shiroha-v1"}:
        raise ValueError("world_profile_unsupported")
    # 位置参数与开关分开解析：--strict 不是路径。
    positional = [arg for arg in argv[1:] if not arg.startswith("--")]
    base = Path(positional[0] if positional else "stella/roles/shiroha/world")
    strict = "--strict" in argv
    def read(path):
        return documents[path.name] if documents is not None else safe_load(path.read_text(encoding="utf-8"))
    world = read(base / "world.yaml")
    activities = read(base / "activities.yaml")
    festivals = read(base / "festivals.yaml")
    mates_path = base / "mates.yaml"
    mates = read(mates_path) if mates_path.is_file() else {}

    places = {p["id"] for p in world["places"]}
    seasons = {s["id"] for s in world["seasons"]["list"]}
    slots = {s["id"] for s in world["slot_definition"]}
    entity_ids = {e["id"] for e in world["entities"]}
    errors: list[str] = []
    pending: list[str] = []

    def check(cond: bool, message: str) -> None:
        if not cond:
            errors.append(message)

    # ---- world ----
    for place in world["places"]:
        check(place["provenance"] in PROVENANCE, f"place {place['id']}: bad provenance")
    for entity in world["entities"]:
        check(entity["provenance"] in PROVENANCE, f"entity {entity['id']}: bad provenance")
        check(entity.get("speech") == "restricted", f"entity {entity['id']}: world must not script speech")
    for season in world["seasons"]["list"]:
        check(bool(season.get("months")), f"season {season['id']}: months required")
    check(0 <= world["day_boundary_minute"] < 1440, "day_boundary_minute out of range")

    # ---- activities ----
    activity_ids = [a["id"] for a in activities["activities"]]
    check(len(activity_ids) == len(set(activity_ids)), "duplicate activity id")
    for activity in activities["activities"]:
        tag = activity["id"]
        check(activity["place"] in places, f"{tag}: unknown place {activity['place']}")
        check(all(s in slots for s in activity["slots"]), f"{tag}: unknown slot in {activity['slots']}")
        check(all(s in seasons for s in activity["seasons"]), f"{tag}: unknown season in {activity['seasons']}")
        check(activity["provenance"] in PROVENANCE, f"{tag}: bad provenance")
        check(0.0 <= float(activity["share_value"]) <= 1.0, f"{tag}: share_value out of range")
        check(activity["tier_floor"] in TIERS, f"{tag}: bad tier_floor")
        check(int(activity.get("duration_slots", 1)) >= 1, f"{tag}: duration_slots must be >= 1")
        check(-1.0 <= float(activity.get("mood_delta", 0.0)) <= 1.0, f"{tag}: mood_delta out of range")
        for followup in activity.get("followups", []) or []:
            check(followup["after"] in activity_ids, f"{tag}: followup target {followup['after']} missing")
        for slot in activity["slots"]:
            check(slot != "late" or activity.get("provenance") != "proposed", f"{tag}: late slot needs declared canon")

    # ---- festivals ----
    festival_ids = [f["id"] for f in festivals["festivals"]]
    check(len(festival_ids) == len(set(festival_ids)), "duplicate festival id")
    for festival in festivals["festivals"]:
        tag = festival["id"]
        check(festival["provenance"] in PROVENANCE, f"{tag}: bad provenance")
        window = festival.get("window", {})
        check(set(window) <= {"pre", "during", "post"}, f"{tag}: bad window keys")
        for injected in festival.get("inject", []):
            name = f"{tag}/{injected['id']}"
            check(injected["place"] in places, f"{name}: unknown place {injected['place']}")
            check(all(s in slots for s in injected["slots"]), f"{name}: unknown slot")
            check(injected.get("tier_floor", "acquaintance") in TIERS, f"{name}: bad tier_floor")
            check(0.0 <= float(injected.get("share_value", 0.0)) <= 1.0, f"{name}: share_value out of range")

    # ---- lexicon closure ----
    lexicon = world["lexicon"]
    forbidden = list(lexicon["forbidden"])
    declared = {w for group in lexicon["declared"].values() for w in group}
    confirmed = {w for group in lexicon.get("confirmed", {}).values() for w in group}
    corpus_files = [base / "world.yaml", base / "activities.yaml", base / "festivals.yaml"]
    # 特殊时期的活动文本同样会进入模型上下文，必须一并扫描。
    for extra in ("culture_festival.yaml",):
        candidate = base / extra
        if candidate.is_file():
            corpus_files.append(candidate)
    for path in corpus_files:
        payload = read(path)
        text = "\n".join(collect_strings(payload, skip_lexicon=True, keys=MODEL_FACING_KEYS))
        for word in forbidden:
            if word in text:
                errors.append(f"lexicon violation: forbidden word {word!r} in {path.name}")

    # ---- 岛上的人（剪影卡） ----
    mate_ids: list[str] = []
    if mates:
        for mate in mates.get("mates", []):
            tag = f"mate:{mate['id']}"
            mate_ids.append(mate["id"])
            check(mate["provenance"] in PROVENANCE, f"{tag}: bad provenance")
            check(bool(str(mate.get("name", "")).strip()), f"{tag}: name required")
            check("speech" not in mate, f"{tag}: world must not script speech")
            if not mate.get("reviewed"):
                pending.append(f"{tag}: do_not_say 未审（reviewed: false）")
            if mate.get("provenance") == "proposed":
                pending.append(f"{tag}: proposed，allow_proposed=false 时不会被启用")
            school = mate.get("school") or {}
            check(
                profile != "shiroha-v1" or school.get("same_class") is False or school.get("same_class") == "",
                f"{tag}: 同校不同班是已确认事实，same_class 不得为 true",
            )
            # 锚点地点必须存在；whole_island 是「全岛游荡」的哨兵值
            for anchor in mate.get("anchors", []) or []:
                check(
                    anchor == "whole_island" or anchor in places,
                    f"{tag}: unknown anchor {anchor}",
                )
            # 未入学的角色不得有年级
            if school.get("enrolled") is False:
                check(
                    not str(school.get("grade", "")).strip(),
                    f"{tag}: enrolled=false 时 grade 必须为空",
                )
            # 居住地点（可选）
            residence = mate.get("residence")
            check(
                residence in (None, "") or residence in places,
                f"{tag}: unknown residence {residence}",
            )
            # 只做背景的角色不得有任何锚点，否则会被邂逅表匹配到
            if mate.get("encounterable") is False:
                check(
                    not (mate.get("anchors") or []),
                    f"{tag}: encounterable=false 的角色 anchors 必须为空",
                )
            check(
                isinstance(mate.get("encounterable"), bool),
                f"{tag}: encounterable 必须显式声明 true/false",
            )
        check(len(mate_ids) == len(set(mate_ids)), "duplicate mate id")

        # 剪影不得被写成台词。
        #
        # 判据只看「有内容的台词」，不看「提到她」——
        # 「小鸠留了饭」是合法的世界事实，「苍说『你也来啊』」才是越界。
        names = [m["name"] for m in mates.get("mates", [])]
        speech_paths = [
            base / "world.yaml",
            base / "activities.yaml",
            base / "festivals.yaml",
            base / "culture_festival.yaml",
        ]
        for path in speech_paths:
            if not path.is_file():
                continue
            payload = read(path)
            for chunk in collect_strings(payload, skip_lexicon=True, keys=MODEL_FACING_KEYS):
                for name in names:
                    violated = scripted_dialogue(name, chunk)
                    if violated:
                        errors.append(
                            f"{path.name}: {name} 被写成了台词（{violated}）：{chunk[:40]}"
                        )


    # ---- 称谓守卫：她对祖父只叫「爷爷」 ----
    #
    # 世界模板用什么词，模型就会跟着用什么词。这里出现「小鸠」，
    # 她就会叫名字，而这是产品明确排除的。
    for path in (base / "world.yaml", base / "activities.yaml",
                 base / "festivals.yaml", base / "culture_festival.yaml"):
        if not path.is_file():
            continue
        payload = read(path)
        for chunk in collect_strings(payload, skip_lexicon=True, keys={"material", "tags"}):
            if profile == "shiroha-v1" and "小鸠" in chunk:
                errors.append(f"{path.name}: 世界文本里出现「小鸠」：{chunk[:40]}（应写作「爷爷」）")

    # ---- 特殊时期：文化祭 ----
    event_path = base / "culture_festival.yaml"
    if event_path.is_file():
        event = read(event_path)
        anchor = event.get("anchor", {})
        check(profile != "shiroha-v1" or (int(anchor.get("month", 0)) == 10 and int(anchor.get("day", 0)) == 15), "culture_festival: anchor must be October 15")
        mate_ids_now = {m["id"] for m in mates.get("mates", [])} if mates else set()
        period_ids = {p["id"] for p in event.get("periods", [])}
        seen_ids: list[str] = []
        for activity in event.get("activities", []):
            tag = f"event:{activity['id']}"
            seen_ids.append(activity["id"])
            check(activity["period"] in period_ids, f"{tag}: unknown period {activity['period']}")
            check(activity["place"] in places, f"{tag}: unknown place {activity['place']}")
            check(all(s in slots for s in activity["slots"]), f"{tag}: unknown slot")
            check(0.0 <= float(activity.get("share_value", 0.0)) <= 1.0, f"{tag}: share_value range")
            check(activity.get("tier_floor", "acquaintance") in TIERS, f"{tag}: bad tier_floor")
        check(len(seen_ids) == len(set(seen_ids)), "duplicate event activity id")
        # 每个时期至少要有一条活动，否则那一整天会空掉
        covered = {a["period"] for a in event.get("activities", [])}
        for pid in period_ids:
            check(pid in covered, f"period {pid} 没有任何活动")
        # cast 只能引用已知人物，且只记事实、不写台词。
        # 判据同世界模板：引号台词与剧本格式才算越界，
        # 「在招呼一群小孩」「跟人说话」这类事实陈述合法。
        for mate_id, line in (event.get("cast") or {}).items():
            check(mate_id in mate_ids_now, f"cast: unknown mate {mate_id}")
            if isinstance(line, str):
                violated = scripted_dialogue("\u0000", line)
                check(violated is None, f"cast[{mate_id}]: 写成台词了（{violated}）")
        # 锚点改写目标必须是合法地点
        override = event.get("anchor_override") or {}
        target = override.get("same_school_mates_anchor")
        check((not override and profile == "generic-v1") or target in places, f"anchor_override: unknown place {target}")

    print(
        f"activities={len(activity_ids)} festivals={len(festival_ids)} "
        f"places={len(places)} entities={len(entity_ids)} seasons={len(seasons)} slots={len(slots)} "
        f"mates={len(mate_ids)}"
    )
    print(f"lexicon declared={len(declared)} forbidden={len(forbidden)}")
    if pending:
        print(f"PENDING ({len(pending)}):" + ("" if strict else "  [不阻塞]"))
        for item in pending:
            print("  ·", item)
    if errors:
        print("FAIL")
        for problem in errors:
            print("  -", problem)
        return 1
    if strict and pending:
        print("FAIL (--strict)")
        return 1
    print("OK")
    return 0


def validate_world_directory(base: str | Path, *, strict: bool = False, profile: str = "shiroha-v1") -> dict[str, object]:
    """Return structured results while keeping main() as the rule authority."""
    output = io.StringIO()
    try:
        base = Path(base)
        documents = {}
        for name in ("world.yaml", "activities.yaml", "festivals.yaml", "mates.yaml", "culture_festival.yaml"):
            path = base / name
            if name in {"world.yaml", "activities.yaml", "festivals.yaml"} or path.is_file():
                documents[name] = safe_load(path.read_text(encoding="utf-8"))
        with contextlib.redirect_stdout(output):
            validate_common_world(base, profile=profile, documents=documents)
            code = main(["check_role_world.py", str(base), *( ["--strict"] if strict else [])], profile=profile, documents=documents)
    except (OSError, KeyError, TypeError, ValueError, AttributeError, RecursionError, OverflowError, yaml.YAMLError) as exc:
        return {"valid": False, "strict": strict, "statistics": {}, "errors": [f"{type(exc).__name__}: {exc}"], "pending": []}
    lines = output.getvalue().splitlines()
    summary = next((line for line in lines if line.startswith("activities=")), "")
    statistics = {key: int(value) for key, value in re.findall(r"([a-z_]+)=(\d+)", summary)}
    errors: list[str] = []
    pending: list[str] = []
    section = ""
    for line in lines:
        if line.startswith("FAIL"):
            section = "errors"
        elif line.startswith("PENDING"):
            section = "pending"
        elif line == "OK":
            section = ""
        elif line.lstrip().startswith("- ") and section == "errors":
            errors.append(line.strip()[2:])
        elif line.lstrip().startswith("· ") and section == "pending":
            pending.append(line.strip()[2:])
    return {"valid": code == 0, "strict": strict, "statistics": statistics, "errors": errors, "pending": pending}


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
