"""Independent contract acceptance against a real source or frozen sidecar."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from uuid import uuid4
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "packaging"))
from smoke_sidecar import SidecarProcess


CHAPTERS = ("identity", "personality_history", "speaking_style", "home_world",
            "customs_festivals", "daily_life", "relationships")


@contextmanager
def local_notebook_provider():
    observed = []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            source = json.loads(body['messages'][1]['content'])['chapters']
            def ev(chapter, quote):
                start = source[chapter].index(quote)
                return {'chapter_id': chapter, 'start': start, 'end': start + len(quote), 'quote': quote}
            output = {}
            if 'home_world' in source:
                output['home_world'] = {'places': [ev('home_world', '书房')]}
            if 'daily_life' in source:
                material = '读书' if '读书' in source['daily_life'] else '写字'
                output['daily_life'] = {'activities': [{
                    'description': ev('daily_life', source['daily_life']),
                    'material': ev('daily_life', material), 'place': ev('daily_life', '书房')}]}
            observed.append(set(source))
            raw = json.dumps({'choices': [{'message': {'content': json.dumps(output, ensure_ascii=False)},
                                          'finish_reason': 'stop'}]}).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield f'http://127.0.0.1:{server.server_port}/v1', observed
    finally:
        server.shutdown(); server.server_close(); worker.join(timeout=2)
        assert not worker.is_alive()


def files_at(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*")
            if p.is_file() and p.name not in {"notebook.json", "manifest.json"}}


def wait_job(process, job_id):
    deadline = time.monotonic() + 15
    while True:
        result = process.request("/system/jobs/" + job_id)["data"]
        if result["status"] in {"succeeded", "failed"}:
            assert result["status"] == "succeeded", result
            return
        assert time.monotonic() < deadline, "activation deadline"
        time.sleep(.05)


def run(exe=None, core_root=None):
    backend = Path(__file__).resolve().parents[1]
    environment = {k: v for k, v in os.environ.items()
                   if not k.startswith("STELLA_") and k not in {"PYTHONPATH", "PYTHONHOME"}}
    command = [str(Path(exe).resolve(strict=True))] if exe else [sys.executable, "-m", "app.sidecar"]
    if not exe:
        if core_root is None:
            raise ValueError("source acceptance requires --core-root")
        environment["PYTHONPATH"] = os.pathsep.join((str(backend), str(Path(core_root).resolve(strict=True))))
    started = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="notebook-contract-") as temp:
        root = Path(temp)
        cwd = root / "cwd"
        cwd.mkdir()
        process = SidecarProcess(command, root / "data", cwd=cwd, env=environment)
        try:
            process.start()
            old = process.request("/roles/shiroha/notebook")["data"]
            assert old["exists"] is False and old["notebook_version"] == "absent"
            assert tuple(old["chapters"]) == CHAPTERS
            assert len(old["chapter_definitions"]) == 7
            assert not (root / "data/roles/shiroha/notebook.json").exists()
            avatar = process.request("/roles/shiroha/assets/avatar")
            role_id = "notebook-contract"
            role_path = root / "data/roles" / role_id
            process.request("/roles", method="POST", expected=201,
                            data={"role_id": role_id, "name": "合同验收角色"})
            endpoint = "/roles/" + role_id
            initial = process.request(endpoint + "/notebook")["data"]
            runtime_files = files_at(role_path)
            original_manifest = json.loads((role_path / "manifest.json").read_bytes())
            chapters = {key: "" for key in CHAPTERS}
            chapters["identity"] = "她叫验收白龙。她只知道这里写下的事实。"
            saved = process.request(endpoint + "/notebook", method="PUT", data={
                "notebook_version": initial["notebook_version"],
                "source_revision": initial["source_revision"], "chapters": chapters})["data"]
            assert saved["saved"] and saved["runtime_files_changed"] is False
            assert files_at(role_path) == runtime_files
            saved_manifest = json.loads((role_path / "manifest.json").read_bytes())
            assert all(saved_manifest[key] == value for key, value in original_manifest.items()
                       if key != "stella_spec_version")
            assert process.request(endpoint)["data"]["pending_restart"] is False
            stale = process.request(endpoint + "/notebook", method="PUT", expected=409, data={
                "notebook_version": initial["notebook_version"],
                "source_revision": initial["source_revision"], "chapters": chapters})
            assert stale["error"]["code"] == "NOTEBOOK_VERSION_CONFLICT"
            boundary = "notebook-avatar-" + uuid4().hex
            multipart = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"type\"\r\n\r\navatar\r\n"
                         f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"avatar.png\"\r\n"
                         "Content-Type: image/png\r\n\r\n").encode() + avatar + f"\r\n--{boundary}--\r\n".encode()
            process.request(endpoint + "/assets/upload", method="POST", expected=201,
                            data=multipart, content_type="multipart/form-data; boundary=" + boundary)
            current = process.request(endpoint + "/notebook")["data"]
            assert current["source_revision"] == saved["source_revision"]
            operation = {"notebook_version": current["notebook_version"],
                         "source_revision": current["source_revision"],
                         "operation_id": str(uuid4()), "clear_chapter_ids": []}
            applied = process.request(endpoint + "/notebook/apply", method="POST", data=operation)["data"]
            assert applied["status"] == "completed" and applied["runtime_applied"] is False
            assert applied["requires_restart"] is False and applied["replayed"] is False
            assert process.request(endpoint)["data"]["status"] == "draft"
            repeated = process.request(endpoint + "/notebook/apply", method="POST", data=operation)["data"]
            assert repeated == {**applied, "replayed": True}
            conflict = process.request(endpoint + "/notebook/apply", method="POST", expected=409,
                                       data={**operation, "clear_chapter_ids": ["daily_life"]})
            assert conflict["error"]["code"] == "NOTEBOOK_OPERATION_CONFLICT"
            current = process.request(endpoint + "/notebook")["data"]
            assert not current["out_of_sync"] and not current["unapplied_changes"]
            manifest = json.loads((role_path / "manifest.json").read_bytes())
            assert manifest["stella_spec_version"] == manifest["minimum_reader_version"] == "1.1.0"
            assert manifest["world_validation_profile"] == "generic-v1"
            assert not (role_path / "world/culture_festival.yaml").exists()
            process.request(endpoint + "/finalize", method="POST")
            exported = process.request(endpoint + "/export")
            with zipfile.ZipFile(io.BytesIO(exported)) as package:
                assert "notebook.json" in package.namelist()
                assert json.loads(package.read("notebook.json"))["chapters"] == chapters
                archive_files = {name: package.read(name) for name in package.namelist()}
            imported = process.request("/roles/import?on_conflict=new_role", method="POST",
                                       data=exported, content_type="application/zip", expected=201)["data"]
            imported_id = imported["role_id"]
            imported_view = process.request("/roles/" + imported_id + "/notebook")["data"]
            assert imported_view["chapters"] == chapters and imported_view["out_of_sync"] is False, imported_view
            assert imported_view["unapplied_changes"] is False
            assert imported_view["last_application"]["imported_history"] is True
            assert imported_view["last_application"]["source_role_id"] == role_id
            archive_files["persona/prompt.txt"] += "\n高级编辑保留。".encode()
            stale_archive = io.BytesIO()
            with zipfile.ZipFile(stale_archive, "w") as package:
                for name, content in archive_files.items():
                    package.writestr(name, content)
            mismatch = process.request("/roles/import?on_conflict=new_role", method="POST",
                                       data=stale_archive.getvalue(), content_type="application/zip", expected=201)["data"]
            mismatch_view = process.request("/roles/" + mismatch["role_id"] + "/notebook")["data"]
            assert mismatch_view["out_of_sync"] is True and mismatch_view["unapplied_changes"] is False
            job_id = process.request(endpoint + "/activate", method="POST", expected=202)["data"]["job_id"]
            wait_job(process, job_id)
            world = process.request(endpoint + "/scope/desktop/world-state")["data"]
            assert world["weather"] == "unknown" and world["current_entry"] is None
            assert world["entries"] == []
            persona = process.request(endpoint + "/persona")["data"]["text"]
            assert chapters["identity"] in persona and "就是你" in persona
            # Existing empty day plan must not survive a real same-role graph reload.
            with local_notebook_provider() as (provider_url, observed):
                process.request('/settings/providers', method='POST', expected=201, data={
                    'id': 'notebook-local', 'name': 'Notebook local acceptance', 'type': 'openai',
                    'endpoint': provider_url, 'apiKey': 'synthetic-notebook-smoke-key',
                    'selected_model': 'notebook-smoke'})
                process.request('/settings/active-provider', method='PUT', data={'provider_id': 'notebook-local'})
                for i, material in enumerate(('读书', '写字')):
                    chapters['home_world'] = '她住在书房。'
                    chapters['daily_life'] = f'每天00:00在书房{material}'
                    current = process.request(endpoint + '/notebook')['data']
                    saved = process.request(endpoint + '/notebook', method='PUT', data={
                        **{k: current[k] for k in ('notebook_version', 'source_revision')},
                        'chapters': chapters})['data']
                    result = process.request(endpoint + '/notebook/apply', method='POST', data={
                        **{k: saved[k] for k in ('notebook_version', 'source_revision')},
                        'operation_id': str(uuid4())})['data']
                    assert result['requires_restart'] and not result['runtime_applied'], result
                    assert result['converted_chapters'] == (['home_world', 'daily_life'] if i == 0 else ['daily_life'])
                    before_reload = process.request(endpoint + '/scope/desktop/world-state')['data']
                    assert [entry['material'] for entry in before_reload['entries']] == ([] if i == 0 else ['读书'])
                    job_id = process.request(endpoint + '/activate', method='POST', expected=202)['data']['job_id']
                    wait_job(process, job_id)
                    after_reload = process.request(endpoint + '/scope/desktop/world-state')['data']
                    assert [entry['material'] for entry in after_reload['entries']] == [material], after_reload
                    assert after_reload['entries'][0]['at_minute'] == 0
                    assert process.request(endpoint)['data']['pending_restart'] is False
                assert observed == [{'home_world', 'daily_life'}, {'daily_life'}]
            process.stop()
            assert b'synthetic-notebook-smoke-key' not in process.stdout + process.stderr
        finally:
            process.kill()
    return {"status": "passed", "mode": "frozen" if exe else "source",
            "seconds": round(time.perf_counter() - started, 3),
            "checks": ["notebook_empty_get", "save_runtime_purity", "optimistic_versions",
                       "identity_avatar_without_provider", "application_replay", "operation_conflict",
                       "generic_v11_export", "rename_preserves_baseline", "rename_preserves_mismatch",
                       "real_core_activation", "empty_unknown_world", "loopback_evidence_conversion",
                       "same_role_graph_reload", "persisted_plan_revision", "active_pending_receipt"]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--exe", type=Path)
    parser.add_argument("--core-root", type=Path)
    args = parser.parse_args()
    print(json.dumps(run(args.exe, args.core_root), ensure_ascii=True))
