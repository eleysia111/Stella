"""Versioned Chinese time vocabulary, resolved without host-local time."""
from __future__ import annotations
import re
from datetime import date

SLOTS = [("early", "05:30", "09:00", ("清晨", "早上")), ("forenoon", "09:00", "12:00", ("上午",)), ("noon", "12:00", "14:30", ("中午",)), ("afternoon", "14:30", "17:30", ("下午",)), ("evening", "17:30", "19:30", ("傍晚",)), ("night", "19:30", "00:00", ("晚上",)), ("late", "00:00", "05:30", ("深夜", "凌晨"))]
STANDARD_SLOTS = [{"id": i, "start": s, "end": e} for i,s,e,_ in SLOTS]

def minutes(text):
    h,m=map(int,text.split(":")); return h*60+m

def covered(row):
    a,b=minutes(row["start"]),minutes(row["end"])
    return set(range(a,b)) if a<b else set(range(a,1440)) | set(range(b))

def support(slots, timezone_name="Asia/Shanghai"):
    terms=[]
    for identifier,start,end,names in SLOTS:
        matches=[row["id"] for row in slots if covered({"start":start,"end":end}) <= covered(row)]
        for term in names:
            terms.append({"term":term,"slot_id":matches[0] if len(matches)==1 else None,"start":start,"end":end,"issue_code":None if len(matches)==1 else "SLOT_MAPPING_AMBIGUOUS"})
    return {"version":"notebook-time-v1","timezone_name":timezone_name,"lunar_supported":False,"relative_dates_supported":False,"terms":terms}

def chinese_number(s):
    if s.isdigit(): return int(s)
    nums={c:i for i,c in enumerate("零一二三四五六七八九")}
    if s=="十": return 10
    if "十" in s:
        a,b=s.split("十"); return (nums[a] if a else 1)*10+(nums[b] if b else 0)
    return nums[s]

