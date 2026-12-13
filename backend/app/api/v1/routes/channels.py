"""wechatauto channel settings, discovery, probe, restart, status and guided setup (N8 §4, §5)."""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, HTTPException, Path, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from app.desktop import envelope, runtime_for
from app.wechat_channel import (RISK_TEXT, RISK_TEXT_VERSION, ChannelError, ChannelManager, ChannelWizard,
                                risk_ack_valid)

router = APIRouter(prefix="/channels/wechatauto", tags=["channels"])
_REF = r"^conv_[0-9a-f]{24}$"
_WIZARD = r"^wiz_[0-9a-f]{24}$"


class AllowlistEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    conversation_ref: str = Field(pattern=_REF)
    kind: Literal["private", "group"]
    label: str = Field("", max_length=64)


class AdvancedSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    interval_seconds: float | None = Field(None, ge=0.5, le=10)
    turn_quiet_seconds: float | None = Field(None, ge=0.05, le=60)
    turn_active_seconds: float | None = Field(None, ge=0.05, le=60)
    turn_continuation_seconds: float | None = Field(None, ge=0.05, le=60)
    turn_max_seconds: float | None = Field(None, ge=0.05, le=120)
    memory_extraction_enabled: bool | None = None
    proactive_interval_seconds: int | None = Field(None, ge=10, le=3600)
    proactive_cooldown_seconds: int | None = Field(None, ge=60, le=86400)
    proactive_silence_seconds: int | None = Field(None, ge=60, le=604800)
    proactive_role_daily_hard_cap: int | None = Field(None, ge=0, le=50)
    quiet_start_minute: int | None = Field(None, ge=0, le=1439)
    quiet_end_minute: int | None = Field(None, ge=0, le=1439)
    # D26 §7: natural closure of private chats (Q18: on by default).
    natural_end_enabled: bool | None = None
    natural_end_gap_hours: float | None = Field(None, ge=1, le=24)
    natural_end_busy_cooldown_hours: float | None = Field(None, ge=1, le=12)


class SettingsPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool | None = None
    account_ref: str | None = Field(None, pattern=r"^acct_[0-9a-f]{24}$")
    allowlist: list[AllowlistEntry] | None = Field(None, max_length=200)
    primary_users: list[str] | None = Field(None, max_length=20)
    proactive_enabled: bool | None = None
    proactive_targets: list[str] | None = Field(None, max_length=20)
    # D16: lowest relationship tier for 「这就是我」; applied at once, no restart.
    primary_user_min_tier: Literal["stranger", "acquaintance", "close", "romantic_interest",
                                   "confirmed_romance"] | None = None
    advanced: AdvancedSettings | None = None


class ConversationsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_ref: str = Field(pattern=r"^acct_[0-9a-f]{24}$")


class ProbeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    conversation_ref: str = Field(pattern=_REF)
    probe_text: str = Field(min_length=1, max_length=200)
    confirm_send: bool


