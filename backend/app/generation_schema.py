"""B5 §5 candidate whitelists. Models and users submit the same input form;
the server validates it and derives every machine ID from normalized names."""
from __future__ import annotations

import hashlib
import json
import math
import re
import unicodedata
from datetime import date

from app.role_registry import role_error
from app.notebook_time import STANDARD_SLOTS, minutes

STEPS = ("appearance", "personality", "history", "speaking_style", "tone",
         "places", "rhythm", "festivals", "people")
TITLES = {"appearance": "外貌", "personality": "性格", "history": "来历", "speaking_style": "说话方式",
          "tone": "语气范例", "places": "生活的地方", "rhythm": "作息与活动库",
          "festivals": "节日与特殊时期", "people": "身边的人"}
DEPENDS = {
    "appearance": (), "personality": ("appearance",), "history": ("personality",),
    "speaking_style": ("personality", "history"), "tone": ("personality", "speaking_style"),
    "places": ("history",), "rhythm": ("personality", "places"),
    "festivals": ("places", "rhythm"), "people": ("places",),
}
OPTIONAL_STEPS = ("festivals", "people")
BANDS = ("stranger", "acquaintance", "close")
VOICE_BANDS_V2 = (*BANDS, "romantic_interest", "confirmed_romance")
TIERS = BANDS
# Server vocabularies: the model picks from these, it never invents IDs.
WEATHER_KINDS = ("clear", "cloudy", "rain", "humid", "wind", "storm", "snow", "fog")
DAY_KINDS = ("weekday", "weekend", "holiday", "exam", "event_day", "event_prep", "afterglow")
PLACE_KINDS = ("home", "school", "public", "nature", "other")
PROVENANCE = ("declared", "inferred")
WEEKDAY_NAMES = {1: "monday", 2: "tuesday", 3: "wednesday", 4: "thursday", 5: "friday", 6: "saturday", 7: "sunday"}
FULL_DAY_WORDS = ("一整天", "整天", "一天", "全天", "整日", "一整日")
SCHEDULING_FLAGS = ("pinned", "pinned_once", "once_per_year", "once_per_event", "variant_group")
DEFAULT_LIMITS = {"stranger": [15, 3], "acquaintance": [30, 3], "close": [45, 4]}

ISSUE_MESSAGES = {
    "GENERATION_CANDIDATE_INVALID": "候选内容不符合该步骤的字段要求，请修改或重新生成",
    "GENERATION_ID_CONFLICT": "名称规范化后重复，请改成不同的名字",
    "GENERATION_REFERENCE_UNKNOWN": "引用了尚未采纳的地点、时段、季节、天气或活动",
    "ACTIVITY_TEXT_SLOT_MISMATCH": "活动文案写了一整天，但占用的时段不满一天",
    "GENERATION_PERSON_INVENTED": "候选里出现了你没有提供的人物、关系或特点",
    "GENERATION_STEP_STALE": "上游步骤已重新采纳，请重新生成或确认保持原样",
    "AVATAR_REQUIRED": "请上传一张有效头像",
    "GENERATION_ASSEMBLY_INVALID": "组装后的角色包未通过校验或真实加载",
}


class CandidateError(Exception):
    def __init__(self, field, code="GENERATION_CANDIDATE_INVALID"):
        super().__init__(field)
        self.field = field
        self.code = code


def issue(step, field, code, file=None):
    row = {"step": step, "field": field, "code": code, "message": ISSUE_MESSAGES[code]}
    if file:
        row["file"] = file
    return row


def reject(step, error):
    """One 422 per error; the response code is the most specific issue code."""
    status_code = error.code if error.code in {"ACTIVITY_TEXT_SLOT_MISMATCH", "GENERATION_PERSON_INVENTED"} else "GENERATION_CANDIDATE_INVALID"
    return role_error(422, status_code, issues=[issue(step, error.field, error.code)])


_UNSAFE = re.compile(r"\{\{|\{%|\$\{|<%|```|<script|__import__|\beval\(|\bexec\(|file://|(?:^|[\s\"'(（])(?:[A-Za-z]:[\\/]|\\\\|/(?:etc|usr|home|var|tmp|Users|root|opt)/)", re.I)


def text(value, field, limit, *, allow_empty=False):
    if not isinstance(value, str) or len(value) > limit or (not allow_empty and not value.strip()):
        raise CandidateError(field)
    if any((ord(c) < 32 and c not in "\n\t") or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF for c in value):
        raise CandidateError(field)
    # Markdown headings would break the B4 persona template sections.
    if _UNSAFE.search(value) or value.lstrip().startswith("#") or "\n#" in value:
        raise CandidateError(field)
    return value.strip()


def strings(value, field, max_items, limit, *, min_items=0):
    if not isinstance(value, list) or not min_items <= len(value) <= max_items:
        raise CandidateError(field)
    return [text(item, f"{field}[{i}]", limit) for i, item in enumerate(value)]


def number(value, field, low, high=None, *, integer=False):
    if type(value) is bool or type(value) not in ({int} if integer else {int, float}) or not math.isfinite(value) or value < low or (high is not None and value > high):
        raise CandidateError(field)
    return value


def boolean(value, field):
    if type(value) is not bool:
        raise CandidateError(field)
    return value


def shape(value, field, required, optional=()):
    if not isinstance(value, dict) or not set(required) <= set(value) or set(value) - set(required) - set(optional):
        raise CandidateError(field)
    return value


