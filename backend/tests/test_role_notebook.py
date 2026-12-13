"""B4 HTTP contracts use isolated DB copies and fake upstreams only."""
from __future__ import annotations
import base64
import json
import shutil
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4
import httpx
import pytest
from fastapi.testclient import TestClient as Client
from app.main import create_app
from app.role_registry import RoleRegistryStore
from app.role_notebook import CHAPTERS
from stella.memory.store import MemoryStore
from test_role_registry_api import API_KEY
from test_role_drafts import create,avatar
from test_role_ai_stream import activate

@pytest.fixture
def env(tmp_path,migrated_memory_database):
    directory=tmp_path/'data';directory.mkdir()
    db=directory/'memory.sqlite3';shutil.copy2(migrated_memory_database('shiroha'),db)
    runtime=SimpleNamespace(data_dir=directory,config=SimpleNamespace(role_id='shiroha'))
    runtime.store=MemoryStore(db,default_role_id='shiroha').open()
    app=create_app(stella_service=SimpleNamespace(runtime=runtime),api_key=API_KEY,desktop_encryption_key=base64.urlsafe_b64encode(b'R'*32))
    with Client(app,base_url='http://127.0.0.1',headers={'X-API-Key':API_KEY}) as client:
        yield runtime,app,client
    runtime.store.close()

def get(client,role='wizard'):
    response=client.get(f'/api/v1/roles/{role}/notebook');assert response.status_code==200,response.text
    return response.json()['data']

def save(client,chapters,role='wizard'):
    current=get(client,role)
    response=client.put(f'/api/v1/roles/{role}/notebook',json={k:current[k] for k in ('notebook_version','source_revision')}|{'chapters':chapters})
    assert response.status_code==200,response.text
    return response.json()['data']

def apply(client,role='wizard',payload=None):
    current=get(client,role)
    payload=payload or {k:current[k] for k in ('notebook_version','source_revision')}|{'operation_id':str(uuid4())}
    return client.post(f'/api/v1/roles/{role}/notebook/apply',json=payload),payload

def fake(app,value,calls):
    def handler(request):
        calls.append(json.loads(request.content))
        return httpx.Response(200,json={'choices':[{'message':{'content':json.dumps(value,ensure_ascii=False)},'finish_reason':'stop'}]})
    app.state.role_ai_transport=httpx.MockTransport(handler)

def test_identity_only_apply_replay_and_export(env):
    runtime,app,client=env;create(client);avatar(client)
    before=RoleRegistryStore(runtime).package_files('wizard')
    current=get(client);assert current['notebook_version']=='absent'
    assert RoleRegistryStore(runtime).package_files('wizard')==before
    chapters=dict.fromkeys(CHAPTERS,'');chapters['identity']='她叫星见。'
    saved=save(client,chapters)
    assert saved['runtime_files_changed'] is False and not app.state.desktop.pending_restarts()
    response,payload=apply(client);assert response.status_code==200,response.text
    data=response.json()['data'];assert data['converted_chapters']==list(CHAPTERS) and not data['requires_restart']
    again,_=apply(client,payload=payload);assert again.status_code==200,again.text
    assert again.json()['data']['replayed']
    root=runtime.data_dir/'roles/wizard'
    from stella.roles import load_role_package
    from stella.proactive.world import RoleWorld
    prompt = load_role_package('wizard',override_path=root).build_prompt()
    assert prompt.startswith('你是')
    assert '。这里是微信，你在跟人聊天，不是在写东西。' in prompt
    assert not RoleWorld.load('wizard',root=root).plan_day('2026-11-13').entries
    assert client.post('/api/v1/roles/wizard/finalize').status_code==200
    exported=client.get('/api/v1/roles/wizard/export');assert exported.status_code==200,exported.text
    imported=client.post('/api/v1/roles/import?on_conflict=new_role',content=exported.content,headers={'Content-Type':'application/zip'})
    assert imported.status_code==201,imported.text
    imported_view=get(client,imported.json()['data']['role_id'])
    assert not imported_view['out_of_sync'] and not imported_view['unapplied_changes']
    assert imported_view['last_application']['imported_history']

def ev(chapters,chapter,text):
    start=chapters[chapter].index(text)
    return {'chapter_id':chapter,'start':start,'end':start+len(text),'quote':text}

def test_evidence_uses_unique_saved_quote_when_model_offsets_drift():
    from app.notebook_conversion import EvidenceConverter,neutral_world,yaml_bytes
    from fastapi import HTTPException

    chapters=dict.fromkeys(CHAPTERS,'')
    chapters['home_world']='前缀书房后缀'
    converter=EvidenceConverter(chapters,{'world/world.yaml':yaml_bytes(neutral_world('test'))})
    evidence={'chapter_id':'home_world','start':0,'end':2,'quote':'书房'}
    assert converter.evidence(evidence,'home_world')=='书房'
    assert evidence['start']==2 and evidence['end']==4

    for text,quote,chapter_id,start in (
        ('没有这个地点','书房','home_world',0),
        ('书房和书房','书房','home_world',1),
        ('aaa','aa','home_world',2),
        ('aaa','aa','home_world',True),
        ('书房','书房','daily_life',0),
    ):
        chapters['home_world']=text
        value={'chapter_id':chapter_id,'start':start,'end':len(quote),'quote':quote}
        with pytest.raises(HTTPException) as exc:
            converter.evidence(value,'home_world')
        assert any(issue['code']=='EVIDENCE_INVALID' for issue in exc.value.detail['issues'])


