"""Explicit notebook apply: validate, convert, then one compensated commit."""
from __future__ import annotations
import asyncio
from copy import deepcopy
from datetime import datetime
import json
import time
from uuid import UUID
import anyio
from fastapi import HTTPException
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
from app.desktop import desktop_for, envelope
from app.role_registry import PACKAGE_FILE_LOCK, SHANGHAI, role_error
from app.role_notebook import CHAPTERS, PROMPT_VERSION, snapshot, accessible_record, check_versions, registry_for_request, digest, encode, invalid, problem, source_revision
from app import notebook_operations as ops
from app import notebook_conversion as conversion


def replay(record):
    if record['status']=='in_progress':
        return {'status':'in_progress','operation_id':record['operation_id'],'replayed':True,'retry_after_ms':1000}
    if time.time()-record['finished_at']>=86400: raise role_error(410,'NOTEBOOK_OPERATION_EXPIRED')
    if record['status']=='failed':
        raise role_error(record['http'],record['error']['code'],**record['error'].get('details',{}),operation_id=record['operation_id'],replayed=True)
    return {**record['result'],'replayed':True}

def begin(registry,role_id,payload):
    operation=str(UUID(payload.operation_id));clear=sorted(set(payload.clear_chapter_ids))
    if any(c not in CHAPTERS or c=='identity' for c in clear): raise role_error(422,'INVALID_INPUT')
    request_hash=digest({'notebook_version':payload.notebook_version,'source_revision':payload.source_revision,'clear_chapter_ids':clear})
    with PACKAGE_FILE_LOCK:
        accessible_record(registry,role_id)
        ops.maintain(registry)
        state=ops.read_state(registry);receipt=state['operations'].get(ops.key(role_id,operation))
        with registry.runtime.store.transaction() as tx:
            record=ops.get(tx,role_id,operation)
            if record or receipt:
                if (record or receipt)['request_hash']!=request_hash: raise role_error(409,'NOTEBOOK_OPERATION_CONFLICT')
                if not record or not receipt or any(record.get(k)!=receipt.get(k) for k in ('request_hash','generation','status','output_revision')) or record['generation']!=state['generation']:
                    raise role_error(409,'NOTEBOOK_OPERATION_STATE_DIVERGED')
                return None,replay(record)
            for row in tx.execute('SELECT payload_json FROM notebook_operations WHERE role_id=?',(role_id,)):
                if json.loads(row[0])['status']=='in_progress': raise role_error(409,'NOTEBOOK_APPLY_IN_PROGRESS')
        role,files,notebook=snapshot(registry,role_id)
        check_versions(role,files,notebook,payload,baseline=True)
        # 契约 §166：clear 只表达「空章清空运行设定」。非空章若被清空，
        # 基准会把未反映到运行文件的正文记成已应用。
        if notebook and any(notebook['chapters'][c].strip() for c in clear): raise role_error(422,'INVALID_INPUT')
        issues=[]
        if not notebook or not notebook['chapters']['identity'].strip(): issues.append(problem('identity','IDENTITY_REQUIRED',['identity']))
        from app.api.v1.routes.roles import _asset_png
        avatar=_asset_png(registry.runtime,role_id,'avatar')
        if avatar is None: issues.append(problem('identity','AVATAR_REQUIRED',['avatar']))
        if issues: raise invalid(issues)
        converted,defaults,new=conversion.conversion_set(files,notebook,clear)
        # B5 §7: world chapters written by the generation chain are a readable
        # view here; re-converting their summaries would downgrade the fields.
        managed=[c for c in CHAPTERS if c in converted and c in notebook.get('generation_managed',[])] if not new else []
        if managed: raise invalid([{'chapter_id':c,'code':'SOURCE_SECTION_UNMAPPABLE','message':'这一章由角色生成链管理，请回到生成链对应步骤修改','missing_fields':[]} for c in managed])
        record={'role_id':role_id,'operation_id':operation,'request_hash':request_hash,'input_notebook_version':payload.notebook_version,'input_source_revision':payload.source_revision,'generation':state['generation'],'status':'in_progress','created_at':time.time()}
        with registry.runtime.store.transaction() as tx: ops.put(tx,record)
        try:
            ops.receipt(registry,record)
        except (OSError,HTTPException):
            # Registration precedes model work. Persist a terminal failure even
            # when the external receipt storage remains unavailable, so a new
            # ID can proceed and this ID can never consume the model twice.
            try: fail(registry,record,role_error(409,'NOTEBOOK_APPLY_INTERRUPTED'))
            except (OSError,HTTPException): pass
            raise role_error(409,'NOTEBOOK_APPLY_INTERRUPTED') from None
        return {'record':record,'role':role,'files':files,'notebook':notebook,'clear':clear,'converted':converted,'defaults':defaults,'new':new},None