def derive(kind, name):
    normalized = re.sub(r"\s+", " ", unicodedata.normalize("NFKC", name)).strip().casefold()
    return f"{kind}_{hashlib.sha256(normalized.encode('utf-8')).hexdigest()[:12]}"


def unique_ids(rows, field):
    ids = [row["id"] for row in rows]
    if len(ids) != len(set(ids)):
        raise CandidateError(field, "GENERATION_ID_CONFLICT")


def resolve(table, value, field):
    """References accept a server ID or the exact accepted name."""
    if isinstance(value, str):
        for row in table:
            if value == row["id"]:
                return row["id"]
        matches = [row["id"] for row in table if row.get("name") == value]
        if len(matches) == 1:
            return matches[0]
    raise CandidateError(field, "GENERATION_REFERENCE_UNKNOWN")


def hhmm(value, field):
    if not isinstance(value, str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value):
        raise CandidateError(field)
    return value


# ---- steps 1–3 -------------------------------------------------------------

def appearance(value, _deps):
    shape(value, "$", ("summary",), ("age_range", "build", "hair", "eyes", "clothing", "features"))
    result = {"summary": text(value["summary"], "summary", 1000)}
    for key in ("age_range", "build", "hair", "eyes", "clothing"):
        result[key] = text(value.get(key, ""), key, 200, allow_empty=True)
    result["features"] = strings(value.get("features", []), "features", 10, 100)
    return result


def personality(value, _deps):
    lists = ("stated", "inferred", "cares", "boundaries", "tendencies")
    shape(value, "$", (), (*lists, "temper"))
    result = {key: strings(value.get(key, []), key, 12, 300) for key in lists}
    result["temper"] = text(value.get("temper", ""), "temper", 300, allow_empty=True)
    if not any(result.values()):
        raise CandidateError("$")
    return result


def history(value, _deps):
    shape(value, "$", ("background",), ("past", "motivation", "undetermined"))
    return {"background": text(value["background"], "background", 2000),
            "past": strings(value.get("past", []), "past", 12, 300),
            "motivation": text(value.get("motivation", ""), "motivation", 500, allow_empty=True),
            "undetermined": strings(value.get("undetermined", []), "undetermined", 12, 200)}


# ---- steps 4–5 (voice) -----------------------------------------------------

def limits(value, field):
    if not isinstance(value, dict) or set(value) not in (set(BANDS), set(VOICE_BANDS_V2)):
        raise CandidateError(field)
    result = {}
    for band in value:
        pair = value[band]
        if not isinstance(pair, list) or len(pair) != 2:
            raise CandidateError(f"{field}.{band}")
        result[band] = [number(pair[0], f"{field}.{band}", 1, 200, integer=True),
                        number(pair[1], f"{field}.{band}", 1, 8, integer=True)]
    return result


def limits_pair(value, field):
    if not isinstance(value, list) or len(value) != 2:
        raise CandidateError(field)
    return [number(value[0], f"{field}[0]", 1, 200, integer=True),
            number(value[1], f"{field}[1]", 1, 8, integer=True)]


def speaking_style(value, _deps):
    optional = ("sentence_length", "tone", "punctuation", "catchphrases", "address", "forbidden_expressions", "blacklist_extra")
    shape(value, "$", ("limits",), optional)
    result = {key: text(value.get(key, ""), key, 300, allow_empty=True) for key in ("sentence_length", "tone", "punctuation")}
    result["catchphrases"] = strings(value.get("catchphrases", []), "catchphrases", 10, 50)
    result["address"] = strings(value.get("address", []), "address", 10, 100)
    result["forbidden_expressions"] = strings(value.get("forbidden_expressions", []), "forbidden_expressions", 20, 100)
    result["blacklist_extra"] = strings(value.get("blacklist_extra", []), "blacklist_extra", 50, 50)
    if len(set(result["blacklist_extra"])) != len(result["blacklist_extra"]):
        raise CandidateError("blacklist_extra")
    result["limits"] = limits(value["limits"], "limits")
    if not any(result[key] for key in ("sentence_length", "tone", "punctuation", "catchphrases", "address", "forbidden_expressions")):
        raise CandidateError("$")
    return result


def tone(value, _deps):
    schema_v2 = isinstance(value, dict) and set(value) == {"band_reminders", "tone_examples", "avoid_prefer", "tense"}
    bands = VOICE_BANDS_V2 if schema_v2 else BANDS
    required = ("band_reminders", "tone_examples", "avoid_prefer", "tense") if schema_v2 else ("band_reminders", "tone_examples", "avoid_prefer")
    shape(value, "$", required)
    reminders = shape(value["band_reminders"], "band_reminders", bands)
    examples = shape(value["tone_examples"], "tone_examples", bands)
    rows = value["avoid_prefer"]
    if not isinstance(rows, list) or not (3 <= len(rows) <= 20 if schema_v2 else 5 <= len(rows) <= 12):
        raise CandidateError("avoid_prefer")
    reminder_limit = 25 if schema_v2 else 200
    example_limit = 25 if schema_v2 else 120
    minimum_examples = 4 if schema_v2 else 3
    result = {
        "band_reminders": {b: text(reminders[b], f"band_reminders.{b}", reminder_limit) for b in bands},
        "tone_examples": {b: strings(examples[b], f"tone_examples.{b}", 6, example_limit, min_items=minimum_examples) for b in bands},
        "avoid_prefer": [{"avoid": text(shape(row, f"avoid_prefer[{i}]", ("avoid", "prefer"))["avoid"], f"avoid_prefer[{i}].avoid", 200),
                          "prefer": text(row["prefer"], f"avoid_prefer[{i}].prefer", 200)} for i, row in enumerate(rows)],
    }
    if schema_v2:
        flat_examples = [row for values in result["tone_examples"].values() for row in values]
        if len(flat_examples) != len(set(flat_examples)):
            raise CandidateError("tone_examples")
        for band, samples in result["tone_examples"].items():
            if len(samples) < 4 or sum(not any(mark in row for mark in "!！~～") for row in samples) < (len(samples) + 1) // 2:
                raise CandidateError(f"tone_examples.{band}")
        tense = shape(value["tense"], "tense", ("reminder", "limits"))
        result["tense"] = {"reminder": text(tense["reminder"], "tense.reminder", 25),
                            "limits": limits_pair(tense["limits"], "tense.limits")}
    return result