def test_repeated_quote_is_located_by_the_model_start():
    from app.notebook_conversion import EvidenceConverter,neutral_world,yaml_bytes
    from fastapi import HTTPException

    chapters=dict.fromkeys(CHAPTERS,'')
    chapters['home_world']='她住在码头边，每天傍晚去码头看船。'
    converter=EvidenceConverter(chapters,{'world/world.yaml':yaml_bytes(neutral_world('test'))})
    second=chapters['home_world'].index('码头',4)
    # Repeated quote and the start hits the second occurrence exactly: accepted.
    evidence={'chapter_id':'home_world','start':second,'end':second+5,'quote':'码头'}
    assert converter.evidence(evidence,'home_world')=='码头'
    assert evidence['start']==second and evidence['end']==second+2
    # Repeated quote but the start is off by one: we cannot tell which one, rejected.
    for start in (second+1,second-1):
        with pytest.raises(HTTPException) as exc:
            converter.evidence({'chapter_id':'home_world','start':start,'end':start+2,'quote':'码头'},'home_world')
        assert any(issue['code']=='EVIDENCE_INVALID' for issue in exc.value.detail['issues'])

def test_incremental_reverse_real_shiroha_and_versions(env):
    runtime,app,client=env;activate(app);calls=[]
    chapters=dict.fromkeys(CHAPTERS,'');chapters.update(identity='她叫白羽。',speaking_style='简短表达。')
    original=RoleRegistryStore(runtime).package_files('shiroha');fake(app,chapters,calls)
    before=get(client,'shiroha');versions={k:before[k] for k in ('notebook_version','source_revision')}
    reverse=client.post('/api/v1/roles/shiroha/notebook/reverse',json=versions)
    assert reverse.status_code==200,reverse.text
    assert get(client,'shiroha')['exists'] is False
    candidate=reverse.json()['data']
    accepted=client.post('/api/v1/roles/shiroha/notebook/accept-reverse',json=versions|{'candidate_token':candidate['candidate_token'],'chapters':chapters})
    assert accepted.status_code==200,accepted.text
    assert accepted.json()['data']['unapplied_changes'] is False
    assert client.post('/api/v1/roles/shiroha/notebook/accept-reverse',json=versions|{'candidate_token':candidate['candidate_token'],'chapters':chapters}).json()['error']['code']=='NOTEBOOK_CANDIDATE_USED'
    chapters['speaking_style']='保持自然；说短句。';save(client,chapters,'shiroha')
    result,payload=apply(client,'shiroha');assert result.status_code==200,result.text
    data=result.json()['data'];assert data['converted_chapters']==['speaking_style'] and len(data['preserved_chapters'])==6
    files=RoleRegistryStore(runtime).package_files('shiroha')
    assert all(files[k]==v for k,v in original.items())
    from stella.roles import load_role_package
    prompt=load_role_package('shiroha',override_path=runtime.data_dir/'roles/shiroha').build_prompt()
    expression=prompt.split('【角色表达规则】\n',1)[1].split('\n\n【当前场景】',1)[0]
    assert expression==chapters['speaking_style']
    assert len(calls)==1
    before_noop=RoleRegistryStore(runtime).package_files('shiroha')
    again,_=apply(client,'shiroha');assert again.status_code==200,again.text
    assert again.json()['data']['changed_files']==[] and again.json()['data']['converted_chapters']==[]
    assert RoleRegistryStore(runtime).package_files('shiroha')==before_noop
    # Advanced edit requires reverse, while completed retries precede stale checks.
    path=runtime.data_dir/'roles/shiroha/persona/rules.yaml';path.write_bytes(path.read_bytes()+b'\n')
    assert get(client,'shiroha')['out_of_sync']
    stale,_=apply(client,'shiroha');assert stale.json()['error']['code']=='NOTEBOOK_SOURCE_CHANGED'
    replayed,_=apply(client,'shiroha',payload);assert replayed.status_code==200

