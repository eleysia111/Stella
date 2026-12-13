from __future__ import annotations

import asyncio
import json
from datetime import datetime
from types import SimpleNamespace

import pytest

from stella.history import ConversationHistoryStore
from stella.media import NormalizedInbound
from stella.proactive import PollConfig
from stella.role_lifecycle import STAGING_ROLE, RoleSwitchError, journal, recover_journal, replay_staged
from stella.roles import load_role_package
from stella.runtime import StellaConfig, StellaRuntime
from stella.service import StellaService, StellaServiceConfig
from stella.memory.store import MemoryStore


def _write_role(root, role_id):
    (root / "persona").mkdir(parents=True)
    (root / "world").mkdir()
    (root / "manifest.json").write_text(json.dumps({
        "stella_spec_version": "1.0.0", "role_id": role_id,
        "name": "Temporary Role", "version": "1.0.0",
    }), encoding="utf-8")
    (root / "persona/prompt.txt").write_text("A quiet test persona.", encoding="utf-8")
    (root / "persona/rules.yaml").write_text("rules: []\n", encoding="utf-8")
    (root / "world/schedule.yaml").write_text(
        "timezone_name: Asia/Shanghai\nday_boundary_minute: 420\n"
        "slot_definition:\n  - id: day\n    start: '00:00'\n    end: '23:59'\n",
        encoding="utf-8",
    )
    (root / "world/places.yaml").write_text("places: []\n", encoding="utf-8")


class _Provider:
    def complete(self, request):
        return "test reply"


class _Poller:
    def __init__(self, config=None, *, fail_start=False):
        self.config = config or PollConfig(enabled=False)
        self.running = False
        self.fail_start = fail_start
        self.received = []
        self.generator = SimpleNamespace(provider=None)

    async def start(self, _snapshot_provider):
        if self.fail_start:
            raise RuntimeError("poller_start_failed")
        self.running = True

    async def stop(self):
        self.running = False

    def record_inbound(self, target, *, received_at):
        self.received.append((target, received_at))


class _TurnBuffer:
    def __init__(self):
        self.seen = []

    def observe(self, inbound, now):
        self.seen.append((inbound, now))


@pytest.fixture
def role_service(tmp_path, monkeypatch):
    star_root = tmp_path / "roles" / "star"
    _write_role(star_root, "star")
    original_package = load_role_package("shiroha")
    runtime = StellaRuntime(StellaConfig(
        data_dir=tmp_path / "data", role_id="shiroha", world_role_id="shiroha",
        role_package=original_package, role_package_root=original_package.root,
    ))
    channel = object()

    def make_poller(_runtime, _provider, _channel, *, model, config, role_package, primary_user_ids):
        return _Poller(config, fail_start=role_package.role_id == "star" and getattr(make_poller, "fail_target", False))

    monkeypatch.setattr(StellaRuntime, "create_proactive_poller", make_poller)
    poller = _Poller(PollConfig(enabled=False))
    service = StellaService(runtime, _Provider(), channel, config=StellaServiceConfig(
        model="test-model", role_package=original_package, retention_enabled=False,
        promotion_enabled=False, consolidation_enabled=False, embedding_index_enabled=False,
        memory_extraction_enabled=False, belief_extraction_enabled=False,
        role_switch_drain_seconds=1,
    ), poller=poller)
    yield service, star_root, make_poller
    if service.running:
        asyncio.run(service.stop())
    service.runtime.close()


def test_switch_role_replaces_runtime_and_commits_after_target_is_ready(role_service):
    service, star_root, _make_poller = role_service
    old_runtime = service.runtime
    committed = []

    async def exercise():
        await service.start()

        async def commit(ready_service):
            assert ready_service.running
            assert ready_service.runtime.config.role_id == "star"
            committed.append("star")

        result = await service.switch_role("star", star_root, job_id="job-success", commit=commit)
        assert result["role_id"] == "star"
        assert service.runtime is not old_runtime
        assert service.runtime.config.role_id == "star"
        assert service.role_package.role_id == "star"
        assert service.running
        await service.stop()

    asyncio.run(exercise())
    assert committed == ["star"]
    with service.runtime.store.transaction() as tx:
        row = tx.execute("SELECT stage FROM core_role_switch_journal WHERE job_id='job-success'").fetchone()
    assert row[0] == "committed"