# ---- step 6 (world skeleton) ---------------------------------------------

def places(value, _deps):
    shape(value, "$", ("places", "seasons", "weather"), ("geography", "weather_events", "physics", "constraints"))
    rows = value["places"]
    if not isinstance(rows, list) or not 1 <= len(rows) <= 40:
        raise CandidateError("places")
    place_rows = []
    for i, row in enumerate(rows):
        f = f"places[{i}]"
        shape(row, f, ("name", "kind", "provenance"), ("description", "tags"))
        if row["kind"] not in PLACE_KINDS or row["provenance"] not in PROVENANCE:
            raise CandidateError(f)
        name = text(row["name"], f + ".name", 50)
        place_rows.append({"id": derive("place", name), "name": name, "kind": row["kind"],
                           "description": text(row.get("description", ""), f + ".description", 300, allow_empty=True),
                           "tags": strings(row.get("tags", []), f + ".tags", 8, 20), "provenance": row["provenance"]})
    unique_ids(place_rows, "places")
    seasons = value["seasons"]
    if not isinstance(seasons, list) or not 1 <= len(seasons) <= 12:
        raise CandidateError("seasons")
    season_rows, months = [], []
    for i, row in enumerate(seasons):
        f = f"seasons[{i}]"
        shape(row, f, ("name", "months"), ("warmth", "note"))
        name = text(row["name"], f + ".name", 20)
        if not isinstance(row["months"], list) or not row["months"]:
            raise CandidateError(f + ".months")
        month_list = [number(m, f + ".months", 1, 12, integer=True) for m in row["months"]]
        months.extend(month_list)
        season = {"id": derive("season", name), "name": name, "months": month_list}
        if "warmth" in row:
            season["warmth"] = number(row["warmth"], f + ".warmth", 0, 1)
        if row.get("note"):
            season["note"] = text(row["note"], f + ".note", 200)
        season_rows.append(season)
    unique_ids(season_rows, "seasons")
    if sorted(months) != list(range(1, 13)):
        raise CandidateError("seasons")
    weather = shape(value["weather"], "weather", ("kinds", "seasonal_weights"), ("blocks",))
    kinds = weather["kinds"]
    if not isinstance(kinds, list) or not kinds or len(set(kinds)) != len(kinds) or any(k not in WEATHER_KINDS for k in kinds):
        raise CandidateError("weather.kinds")
    weights = weather["seasonal_weights"]
    if not isinstance(weights, dict) or len(weights) != len(season_rows):
        raise CandidateError("weather.seasonal_weights")
    seasonal = {}
    for key, table in weights.items():
        season_id = resolve(season_rows, key, f"weather.seasonal_weights.{key if key.isascii() else 'season'}")
        if season_id in seasonal or not isinstance(table, dict) or not table or set(table) - set(kinds):
            raise CandidateError("weather.seasonal_weights")
        seasonal[season_id] = {k: number(v, "weather.seasonal_weights", 0, 100) for k, v in table.items()}
        if sum(seasonal[season_id].values()) <= 0:
            raise CandidateError("weather.seasonal_weights")
    blocks = weather.get("blocks", {})
    if not isinstance(blocks, dict) or set(blocks) - set(kinds):
        raise CandidateError("weather.blocks")
    result = {"places": place_rows, "seasons": season_rows,
              "weather": {"kinds": list(kinds), "seasonal_weights": seasonal,
                          "blocks": {k: strings(v, f"weather.blocks.{k}", 10, 20) for k, v in blocks.items()}}}
    geography = value.get("geography", {"description": ""})
    shape(geography, "geography", (), ("description",))
    result["geography"] = {"description": text(geography.get("description", ""), "geography.description", 1000, allow_empty=True)}
    events = value.get("weather_events", [])
    if not isinstance(events, list) or len(events) > 10:
        raise CandidateError("weather_events")
    result["weather_events"] = []
    for i, row in enumerate(events):
        f = f"weather_events[{i}]"
        shape(row, f, ("name", "weather", "season", "place", "material", "provenance"), ("share_value", "tier_floor", "min_gap_days", "mood_delta"))
        if row["weather"] not in kinds or row["provenance"] not in PROVENANCE or row.get("tier_floor", "stranger") not in TIERS:
            raise CandidateError(f)
        name = text(row["name"], f + ".name", 30)
        result["weather_events"].append({
            "id": derive("event", name), "name": name, "weather": row["weather"],
            "season": resolve(season_rows, row["season"], f + ".season"),
            "place": resolve(place_rows, row["place"], f + ".place"),
            "material": text(row["material"], f + ".material", 200),
            "share_value": number(row.get("share_value", 0.5), f + ".share_value", 0, 1),
            "tier_floor": row.get("tier_floor", "stranger"),
            "min_gap_days": number(row.get("min_gap_days", 7), f + ".min_gap_days", 1, 365, integer=True),
            "mood_delta": number(row.get("mood_delta", 0), f + ".mood_delta", -1, 1),
            "provenance": row["provenance"]})
    unique_ids(result["weather_events"], "weather_events")
    physics = value.get("physics", [])
    if not isinstance(physics, list) or len(physics) > 20:
        raise CandidateError("physics")
    result["physics"] = []
    for i, row in enumerate(physics):
        f = f"physics[{i}]"
        shape(row, f, ("fact",), ("seasons", "forbid"))
        fact = text(row["fact"], f + ".fact", 300)
        result["physics"].append({"id": derive("physics", fact), "fact": fact,
                                  "seasons": [resolve(season_rows, s, f + ".seasons") for s in (row.get("seasons") or [])],
                                  "forbid": strings(row.get("forbid", []), f + ".forbid", 10, 30)})
    unique_ids(result["physics"], "physics")
    result["constraints"] = strings(value.get("constraints", []), "constraints", 20, 300)
    return result


