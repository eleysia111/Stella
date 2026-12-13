"""Durable operation deduplication and filesystem restore generations."""
from __future__ import annotations
import json
import os
import tempfile
import time
from uuid import uuid4
from app.role_registry import PACKAGE_FILE_LOCK, runtime_data_dir, role_error
from app.role_notebook import digest


def state_path(registry):
    path=runtime_data_dir(registry.runtime)/'.notebook-operations.json'
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise role_error(409,'NOTEBOOK_OPERATION_STATE_DIVERGED')
    return path

def read_state(registry):
    path=state_path(registry)
    if not path.exists():
        value={'version':1,'generation':uuid4().hex,'operations':{}}
        write_state(registry,value)
        return value
    try:
        value=json.loads(path.read_bytes())
        if not isinstance(value,dict) or set(value)!={'version','generation','operations'} or value['version']!=1 or not isinstance(value['operations'],dict): raise ValueError
        return value
    except (ValueError,TypeError,UnicodeError): raise role_error(409,'NOTEBOOK_OPERATION_STATE_DIVERGED') from None

def write_state(registry,state):
    path=state_path(registry);path.parent.mkdir(parents=True,exist_ok=True)
    fd,name=tempfile.mkstemp(prefix='.notebook-operations-',dir=path.parent)
    try:
        with os.fdopen(fd,'w',encoding='utf-8') as stream:
            json.dump(state,stream,ensure_ascii=False);stream.flush();os.fsync(stream.fileno())
        os.replace(name,path)
    finally:
        if os.path.exists(name): os.unlink(name)

def schema(tx):
    tx.execute('CREATE TABLE IF NOT EXISTS notebook_operations(role_id TEXT NOT NULL, operation_id TEXT NOT NULL, payload_json TEXT NOT NULL, PRIMARY KEY(role_id,operation_id))')

def get(tx,role,operation):
    schema(tx)
    row=tx.execute('SELECT payload_json FROM notebook_operations WHERE role_id=? AND operation_id=?',(role,operation)).fetchone()
    return json.loads(row[0]) if row else None

def put(tx,record):
    schema(tx)
    tx.execute('INSERT INTO notebook_operations VALUES(?,?,?) ON CONFLICT(role_id,operation_id) DO UPDATE SET payload_json=excluded.payload_json',(record['role_id'],record['operation_id'],json.dumps(record,ensure_ascii=False)))

def key(role,operation): return role+':'+operation

def receipt(registry,record):
    state=read_state(registry)
    state['operations'][key(record['role_id'],record['operation_id'])]={k:record.get(k) for k in ('request_hash','generation','status','output_revision','finished_at')}
    write_state(registry,state)

def advance_generation(registry):
    with PACKAGE_FILE_LOCK:
        registry._recover_file_operation()
        state=read_state(registry);state['generation']=uuid4().hex;write_state(registry,state)

def maintain(registry):
    """Retire restored runs and compact expired aligned results to seen-ID tombstones."""
    state=read_state(registry);changed=False;now=time.time()
    with registry.runtime.store.transaction() as tx:
        schema(tx)
        for row in tx.execute('SELECT payload_json FROM notebook_operations').fetchall():
            record=json.loads(row[0]);identifier=key(record['role_id'],record['operation_id'])
            if record['status']=='in_progress' and record['generation']!=state['generation']:
                record.update(status='failed',http=409,error={'code':'NOTEBOOK_OPERATION_STATE_DIVERGED'},finished_at=now)
                put(tx,record)
                # Old receipts are evidence of the restore boundary, never repaired.
                continue
            file_receipt=state['operations'].get(identifier)
            aligned=file_receipt and all(record.get(k)==file_receipt.get(k) for k in ('request_hash','generation','status','output_revision'))
            if aligned and record['status'] in {'completed','failed'} and now-record['finished_at']>=86400:
                tombstone={k:record[k] for k in ('role_id','operation_id','request_hash','generation','finished_at')}
                tombstone.update(status='expired',output_revision=record.get('output_revision'))
                put(tx,tombstone)
                state['operations'][identifier]={k:tombstone.get(k) for k in ('request_hash','generation','status','output_revision','finished_at')}
                changed=True
    if changed: write_state(registry,state)

def recover(registry):
    with PACKAGE_FILE_LOCK:
        registry._recover_file_operation()
        state=read_state(registry)
        changed=False
        with registry.runtime.store.transaction() as tx:
            schema(tx)
            for row in tx.execute('SELECT payload_json FROM notebook_operations').fetchall():
                record=json.loads(row[0])
                if record['status']=='in_progress':
                    file_receipt=state['operations'].get(key(record['role_id'],record['operation_id']))
                    aligned=file_receipt is not None and record['generation']==state['generation'] and all(record.get(k)==file_receipt.get(k) for k in ('request_hash','generation','status','output_revision'))
                    interrupted='GENERATION_INTERRUPTED' if str(record.get('kind','')).startswith('generation.') else 'NOTEBOOK_APPLY_INTERRUPTED'
                    record.update(status='failed',http=409,error={'code':interrupted if aligned else 'NOTEBOOK_OPERATION_STATE_DIVERGED'},finished_at=time.time())
                    put(tx,record)
                    if aligned:
                        state['operations'][key(record['role_id'],record['operation_id'])]={k:record.get(k) for k in ('request_hash','generation','status','output_revision','finished_at')}
                        changed=True
        # Rewriting identical content on every startup only costs an fsync and
        # replace; read_state already persisted a freshly created state.
        if changed: write_state(registry,state)