class RiskAck(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text_version: str = Field(max_length=64)


def manager_for(request: Request) -> ChannelManager:
    runtime_for(request)
    manager = getattr(request.app.state, "channel_manager", None)
    if manager is None:
        raise HTTPException(503, detail={"code": "SERVICE_UNAVAILABLE"})
    return manager


async def _require_wizard(request: Request, wizard_id: str | None) -> None:
    """An unknown wizard is rejected before any setting is changed."""
    if wizard_id:
        await run_in_threadpool(ChannelWizard(manager_for(request)).load, wizard_id)


async def _record(request: Request, wizard_id: str | None, step: str, code: str | None) -> None:
    if wizard_id:
        await run_in_threadpool(ChannelWizard(manager_for(request)).record_error, wizard_id, step, code)


@router.get("/settings")
async def get_settings(request: Request):
    manager = manager_for(request)
    return envelope(request, await run_in_threadpool(manager.read_settings))


@router.patch("/settings")
async def patch_settings(body: SettingsPatch, request: Request,
                         wizard_id: str | None = Query(None, pattern=_WIZARD)):
    manager = manager_for(request)
    await _require_wizard(request, wizard_id)
    patch = body.model_dump(exclude_unset=True)
    if "allowlist" in patch:
        patch["allowlist"] = [dict(item) for item in patch["allowlist"]]
    if "advanced" in patch:
        patch["advanced"] = {key: value for key, value in (patch["advanced"] or {}).items() if value is not None}
    step = ("account" if "account_ref" in patch else "allowlist" if "allowlist" in patch
            else "primary_user" if "primary_users" in patch else "activate")
    try:
        value = await manager.patch_settings(patch)
    except ChannelError as error:
        await _record(request, wizard_id, error.step or step, error.code)
        raise error.http() from None
    await _record(request, wizard_id, step, None)
    return envelope(request, value)


@router.post("/discover")
async def discover(request: Request, wizard_id: str | None = Query(None, pattern=_WIZARD)):
    manager = manager_for(request)
    await _require_wizard(request, wizard_id)
    try:
        value = await manager.discover()
    except ChannelError as error:
        await _record(request, wizard_id, "discover", error.code)
        raise error.http() from None
    await _record(request, wizard_id, "discover", None)
    if value["selection_required"]:
        await _record(request, wizard_id, "account", "WECHAT_ACCOUNT_SELECTION_REQUIRED")
    return envelope(request, value)


@router.post("/discover/conversations")
async def discover_conversations(body: ConversationsRequest, request: Request,
                                 wizard_id: str | None = Query(None, pattern=_WIZARD)):
    manager = manager_for(request)
    await _require_wizard(request, wizard_id)
    try:
        value = await manager.conversations(body.account_ref)
    except ChannelError as error:
        await _record(request, wizard_id, error.step or "allowlist", error.code)
        raise error.http() from None
    return envelope(request, value)


@router.post("/test")
async def probe(body: ProbeRequest, request: Request):
    manager = manager_for(request)
    if body.confirm_send is not True:
        raise HTTPException(422, detail={"code": "INVALID_INPUT", "field": "confirm_send"})
    try:
        value = await manager.probe(body.conversation_ref, body.probe_text)
    except ChannelError as error:
        raise error.http() from None
    return envelope(request, value)


@router.post("/replies/{failure_id}/retry")
async def retry_reply(request: Request, failure_id: str = Path(..., pattern=r"^rfail_[0-9a-f]{24}$")):
    """N8 third draft D3: resend one unsent reply part of this process; never calls the model."""
    manager = manager_for(request)
    try:
        value = await manager.retry_reply(failure_id)
    except ChannelError as error:
        raise error.http() from None
    return envelope(request, value)


@router.post("/sends/resume")
async def resume_sends(request: Request):
    """K29 (Q15 = B): 「我已核对，继续发送」 after an unconfirmed send; never resends that text."""
    manager = manager_for(request)
    try:
        value = await manager.resume_sends()
    except ChannelError as error:
        raise error.http() from None
    return envelope(request, value)


@router.post("/account/recheck")
async def recheck_account(request: Request):
    """K54 (Q29): read the logged-in WeChat account once, now; same view as ``GET /status``.
    While a check is running a second call does not queue another read."""
    return envelope(request, await manager_for(request).recheck_account())


@router.post("/restart", status_code=202)
async def restart(request: Request):
    manager = manager_for(request)
    try:
        value = await manager.restart()
    except ChannelError as error:
        raise error.http() from None
    return envelope(request, value)


@router.get("/status")
async def status(request: Request):
    return envelope(request, manager_for(request).status_view())


@router.get("/risk")
async def risk_text(request: Request):
    manager_for(request)
    return envelope(request, {"text_version": RISK_TEXT_VERSION, "paragraphs": list(RISK_TEXT)})


@router.post("/wizard", status_code=201)
async def create_wizard(request: Request):
    wizard = ChannelWizard(manager_for(request))
    return envelope(request, await run_in_threadpool(wizard.create))


@router.get("/wizard/{wizard_id}")
async def get_wizard(request: Request, wizard_id: str = Path(..., pattern=_WIZARD)):
    wizard = ChannelWizard(manager_for(request))
    return envelope(request, await run_in_threadpool(lambda: wizard.view(wizard.load(wizard_id))))


@router.post("/wizard/{wizard_id}/risk-ack")
async def wizard_risk_ack(body: RiskAck, request: Request, wizard_id: str = Path(..., pattern=_WIZARD)):
    manager = manager_for(request)
    wizard = ChannelWizard(manager)
    await run_in_threadpool(wizard.load, wizard_id)
    try:
        await manager.acknowledge_risk(body.text_version)
    except ChannelError as error:
        await _record(request, wizard_id, "risk_ack", error.code)
        raise error.http() from None
    await _record(request, wizard_id, "risk_ack", None)
    return envelope(request, await run_in_threadpool(lambda: wizard.view(wizard.load(wizard_id))))


@router.post("/wizard/{wizard_id}/activate", status_code=202)
async def wizard_activate(request: Request, wizard_id: str = Path(..., pattern=_WIZARD)):
    """Save ``enabled`` and start the restart job; never sends any message."""
    manager = manager_for(request)
    wizard = ChannelWizard(manager)
    await run_in_threadpool(wizard.load, wizard_id)
    code = await run_in_threadpool(manager.blocking_code)
    if code == "RISK_ACK_REQUIRED" or code is None:
        settings, _secret_values = await run_in_threadpool(manager.store.load)
        if not risk_ack_valid(settings):
            await _record(request, wizard_id, "risk_ack", "RISK_ACK_REQUIRED")
            raise ChannelError("RISK_ACK_REQUIRED", step="risk_ack").http()
    try:
        await manager.patch_settings({"enabled": True})
        job = await manager.restart()
    except ChannelError as error:
        await _record(request, wizard_id, "activate", error.code)
        raise error.http() from None
    await run_in_threadpool(lambda: wizard.start_first_message(wizard_id, job_id=job["job_id"]))
    await _record(request, wizard_id, "activate", None)
    return envelope(request, job)


@router.post("/wizard/{wizard_id}/first-message/retry")
async def wizard_first_message_retry(request: Request, wizard_id: str = Path(..., pattern=_WIZARD)):
    wizard = ChannelWizard(manager_for(request))
    await run_in_threadpool(wizard.start_first_message, wizard_id)
    return envelope(request, await run_in_threadpool(lambda: wizard.view(wizard.load(wizard_id))))


__all__ = ["router"]