# ---- activities, shared by steps 7 and 8 ---------------------------------

def when(value, field, kinds, slot_rows):
    shape(value, field, (), ("weekdays", "day_kinds", "exclude_day_kinds", "month_day", "date", "at_minute"))
    result = {}
    if "weekdays" in value:
        days = value["weekdays"]
        if not isinstance(days, list) or not days or len(set(days)) != len(days):
            raise CandidateError(field + ".weekdays")
        result["weekdays"] = sorted(number(d, field + ".weekdays", 1, 7, integer=True) for d in days)
    for key in ("day_kinds", "exclude_day_kinds"):
        if key in value:
            rows = value[key]
            if not isinstance(rows, list) or not rows or len(set(rows)) != len(rows) or any(r not in kinds for r in rows):
                raise CandidateError(f"{field}.{key}")
            result[key] = list(rows)
    if "month_day" in value and "date" in value:
        raise CandidateError(field)
    if "month_day" in value:
        md = shape(value["month_day"], field + ".month_day", ("month", "day"))
        try:
            date(2000, number(md["month"], field + ".month_day", 1, 12, integer=True), number(md["day"], field + ".month_day", 1, 31, integer=True))
        except ValueError:
            raise CandidateError(field + ".month_day") from None
        result["month_day"] = {"month": md["month"], "day": md["day"]}
    if "date" in value:
        try:
            if not isinstance(value["date"], str) or date.fromisoformat(value["date"]).isoformat() != value["date"]:
                raise ValueError
        except ValueError:
            raise CandidateError(field + ".date") from None
        result["date"] = value["date"]
    if "at_minute" in value:
        result["at_minute"] = number(value["at_minute"], field + ".at_minute", 0, 1439, integer=True)
    if not result:
        raise CandidateError(field)
    return result


def slot_of(minute, slot_rows):
    for row in slot_rows:
        a, b = minutes(row["start"]), minutes(row["end"])
        if (a <= minute < b) if a < b else (minute >= a or minute < b):
            return row["id"]
    return None


def activity(value, field, world, *, extra=()):
    """world: {'places','seasons','weather_kinds','slots','day_kinds'}."""
    optional = ("material_by_season", "seasons", "weather_block", "tags", "duration_slots", "exclusive_group",
                "followups", "mood_delta", "weight", "unfinished", "unfinished_hint", "when")
    if isinstance(value, dict) and set(value) & set(SCHEDULING_FLAGS):
        # Scheduling rules are user-only choices in the step 10 preview.
        raise CandidateError(field)
    shape(value, field, ("material", "place", "slots", "share_value", "tier_floor", "provenance"), (*optional, *extra))
    if value["tier_floor"] not in TIERS or value["provenance"] not in PROVENANCE:
        raise CandidateError(field)
    material = text(value["material"], field + ".material", 200)
    place = resolve(world["places"], value["place"], field + ".place")
    slot_values = value["slots"]
    if not isinstance(slot_values, list) or not slot_values or len(set(slot_values)) != len(slot_values):
        raise CandidateError(field + ".slots")
    slots = [resolve(world["slots"], s, field + ".slots") for s in slot_values]
    row = {"id": derive("activity", material + "|" + place), "place": place, "slots": slots,
           "seasons": [resolve(world["seasons"], s, field + ".seasons") for s in value["seasons"]] if value.get("seasons") else [s["id"] for s in world["seasons"]],
           "material": material, "share_value": number(value["share_value"], field + ".share_value", 0, 1),
           "tier_floor": value["tier_floor"], "provenance": value["provenance"],
           "mood_delta": number(value.get("mood_delta", 0), field + ".mood_delta", -1, 1),
           "weight": number(value.get("weight", 1), field + ".weight", 0, 100),
           "duration_slots": number(value.get("duration_slots", 1), field + ".duration_slots", 1, len(world["slots"]), integer=True)}
    if "material_by_season" in value:
        table = value["material_by_season"]
        if not isinstance(table, dict) or len(table) > 12:
            raise CandidateError(field + ".material_by_season")
        row["material_by_season"] = {resolve(world["seasons"], k, field + ".material_by_season"): text(v, field + ".material_by_season", 200) for k, v in table.items()}
    if "weather_block" in value:
        blocked = value["weather_block"]
        if not isinstance(blocked, list) or len(set(blocked)) != len(blocked) or any(w not in world["weather_kinds"] for w in blocked):
            raise CandidateError(field + ".weather_block", "GENERATION_REFERENCE_UNKNOWN")
        row["weather_block"] = list(blocked)
    if "tags" in value:
        row["tags"] = strings(value["tags"], field + ".tags", 8, 20)
    if value.get("exclusive_group"):
        row["exclusive_group"] = text(value["exclusive_group"], field + ".exclusive_group", 30)
    if "unfinished" in value:
        row["unfinished"] = boolean(value["unfinished"], field + ".unfinished")
    if value.get("unfinished_hint"):
        row["unfinished_hint"] = text(value["unfinished_hint"], field + ".unfinished_hint", 100)
    if "followups" in value:
        rows = value["followups"]
        if not isinstance(rows, list) or len(rows) > 5:
            raise CandidateError(field + ".followups")
        row["followups"] = []
        for i, item in enumerate(rows):
            f = f"{field}.followups[{i}]"
            shape(item, f, ("after", "add_weight", "within_days"))
            row["followups"].append({"after": text(item["after"], f + ".after", 200),
                                     "add_weight": number(item["add_weight"], f + ".add_weight", 0, 100),
                                     "within_days": number(item["within_days"], f + ".within_days", 1, 30, integer=True)})
    if "when" in value:
        row["when"] = when(value["when"], field + ".when", world["day_kinds"], world["slots"])
        minute = row["when"].get("at_minute")
        if minute is not None and slots != [slot_of(minute, world["slots"])]:
            raise CandidateError(field + ".when.at_minute")
    # B5 §5.3: text must agree with the occupied time.
    if row["duration_slots"] < len(world["slots"]):
        texts = [material, *row.get("material_by_season", {}).values(), row.get("unfinished_hint", "")]
        if any(word in t for t in texts for word in FULL_DAY_WORDS):
            raise CandidateError(field + ".material", "ACTIVITY_TEXT_SLOT_MISMATCH")
    return row