def test_evidence_apply_actual_world_when_and_atomic_rejection(env):
    runtime,app,client=env;create(client);avatar(client);activate(app)
    chapters=dict.fromkeys(CHAPTERS,'');chapters.update(identity='她叫星见。',home_world='住在书房。',daily_life='每周一、三08:30在书房读书')
    save(client,chapters);calls=[]
    output={'home_world':{'places':[ev(chapters,'home_world','书房')]},'daily_life':{'activities':[{'description':ev(chapters,'daily_life',chapters['daily_life']),'material':ev(chapters,'daily_life','读书'),'place':ev(chapters,'daily_life','书房')}]}}
    fake(app,output,calls);response,_=apply(client);assert response.status_code==200,response.text
    from stella.proactive.world import RoleWorld
    from stella.proactive.life_events import RoleLifeEventSource
    from datetime import datetime
    world=RoleWorld.load('wizard',root=runtime.data_dir/'roles/wizard',store=runtime.store)
    assert not world.plan_day('2026-11-10').entries
    plan=world.plan_day('2026-11-09');assert plan.entries[0].at_minute==510
    source=RoleLifeEventSource(world)
    assert world.state_at(datetime.fromisoformat('2026-11-09T08:29:59+08:00')).current_entry is None
    assert not source.matured_events(now=datetime.fromisoformat('2026-11-09T08:29:59+08:00'))
    assert source.matured_events(now=datetime.fromisoformat('2026-11-09T08:30:00+08:00'))[0].occurred_at=='2026-11-09T08:30:00+08:00'
    chapters['daily_life']='每周一08:30在书房看书';save(client,chapters)
    before=RoleRegistryStore(runtime).package_files('wizard')
    fake(app,{'daily_life':{'activities':[{'description':ev(chapters,'daily_life',chapters['daily_life']),'material':{'chapter_id':'daily_life','start':0,'end':2,'quote':'伪造'},'place':ev(chapters,'daily_life','书房')}]}},calls)
    failed,payload=apply(client);assert failed.status_code==422,failed.text
    assert failed.json()['error']['details']['issues'][0]['code']=='EVIDENCE_INVALID'
    assert RoleRegistryStore(runtime).package_files('wizard')==before
    replayed,_=apply(client,payload=payload);assert replayed.status_code==422 and len(calls)==2
    # fix_issues produces a candidate, then explicit user adoption/save/apply.
    current=get(client);replacement='每周一08:30在书房看书'
    app.state.role_ai_transport=httpx.MockTransport(lambda _:httpx.Response(200,json={'choices':[{'message':{'content':replacement},'finish_reason':'stop'}]}))
    candidate=client.post('/api/v1/roles/studio/ai-complete',json={k:current[k] for k in ('notebook_version','source_revision')}|{'role_id':'wizard','role_name':'星见','target_field':'notebook.daily_life','mode':'fix_issues','issue_codes':['EVIDENCE_INVALID'],'existing_text':chapters['daily_life']})
    assert candidate.status_code==200,candidate.text
    chapters['daily_life']=candidate.json()['data']['candidate_text'];save(client,chapters)
    fake(app,{'daily_life':{'activities':[{'description':ev(chapters,'daily_life',replacement),'material':ev(chapters,'daily_life','看书'),'place':ev(chapters,'daily_life','书房')}]}},calls)
    fixed,_=apply(client);assert fixed.status_code==200,fixed.text


def test_storage_isolation_corruption_and_reverse_lifetime(env,monkeypatch):
    from app import role_notebook
    runtime,app,client=env;create(client);create(client,'second')
    chapters=dict.fromkeys(CHAPTERS,'');chapters['identity']='仅属于第一个角色'
    saved=save(client,chapters);assert get(client,'second')['notebook_version']=='absent'
    old_versions={k:saved[k] for k in ('notebook_version','source_revision')}
    unchanged=client.put('/api/v1/roles/wizard/notebook',json=old_versions|{'chapters':chapters})
    assert unchanged.status_code==200 and unchanged.json()['data']['unchanged']
    invalids=[{**chapters,'unknown':'x'},{**chapters,'identity':'a'*20001},{**chapters,'identity':'a\x00b'}]
    for bad in invalids:
        response=client.put('/api/v1/roles/wizard/notebook',json=old_versions|{'chapters':bad})
        assert response.status_code==422 and response.json()['error']['code']=='NOTEBOOK_INVALID'
    assert client.get('/api/v1/roles/absent/notebook').status_code==404
    before=RoleRegistryStore(runtime).package_files('wizard')
    activate(app);calls=[];fake(app,chapters,calls)
    reverse=client.post('/api/v1/roles/wizard/notebook/reverse',json=old_versions).json()['data']
    request=old_versions|{'candidate_token':reverse['candidate_token'],'chapters':{**chapters,'speaking_style':'用户修改候选'}}
    foreign=client.post('/api/v1/roles/second/notebook/accept-reverse',json=request)
    assert foreign.status_code==410
    accepted=client.post('/api/v1/roles/wizard/notebook/accept-reverse',json=request)
    assert accepted.status_code==200 and accepted.json()['data']['unapplied_changes']
    current=get(client);versions={k:current[k] for k in old_versions}
    reverse=client.post('/api/v1/roles/wizard/notebook/reverse',json=versions).json()['data']
    app.state.notebook_candidates[reverse['candidate_token']]['expires']=0
    assert client.post('/api/v1/roles/wizard/notebook/accept-reverse',json=versions|{'candidate_token':reverse['candidate_token'],'chapters':chapters}).status_code==410
    path=runtime.data_dir/'roles/wizard/notebook.json';path.write_bytes(b'{broken')
    assert client.get('/api/v1/roles/wizard/notebook').json()['error']['code']=='NOTEBOOK_INVALID'
    response=client.put('/api/v1/roles/wizard/notebook',json=versions|{'chapters':chapters})
    assert response.status_code==422 and path.read_bytes()==b'{broken'
    assert not app.state.desktop.pending_restarts()