def fail(registry,operation,exc):
    detail=exc.detail if isinstance(exc,HTTPException) and isinstance(exc.detail,dict) else {'code':'NOTEBOOK_APPLY_INTERRUPTED'}
    record={**operation,'status':'failed','http':exc.status_code if isinstance(exc,HTTPException) else 409,'error':{'code':detail['code'],'details':{k:v for k,v in detail.items() if k!='code'}},'finished_at':time.time()}
    with PACKAGE_FILE_LOCK:
        if registry._file_journal_path().exists(): return
        with registry.runtime.store.transaction() as tx:
            existing=ops.get(tx,operation['role_id'],operation['operation_id'])
            if existing and existing['status']=='completed': return
            ops.put(tx,record)
        ops.receipt(registry,record)

def validate_files(registry,role,files):
    from app.api.v1.routes.roles import _asset_png, _validate_stella_semantics, _strict_world_directory, _read_stella_archive, _archive_bytes
    from app.role_studio import _validate_document
    avatar=_asset_png(registry.runtime,role['role_id'],'avatar')
    if avatar is None: raise invalid([problem('identity','AVATAR_REQUIRED',['avatar'])])
    files=dict(files)
    texts=conversion.runtime_text(files)
    for kind,path in [('persona','persona/prompt.txt'),('speaking-style','persona/rules.yaml')]:
        if not _validate_document(kind,texts.get(path,''))['valid']: raise invalid([problem(None,'PACKAGE_INVALID')])
    if 'manifest.json' not in files:
        # Validation copy only: original legacy Python and world bytes remain intact.
        manifest={'stella_spec_version':'1.1.0','minimum_reader_version':'1.1.0','world_validation_profile':'shiroha-v1','role_id':role['role_id'],'name':role['name'],'version':role['version'],'author':role.get('author',''),'description':role.get('description',''),'created_at':datetime.now(SHANGHAI).isoformat()}
        checked={k:v for k,v in files.items() if not k.endswith('.py') and k!='wechat_persona_prompt.override.txt'}
        checked['manifest.json']=encode(manifest);checked['persona/prompt.txt']=texts['persona/prompt.txt'].encode();checked['persona/rules.yaml']=texts['persona/rules.yaml'].encode()
    else:
        checked=dict(files);manifest=json.loads(files['manifest.json'])
    if 'world/world.yaml' in files:
        world=conversion.load_yaml(files['world/world.yaml'])
        checked.setdefault('world/schedule.yaml',conversion.yaml_bytes({k:world[k] for k in ('timezone_name','day_boundary_minute','slot_definition','school','seasons','weather') if k in world}))
        checked.setdefault('world/places.yaml',conversion.yaml_bytes({'places':world.get('places',[])}))
    from app.api.v1.routes.roles import STELLA_REQUIRED_FILES, STELLA_OPTIONAL_FILES
    checked={k:v for k,v in checked.items() if k in STELLA_REQUIRED_FILES | STELLA_OPTIONAL_FILES}
    checked['assets/avatar.png']=avatar
    try:
        _read_stella_archive(_archive_bytes(checked))
        _validate_stella_semantics(manifest,checked)
    except HTTPException as exc:
        if exc.status_code==503: raise
        raise invalid([problem(None,'PACKAGE_INVALID')]) from None
    return files