def resolve_followups(rows, field):
    by_material = {}
    for row in rows:
        by_material.setdefault(row["material"], []).append(row["id"])
    for i, row in enumerate(rows):
        for item in row.get("followups", []):
            targets = by_material.get(item["after"], [])
            if len(targets) != 1 or targets[0] == row["id"]:
                raise CandidateError(f"{field}[{i}].followups", "GENERATION_REFERENCE_UNKNOWN")
            item["after"] = targets[0]


def world_refs(deps):
    places_step = deps["places"]
    rhythm = deps.get("rhythm")
    return {"places": places_step["places"], "seasons": places_step["seasons"],
            "weather_kinds": places_step["weather"]["kinds"],
            "slots": rhythm["slots"] if rhythm else STANDARD_SLOTS, "day_kinds": DAY_KINDS}


# ---- step 7 -----------------------------------------------------------------

def rhythm(value, deps):
    shape(value, "$", ("activities",), ("day_boundary", "slots", "day_kinds", "holidays"))
    boundary = minutes(hhmm(value.get("day_boundary", "00:00"), "day_boundary"))
    if "slots" in value:
        rows = value["slots"]
        if not isinstance(rows, list) or not 1 <= len(rows) <= 12:
            raise CandidateError("slots")
        slot_rows = []
        for i, row in enumerate(rows):
            f = f"slots[{i}]"
            shape(row, f, ("name", "start", "end"), ("note",))
            start, end = hhmm(row["start"], f + ".start"), hhmm(row["end"], f + ".end")
            standard = next((s["id"] for s in STANDARD_SLOTS if s["start"] == start and s["end"] == end), None)
            name = text(row["name"], f + ".name", 20)
            slot = {"id": standard or derive("slot", name), "name": name, "start": start, "end": end}
            if row.get("note"):
                slot["note"] = text(row["note"], f + ".note", 200)
            slot_rows.append(slot)
        unique_ids(slot_rows, "slots")
        covered = [0] * 1440
        for row in slot_rows:
            a, b = minutes(row["start"]), minutes(row["end"])
            for m in range(1440):
                if (a <= m < b) if a < b else (m >= a or m < b):
                    covered[m] += 1
        if set(covered) != {1}:
            raise CandidateError("slots")
    else:
        slot_rows = [dict(s) for s in STANDARD_SLOTS]
    world = {**world_refs({"places": deps["places"]}), "slots": slot_rows}
    day_kinds = []
    for i, row in enumerate(value.get("day_kinds", [])):
        f = f"day_kinds[{i}]"
        shape(row, f, ("kind",), ("restricted_slots", "restricted_label", "weight_multiplier", "mood_bonus", "note"))
        if row["kind"] not in DAY_KINDS:
            raise CandidateError(f + ".kind", "GENERATION_REFERENCE_UNKNOWN")
        item = {"id": row["kind"], "restricted_slots": [resolve(slot_rows, s, f + ".restricted_slots") for s in row.get("restricted_slots", [])],
                "weight_multiplier": number(row.get("weight_multiplier", 1), f + ".weight_multiplier", 0, 5),
                "mood_bonus": number(row.get("mood_bonus", 0), f + ".mood_bonus", -1, 1)}
        if row.get("restricted_label"):
            item["restricted_label"] = text(row["restricted_label"], f + ".restricted_label", 50)
        if row.get("note"):
            item["note"] = text(row["note"], f + ".note", 200)
        day_kinds.append(item)
    if not isinstance(value.get("day_kinds", []), list) or len(day_kinds) > len(DAY_KINDS):
        raise CandidateError("day_kinds")
    unique_ids(day_kinds, "day_kinds")
    holidays = []
    raw_holidays = value.get("holidays", [])
    if not isinstance(raw_holidays, list) or len(raw_holidays) > 30:
        raise CandidateError("holidays")
    for i, row in enumerate(raw_holidays):
        f = f"holidays[{i}]"
        if isinstance(row, dict) and "months" in row:
            shape(row, f, ("name", "months"))
            months = row["months"]
            if not isinstance(months, list) or not months or len(set(months)) != len(months):
                raise CandidateError(f + ".months")
            item = {"months": [number(m, f + ".months", 1, 12, integer=True) for m in months]}
        else:
            shape(row, f, ("name", "month", "day"))
            try:
                date(2000, number(row["month"], f + ".month", 1, 12, integer=True), number(row["day"], f + ".day", 1, 31, integer=True))
            except ValueError:
                raise CandidateError(f) from None
            item = {"month": row["month"], "day": row["day"]}
        name = text(row["name"], f + ".name", 30)
        holidays.append({"id": derive("holiday", name), "name": name, **item, "day_kind": "holiday"})
    unique_ids(holidays, "holidays")
    rows = value["activities"]
    if not isinstance(rows, list) or not 1 <= len(rows) <= 60:
        raise CandidateError("activities")
    activities = [activity(row, f"activities[{i}]", world) for i, row in enumerate(rows)]
    unique_ids(activities, "activities")
    resolve_followups(activities, "activities")
    return {"day_boundary_minute": boundary, "slots": slot_rows, "day_kinds": day_kinds,
            "holidays": holidays, "activities": activities}


