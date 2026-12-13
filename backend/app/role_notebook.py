"""Role notebook storage. Reading/editing never loads a model or changes pending."""
from __future__ import annotations
import json
import re
import secrets
import time
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path
from threading import RLock

import yaml
from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from app.desktop import envelope
from app.role_registry import PACKAGE_FILE_LOCK, SHANGHAI, role_error
from app.notebook_time import support
from stella.roles.notebook import CHAPTERS, digest, validate_chapters, validate_notebook, valid_text
from stella.roles.yaml_support import safe_load as load_yaml

PROMPT_VERSION = "notebook-v1"
TITLES = ("她是谁","性格与过去","说话方式","她生活的地方","风俗与节日","一天怎么过","身边的人")
QUESTIONS = (
    ("她叫什么？","她如何介绍自己？","她与对话者是什么关系？"),
    ("她在意什么？","有什么明确的过去？","哪些事不应替她编造？"),
    ("她说话长还是短？","常用什么称呼？","有哪些禁用表达？"),
    ("她住在哪里？","常去哪里？","这些地点是什么关系？"),
    ("有哪些习俗？","节日在什么时候？","她如何参与？"),
    ("何时起床休息？","平日有什么固定安排？","何时有空？"),
    ("有哪些人？","彼此怎么称呼？","通常在哪里遇到？"),
)
COMMON_CODES = ("EVIDENCE_REQUIRED", "EVIDENCE_INVALID")
TIME_CODES = ("TIME_AMBIGUOUS","TIME_FORMAT_UNSUPPORTED","SLOT_MAPPING_AMBIGUOUS","HOLIDAY_CALENDAR_REQUIRED","LUNAR_DATE_UNSUPPORTED")
ISSUE_CODES = {c: COMMON_CODES for c in CHAPTERS}
ISSUE_CODES.update(identity=("IDENTITY_REQUIRED",*COMMON_CODES), home_world=("PLACE_REFERENCE_MISSING",*COMMON_CODES), customs_festivals=(*TIME_CODES,"PLACE_REFERENCE_MISSING","PERSON_REFERENCE_MISSING",*COMMON_CODES), daily_life=(*TIME_CODES,"PLACE_REFERENCE_MISSING",*COMMON_CODES), relationships=("PLACE_REFERENCE_MISSING","PERSON_REFERENCE_MISSING",*COMMON_CODES))
ISSUE_MESSAGES = {
 "IDENTITY_REQUIRED":"请先写下她是谁", "AVATAR_REQUIRED":"请上传一张有效头像",
 "EVIDENCE_REQUIRED":"转换内容缺少已保存笔记的来源", "EVIDENCE_INVALID":"转换内容与已保存笔记的来源不一致",
 "TIME_AMBIGUOUS":"请补充明确的时段或时刻", "TIME_FORMAT_UNSUPPORTED":"请使用有效的公历日期或 00:00–23:59 时刻",
 "SLOT_MAPPING_AMBIGUOUS":"这个时段跨越角色现有安排，请提供具体时刻", "HOLIDAY_CALENDAR_REQUIRED":"请先提供角色自己的假期日期",
 "LUNAR_DATE_UNSUPPORTED":"暂不支持农历换算，请提供明确公历日期", "PLACE_REFERENCE_MISSING":"活动或人物引用了未定义的地点，请补充她生活的地方",
 "PERSON_REFERENCE_MISSING":"设定引用了未定义的人物，请补充身边的人", "SOURCE_SECTION_UNMAPPABLE":"无法无损定位原设定片段，请使用高级编辑器修改",
 "PACKAGE_INVALID":"角色设定未通过整包校验，请检查高级设定",
}

def problem(chapter, code, missing=()):
    return {"chapter_id":chapter,"code":code,"message":ISSUE_MESSAGES[code],"missing_fields":list(missing)}

def invalid(issues):
    unique=[]
    for item in issues:
        if item not in unique: unique.append(item)
    return role_error(422,"NOTEBOOK_VALIDATION_FAILED",issues=unique)

def encode(value):
    return json.dumps(value,ensure_ascii=False,sort_keys=True,indent=2,allow_nan=False).encode("utf-8")

def checked_chapters(chapters):
    try: return validate_chapters(chapters)
    except (ValueError,TypeError,UnicodeError): raise role_error(422,"NOTEBOOK_INVALID") from None