def test_all_chapters_modes_streams_and_parameter_whitelists(env):
    import asyncio
    from test_role_ai_stream import AsyncChunks,asgi_request,events,frame
    from app.notebook_ai import MODES
    runtime,app,client=env;create(client);activate(app)
    chapters=dict.fromkeys(CHAPTERS,'素材');save(client,chapters)
    # Legacy targets keep their original protocol: notebook-only fields fail before any upstream call.
    legacy_calls=[];fake(app,'unused',legacy_calls)
    for extra in ({'mode':'expand'},{'issue_codes':['X']},{'answers':[{'a':'b'}]},{'notebook_version':'absent'}):
        refused=client.post('/api/v1/roles/studio/ai-complete',json={'role_name':'x','target_field':'description'}|extra)
        assert refused.status_code==422 and refused.json()['error']['code']=='INVALID_INPUT',refused.text
    assert legacy_calls==[]
    before=RoleRegistryStore(runtime).package_files('wizard');calls=[]
    for chapter in CHAPTERS:
        for mode in MODES:
            current=get(client)
            payload={k:current[k] for k in ('notebook_version','source_revision')}|{'role_id':'wizard','role_name':'用户伪造名字','target_field':'notebook.'+chapter,'existing_text':'本章未保存草稿','mode':mode,'stream':True}
            if mode=='answer_questions': payload['answers']=[{'question_id':chapter+'.q1','answer':'用户回答'}]
            if mode=='fix_issues': payload['issue_codes']=['EVIDENCE_REQUIRED']
            stream=AsyncChunks([frame('完整候选'),b'data: [DONE]\n\n'])
            def handler(request):
                calls.append(json.loads(request.content))
                return httpx.Response(200,headers={'content-type':'text/event-stream'},stream=stream)
            app.state.role_ai_transport=httpx.MockTransport(handler)
            status,raw=asyncio.run(asgi_request(app,payload))
            parsed=events(raw);assert status==200 and parsed[-1][0]=='done',raw
            done=parsed[-1][1];assert done['mode']==mode and done['chapter_id']==chapter and not done['saved']
            assert MODES[mode] in calls[-1]['messages'][0]['content']
            assert '用户伪造名字' not in json.dumps(calls[-1]) and stream.closed
    assert RoleRegistryStore(runtime).package_files('wizard')==before and len(calls)==28
    base={k:current[k] for k in ('notebook_version','source_revision')}|{'role_id':'wizard','role_name':'角色','target_field':'notebook.identity','mode':'polish'}
    for extra in ({'mode':'invalid'},{'mode':'fix_issues','issue_codes':[]},{'mode':'fix_issues','issue_codes':['TIME_AMBIGUOUS']},{'issue_codes':['EVIDENCE_REQUIRED']},{'answers':[]},{'mode':'answer_questions','answers':[{'question_id':'daily_life.q1','answer':'x'}]},{'mode':'answer_questions','answers':[{'question_id':'identity.q1','answer':'a'}]*2}):
        response=client.post('/api/v1/roles/studio/ai-complete',json=base|extra)
        assert response.status_code==422,response.text
    assert len(calls)==28


def test_operations_running_conflict_expiry_crash_and_restore(env):
    from app import notebook_operations as ops
    from app.notebook_apply import begin
    from app.role_notebook import NotebookApply
    runtime,app,client=env;create(client);avatar(client)
    chapters=dict.fromkeys(CHAPTERS,'');chapters['identity']='她叫星见。';save(client,chapters)
    registry=RoleRegistryStore(runtime);current=get(client)
    payload={k:current[k] for k in ('notebook_version','source_revision')}|{'operation_id':str(uuid4())}
    ctx,_=begin(registry,'wizard',NotebookApply(**payload))
    running,_=apply(client,payload=payload);assert running.status_code==202,running.text
    competing,_=apply(client);assert competing.json()['error']['code']=='NOTEBOOK_APPLY_IN_PROGRESS'
    conflicting,_=apply(client,payload=payload|{'clear_chapter_ids':['daily_life']})
    assert conflicting.json()['error']['code']=='NOTEBOOK_OPERATION_CONFLICT'
    ops.recover(registry)
    recovered,_=apply(client,payload=payload);assert recovered.json()['error']['code']=='NOTEBOOK_APPLY_INTERRUPTED'
    success,done_payload=apply(client);assert success.status_code==200,success.text
    with runtime.store.transaction() as tx:
        completed=ops.get(tx,'wizard',done_payload['operation_id'])
        expired=dict(completed,finished_at=0);ops.put(tx,expired)
    ops.receipt(registry,expired)
    expired_response,_=apply(client,payload=done_payload);assert expired_response.status_code==410
    with runtime.store.transaction() as tx:
        tombstone=ops.get(tx,'wizard',done_payload['operation_id'])
    assert tombstone['status']=='expired' and 'result' not in tombstone and 'error' not in tombstone
    # A database-only rollback cannot overwrite a completed file receipt at startup.
    with runtime.store.transaction() as tx:
        rolled_back=dict(completed,status='in_progress');rolled_back.pop('output_revision');ops.put(tx,rolled_back)
    ops.receipt(registry,completed);ops.recover(registry)
    diverged,_=apply(client,payload=done_payload);assert diverged.json()['error']['code']=='NOTEBOOK_OPERATION_STATE_DIVERGED'
    assert ops.read_state(registry)['operations'][ops.key('wizard',done_payload['operation_id'])]['status']=='completed'
    fresh,_=apply(client);assert fresh.status_code==200
    ops.advance_generation(registry)
    restored,_=apply(client,payload=done_payload);assert restored.json()['error']['code']=='NOTEBOOK_OPERATION_STATE_DIVERGED'