# ---- step 8 -----------------------------------------------------------------

def festival_calendar(value, field):
    kind = value.get("type") if isinstance(value, dict) else None
    try:
        if kind == "fixed_gregorian":
            shape(value, field, ("type", "month", "day"))
            date(2000, number(value["month"], field, 1, 12, integer=True), number(value["day"], field, 1, 31, integer=True))
            return {"type": kind, "month": value["month"], "day": value["day"]}
        if kind == "explicit_dates":
            shape(value, field, ("type", "dates"))
            dates = value["dates"]
            if not isinstance(dates, list) or not 1 <= len(dates) <= 20 or any(not isinstance(d, str) or date.fromisoformat(d).isoformat() != d for d in dates):
                raise ValueError
            return {"type": kind, "dates": list(dates)}
        if kind == "date_range":
            shape(value, field, ("type", "month", "day_from", "day_to"))
            month = number(value["month"], field, 1, 12, integer=True)
            low, high = (number(value[k], field, 1, 31, integer=True) for k in ("day_from", "day_to"))
            date(2000, month, low), date(2000, month, high)
            if low > high:
                raise ValueError
            return {"type": kind, "month": month, "day_from": low, "day_to": high}
        if kind == "nth_weekday":
            shape(value, field, ("type", "month", "weekday", "nth"))
            return {"type": kind, "month": number(value["month"], field, 1, 12, integer=True),
                    "weekday": WEEKDAY_NAMES[number(value["weekday"], field, 1, 7, integer=True)],
                    "nth": number(value["nth"], field, 1, 5, integer=True)}
    except ValueError:
        raise CandidateError(field) from None
    raise CandidateError(field)


def month_day(value, field):
    shape(value, field, ("month", "day"))
    try:
        date(2000, number(value["month"], field, 1, 12, integer=True), number(value["day"], field, 1, 31, integer=True))
    except ValueError:
        raise CandidateError(field) from None
    return {"month": value["month"], "day": value["day"]}


def claim_ids(rows, field, seen):
    """Activity IDs must be unique across rhythm, festival and period lists:
    scheduling flags and the merged culture list address rows by ID."""
    for i, row in enumerate(rows):
        if row["id"] in seen:
            raise CandidateError(f"{field}[{i}]", "GENERATION_ID_CONFLICT")
        seen.add(row["id"])