def read_notebook(raw,role_id):
    try:
        return validate_notebook(json.loads(raw),role_id)
    except (ValueError,TypeError,KeyError,UnicodeError,RecursionError) as exc:
        code="NOTEBOOK_VERSION_UNSUPPORTED" if str(exc)=="notebook_version_unsupported" else "NOTEBOOK_INVALID"
        raise role_error(422,code) from None

def source_revision(files,record):
    """Hash every runtime text input, excluding storage, assets and provenance."""
    inputs={k:v.hex() for k,v in files.items() if k.startswith("world/") or k.startswith("persona/") or k in {"wechat_persona_prompt.py","wechat_persona_prompt.override.txt"}}
    inputs["metadata"]={k:record.get(k,"") for k in ("role_id","name","version","author","description")}
    return digest(inputs)

def snapshot(registry,role_id):
    with PACKAGE_FILE_LOCK:
        record=registry._require_record(role_id)
        if record["status"]=="retained": raise role_error(409,"ROLE_RETAINED_CANNOT_ACTIVATE")
        if record.get("recovery_required"): raise role_error(409,"ROLE_RECOVERY_REQUIRED")
        if not record["package_available"] and record["status"]=="draft":
            root=registry._package_path(record)
            path=root / "notebook.json"
            files={"notebook.json":path.read_bytes()} if path.is_file() else {}
        else:
            # package_files validates the package path before reading it.
            files=registry.package_files(role_id)
        notebook=read_notebook(files["notebook.json"],role_id) if "notebook.json" in files else None
        return record,files,notebook

def accessible_record(registry,role_id):
    record=registry._require_record(role_id)
    if record['status']=='retained': raise role_error(409,'ROLE_RETAINED_CANNOT_ACTIVATE')
    if record.get('recovery_required'): raise role_error(409,'ROLE_RECOVERY_REQUIRED')
    return record

def definitions(files):
    try:
        world=load_yaml(files.get("world/world.yaml",files.get("world/schedule.yaml",b"{}"))) or {}
        if not isinstance(world,dict): raise ValueError
        slots=world.get("slot_definition",[])
        if not isinstance(slots,list): raise ValueError
        ids=set()
        for row in slots:
            if not isinstance(row,dict) or not isinstance(row.get('id'),str) or not row['id'] or row['id'] in ids: raise ValueError
            ids.add(row['id'])
            if any(not isinstance(row.get(key),str) or not re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]',row[key]) for key in ('start','end')): raise ValueError
        zone=world.get("timezone_name")
        time_support=support(slots,zone if isinstance(zone,str) and zone else "Asia/Shanghai")
    except (ValueError,TypeError,KeyError,UnicodeError,RecursionError,yaml.YAMLError): time_support=support([])
    result=[]
    for chapter,title,questions in zip(CHAPTERS,TITLES,QUESTIONS):
        row={"id":chapter,"title":title,"required":chapter=="identity","questions":[{"id":f"{chapter}.q{i}","text":text} for i,text in enumerate(questions,1)],"prompt_version":PROMPT_VERSION,"allowed_issue_codes":list(ISSUE_CODES[chapter])}
        if chapter in {"daily_life","customs_festivals"}: row["time_support"]=time_support
        result.append(row)
    return result

def view(registry,role_id):
    record,files,notebook=snapshot(registry,role_id)
    source=source_revision(files,record)
    chapters=notebook["chapters"] if notebook else dict.fromkeys(CHAPTERS,"")
    rows=definitions(files)
    for row in rows:
        # B5 §7: these chapters are edited in the generation chain, not here.
        row["managed_by"]="generation" if notebook and row["id"] in notebook.get("generation_managed",[]) else None
    return {"exists":notebook is not None,"notebook_version":digest(notebook) if notebook else "absent","source_revision":source,"out_of_sync":bool(notebook and notebook["base_source_revision"]!=source),"unapplied_changes":bool(notebook and any(digest(chapters[c])!=notebook["base_chapter_revisions"][c] for c in CHAPTERS)),"chapters":chapters,"chapter_definitions":rows,"last_application":notebook["last_application"] if notebook else None}

def check_versions(record,files,notebook,payload,*,baseline=False):
    if payload.notebook_version!=(digest(notebook) if notebook else "absent"):
        raise role_error(409,"NOTEBOOK_VERSION_CONFLICT")
    current=source_revision(files,record)
    if payload.source_revision!=current or (baseline and notebook and notebook["base_source_revision"]!=current):
        raise role_error(409,"NOTEBOOK_SOURCE_CHANGED")
    return current