def test_same_role_reload_invalidates_persisted_plan_without_reclaiming_mood(role_service):
    import yaml
    from stella.proactive.mood import MoodEngine
    service, root, _ = role_service
    manifest=json.loads((root/'manifest.json').read_text(encoding='utf-8'))
    manifest.update(stella_spec_version='1.1.0',minimum_reader_version='1.1.0',world_validation_profile='generic-v1',author='',description='',created_at='2026-11-13T00:00:00+08:00')
    (root/'manifest.json').write_text(json.dumps(manifest),encoding='utf-8')
    (root/'persona/rules.yaml').write_text('rules: Keep speech natural.\n',encoding='utf-8')
    world={'role_id':'star','world_id':'star','world_version':'1','timezone_name':'Asia/Shanghai','day_boundary_minute':0,
        'slot_definition':[{'id':'early','start':'00:00','end':'12:00'},{'id':'late','start':'12:00','end':'00:00'}],
        'seasons':{'list':[{'id':'all_year','months':list(range(1,13))}]},'weather':{'seasonal_weights':{'all_year':{'unknown':1}}},
        'places':[{'id':'room','name':'Room','provenance':'declared'}],'entities':[],'school':{},'weekly_rhythm':{'day_kind':[]},'lexicon':{'declared':{},'forbidden':[]},'constraints':[]}
    def activity(identifier,slot,minute):
        return {'id':identifier,'place':'room','slots':[slot],'seasons':['all_year'],'material':identifier,'provenance':'declared','share_value':0.5,'mood_delta':0.1,'tier_floor':'acquaintance','when':{'at_minute':minute}}
    def write(name,value): (root/'world'/f'{name}.yaml').write_text(yaml.safe_dump(value),encoding='utf-8')
    write('world',world);write('activities',{'activities':[activity('read','early',510),activity('obsolete','late',1260)]})
    write('festivals',{'festivals':[]});write('mates',{'mates':[]})
    async def exercise():
        await service.start()
        await service.switch_role('star',root,job_id='first-load',commit=lambda _:None)
        old_runtime=service.runtime;old_world=old_runtime.world
        old_plan=old_world.plan_day('2026-11-13');old_revision=old_world.config_revision
        morning=datetime.fromisoformat('2026-11-13T09:00:00+08:00')
        events=old_runtime.life_event_source.matured_events(now=morning,plan=old_plan)
        assert len(events)==1
        engine=MoodEngine(old_runtime.store,role_id='star')
        before=engine.snapshot(scope_id='test',subject_entity_id='user',day_key='2026-11-13',relationship=None,world_events=[(e.event_id,e.mood_delta,e.entry_id,e.details) for e in events])
        world['slot_definition']=[world['slot_definition'][0],{'id':'afternoon','start':'12:00','end':'18:00'},{'id':'night','start':'18:00','end':'00:00'}]
        write('world',world);write('activities',{'activities':[activity('read','early',510),activity('new_read','afternoon',870)]})
        assert {e.activity_id for e in old_world.plan_day('2026-11-13').entries}=={'read','obsolete'}
        await service.switch_role('star',root,job_id='same-role-reload',commit=lambda _:None)
        assert service.runtime is not old_runtime and service.runtime.world.config_revision!=old_revision
        plan=service.runtime.world.plan_day('2026-11-13')
        assert {(e.activity_id,e.slot) for e in plan.entries}=={('read','early'),('new_read','afternoon')}
        source=service.runtime.life_event_source
        early=source.matured_events(now=datetime.fromisoformat('2026-11-13T14:29:59+08:00'),plan=plan)
        assert [e.event_id for e in early]==[e.event_id for e in events]
        after=MoodEngine(service.runtime.store,role_id='star').snapshot(scope_id='test',subject_entity_id='user',day_key='2026-11-13',relationship=None,world_events=[(e.event_id,e.mood_delta,e.entry_id,e.details) for e in early])
        assert after.role_mood==before.role_mood
        mature=source.matured_events(now=datetime.fromisoformat('2026-11-13T14:30:00+08:00'),plan=plan)
        assert len(mature)==2 and next(e for e in mature if e.title=='new_read').occurred_at=='2026-11-13T14:30:00+08:00'
        await service.stop()
    asyncio.run(exercise())