def parse_time(text, slots, *, holiday_calendar=False, require_slot=True):
    when={}; slot=None
    if any(x in text for x in ("农历","正月","腊月","中秋","端午","春节","七夕","元宵","重阳")) and not re.search(r"[0-9一二三四五六七八九十]+月[0-9一二三四五六七八九十]+[日号]",text):
        raise ValueError("LUNAR_DATE_UNSUPPORTED")
    if "农历" in text: raise ValueError("LUNAR_DATE_UNSUPPORTED")
    if any(x in text for x in ('今天','今日','明天','明日','后天','昨天','昨日','前天','下周','上周','本周','这周','下星期','本星期','下月','下个月','本月','这个月','今年','明年','去年',"过几天","晚一点","有空时","改天")): raise ValueError("TIME_AMBIGUOUS")
    dates=list(re.finditer(r"(?:(\d{4})年)?([0-9一二三四五六七八九十]+)月([0-9一二三四五六七八九十]+)[日号]",text))
    iso_dates=list(re.finditer(r'(?<![0-9])\d{4}-\d{2}-\d{2}(?![0-9])',text))
    if len(dates)+len(iso_dates)>1: raise ValueError("TIME_AMBIGUOUS")
    if dates:
        d=dates[0]; year=int(d[1]) if d[1] else 2000
        try: day=date(year,chinese_number(d[2]),chinese_number(d[3]))
        except (ValueError,KeyError): raise ValueError("TIME_FORMAT_UNSUPPORTED") from None
        when.update({"date":day.isoformat()} if d[1] else {"month_day":{"month":day.month,"day":day.day}})
    if iso_dates:
        try: when['date']=date.fromisoformat(iso_dates[0][0]).isoformat()
        except ValueError: raise ValueError('TIME_FORMAT_UNSUPPORTED') from None
    residual=text
    for match in reversed(sorted(dates+iso_dates,key=lambda m:m.start())): residual=residual[:match.start()]+residual[match.end():]
    if re.search(r'[0-9一二三四五六七八九十]+(?:年|月|日|号)|\d+[-/]\d+|每月|每年|月底|月初|月中|月末|号前|号后',residual):
        raise ValueError('TIME_FORMAT_UNSUPPORTED')
    digits={c:i for i,c in enumerate("一二三四五六日",1)};digits["天"]=7
    ranges=list(re.finditer(r"(?:每?周|星期)([一二三四五六日天])(?:到|至|[-—])(?:周|星期)?([一二三四五六日天])",text))
    days=[];week_text=text
    for match in ranges:
        a,b=digits[match[1]],digits[match[2]]
        if a>b: raise ValueError("TIME_AMBIGUOUS")
        days.extend(range(a,b+1))
    for match in reversed(ranges): week_text=week_text[:match.start()]+week_text[match.end():]
    # 「每周一次」「每周三回」是频率而不是星期几。
    if re.search(r"(?:每?周|星期)[一二三四五六日天两]\s*[次回遍趟]",week_text): raise ValueError("TIME_AMBIGUOUS")
    for match in re.finditer(r"(?:每?周|星期)([一二三四五六日天](?:[、,，](?:(?:周|星期))?[一二三四五六日天])*)",week_text):
        days += [digits[c] for c in match[1] if c in digits]
    if days: when["weekdays"]=sorted(set(days))
    if "周末" in text:
        if "weekdays" in when and not set(when["weekdays"]) <= {6,7}: raise ValueError("TIME_AMBIGUOUS")
        when.setdefault("weekdays",[6,7])
    if "工作日" in text or "平日" in text:
        if "weekdays" in when and not set(when["weekdays"]) <= {1,2,3,4,5}: raise ValueError("TIME_AMBIGUOUS")
        when.setdefault("weekdays",[1,2,3,4,5]);when["exclude_day_kinds"]=["holiday"]
    if "假期" in text:
        if not holiday_calendar: raise ValueError("HOLIDAY_CALENDAR_REQUIRED")
        when["day_kinds"]=["holiday"]
    if "date" in when and "weekdays" in when and date.fromisoformat(when["date"]).isoweekday() not in when["weekdays"]:
        raise ValueError("TIME_AMBIGUOUS")
    if set(when.get("day_kinds",[])) & set(when.get("exclude_day_kinds",[])): raise ValueError("TIME_AMBIGUOUS")
    # 只接受 HH:MM；「下午1点」「十点半」若静默忽略会被排进别的时段。
    # 中文数字只在紧跟时段词或带「半/钟/整/N分」时算钟点，「多吃一点」不算。
    if re.search(r"(?<![0-9])[0-9]{1,2}\s*[点时]|(?:清晨|早上|上午|中午|下午|傍晚|晚上|深夜|凌晨)\s*[零一二两三四五六七八九十]{1,3}点|[零一二两三四五六七八九十]{1,3}点(?:半|钟|整|[零一二三四五六七八九十0-9]+分)",text):
        raise ValueError("TIME_FORMAT_UNSUPPORTED")
    time_like=re.findall(r"[0-9]+[:：][0-9]+(?::[0-9]+)?",text)
    if any(not re.fullmatch(r"[0-9]{1,2}:[0-9]{2}",t) for t in time_like): raise ValueError("TIME_FORMAT_UNSUPPORTED")
    times=re.findall(r"(?<![0-9])([0-9]{1,2}:[0-9]{2})(?![0-9])",text)
    if times:
        if len(set(times))!=1: raise ValueError("TIME_AMBIGUOUS")
        h,m=map(int,times[0].split(":"))
        if not 0<=h<24 or not 0<=m<60: raise ValueError("TIME_FORMAT_UNSUPPORTED")
        minute=h*60+m;when["at_minute"]=minute
        if any(term in text and minute not in covered({'start':start,'end':end}) for _,start,end,terms in SLOTS for term in terms):
            raise ValueError('TIME_AMBIGUOUS')
        found=[r["id"] for r in slots if minute in covered(r)]
        if len(found)!=1: raise ValueError("SLOT_MAPPING_AMBIGUOUS")
        slot=found[0]
    else:
        matches=[row for row in support(slots)["terms"] if row["term"] in text]
        if len({r["slot_id"] for r in matches})>1: raise ValueError("TIME_AMBIGUOUS")
        if matches:
            if matches[0]["issue_code"]: raise ValueError(matches[0]["issue_code"])
            slot=matches[0]["slot_id"]
    if require_slot and slot is None: raise ValueError("TIME_AMBIGUOUS")
    return slot,when