def save(registry,role_id,payload,*,candidate=None):
    chapters=checked_chapters(payload.chapters)
    with PACKAGE_FILE_LOCK:
        record,files,notebook=snapshot(registry,role_id)
        source=check_versions(record,files,notebook,payload)
        old=deepcopy(notebook)
        if notebook is None:
            notebook={"schema_version":1,"role_id":role_id,"chapters":chapters,"origin":"manual","base_source_revision":source,"base_chapter_revisions":dict.fromkeys(CHAPTERS),"last_application":None}
        else: notebook["chapters"]=chapters
        if candidate:
            notebook.update(origin="reverse_generated",base_source_revision=source,base_chapter_revisions=candidate["chapter_revisions"])
        if notebook!=old:
            files={**files,"notebook.json":encode(notebook)}
            # Version metadata is storage capability; it is excluded from source input.
            if "manifest.json" in files:
                manifest=json.loads(files["manifest.json"])
                if manifest["stella_spec_version"]=="1.0.0":
                    manifest.update(stella_spec_version="1.1.0",minimum_reader_version="1.1.0",world_validation_profile="shiroha-v1" if "world/world.yaml" in files else "generic-v1")
                    # 历史 1.0.0 目录可能只有四个字段并带 locale；1.1.0 要求完整的固定字段集。
                    manifest.pop("locale",None)
                    for field,fallback in (("author",record.get("author")),("description",record.get("description")),("created_at",record.get("created_at"))):
                        if not isinstance(manifest.get(field),str):
                            manifest[field]=fallback if isinstance(fallback,str) else (datetime.now(SHANGHAI).isoformat(timespec="seconds") if field=="created_at" else "")
                    files["manifest.json"]=encode(manifest)
            with registry._transaction() as tx:
                registry._commit_files(tx,record,files)
        return {**view(registry,role_id),"saved":True,"runtime_files_changed":False,"unchanged":notebook==old}

class Versions(BaseModel):
    model_config=ConfigDict(extra="forbid",strict=True)
    notebook_version:str=Field(pattern=r"^(absent|sha256:[0-9a-f]{64})$")
    source_revision:str=Field(pattern=r"^sha256:[0-9a-f]{64}$")
class NotebookSave(Versions):
    chapters:dict[str,str]
class AcceptReverse(NotebookSave):
    candidate_token:str=Field(min_length=1,max_length=256)
class NotebookApply(Versions):
    operation_id:str=Field(pattern=r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
    clear_chapter_ids:list[str]=Field(default_factory=list,max_length=7)

router=APIRouter(prefix="/roles",tags=["role-notebook"])

def registry_for_request(request):
    from app.api.v1.routes.roles import registry_for,runtime_for
    return registry_for(runtime_for(request))

@router.get("/{role_id}/notebook")
async def get_notebook(role_id:str,request:Request):
    registry=await run_in_threadpool(registry_for_request,request)
    return envelope(request,await run_in_threadpool(view,registry,role_id))

@router.put("/{role_id}/notebook")
async def put_notebook(role_id:str,payload:NotebookSave,request:Request):
    registry=await run_in_threadpool(registry_for_request,request)
    return envelope(request,await run_in_threadpool(save,registry,role_id,payload))

@router.post("/{role_id}/notebook/reverse")
async def reverse_notebook(role_id:str,payload:Versions,request:Request):
    from app.notebook_ai import reverse
    return await reverse(request,role_id,payload)

@router.post("/{role_id}/notebook/accept-reverse")
async def accept_reverse(role_id:str,payload:AcceptReverse,request:Request):
    registry=await run_in_threadpool(registry_for_request,request)
    def accept():
        with PACKAGE_FILE_LOCK:
            accessible_record(registry,role_id)
            candidates=getattr(request.app.state,"notebook_candidates",{})
            candidate=candidates.get(payload.candidate_token)
            if candidate is None or candidate["expires"]<=time.time() or candidate["role_id"]!=role_id:
                raise role_error(410,"NOTEBOOK_CANDIDATE_EXPIRED")
            if candidate["used"]: raise role_error(409,"NOTEBOOK_CANDIDATE_USED")
            if any(candidate[k]!=getattr(payload,k) for k in ("notebook_version","source_revision")):
                raise role_error(409,"NOTEBOOK_VERSION_CONFLICT")
            result=save(registry,role_id,payload,candidate=candidate)
            candidate["used"]=True
            return result
    return envelope(request,await run_in_threadpool(accept))

@router.post("/{role_id}/notebook/apply")
async def apply_notebook(role_id:str,payload:NotebookApply,request:Request):
    from app.notebook_apply import apply
    return await apply(request,role_id,payload)