def festivals(value, deps):
    shape(value, "$", (), ("festivals", "special_periods", "anchor"))
    world = world_refs(deps)
    result = {"festivals": [], "special_periods": []}
    seen = {row["id"] for row in (deps.get("rhythm") or {}).get("activities", [])}
    rows = value.get("festivals", [])
    if not isinstance(rows, list) or len(rows) > 30:
        raise CandidateError("festivals")
    for i, row in enumerate(rows):
        f = f"festivals[{i}]"
        shape(row, f, ("name", "calendar", "inject", "provenance"), ("window", "optional", "note"))
        if row["provenance"] not in PROVENANCE:
            raise CandidateError(f + ".provenance")
        name = text(row["name"], f + ".name", 30)
        window = shape(row.get("window", {}), f + ".window", (), ("pre", "during", "post"))
        inject = row["inject"]
        if not isinstance(inject, list) or not 1 <= len(inject) <= 10:
            raise CandidateError(f + ".inject")
        festival = {"id": derive("festival", name), "name": name, "provenance": row["provenance"],
                    "calendar": festival_calendar(row["calendar"], f + ".calendar"),
                    "window": {k: number(v, f + ".window", 0, 14, integer=True) for k, v in window.items()},
                    "optional": boolean(row.get("optional", False), f + ".optional"),
                    "inject": [activity(a, f"{f}.inject[{j}]", world) for j, a in enumerate(inject)]}
        claim_ids(festival["inject"], f + ".inject", seen)
        resolve_followups(festival["inject"], f + ".inject")
        if row.get("note"):
            festival["note"] = text(row["note"], f + ".note", 300)
        result["festivals"].append(festival)
    unique_ids(result["festivals"], "festivals")
    periods = value.get("special_periods", [])
    if not isinstance(periods, list) or len(periods) > 10:
        raise CandidateError("special_periods")
    needs_anchor = False
    for i, row in enumerate(periods):
        f = f"special_periods[{i}]"
        shape(row, f, ("name", "day_kind", "activities"), ("calendar", "offset"))
        if ("calendar" in row) == ("offset" in row):
            raise CandidateError(f)
        if row["day_kind"] not in DAY_KINDS:
            raise CandidateError(f + ".day_kind", "GENERATION_REFERENCE_UNKNOWN")
        name = text(row["name"], f + ".name", 30)
        period = {"id": derive("period", name), "name": name, "day_kind": row["day_kind"]}
        if "calendar" in row:
            calendar = shape(row["calendar"], f + ".calendar", ("start", "end"))
            # D12: start after end is a period over New Year (寒假 12/20–2/15).
            period["calendar"] = {k: month_day(calendar[k], f"{f}.calendar.{k}") for k in ("start", "end")}
        else:
            offset = row["offset"]
            if not isinstance(offset, list) or len(offset) != 2:
                raise CandidateError(f + ".offset")
            low, high = (number(x, f + ".offset", -60, 60, integer=True) for x in offset)
            if low > high:
                raise CandidateError(f + ".offset")
            period["offset"] = [low, high]
            needs_anchor = True
        acts = row["activities"]
        if not isinstance(acts, list) or not 1 <= len(acts) <= 20:
            raise CandidateError(f + ".activities")
        period["activities"] = [activity(a, f"{f}.activities[{j}]", world) for j, a in enumerate(acts)]
        claim_ids(period["activities"], f + ".activities", seen)
        resolve_followups(period["activities"], f + ".activities")
        result["special_periods"].append(period)
    unique_ids(result["special_periods"], "special_periods")
    if needs_anchor != ("anchor" in value):
        raise CandidateError("anchor")
    if needs_anchor:
        result["anchor"] = month_day(value["anchor"], "anchor")
    if not result["festivals"] and not result["special_periods"]:
        raise CandidateError("$")
    return result


# ---- step 9 -----------------------------------------------------------------

def people(value, deps):
    shape(value, "$", ("people",), ("missing", "questions"))
    rows = value["people"]
    if not isinstance(rows, list) or len(rows) > 30:
        raise CandidateError("people")
    place_rows = deps["places"]["places"]
    result = []
    for i, row in enumerate(rows):
        f = f"people[{i}]"
        # Only fields the user can supply; speech, age and birthday never pass.
        shape(row, f, ("name", "relation", "encounterable"), ("anchors", "residence", "school", "traits", "do_not_say"))
        name = text(row["name"], f + ".name", 30)
        person = {"id": derive("person", name), "name": name, "relation": text(row["relation"], f + ".relation", 50),
                  "anchors": [resolve(place_rows, a, f + ".anchors") for a in row.get("anchors", [])],
                  "encounterable": boolean(row["encounterable"], f + ".encounterable"),
                  "traits": strings(row.get("traits", []), f + ".traits", 8, 50),
                  "do_not_say": strings(row.get("do_not_say", []), f + ".do_not_say", 8, 100)}
        if not isinstance(row.get("anchors", []), list) or (not person["encounterable"] and person["anchors"]):
            raise CandidateError(f + ".anchors")
        if row.get("residence") is not None:
            person["residence"] = resolve(place_rows, row["residence"], f + ".residence")
        if "school" in row:
            school = shape(row["school"], f + ".school", (), ("same_school", "same_class"))
            person["school"] = {k: boolean(v, f"{f}.school.{k}") for k, v in school.items()}
        result.append(person)
    unique_ids(result, "people")
    return {"people": result, "missing": strings(value.get("missing", []), "missing", 10, 200),
            "questions": strings(value.get("questions", []), "questions", 10, 200)}


UNSTATED_RELATION = "未说明"
# Function words that carry no fact; a reworded trait may freely add or drop them.
_FILLER = set("的了着过很太挺还也都就又再是在有和与跟及或个位些一这那其她他它们我你吧呢啊吗呀哦嗯人")


def _meaningful(text_value: str) -> list[str]:
    """CJK characters minus filler, plus whole ASCII words (lower-cased)."""
    tokens = [char for char in text_value if "一" <= char <= "鿿" and char not in _FILLER]
    tokens += [word.lower() for word in re.findall(r"[A-Za-z0-9]+", text_value)]
    return tokens


def grounded(item: str, user_input: str) -> bool:
    """D14: rewording passes, additions do not. At least half of the item's meaningful
    characters must appear in what the user wrote (「做饭很咸」→「做菜偏咸」 passes,
    「阿姨」→「邻居王阿姨，退休教师」 does not)."""
    item = item.strip()
    if not item or item in user_input:
        return True
    tokens = _meaningful(item)
    if not tokens:
        return True
    known = set(_meaningful(user_input))
    return sum(token in known for token in tokens) * 2 >= len(tokens)


def invented_people(content, user_input):
    """Return the first field the user never wrote down: a person's name (verbatim), or a
    relation or trait without support in the user's words (D14). A relation the user did
    not give must be 「未说明」."""
    for i, row in enumerate(content.get("people", []) if isinstance(content, dict) else []):
        if not isinstance(row, dict):
            continue
        name = row.get("name")
        if isinstance(name, str) and name.strip() and name.strip() not in user_input:
            return f"people[{i}].name"
        relation = row.get("relation")
        if isinstance(relation, str) and relation.strip() != UNSTATED_RELATION and not grounded(relation, user_input):
            return f"people[{i}].relation"
        for j, trait in enumerate(row.get("traits") or []):
            if isinstance(trait, str) and not grounded(trait, user_input):
                return f"people[{i}].traits[{j}]"
    return None