def test_config_change_keeps_stored_plans_and_activity_identity(tmp_path):
    import yaml
    from stella.proactive.world import RoleWorld
    from stella.proactive.life_events import RoleLifeEventSource
    root=tmp_path/'star';(root/'world').mkdir(parents=True)
    (root/'manifest.json').write_text(json.dumps({'stella_spec_version':'1.1.0','minimum_reader_version':'1.1.0','world_validation_profile':'generic-v1','role_id':'star','name':'S','version':'1','author':'','description':'','created_at':'2026-11-13T00:00:00+08:00'}),encoding='utf-8')
    world={'role_id':'star','world_id':'star','world_version':'1','timezone_name':'Asia/Shanghai','day_boundary_minute':0,
        'slot_definition':[{'id':'am','start':'00:00','end':'12:00'},{'id':'pm','start':'12:00','end':'00:00'}],
        'seasons':{'list':[{'id':'all_year','months':list(range(1,13))}]},'weather':{'seasonal_weights':{'all_year':{'unknown':1}}},
        'places':[{'id':'room','name':'Room','provenance':'declared'}],'entities':[],'school':{},'weekly_rhythm':{'day_kind':[]},'lexicon':{'declared':{},'forbidden':[]},'constraints':[]}
    def act(identifier,slot): return {'id':identifier,'place':'room','slots':[slot],'seasons':['all_year'],'material':identifier,'provenance':'declared','share_value':0.5,'mood_delta':0.1,'tier_floor':'acquaintance'}
    def write(name,value): (root/'world'/f'{name}.yaml').write_text(yaml.safe_dump(value),encoding='utf-8')
    write('world',world);write('festivals',{'festivals':[]});write('mates',{'mates':[]})
    write('activities',{'activities':[act('x','am')]})
    store=MemoryStore(tmp_path/'m.sqlite3',default_role_id='star').open()
    try:
        old=RoleWorld.load('star',root=root,store=store)
        old.plan_day('2026-11-02');old_plan=old.plan_day('2026-11-03')
        stored={d:store.get_world_day_plan(world_id='star',day_key=d,role_id='star') for d in ('2026-11-02','2026-11-03')}
        claimed=RoleLifeEventSource(old).matured_events(now=datetime.fromisoformat('2026-11-03T09:00:00+08:00'),plan=old_plan)
        assert [e.entry_id for e in claimed]==[old_plan.entries[0].entry_id]
        # The same activity moves to another slot after the config change.
        write('activities',{'activities':[act('x','pm')]})
        new=RoleWorld.load('star',root=root,store=store);plan=new.plan_day('2026-11-03');new.plan_day('2026-11-02')
        assert new.config_revision!=old.config_revision and plan.entries[0].slot=='pm'
        assert plan.entries[0].entry_id==old_plan.entries[0].entry_id
        events=RoleLifeEventSource(new).matured_events(now=datetime.fromisoformat('2026-11-03T13:00:00+08:00'),plan=plan)
        assert [e.event_id for e in events]==[e.event_id for e in claimed]
        assert {d:store.get_world_day_plan(world_id='star',day_key=d,role_id='star') for d in stored}==stored
    finally:
        store.close()


def test_replay_capable_listener_handoff_processes_staged_event_once(role_service, monkeypatch):
    service, star_root, _make_poller = role_service
    inbound = NormalizedInbound(
        message_id="switch-provider-message", scope_id="wechat-private", entity_id="contact-1",
        text="hello during switch", received_at="2026-11-09T12:00:00Z", sender_id="contact-1",
        metadata={"conversation_id": "contact-1"},
    )
    processed = []
    processed_event = asyncio.Event()

    class ReplayChannel:
        def normalize_sync_event(self, _payload, *, scope_prefix):
            assert scope_prefix == service.config.scope_prefix
            return (inbound,)

    class ReplayListener:
        channel_id = "listener-test"
        channel_kind = "fake_replay"

        def role_switch_capability(self):
            return True

        async def run_forever(self, _callback, *, stop_event):
            await stop_event.wait()

        async def stop(self):
            return None

    async def record_inbound(self):
        while not self._worker_stop_event.is_set():
            try:
                message = await asyncio.wait_for(self._queue.get(), timeout=0.05)
            except asyncio.TimeoutError:
                continue
            try:
                processed.append((self.runtime.config.role_id, message.message_id))
                self.runtime.history.finish_inbound((message,), role_id=self.runtime.config.role_id)
                processed_event.set()
            finally:
                self._queue.task_done()

    monkeypatch.setattr(StellaService, "_inbound_worker", record_inbound)
    service.channel = ReplayChannel()
    service.listener = ReplayListener()

    async def exercise():
        await service.start()

        async def progress(stage):
            if stage == "draining":
                await service._on_provider_event({"provider_event": "injected"})

        result = await service.switch_role("star", star_root, job_id="job-replay", commit=lambda _service: None,
                                           progress=progress)
        assert result["role_id"] == "star"
        await asyncio.wait_for(processed_event.wait(), timeout=2)
        assert processed == [("star", "switch-provider-message")]
        # Desktop D24: the channel's private/group scopes become one person scope on the way in.
        from stella.person import unify_scope
        assert service.runtime.history.inbound_state(unify_scope(inbound), role_id="star") == "done"
        await service.stop()

    asyncio.run(exercise())


