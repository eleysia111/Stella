"""Versioned vocabulary executes through the real world loader and plan engine."""
from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import pytest
import yaml

from app.notebook_time import STANDARD_SLOTS, SLOTS, parse_time, support
from app.notebook_conversion import neutral_world
from stella.proactive.world import RoleWorld
from stella.proactive.life_events import RoleLifeEventSource
from stella.roles.world_validation import validate_world_directory


def load_world(tmp_path, text, *, calendar=(), boundary=0):
    root=tmp_path/'role';(root/'world').mkdir(parents=True,exist_ok=True)
    world=neutral_world('role');world['slot_definition']=STANDARD_SLOTS
    world['day_boundary_minute']=boundary;world['school']={'calendar':list(calendar)}
    world['places']=[{'id':'room','name':'书房','provenance':'declared'}]
    slot,when=parse_time(text,STANDARD_SLOTS,holiday_calendar=bool(calendar))
    row={'id':'read','place':'room','slots':[slot],'when':when,'seasons':['all_year'],'material':'读书','provenance':'declared','share_value':0.5,'mood_delta':0.1,'tier_floor':'acquaintance'}
    (root/'manifest.json').write_text(json.dumps({'stella_spec_version':'1.1.0','minimum_reader_version':'1.1.0','world_validation_profile':'generic-v1','role_id':'role','name':'Role','version':'1','author':'','description':'','created_at':'2026-11-13T00:00:00+08:00'}),encoding='utf-8')
    for name,value in [('world',world),('activities',{'activities':[row]}),('festivals',{'festivals':[]}),('mates',{'mates':[]})]:
        (root/'world'/f'{name}.yaml').write_text(yaml.safe_dump(value,allow_unicode=True),encoding='utf-8')
    assert validate_world_directory(root/'world',strict=True,profile='generic-v1')['valid']
    return RoleWorld.load('role',root=root)


@pytest.mark.parametrize('term,expected',[(term,slot) for slot,_,_,terms in SLOTS for term in terms])
def test_every_time_word_uses_the_actual_slot(tmp_path,term,expected):
    world=load_world(tmp_path,term+'在书房读书')
    assert world.plan_day('2026-11-13').entries[0].slot==expected


@pytest.mark.parametrize('phrase,day,match',[
    ('每周一、三08:30','2026-11-09',True),('每周一、三08:30','2026-11-10',False),
    ('周一到周五08:30','2026-11-13',True),('星期天08:30','2026-11-15',True),
    ('工作日08:30','2026-11-13',False),('平日08:30','2026-11-16',True),
    ('周末08:30','2026-11-14',True),('假期08:30','2026-11-13',True),
    ('假期08:30','2026-11-14',False),('二月二十九日08:30','2028-02-29',True),
    ('2月29号08:30','2027-02-28',False),('2026年11月13日08:30','2026-11-13',True),
    ('2026年11月13日08:30','2027-11-13',False),
])
def test_calendar_filters_change_actual_plan(tmp_path,phrase,day,match):
    world=load_world(tmp_path,phrase+'在书房读书',calendar=[{'id':'break','month':11,'day':13,'year':2026,'day_kind':'holiday'}])
    assert bool(world.plan_day(day).entries)==match


@pytest.mark.parametrize('text,code',[
    ('24:00','TIME_FORMAT_UNSUPPORTED'),('23:60','TIME_FORMAT_UNSUPPORTED'),('13月1日早上','TIME_FORMAT_UNSUPPORTED'),
    ('2月30日早上','TIME_FORMAT_UNSUPPORTED'),('农历八月十五晚上','LUNAR_DATE_UNSUPPORTED'),
    ('中秋晚上','LUNAR_DATE_UNSUPPORTED'),('明天早上','TIME_AMBIGUOUS'),('晚一点','TIME_AMBIGUOUS'),
    ('周末睡懒觉','TIME_AMBIGUOUS'),('假期早上','HOLIDAY_CALENDAR_REQUIRED'),
    ('每周一周末08:30','TIME_AMBIGUOUS'),('2026年5月1日周二08:30','TIME_AMBIGUOUS'),
    ('早上100:00','TIME_FORMAT_UNSUPPORTED'),('早上08:3','TIME_FORMAT_UNSUPPORTED'),('早上08:30:20','TIME_FORMAT_UNSUPPORTED'),
    ('下午1点在学校读书','TIME_FORMAT_UNSUPPORTED'),('早上十点散步','TIME_FORMAT_UNSUPPORTED'),('十点半在书房','TIME_FORMAT_UNSUPPORTED'),
    ('每周一次下午看书','TIME_AMBIGUOUS'),('每周三次下午跑步','TIME_AMBIGUOUS'),
])
def test_ambiguous_or_unsupported_times_fail_explicitly(text,code):
    with pytest.raises(ValueError,match=code): parse_time(text,STANDARD_SLOTS)