VALIDATORS = {"appearance": appearance, "personality": personality, "history": history,
              "speaking_style": speaking_style, "tone": tone, "places": places, "rhythm": rhythm,
              "festivals": festivals, "people": people}


# ---- D11 drafts: what the user is still writing in the editor ---------------------

DRAFT_FIELDS = {
    "appearance": ("summary", "age_range", "build", "hair", "eyes", "clothing", "features"),
    "personality": ("stated", "inferred", "cares", "boundaries", "tendencies", "temper"),
    "history": ("background", "past", "motivation", "undetermined"),
    "speaking_style": ("limits", "sentence_length", "tone", "punctuation", "catchphrases", "address",
                       "forbidden_expressions", "blacklist_extra"),
    "tone": ("band_reminders", "tone_examples", "avoid_prefer", "tense"),
    "places": ("places", "seasons", "weather", "geography", "weather_events", "physics", "constraints"),
    "rhythm": ("activities", "day_boundary", "slots", "day_kinds", "holidays"),
    "festivals": ("festivals", "special_periods", "anchor"),
    "people": ("people", "missing", "questions"),
}
# Same ceilings as the step validators above; a field name not listed falls back to the
# largest text any step allows. Missing fields are fine: the draft is unfinished.
DRAFT_TEXT_LIMITS = {
    "summary": 1000, "age_range": 200, "build": 200, "hair": 200, "eyes": 200, "clothing": 200, "features": 100,
    "stated": 300, "inferred": 300, "cares": 300, "boundaries": 300, "tendencies": 300, "temper": 300,
    "background": 2000, "past": 300, "motivation": 500, "undetermined": 200,
    "sentence_length": 300, "tone": 300, "punctuation": 300, "catchphrases": 50, "address": 100,
    "forbidden_expressions": 100, "blacklist_extra": 50, "band_reminders": 200, "tone_examples": 120,
    "avoid": 200, "prefer": 200, "material": 200, "after": 200, "fact": 300, "note": 300, "name": 50,
    "relation": 50, "restricted_label": 50, "exclusive_group": 30, "unfinished_hint": 100,
}
DRAFT_DEFAULT_TEXT = 2000
DRAFT_MAX_ITEMS = 200
DRAFT_MAX_BYTES = 200_000


def check_draft(step, value):
    """Lenient D11 check: known top-level fields, text within limits, nothing unsafe."""
    def walk(node, field, limit, depth):
        if depth > 8:
            raise CandidateError(field)
        if isinstance(node, str):
            text(node, field, limit, allow_empty=True)
        elif isinstance(node, list):
            if len(node) > DRAFT_MAX_ITEMS:
                raise CandidateError(field)
            for index, item in enumerate(node):
                walk(item, f"{field}[{index}]", limit, depth + 1)
        elif isinstance(node, dict):
            for key, item in node.items():
                if not isinstance(key, str) or not key or len(key) > 64:
                    raise CandidateError(field)
                walk(item, f"{field}.{key}", DRAFT_TEXT_LIMITS.get(key, limit), depth + 1)
        elif node is not None and type(node) is not bool and not (type(node) in (int, float) and math.isfinite(node)):
            raise CandidateError(field)

    try:
        if not isinstance(value, dict) or set(value) - set(DRAFT_FIELDS[step]):
            raise CandidateError("draft")
        if len(json.dumps(value, ensure_ascii=False).encode("utf-8")) > DRAFT_MAX_BYTES:
            raise CandidateError("draft")
        for key, item in value.items():
            walk(item, f"draft.{key}", DRAFT_TEXT_LIMITS.get(key, DRAFT_DEFAULT_TEXT), 0)
    except CandidateError as exc:
        raise reject(step, exc) from None
    except (TypeError, ValueError, RecursionError):
        raise reject(step, CandidateError("draft")) from None
    return value


def draft_text(value) -> str:
    """Every string in a draft, for the "no invented people" check."""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(draft_text(item) for item in value)
    if isinstance(value, dict):
        return "\n".join(draft_text(item) for item in value.values())
    return ""


def validate(step, content, deps):
    """deps: normalized accepted content of this step's dependencies."""
    try:
        return VALIDATORS[step](content, deps)
    except CandidateError as exc:
        raise reject(step, exc) from None
    except (TypeError, KeyError, AttributeError, RecursionError):
        raise reject(step, CandidateError("$")) from None


def apply_flags(rows, flags, used):
    """Step 10 only: user-ticked scheduling fields onto activity rows by ID."""
    for row in rows:
        chosen = flags.get(row["id"])
        if chosen is None:
            continue
        used.add(row["id"])
        for key, value in chosen.items():
            field = f"scheduling_flags.{row['id']}.{key}"
            if key == "variant_group":
                try:
                    value = text(value, field, 30)
                except CandidateError:
                    value = None
                valid = value is not None
            else:
                valid = key in SCHEDULING_FLAGS and type(value) is bool
            if not valid:
                raise role_error(422, "GENERATION_ASSEMBLY_INVALID", issues=[issue("assembly", field, "GENERATION_ASSEMBLY_INVALID")])
            row[key] = value