def test_switch_role_rolls_back_registry_side_effect_when_new_poller_fails(role_service):
    service, star_root, make_poller = role_service
    old_runtime = service.runtime
    marker = {"active": "shiroha"}
    make_poller.fail_target = True

    async def exercise():
        await service.start()

        async def commit(_ready_service):
            marker["active"] = "star"

        async def rollback(_old_service, _failure):
            marker["active"] = "shiroha"

        with pytest.raises(RoleSwitchError) as caught:
            await service.switch_role("star", star_root, job_id="job-rollback", commit=commit, rollback=rollback)
        assert caught.value.code == "ROLE_SWITCH_FAILED"
        assert caught.value.rolled_back is True
        assert service.runtime is old_runtime
        assert service.runtime.config.role_id == "shiroha"
        assert service.running
        await service.stop()

    asyncio.run(exercise())
    assert marker["active"] == "shiroha"


def test_double_failure_leaves_service_unavailable_and_closes_orphan_runtimes(role_service, monkeypatch):
    service, star_root, make_poller = role_service
    make_poller.fail_target = True
    closed_role_ids = []
    original_close = StellaRuntime.close

    def track_close(runtime):
        closed_role_ids.append(runtime.config.role_id)
        return original_close(runtime)

    monkeypatch.setattr(StellaRuntime, "close", track_close)

    async def exercise():
        await service.start()
        old_runtime = service.runtime
        service.poller.fail_start = True
        with pytest.raises(RoleSwitchError) as caught:
            await service.switch_role("star", star_root, job_id="job-double-failure",
                                      commit=lambda _service: None)
        assert caught.value.code == "ROLE_SWITCH_ROLLBACK_FAILED"
        assert caught.value.rolled_back is False
        assert service.runtime is old_runtime
        assert service.runtime.config.role_id == "shiroha"
        assert not service.running
        assert service._role_unavailable
        assert not service._accepting
        assert service._role_staging_history is None
        assert "star" in closed_role_ids

    asyncio.run(exercise())


def test_drain_timeout_keeps_old_runtime_and_resumes_after_inflight_turn_finishes(role_service):
    service, star_root, _make_poller = role_service

    async def exercise():
        await service.start()
        release = asyncio.Event()
        pending = asyncio.create_task(release.wait())
        service._conversation_tasks[("scope", "conversation", "entity")] = pending
        with pytest.raises(RoleSwitchError) as caught:
            await service.switch_role("star", star_root, job_id="job-timeout", commit=lambda _service: None)
        assert caught.value.code == "ROLE_SWITCH_DRAIN_TIMEOUT"
        assert service.runtime.config.role_id == "shiroha"
        assert service.running
        release.set()
        await asyncio.wait_for(service._role_drain_resume, timeout=2)
        service._conversation_tasks.clear()
        assert service._role_staging_history is None
        assert service.poller.running
        await service.stop()

    asyncio.run(exercise())