def test_short_timeout_cancellation_and_write_failure_are_atomic(env,monkeypatch):
    import asyncio
    from app.notebook_apply import apply as execute
    from app.role_notebook import NotebookApply
    from starlette.requests import Request
    from test_role_ai_stream import AsyncChunks
    runtime,app,client=env;create(client);avatar(client);activate(app)
    chapters=dict.fromkeys(CHAPTERS,'');chapters.update(identity='她叫星见。',home_world='住在书房。');save(client,chapters)
    before=RoleRegistryStore(runtime).package_files('wizard');pending=app.state.desktop.pending_restarts();calls=[]
    stream=AsyncChunks([b' '],repeat=True,interval=0.01)
    def handler(request):
        calls.append(1);return httpx.Response(200,stream=stream)
    app.state.role_ai_transport=httpx.MockTransport(handler);app.state.role_ai_timeout_seconds=0.03
    response,payload=apply(client);assert response.status_code==504 and stream.closed
    assert RoleRegistryStore(runtime).package_files('wizard')==before and app.state.desktop.pending_restarts()==pending
    replayed,_=apply(client,payload=payload);assert replayed.status_code==504 and len(calls)==1
    # Disconnect while upstream is running; the cancelled operation becomes terminal.
    app.state.role_ai_timeout_seconds=90;stream=AsyncChunks([],hang=True)
    current=get(client);cancel_payload={k:current[k] for k in ('notebook_version','source_revision')}|{'operation_id':str(uuid4())}
    async def scenario():
        async def receive():
            while not stream.started: await asyncio.sleep(0.001)
            return {'type':'http.disconnect'}
        req=Request({'type':'http','app':app,'method':'POST','path':'/','headers':[]},receive)
        with pytest.raises(Exception) as exc: await execute(req,'wizard',NotebookApply(**cancel_payload))
        assert exc.value.status_code==409
    asyncio.run(scenario());assert stream.closed
    cancelled,_=apply(client,payload=cancel_payload);assert cancelled.json()['error']['code']=='NOTEBOOK_APPLY_INTERRUPTED'
    chapters['home_world']='';save(client,chapters);before=RoleRegistryStore(runtime).package_files('wizard')
    original=RoleRegistryStore._commit_files
    def broken(self,tx,record,files):
        original(self,tx,record,files);raise OSError('synthetic post-replacement failure')
    monkeypatch.setattr(RoleRegistryStore,'_commit_files',broken)
    with pytest.raises(OSError): apply(client)
    assert RoleRegistryStore(runtime).package_files('wizard')==before and app.state.desktop.pending_restarts()==pending


def test_package_versions_rename_baselines_and_invalid_evidence_aggregate(env):
    import io,zipfile
    runtime,app,client=env;create(client);avatar(client)
    chapters=dict.fromkeys(CHAPTERS,'');chapters['identity']='她叫星见。';save(client,chapters)
    response,_=apply(client);assert response.status_code==200
    assert client.post('/api/v1/roles/wizard/finalize').status_code==200
    raw=client.get('/api/v1/roles/wizard/export').content
    with zipfile.ZipFile(io.BytesIO(raw)) as z: files={n:z.read(n) for n in z.namelist()}
    from app.api.v1.routes.roles import _archive_bytes
    for suffix in ('.sor','.stella'):
        response=client.post('/api/v1/roles/import?on_conflict=new_role',files={'file':('role'+suffix,raw,'application/zip')})
        assert response.status_code==201,response.text
        assert not get(client,response.json()['data']['role_id'])['out_of_sync']
    for malformed in (b'world_id: role\nunknown: true\n',b'world_id: role\nconstraints: &cycle [*cycle]\n',b'world_id: role\nconstraints: '+b'['*110+b'0'+b']'*110+b'\n'):
        bad=files|{'world/world.yaml':malformed}
        response=client.post('/api/v1/roles/import?on_conflict=new_role',content=_archive_bytes(bad),headers={'Content-Type':'application/zip'})
        assert response.status_code==422 and response.json()['error']['code']=='ROLE_PACKAGE_INVALID',response.text
    files['persona/prompt.txt']+=b'\nAdvanced text.'
    response=client.post('/api/v1/roles/import?on_conflict=new_role',content=_archive_bytes(files),headers={'Content-Type':'application/zip'})
    assert response.status_code==201 and get(client,response.json()['data']['role_id'])['out_of_sync']
    manifest=json.loads(files['manifest.json'])
    for patch in ({'stella_spec_version':'9.0.0'},{'minimum_reader_version':'9.0.0'}):
        bad={**files,'manifest.json':json.dumps(manifest|patch).encode()}
        response=client.post('/api/v1/roles/import',content=_archive_bytes(bad),headers={'Content-Type':'application/zip'})
        assert response.json()['error']['code']=='ROLE_PACKAGE_VERSION_UNSUPPORTED'
    notebook=json.loads(files['notebook.json']);notebook['schema_version']=2
    response=client.post('/api/v1/roles/import',content=_archive_bytes(files|{'notebook.json':json.dumps(notebook).encode()}),headers={'Content-Type':'application/zip'})
    assert response.json()['error']['code']=='NOTEBOOK_VERSION_UNSUPPORTED'
    from app.notebook_conversion import EvidenceConverter,neutral_world,yaml_bytes
    from fastapi import HTTPException
    converter=EvidenceConverter(dict.fromkeys(CHAPTERS,'saved'),{'world/world.yaml':yaml_bytes(neutral_world('test'))})
    with pytest.raises(HTTPException) as exc:
        converter.convert({'home_world':{'places':[{'source_file':'foreign','field_path':'name','source_revision':'fake'}]},'relationships':{'people':[{'name':None,'relation':None,'anchors':[]}]}},{'home_world','relationships'},[])
    assert {i['chapter_id'] for i in exc.value.detail['issues']}=={'home_world','relationships'}