def commit(registry,desktop,payload,context,files,provider):
    operation=context['record'];role_id=operation['role_id']
    with PACKAGE_FILE_LOCK,desktop.lock:
        role,current,notebook=snapshot(registry,role_id)
        check_versions(role,current,notebook,payload,baseline=True)
        if ops.read_state(registry)['generation']!=operation['generation']: raise role_error(409,'NOTEBOOK_OPERATION_STATE_DIVERGED')
        # The private candidate was fully validated before entering this lock.
        # Recheck mutable inputs only: snapshot/check_versions covers the role
        # and both versions; assets are excluded from source_revision, so their
        # current validity must still be checked here.
        from app.api.v1.routes.roles import _asset_png
        if _asset_png(registry.runtime,role_id,'avatar') is None:
            raise invalid([problem('identity','AVATAR_REQUIRED',['avatar'])])
        runtime_changed=[name for name in sorted(set(files)|set(current)) if name not in {'notebook.json','manifest.json'} and files.get(name)!=current.get(name)]
        revision=source_revision(files,role)
        if not context['converted'] and not context['clear']:
            result={'status':'completed','saved':True,'runtime_applied':False,'notebook_version':digest(notebook),'source_revision':revision,'pending_revision':None,'requires_restart':False,'changed_files':[],'converted_chapters':[],'preserved_chapters':list(CHAPTERS),'defaults_used':[],'operation_id':operation['operation_id'],'replayed':False,'unchanged':True}
            completed={**operation,'status':'completed','result':result,'output_revision':revision,'finished_at':time.time()}
            with registry.runtime.store.transaction() as tx:
                ops.put(tx,completed)
                ops.receipt(registry,completed)
            return result
        notebook=deepcopy(notebook)
        notebook['base_source_revision']=revision
        notebook['base_chapter_revisions']={c:digest(notebook['chapters'][c]) for c in CHAPTERS}
        notebook['last_application']={'chapter_revisions':dict(notebook['base_chapter_revisions']),'source_revision':revision,'conversion_version':'notebook-conversion-v1','prompt_version':PROMPT_VERSION,'provider_id':provider.provider_id if provider else None,'model':provider.model if provider else None,'applied_at':datetime.now(SHANGHAI).isoformat(),'operation_id':operation['operation_id']}
        files['notebook.json']=encode(notebook)
        pending=None
        with registry._transaction() as tx:
            if context['new']: role.update(package_available=True,package_path=str(registry._user_path(role_id)))
            registry._commit_files(tx,role,files)
            if runtime_changed: pending=desktop.mark_pending_restart('notebook',role_id,'角色笔记本',tx=tx)
            result={'status':'completed','saved':True,'runtime_applied':False,'notebook_version':digest(notebook),'source_revision':revision,'pending_revision':pending['revision'] if pending else None,'requires_restart':bool(runtime_changed and role['status']=='active'),'changed_files':runtime_changed,'converted_chapters':[c for c in CHAPTERS if c in context['converted']],'preserved_chapters':[c for c in CHAPTERS if c not in context['converted']],'defaults_used':context['defaults'],'operation_id':operation['operation_id'],'replayed':False,'unchanged':not runtime_changed}
            completed={**operation,'status':'completed','result':result,'output_revision':revision,'finished_at':time.time()}
            ops.put(tx,completed)
            # Persist before SQLite commit. A DB-only rollback is detected as divergence.
            ops.receipt(registry,completed)
        return result

async def apply(request,role_id,payload):
    from app.notebook_ai import structured,with_disconnect
    registry=await run_in_threadpool(registry_for_request,request)
    context,old=await run_in_threadpool(begin,registry,role_id,payload)
    if old is not None:
        response=envelope(request,old)
        return JSONResponse(response,status_code=202) if old['status']=='in_progress' else response
    async def work():
        operation=context['record']
        try:
            if not context['converted'] and not context['clear']:
                # Legacy rules/schedules may be valid for their reader but not
                # for newly generated N4 documents. A genuine no-op never runs
                # conversion or upgrades those unchanged runtime documents.
                task=asyncio.create_task(run_in_threadpool(commit,registry,desktop_for(request),payload,context,context['files'],None))
                try:
                    with anyio.CancelScope(shield=True): return await asyncio.shield(task)
                except asyncio.CancelledError:
                    with anyio.CancelScope(shield=True): return await task
            effective=deepcopy(context['notebook'])
            for chapter in context['clear']: effective['chapters'][chapter]=''
            files=conversion.base_files(context['role'],context['files'],effective,context['converted'],context['defaults'],context['new'])
            requested={c for c in context['converted'] if c in {'home_world','customs_festivals','daily_life','relationships'} and context['notebook']['chapters'][c] and c not in context['clear']}
            provider=None;result={}
            if requested:
                try: result,provider=await structured(request,conversion.messages(context['role'],context['notebook'],requested,files))
                except Exception as exc:
                    from app import role_ai
                    role_ai.log_ai_failure("notebook_ai_failed",exc,step="apply",provider_id=await run_in_threadpool(role_ai.active_provider_id,request.app))
                    raise
            if requested or set(context['clear']) & {'home_world','customs_festivals','daily_life','relationships'}:
                files=conversion.EvidenceConverter(context['notebook']['chapters'],files).convert(result,requested,context['clear'])
            if context['new']:
                world=conversion.load_yaml(files['world/world.yaml'])
                files['world/schedule.yaml']=conversion.yaml_bytes({k:world[k] for k in ('timezone_name','day_boundary_minute','slot_definition','school','seasons','weather')})
                files['world/places.yaml']=conversion.yaml_bytes({'places':world['places']})
            # Validation outside the commit lock, then repeat required checks at commit.
            await run_in_threadpool(validate_files,registry,context['role'],files)
            commit_task=asyncio.create_task(run_in_threadpool(commit,registry,desktop_for(request),payload,context,files,provider))
            try:
                with anyio.CancelScope(shield=True):
                    return await asyncio.shield(commit_task)
            except asyncio.CancelledError:
                with anyio.CancelScope(shield=True):
                    return await commit_task
        except BaseException as exc:
            with anyio.CancelScope(shield=True): await run_in_threadpool(fail,registry,operation,exc)
            raise
    return envelope(request,await with_disconnect(request,work))