def test_replay_staged_transfers_once_when_target_inbox_already_has_the_provider_id(tmp_path):
    path = tmp_path / "history.sqlite3"
    target = ConversationHistoryStore(path, default_role_id="star").open()
    staging = ConversationHistoryStore(path, default_role_id=STAGING_ROLE).open()
    inbound = NormalizedInbound(
        message_id="provider-message-1", scope_id="wechat-private", entity_id="contact-1",
        text="hello", received_at="2026-11-09T12:00:00Z", sender_id="contact-1",
        metadata={"conversation_id": "contact-1"},
    )
    assert target.stage_inbound(inbound, role_id="star") is True
    assert staging.stage_inbound(inbound, role_id=STAGING_ROLE) is True
    runtime = SimpleNamespace(config=SimpleNamespace(role_id="star"), history=target,
                              record_diagnostic=lambda *_args: None)
    poller = _Poller()
    service = SimpleNamespace(
        runtime=runtime, _role_staging_history=staging, _queue=asyncio.Queue(),
        _turn_buffer=_TurnBuffer(), _observed_inbounds={}, _proactive_targets=(),
        poller=poller, channel=object(), config=SimpleNamespace(media_prepare_timeout_seconds=1),
    )

    async def exercise():
        keys = await replay_staged(service)
        assert len(keys) == 1
        assert service._queue.qsize() == 1
        assert target.inbound_state(inbound, role_id="star") == "prepared"
        return service._queue.get_nowait()

    replayed = asyncio.run(exercise())
    assert replayed.message_id == inbound.message_id
    reopened_staging = ConversationHistoryStore(path, default_role_id=STAGING_ROLE).open()
    assert reopened_staging.inbound_state(inbound, role_id=STAGING_ROLE) == "done"
    reopened_staging.close()
    target.close()


@pytest.mark.parametrize(("loaded_role", "stage", "expected", "rolled_back"), [
    ("star", "starting", "succeeded", False),
    ("shiroha", "starting", "failed", True),
    ("shiroha", "draining", "failed", False),
])
def test_recover_journal_classifies_loaded_role_and_drain_state(tmp_path, loaded_role, stage, expected, rolled_back):
    store = MemoryStore(tmp_path / "recovery.sqlite3", default_role_id=loaded_role).open()
    service = SimpleNamespace(
        runtime=SimpleNamespace(store=store, config=SimpleNamespace(role_id=loaded_role)),
        running=True,
        _role_unavailable=False,
    )
    try:
        journal(service, job_id="recovery-job", old_role_id="shiroha", target_role_id="star", stage=stage)
        result = recover_journal(service, "recovery-job")
        assert result["status"] == expected
        assert result["rolled_back"] is rolled_back
        if loaded_role == "star":
            with store.transaction() as tx:
                assert tx.execute(
                    "SELECT stage FROM core_role_switch_journal WHERE job_id='recovery-job'"
                ).fetchone()[0] == "committed"
    finally:
        store.close()


def test_recover_journal_marks_unverifiable_runtime_unavailable(tmp_path):
    store = MemoryStore(tmp_path / "recovery.sqlite3", default_role_id="other").open()
    service = SimpleNamespace(
        runtime=SimpleNamespace(store=store, config=SimpleNamespace(role_id="other")),
        running=False,
        _role_unavailable=False,
    )
    try:
        journal(service, job_id="unknown-job", old_role_id="shiroha", target_role_id="star", stage="starting")
        assert recover_journal(service, "unknown-job") is None
        assert service._role_unavailable is True
    finally:
        store.close()


def test_legacy_proactive_state_is_migrated_only_to_first_role_owner(tmp_path):
    legacy = tmp_path / "proactive_state.json"
    legacy.write_text('{"owner":"initial"}', encoding="utf-8")
    first = StellaRuntime(StellaConfig(data_dir=tmp_path, role_id="shiroha", world_role_id="shiroha"))
    second = None
    reopened = None
    try:
        first_path = first._role_poll_state_path()
        assert first_path.read_text(encoding="utf-8") == '{"owner":"initial"}'

        legacy.write_text('{"owner":"later"}', encoding="utf-8")
        second = StellaRuntime(StellaConfig(data_dir=tmp_path, role_id="star", world_role_id="shiroha"))
        second_path = second._role_poll_state_path()
        assert second_path != first_path and not second_path.exists()

        first.close()
        first = None
        reopened = StellaRuntime(StellaConfig(data_dir=tmp_path, role_id="shiroha", world_role_id="shiroha"))
        assert reopened._role_poll_state_path() == first_path
        assert first_path.read_text(encoding="utf-8") == '{"owner":"initial"}'
        with reopened.store.transaction() as tx:
            assert tx.execute("SELECT role_id FROM role_state_migration WHERE singleton=1").fetchone()[0] == "shiroha"
    finally:
        if first is not None:
            first.close()
        if second is not None:
            second.close()
        if reopened is not None:
            reopened.close()