def test_stream_secret_fragments_conflicts_and_disconnect(env,caplog):
    import asyncio,logging
    from test_role_ai_stream import AsyncChunks,asgi_request,events,frame,SECRET
    runtime,app,client=env;create(client);activate(app)
    chapters=dict.fromkeys(CHAPTERS,'');chapters['identity']='她叫星见。';save(client,chapters)
    current=get(client);payload={k:current[k] for k in ('notebook_version','source_revision')}|{'role_id':'wizard','role_name':'角色','target_field':'notebook.identity','mode':'polish','stream':True}
    stream=AsyncChunks([frame(SECRET[:9]),frame(SECRET[9:]),b'data: [DONE]\n\n'])
    app.state.role_ai_transport=httpx.MockTransport(lambda _:httpx.Response(200,headers={'content-type':'text/event-stream','x-secret':SECRET},stream=stream,extensions={'reason_phrase':SECRET.encode()}))
    with caplog.at_level(logging.DEBUG): status,raw=asyncio.run(asgi_request(app,payload))
    assert status==200 and [x[0] for x in events(raw)]==['error']
    assert SECRET not in raw.decode() and SECRET not in caplog.text and stream.closed
    # The upstream ends only after the source file has changed. The client's on_delta hook
    # runs concurrently with the server's generator (the body is relayed through middleware
    # in another task), so without this gate the server could read [DONE], validate the
    # candidate and send `done` before the change: the intermittent failure fixed in K28.
    changed=None
    class GatedChunks(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield frame('用户候选')
            await changed.wait()
            yield b'data: [DONE]\n\n'
    stream=GatedChunks()
    app.state.role_ai_transport=httpx.MockTransport(lambda _:httpx.Response(200,headers={'content-type':'text/event-stream'},stream=stream))
    async def change_source():
        await asyncio.to_thread((runtime.data_dir/'roles/wizard/persona/prompt.txt').write_text,'高级编辑',encoding='utf-8')
        changed.set()
    async def run_gated():
        nonlocal changed
        changed=asyncio.Event()
        return await asgi_request(app,payload,on_delta=change_source)
    status,raw=asyncio.run(run_gated())
    assert events(raw)[-1][0]=='error' and events(raw)[-1][1]['error']['code']=='NOTEBOOK_SOURCE_CHANGED'
    assert not any(name=='done' for name,_ in events(raw))
    current=get(client);payload.update({k:current[k] for k in ('notebook_version','source_revision')})
    stream=AsyncChunks([frame('preview')],hang=True)
    status,raw=asyncio.run(asgi_request(app,payload,disconnect_on_delta=True))
    assert stream.closed and b'event: done' not in raw


def test_invalid_history_shapes_are_safe_422(env):
    runtime,app,client=env;create(client);avatar(client)
    chapters=dict.fromkeys(CHAPTERS,'');chapters['identity']='她叫星见。';save(client,chapters);response,_=apply(client)
    assert response.status_code==200
    path=runtime.data_dir/'roles/wizard/notebook.json';value=json.loads(path.read_bytes())
    for patch in ({'operation_id':1},{'operation_id':None},{'chapter_revisions':list(CHAPTERS)},{'chapter_revisions':None},{'applied_at':False}):
        broken={**value,'last_application':value['last_application']|patch};path.write_text(json.dumps(broken),encoding='utf-8')
        result=client.get('/api/v1/roles/wizard/notebook')
        assert result.status_code==422 and result.json()['error']['code']=='NOTEBOOK_INVALID'


def test_all_world_chapters_dependencies_clear_and_roundtrip(env):
    import io,zipfile,yaml
    from stella.proactive.world import RoleWorld
    from app.notebook_conversion import NEUTRAL_RULES,EMPTY_HISTORY
    runtime,app,client=env;create(client);avatar(client);activate(app)
    chapters=dict.fromkeys(CHAPTERS,'');chapters.update(identity='她叫星见。',personality_history='喜欢安静。',speaking_style='简短。',home_world='书房和厨房',customs_festivals='读书节在11月14日，11月14日早上在书房读书；假期11月15日',daily_life='工作日08:30在书房读书；假期08:30在厨房写字',relationships='小明是同班朋友，常在书房')
    def evidence(c,t): return ev(chapters,c,t)
    def act(c,description,material,place_name):
        start=chapters[c].index(place_name,chapters[c].index(description))
        return {'description':evidence(c,description),'material':evidence(c,material),'place':evidence(c,place_name)|{'start':start,'end':start+len(place_name)}}
    output={'home_world':{'places':[evidence('home_world','书房'),evidence('home_world','厨房')]},'customs_festivals':{'festivals':[{'name':evidence('customs_festivals','读书节'),'date':evidence('customs_festivals','11月14日早上'),'activities':[act('customs_festivals','11月14日早上在书房读书','在书房读书','书房')]}],'holidays':[evidence('customs_festivals','11月15日')]},'daily_life':{'activities':[act('daily_life','工作日08:30在书房读书','在书房读书','书房'),act('daily_life','假期08:30在厨房写字','在厨房写字','厨房')]},'relationships':{'people':[{'name':evidence('relationships','小明'),'relation':evidence('relationships','同班朋友'),'anchors':[evidence('relationships','书房')],'same_class':evidence('relationships','同班')}]}}
    save(client,chapters);calls=[];fake(app,output,calls)
    response,_=apply(client);assert response.status_code==200,response.text
    root=runtime.data_dir/'roles/wizard';world=RoleWorld.load('wizard',root=root)
    assert len(world.data['slot_definition'])==7
    assert world.plan_day('2026-11-14').entries and world.plan_day('2026-11-15').entries
    assert all(e.slot!='all_day' for d in ('2026-11-14','2026-11-15') for e in world.plan_day(d).entries)
    # Clearing a non-empty chapter would record unreflected text as applied.
    current=get(client);before=RoleRegistryStore(runtime).package_files('wizard')
    refused,_=apply(client,payload={k:current[k] for k in ('notebook_version','source_revision')}|{'operation_id':str(uuid4()),'clear_chapter_ids':['speaking_style']})
    assert refused.status_code==422 and refused.json()['error']['code']=='INVALID_INPUT'
    assert RoleRegistryStore(runtime).package_files('wizard')==before
    chapters.update(speaking_style='',personality_history='');save(client,chapters)
    current=get(client);cleared,_=apply(client,payload={k:current[k] for k in ('notebook_version','source_revision')}|{'operation_id':str(uuid4()),'clear_chapter_ids':['speaking_style','personality_history']})
    assert cleared.status_code==200,cleared.text
    assert not get(client)['unapplied_changes']
    assert yaml.safe_load((root/'persona/rules.yaml').read_bytes())['rules']==NEUTRAL_RULES
    assert EMPTY_HISTORY in (root/'persona/prompt.txt').read_text(encoding='utf-8')
    current=get(client);before=RoleRegistryStore(runtime).package_files('wizard')
    missing,_=apply(client,payload={k:current[k] for k in ('notebook_version','source_revision')}|{'operation_id':str(uuid4()),'clear_chapter_ids':['home_world']})
    assert missing.status_code==422 and RoleRegistryStore(runtime).package_files('wizard')==before
    chapters['identity']='她叫星见，还没有应用的身份修改。';save(client,chapters)
    assert client.post('/api/v1/roles/wizard/finalize').status_code==200
    raw=client.get('/api/v1/roles/wizard/export').content
    with zipfile.ZipFile(io.BytesIO(raw)) as archive: assert yaml.safe_load(archive.read('persona/rules.yaml'))['rules']==NEUTRAL_RULES
    imported=client.post('/api/v1/roles/import?on_conflict=new_role',content=raw,headers={'Content-Type':'application/zip'})
    assert imported.status_code==201,imported.text
    view=get(client,imported.json()['data']['role_id']);assert view['unapplied_changes'] and not view['out_of_sync'] and view['chapters']==chapters


def test_access_matrix_legacy_draft_and_restore_generation(env):
    from app import notebook_operations as ops
    from app.notebook_apply import begin
    from app.role_notebook import NotebookApply
    runtime,app,client=env;registry=RoleRegistryStore(runtime);registry.ensure_migrated()
    with runtime.store.transaction() as tx: registry._save(tx,registry._value({'role_id':'wizard','name':'遗留'},'created','draft',None,package_available=False))
    chapters=dict.fromkeys(CHAPTERS,'');chapters['identity']='只保存笔记';save(client,chapters)
    assert get(client)['chapters']==chapters
    assert not registry._require_record('wizard')['package_available']
    assert set(p.name for p in (runtime.data_dir/'roles/wizard').iterdir())=={'notebook.json'}
    current=get(client);versions={k:current[k] for k in ('notebook_version','source_revision')}
    for role,code in [('unknown','ROLE_NOT_FOUND'),('BAD','INVALID_INPUT')]:
        response=client.post(f'/api/v1/roles/{role}/notebook/accept-reverse',json=versions|{'candidate_token':'arbitrary','chapters':chapters})
        assert response.json()['error']['code']==code,response.text
    with runtime.store.transaction() as tx:
        record=registry._read(tx,'wizard');record.update(status='retained',package_available=False);registry._save(tx,record)
    for suffix,payload in [('',None),('/reverse',versions),('/accept-reverse',versions|{'candidate_token':'arbitrary','chapters':chapters}),('/apply',versions|{'operation_id':str(uuid4())})]:
        response=client.get('/api/v1/roles/wizard/notebook') if payload is None else client.post('/api/v1/roles/wizard/notebook'+suffix,json=payload)
        assert response.status_code==409 and response.json()['error']['code']=='ROLE_RETAINED_CANNOT_ACTIVATE'
    create(client,'fresh');avatar(client,'fresh');chapters['identity']='新角色';save(client,chapters,'fresh')
    current=get(client,'fresh');payload={k:current[k] for k in ('notebook_version','source_revision')}|{'operation_id':str(uuid4())}
    begin(registry,'fresh',NotebookApply(**payload));ops.advance_generation(registry)
    response,_=apply(client,'fresh');assert response.status_code==200,response.text
    stale,_=apply(client,'fresh',payload);assert stale.json()['error']['code']=='NOTEBOOK_OPERATION_STATE_DIVERGED'
    with runtime.store.transaction() as tx:
        record=registry._read(tx,'fresh');record['status']='blocked';registry._save(tx,record)
    chapters['identity']='被阻止的角色仍可安全改笔记';save(client,chapters,'fresh')
    assert get(client,'fresh')['chapters']==chapters


def test_blocked_malformed_world_keeps_notebook_readable_and_editable(env):
    runtime,app,client=env;create(client)
    registry=RoleRegistryStore(runtime)
    with runtime.store.transaction() as tx:
        record=registry._read(tx,'wizard');record['status']='blocked';registry._save(tx,record)
    root=runtime.data_dir/'roles/wizard'
    chapters=dict.fromkeys(CHAPTERS,'');chapters['identity']='仍可编辑'
    for content in ('- malformed\n','slot_definition: [1]\n','slot_definition: [{id: x, start: bad, end: null}]\n'):
        (root/'world/world.yaml').write_text(content,encoding='utf-8')
        view=get(client)
        for definition in view['chapter_definitions']:
            if 'time_support' in definition:
                assert all(t['slot_id'] is None and t['issue_code']=='SLOT_MAPPING_AMBIGUOUS' for t in definition['time_support']['terms'])
        assert save(client,chapters)['chapters']==chapters


def test_initial_receipt_failure_is_terminal_and_new_id_can_continue(env,monkeypatch):
    from app import notebook_operations as ops
    runtime,app,client=env;create(client);avatar(client)
    chapters=dict.fromkeys(CHAPTERS,'');chapters['identity']='她叫星见。';save(client,chapters)
    original=ops.receipt;calls=[]
    def once(registry,record):
        calls.append(record['status'])
        if len(calls)==1: raise OSError('synthetic initial receipt write failure')
        return original(registry,record)
    monkeypatch.setattr(ops,'receipt',once)
    before=RoleRegistryStore(runtime).package_files('wizard')
    response,payload=apply(client);assert response.status_code==409 and response.json()['error']['code']=='NOTEBOOK_APPLY_INTERRUPTED'
    replayed,_=apply(client,payload=payload);assert replayed.status_code==409 and replayed.json()['error']['details']['replayed']
    assert RoleRegistryStore(runtime).package_files('wizard')==before
    result,_=apply(client);assert result.status_code==200,result.text


def test_legacy_data_save_preserves_loader_and_noop_skips_n4(env):
    from test_role_registry_api import archive,package_files
    from stella.roles import load_role_package
    from stella.proactive.world import RoleWorld
    runtime,app,client=env;files=package_files('legacy-notebook')
    files['persona/rules.yaml']=b'rules: []\ntone: quiet\n'
    response=client.post('/api/v1/roles/import',content=archive(files=files),headers={'Content-Type':'application/zip'})
    assert response.status_code==201,response.text
    root=runtime.data_dir/'roles/legacy-notebook'
    # Historical local directories carry only four display fields plus locale.
    manifest=json.loads((root/'manifest.json').read_text(encoding='utf-8'))
    (root/'manifest.json').write_text(json.dumps({k:manifest[k] for k in ('stella_spec_version','role_id','name','version')}|{'locale':'zh-CN'}),encoding='utf-8')
    before_prompt=load_role_package('legacy-notebook',override_path=root).build_prompt()
    before_world=RoleWorld.load('legacy-notebook',root=root)
    chapters=dict.fromkeys(CHAPTERS,'');chapters['identity']='她叫星见。'
    save(client,chapters,'legacy-notebook')
    upgraded=json.loads((root/'manifest.json').read_text(encoding='utf-8'))
    assert upgraded['stella_spec_version']=='1.1.0' and 'locale' not in upgraded and {'author','description','created_at'}<=set(upgraded)
    assert load_role_package('legacy-notebook',override_path=root).build_prompt()==before_prompt
    after_world=RoleWorld.load('legacy-notebook',root=root)
    assert after_world.data==before_world.data and after_world.plan_day('2026-11-13')==before_world.plan_day('2026-11-13')
    activate(app);calls=[];fake(app,chapters,calls)
    current=get(client,'legacy-notebook');versions={k:current[k] for k in ('notebook_version','source_revision')}
    reversed_=client.post('/api/v1/roles/legacy-notebook/notebook/reverse',json=versions);assert reversed_.status_code==200,reversed_.text
    token=reversed_.json()['data']['candidate_token']
    assert client.post('/api/v1/roles/legacy-notebook/notebook/accept-reverse',json=versions|{'candidate_token':token,'chapters':chapters}).status_code==200
    before=RoleRegistryStore(runtime).package_files('legacy-notebook')
    result,payload=apply(client,'legacy-notebook');assert result.status_code==200,result.text
    assert result.json()['data']['unchanged'] and result.json()['data']['converted_chapters']==[]
    assert RoleRegistryStore(runtime).package_files('legacy-notebook')==before and len(calls)==1
    assert apply(client,'legacy-notebook',payload)[0].json()['data']['replayed']


def test_two_real_app_lifespans_recover_in_progress(tmp_path,migrated_memory_database):
    from app.notebook_apply import begin
    from app.role_notebook import NotebookApply
    directory=tmp_path/'restart';directory.mkdir();db=directory/'memory.sqlite3'
    shutil.copy2(migrated_memory_database('shiroha'),db)
    runtime=SimpleNamespace(data_dir=directory,config=SimpleNamespace(role_id='shiroha'),store=MemoryStore(db,default_role_id='shiroha').open())
    def application(): return create_app(stella_service=SimpleNamespace(runtime=runtime),api_key=API_KEY,desktop_encryption_key=base64.urlsafe_b64encode(b'R'*32))
    try:
        with Client(application(),base_url='http://127.0.0.1',headers={'X-API-Key':API_KEY}) as client:
            create(client);avatar(client);chapters=dict.fromkeys(CHAPTERS,'');chapters['identity']='她叫星见。';save(client,chapters)
            current=get(client);payload={k:current[k] for k in ('notebook_version','source_revision')}|{'operation_id':str(uuid4())}
            begin(RoleRegistryStore(runtime),'wizard',NotebookApply(**payload))
        runtime.store.close();runtime.store=MemoryStore(db,default_role_id='shiroha').open()
        with Client(application(),base_url='http://127.0.0.1',headers={'X-API-Key':API_KEY}) as client:
            old,_=apply(client,payload=payload)
            assert old.status_code==409 and old.json()['error']['code']=='NOTEBOOK_APPLY_INTERRUPTED'
            fresh,_=apply(client);assert fresh.status_code==200,fresh.text
    finally: runtime.store.close()