@pytest.mark.parametrize('text',['早上多吃一点','早上吃一点点东西','早上差一点迟到'])
def test_degree_words_are_not_clock_times(text):
    assert parse_time(text,STANDARD_SLOTS)==('early',{})


def test_exact_boundaries_custom_mapping_and_logical_day(tmp_path):
    custom=[{'id':'a','start':'00:00','end':'08:00'},{'id':'b','start':'08:00','end':'00:00'}]
    assert next(x for x in support(custom)['terms'] if x['term']=='早上')['issue_code']=='SLOT_MAPPING_AMBIGUOUS'
    with pytest.raises(ValueError,match='SLOT_MAPPING_AMBIGUOUS'): parse_time('早上',custom)
    assert parse_time('8:00',custom)==('b',{'at_minute':480})
    for clock,slot in [('00:00','late'),('05:30','early'),('09:00','forenoon'),('12:00','noon'),('14:30','afternoon'),('17:30','evening'),('19:30','night'),('23:59','night')]:
        assert parse_time(clock,STANDARD_SLOTS)[0]==slot
    world=load_world(tmp_path,'06:30在书房读书',boundary=420)
    source=RoleLifeEventSource(world);plan=world.plan_day('2026-11-13')
    assert not source.matured_events(now=datetime.fromisoformat('2026-11-13T07:01:00+08:00'),plan=plan)
    events=source.matured_events(now=datetime.fromisoformat('2026-11-14T06:30:00+08:00'),plan=plan)
    assert events[0].occurred_at=='2026-11-14T06:30:00+08:00'


def test_generic_profile_optional_culture_and_shiroha_content_guard(tmp_path):
    world=load_world(tmp_path,'08:30在书房读书')
    root=world.root
    (root/'mates.yaml').write_text(yaml.safe_dump({'mates':[{'id':'friend','name':'朋友','relation':'同班','anchors':['room'],'school':{'same_class':True},'reviewed':True,'encounterable':True,'provenance':'declared'}]},allow_unicode=True),encoding='utf-8')
    assert validate_world_directory(root,strict=True,profile='generic-v1')['valid']
    assert not validate_world_directory(root,strict=True,profile='shiroha-v1')['valid']
    culture={'anchor':{'month':2,'day':29},'periods':[{'id':'special','offset':[0,0]}],'activities':[{'id':'party','period':'special','place':'room','slots':['early'],'material':'聚会','share_value':0.5,'tier_floor':'acquaintance'}]}
    (root/'culture_festival.yaml').write_text(yaml.safe_dump(culture,allow_unicode=True),encoding='utf-8')
    loaded=RoleWorld.load('role',root=root.parent)
    assert loaded.plan_day('2027-02-28').entries[0].activity_id=='read'
    assert loaded.plan_day('2028-02-29').entries[0].activity_id=='party'
    for bad in ({'at_minute':True},{'weekdays':[1,1]},{'weekdays':[8]},{'date':'bad'},{'unknown':1},{'month_day':{'month':2,'day':30}}):
        row=yaml.safe_load((root/'activities.yaml').read_text(encoding='utf-8'));row['activities'][0]['when']=bad
        (root/'activities.yaml').write_text(yaml.safe_dump(row),encoding='utf-8')
        assert not validate_world_directory(root,strict=True,profile='generic-v1')['valid']


def test_shared_yaml_and_persona_preserve_unowned_bytes():
    from app.notebook_conversion import splice_yaml,base_files,TEMPLATE
    from stella.roles.notebook import CHAPTERS
    raw=b'# header\r\nschool:\r\n  grade: "kept" # exact\r\n  calendar: []\r\n  # follows calendar\r\n  note: untouched\r\n# next section\r\nplaces: []\r\n'
    result=splice_yaml(raw,{'calendar':[{'id':'holiday','month':11,'day':15}]},'customs_festivals',parent='school')
    assert result.startswith(b'# header\r\nschool:\r\n  grade: "kept" # exact\r\n')
    assert result.endswith(b'\r\n  # follows calendar\r\n  note: untouched\r\n# next section\r\nplaces: []\r\n')
    assert yaml.safe_load(result)['school']['calendar'][0]['day']==15
    chapters=dict.fromkeys(CHAPTERS,'');chapters.update(identity='new',personality_history='ignored')
    original=TEMPLATE.format(name='旧角色',identity='old',history='original history').replace('\n','\r\n').encode()
    result=base_files({'role_id':'role','name':'旧角色'},{'persona/prompt.txt':original},{'chapters':chapters},{'identity'},[],False)
    assert result['persona/prompt.txt'].endswith(b'\r\n\r\n## '+ '性格与过去'.encode()+b'\r\noriginal history\r\n')
