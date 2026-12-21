from fastapi import FastAPI, APIRouter, HTTPException, Request, BackgroundTasks, Header, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, Response, StreamingResponse
from dotenv import load_dotenv
from starlette.middleware.cors import CORSMiddleware
import os
import json
import asyncio
import httpx
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from pydantic import BaseModel
from typing import Optional, List, Dict, Any
from datetime import datetime, timezone

from services.audit import get_audit_log
from services.opportunity_service import get_opportunity_service, reset_opportunity_service
from services.leads_service import OutreachBlocked, get_leads_service, reset_leads_service
from services.airtable_service import AirtableWriteError
from services.slack_service import get_slack_alerter, is_configured as slack_is_configured
from services.playbook_service import get_playbook_service
from services.draft_service import get_draft_service, REVIEW_STATUSES
from services.handoff_service import get_handoff_service
from services.user_settings_service import (
    get_user_settings_service,
    _daily_target,
    DEFAULTS as USER_SETTINGS_DEFAULTS,
)
from services.airtable_settings_service import AirtableSettingsError
from services import intake_delivery, intake_routes, intake_store, quote_routes
from services.field_norm import (
    is_valid_email,
    is_valid_phone,
    normalize_email,
    resolved_email,
    resolved_phone,
)
from services.webhook_service import (
    init_webhook_manager,
    shutdown_webhook_manager,
    get_webhook_manager,
)


ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / '.env')


async def _lockin_loop(every: int = 300):
    log = logging.getLogger("bloodhound.lockin")
    await asyncio.sleep(60)
    while True:
        try:
            from services import lockin_service as lock
            svc = get_opportunity_service()
            leads = await _bg(svc.all) if hasattr(svc, "all") else []
            actions = await _bg(lambda: lock.tick(leads, svc=svc))
            if actions:
                log.info("Lock-in tick: %s", [(a["kind"], a.get("sms") or a.get("alerted")) for a in actions])
        except Exception as exc:  # noqa: BLE001
            log.warning("Lock-in tick failed: %s", type(exc).__name__)
        await asyncio.sleep(every)


async def _followup_clock_loop():
    """Weekdays at 10 AM CT. Clock Stage decides the step; flags go out on this pass."""
    log = logging.getLogger("bloodhound.followup_clock")
    await asyncio.sleep(90)
    ran_on = None
    while True:
        delay = 300
        try:
            from datetime import datetime
            from services import followup_clock_service as clock
            now = datetime.now(clock.CHICAGO)
            if clock.should_run_scheduled(now, already_ran=ran_on == now.date()):
                svc = get_opportunity_service()
                leads = await _bg(svc.all) if hasattr(svc, "all") else []
                actions = await _bg(lambda: clock.tick(leads, svc=svc, now=now))
                ran_on = now.date()
                if actions:
                    log.info("Follow-up clock: %s", [(a.get("kind"), a.get("status")) for a in actions])
            delay = clock.seconds_until_next_window(
                datetime.now(clock.CHICAGO), already_ran=ran_on == datetime.now(clock.CHICAGO).date()
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("Follow-up clock tick failed: %s", type(exc).__name__)
        await asyncio.sleep(delay)


async def _intake_delivery_loop():
    while True:
        try:
            await asyncio.to_thread(intake_delivery.process_delivery)
        except Exception as exc:
            logger.warning("Intake delivery unavailable: %s", type(exc).__name__)
        await asyncio.sleep(15)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Worker pool for _bg(): the default is min(32, cpu+4), which on a small
    # Render container is ~5 threads — a few slow Airtable reads can starve
    # every other request. Airtable calls are I/O-bound, so a wider pool is cheap.
    from concurrent.futures import ThreadPoolExecutor
    asyncio.get_running_loop().set_default_executor(
        ThreadPoolExecutor(max_workers=32, thread_name_prefix="airtable-io"))
    # Startup: register the Airtable webhook (idempotent).
    try:
        await init_webhook_manager()
    except Exception:
        logging.getLogger("bloodhound").exception("Webhook init failed at startup")
    # Slack alerter init — logs a one-time warning if webhook URL is absent.
    try:
        get_slack_alerter()
    except Exception:
        logging.getLogger("bloodhound").exception("Slack alerter init failed at startup")
    # Phone secretary: render the fixed lines (greeting, voicemail prompt)
    # with the human-sounding voice in the background, so the first caller
    # hears <Play> of cached audio instead of waiting on <Say> synthesis.
    try:
        from services import phone_secretary_service as _secretary
        _app.state.phone_audio_task = asyncio.create_task(_secretary.warm_audio())
    except Exception:
        logging.getLogger("bloodhound").exception("Phone audio warmup did not start")
    # Same-day lock-in: day-before YES text, 2-hour reminder, no-YES flag. Markers live on
    # the leads, so a restart loses nothing. LOCKIN_TICKS=off turns the loop off.
    if (os.environ.get("LOCKIN_TICKS") or "on").strip().lower() != "off":
        _app.state.lockin_task = asyncio.create_task(_lockin_loop())
    # Follow-up clock: weekday 10 AM CT. Missed call, yes-before-quote, and
    # quote-sent each have their own steps. FOLLOWUP_CLOCK_TICKS=off leaves the
    # loop unstarted. Live sends also wait for FOLLOWUP_CLOCK_START_DATE
    # (default 2026-12-04).
    if (os.environ.get("FOLLOWUP_CLOCK_TICKS") or "on").strip().lower() != "off":
        _app.state.followup_clock_task = asyncio.create_task(_followup_clock_loop())
    # Research does not start from this process. A restart used to arm a
    # 24-hour timer and could spend the day's cap ten minutes after every
    # deploy. The morning cron calls POST /api/enrichment/run instead.
    intake_task = asyncio.create_task(_intake_delivery_loop()) if intake_store.configured() else None
    yield
    if intake_task:
        intake_task.cancel()
    # Shutdown: best-effort webhook cleanup.
    try:
        await shutdown_webhook_manager()
    except Exception:
        pass


# The public /docs map listed every button, including send and research.
# Ryan uses the website, not the schema browser.
app = FastAPI(
    title="GEAUXleads Intelligence API",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)
api_router = APIRouter(prefix="/api")

logging.basicConfig(level=logging.INFO,
                    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
logger = logging.getLogger("bloodhound")
logging.getLogger("uvicorn.access").addFilter(intake_routes.RedactIntakeToken())
logging.getLogger("uvicorn.access").addFilter(quote_routes.RedactQuoteToken())


async def _bg(fn, /, *args, **kwargs):
    """Run a blocking (sync) service call in a worker thread.

    The Airtable-backed services are synchronous, but the API layer is async.
    Calling them directly would stall the event loop on every cache miss or
    slow Airtable response, freezing all concurrent requests. Routing them
    through asyncio.to_thread keeps the loop responsive.
    """
    return await asyncio.to_thread(fn, *args, **kwargs)


class StatusUpdate(BaseModel):
    status: str


class MissionUpdate(BaseModel):
    daily_mission: str


class ActivityEntry(BaseModel):
    type: str
    note: Optional[str] = None


class FieldUpdate(BaseModel):
    status: Optional[str] = None
    ryans_decision: Optional[str] = None
    next_follow_up: Optional[str] = None
    outcome: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    notes: Optional[str] = None
    decision_maker: Optional[str] = None
    company: Optional[str] = None
    clock_stage: Optional[str] = None
    next_touch: Optional[str] = None
    enrichment_status: Optional[str] = None
    contact_confidence: Optional[str] = None
    contact_readiness: Optional[str] = None
    public_contact_evidence: Optional[str] = None
    source_url: Optional[str] = None
    owner: Optional[str] = None
    owner_mailing_address: Optional[str] = None


class ResultUpdate(BaseModel):
    """A human-confirmed outcome. This never opens or sends a message."""
    event: str
    channel: Optional[str] = None
    note: Optional[str] = None


@api_router.get("/")
async def root():
    return {"service": "GEAUXleads Intelligence API", "status": "online"}


@api_router.get("/health")
async def health():
    """Cheap liveness check. Stays open, and does not load the leads list.

    A deleted line once crashed every /api/leads route while this check
    still returned ok. Use /api/health/deep after a deploy to prove the
    leads path. Do not poll deep on a timer: each miss re-reads Airtable.
    """
    svc = get_opportunity_service()
    return {"ok": True, "backend": svc.backend_name, "count": await _bg(svc.count, )}


@api_router.get("/health/deep")
async def health_deep():
    """Load the leads list. Open on purpose, and it returns counts only.

    A NameError in the leads service (the deleted `_singleton` line)
    shows up here as ok: false. Lead names, phones, and emails do not.
    """
    errors = []
    opp_count = None
    lead_count = None
    backend = None
    try:
        svc = get_opportunity_service()
        backend = svc.backend_name
        opp_count = await _bg(svc.count)
    except Exception as exc:  # noqa: BLE001
        logger.exception("deep health: opportunities failed")
        errors.append(f"opportunities: {type(exc).__name__}")
    try:
        leads = get_leads_service()
        if leads is None:
            errors.append("leads: service is not available")
        else:
            lead_count = len(await _bg(leads.all))
    except Exception as exc:  # noqa: BLE001
        logger.exception("deep health: leads failed")
        errors.append(f"leads: {type(exc).__name__}")
    body = {
        "ok": not errors,
        "backend": backend,
        "opportunities": opp_count,
        "leads": lead_count,
        "errors": errors,
    }
    if errors:
        return JSONResponse(status_code=503, content=body)
    return body


@api_router.get("/opportunities")
async def list_opportunities(
    source: Optional[str] = None,
    status: Optional[str] = None,
    priority_band: Optional[str] = None,
    daily_mission: Optional[str] = None,
    project_type: Optional[str] = None,
    min_score: Optional[float] = None,
    q: Optional[str] = None,
    lane: Optional[str] = None,
    sort: Optional[str] = "lead_score",
    view: Optional[str] = None,
):
    svc = get_opportunity_service()
    return await _bg(svc.list, 
        source=source,
        status=status,
        priority_band=priority_band,
        daily_mission=daily_mission,
        project_type=project_type,
        min_score=min_score,
        q=q,
        lane=lane,
        sort=sort,
        view=view,
    )


@api_router.get("/opportunities/lanes")
async def lane_breakdown():
    """Counts + pipeline value per lane."""
    from services.airtable_service import LANES, LANE_LABELS as LABEL
    svc = get_opportunity_service()
    all_ops = await _bg(svc.all, ) if hasattr(svc, "all") else []
    out = []
    for lane in LANES:
        rows = [o for o in all_ops if o.get("lane") == lane]
        active = [o for o in rows if o.get("status") not in ("Won", "Lost", "Disqualified")]
        value = sum((o.get("estimated_value") or 0) for o in active)
        scored = [o for o in active if isinstance(o.get("priority_score"), (int, float))]
        scored.sort(key=lambda o: -o["priority_score"])
        out.append({
            "lane": lane,
            "label": LABEL[lane],
            "total": len(rows),
            "active": len(active),
            "pipeline_value": value,
            "top_score": (scored[0].get("priority_score") if scored else None),
        })
    return out


@api_router.get("/opportunities/top-by-lane")
async def top_by_lane(limit: int = 4):
    """Top N per lane, ranked by canonical Lead score."""
    from services.airtable_service import LANES, sort_opportunities as _sort_ops
    svc = get_opportunity_service()
    all_ops = await _bg(svc.all, ) if hasattr(svc, "all") else []
    out = {}
    for lane in LANES:
        rows = [o for o in all_ops
                if o.get("lane") == lane
                and o.get("status") not in ("Won", "Lost", "Disqualified")]
        out[lane] = _sort_ops(rows, mode="lead_score")[:limit]
    return out


@api_router.get("/opportunities/summary")
async def summary():
    svc = get_opportunity_service()
    return await _bg(svc.summary, )


@api_router.get("/opportunities/missions")
async def missions_grouped():
    svc = get_opportunity_service()
    return await _bg(svc.group_by_mission, )


@api_router.get("/opportunities/pipeline")
async def pipeline():
    svc = get_opportunity_service()
    return await _bg(svc.pipeline_counts, )


@api_router.get("/scoreboard/warming")
async def warming_scoreboard():
    """Reply-rate scoreboard for the four-touch warm-up sequence.

    Read-only rollup over logged touches — never writes, never contacts anyone.
    Per touch N (1-4): reached = leads with attempt >= N; replied = leads with
    attempt == N and a confirmed reply. Reply rate = replied / reached.
    A reply is only counted when Ryan confirmed it (flag_reply_received);
    nothing is inferred from inboxes.
    """
    svc = get_opportunity_service()

    def _coerce_int(v):
        try:
            return int(v)
        except (TypeError, ValueError):
            return 0

    def _is_true(v):
        return v is True or v == 1 or (isinstance(v, str) and v.strip().lower() in {"true", "yes", "checked"})

    all_opps = await _bg(svc.all, )
    touched = [o for o in all_opps if _coerce_int(o.get("outreach_attempt")) >= 1]

    touches = []
    for n in (1, 2, 3, 4):
        reached = [o for o in touched if _coerce_int(o.get("outreach_attempt")) >= n]
        replied = [o for o in reached
                   if _coerce_int(o.get("outreach_attempt")) == n and _is_true(o.get("flag_reply_received"))]
        rate = round(len(replied) / len(reached) * 100) if reached else None
        touches.append({
            "touch": n,
            "reached": len(reached),
            "replied": len(replied),
            "reply_rate_pct": rate,
        })

    leads = []
    for o in touched:
        attempt = _coerce_int(o.get("outreach_attempt"))
        leads.append({
            "id": o.get("id"),
            "name": o.get("name") or "Unnamed",
            "touch": attempt,
            "channel": o.get("outreach_channel") or "",
            "status": o.get("outreach_status") or "",
            "replied": _is_true(o.get("flag_reply_received")),
            "date_replied": o.get("date_replied") or "",
            "reply_summary": o.get("reply_summary") or "",
            "estimate": _is_true(o.get("flag_estimate")),
            "won": _is_true(o.get("flag_won")),
            "next_follow_up": o.get("next_follow_up") or "",
            "message_sent_date": o.get("message_sent_date") or "",
            "date_contacted": o.get("date_contacted") or "",
        })
    leads.sort(key=lambda l: (l["touch"], l["name"]))

    total_replied = sum(1 for o in touched if _is_true(o.get("flag_reply_received")))
    return {
        "touched_leads": len(touched),
        "replied_leads": total_replied,
        "estimate_leads": sum(1 for o in touched if _is_true(o.get("flag_estimate"))),
        "won_leads": sum(1 for o in touched if _is_true(o.get("flag_won"))),
        "touches": touches,
        "leads": leads,
        "empty": len(touched) == 0,
    }


@api_router.get("/opportunities/recent")
async def recent(limit: int = 10):
    svc = get_opportunity_service()
    return await _bg(svc.recent, limit=limit)


@api_router.get("/opportunities/top")
async def top(limit: int = 10):
    svc = get_opportunity_service()
    return await _bg(svc.top, limit=limit)


@api_router.get("/opportunities/duplicates")
async def opportunity_duplicates():
    """Duplicate groups and which record was elected canonical.

    Declared before /opportunities/{opp_id} so the literal path wins the match.
    """
    svc = get_opportunity_service()
    if not hasattr(svc, "duplicates_report"):
        return {"backend": svc.backend_name, "duplicate_groups": 0, "groups": []}
    return await _bg(svc.duplicates_report, )


@api_router.get("/opportunities/{opp_id}")
async def get_opportunity(opp_id: str, fresh: bool = False):
    svc = get_opportunity_service()
    # fresh=true re-reads this one record from Airtable first, so a page
    # waiting on a Make agent's write-back sees it without the cache TTL.
    if fresh and hasattr(svc, "_refresh_one"):
        await _bg(svc._refresh_one, opp_id)
    opp = await _bg(svc.get, opp_id)
    if not opp:
        raise HTTPException(status_code=404, detail="Opportunity not found")
    return opp


@api_router.patch("/opportunities/{opp_id}/status")
async def update_status(opp_id: str, body: StatusUpdate):
    svc = get_opportunity_service()
    updated = await _bg(svc.update_status, opp_id, body.status)
    if not updated:
        raise HTTPException(status_code=404, detail="Opportunity not found")
    return updated


# ---------- Pass (disqualify with a reason) ----------
# One tap from Home or the detail page. The reason feeds the classifier
# learning loop; see services/rejection_service.py.

class PassBody(BaseModel):
    reason: str
    note: Optional[str] = None


class PassUndoBody(BaseModel):
    previous_status: Optional[str] = None


@api_router.get("/rejection-reasons")
async def rejection_reasons():
    from services.rejection_service import REJECTION_REASONS
    return [{"key": r["key"], "label": r["label"], "detail": r["detail"]} for r in REJECTION_REASONS]


@api_router.get("/pass-backlog")
async def pass_backlog(limit: int = 200):
    """Disqualified leads with no real Rejection reason, newest first."""
    from services.rejection_service import backlog
    return await _bg(backlog, get_opportunity_service(), max(1, min(limit, 500)))


@api_router.post("/opportunities/{opp_id}/pass")
async def pass_opportunity(opp_id: str, body: PassBody):
    from services.rejection_service import UnknownReason, pass_lead
    try:
        result = await _bg(pass_lead, get_opportunity_service(), opp_id, body.reason, body.note)
    except UnknownReason as e:
        raise HTTPException(status_code=422, detail=str(e))
    except AirtableWriteError as e:
        raise HTTPException(status_code=e.status_code, detail=str(e))
    if result is None:
        raise HTTPException(status_code=404, detail="Opportunity not found")
    get_audit_log().record(
        action="pass", entity_id=opp_id, entity_type="opportunity", outcome="accepted",
        reason=result["rejection_reason_written"],
        changes={"Rejection reason": result["rejection_reason_written"],
                 **({"Status": "Disqualified"} if result["status_changed"] else {})},
    )
    return result


@api_router.post("/opportunities/{opp_id}/pass/undo")
async def undo_pass_opportunity(opp_id: str, body: PassUndoBody):
    from services.rejection_service import undo_pass
    try:
        opp = await _bg(undo_pass, get_opportunity_service(), opp_id, body.previous_status)
    except AirtableWriteError as e:
        raise HTTPException(status_code=e.status_code, detail=str(e))
    if opp is None:
        raise HTTPException(status_code=404, detail="Opportunity not found")
    get_audit_log().record(action="pass_undone", entity_id=opp_id, entity_type="opportunity",
                           outcome="accepted", changes={"Status": body.previous_status})
    return opp


# ---------- Waiting on you (AI-approved signals not yet on the list) ----------
# See services/promotion_service.py: the Make promotion scenario stopped
# moving approved permits into Leads, so Ryan can do it here, one tap each.

@api_router.get("/pipeline/waiting")
async def pipeline_waiting():
    from services.promotion_service import get_promotion_service
    svc = get_promotion_service()
    if svc is None:
        return {"available": False, "items": [], "count": 0}
    try:
        items = await _bg(svc.waiting)
    except Exception as e:  # noqa: BLE001
        logger.exception("pipeline/waiting read failed")
        raise HTTPException(status_code=502, detail=f"Could not read Raw Signals: {e}")
    return {"available": True, "items": items, "count": len(items)}


@api_router.post("/pipeline/waiting/{raw_id}/promote")
async def pipeline_promote(raw_id: str):
    from services.promotion_service import AlreadyHandled, get_promotion_service
    svc = get_promotion_service()
    if svc is None:
        raise HTTPException(status_code=503, detail="Airtable is not configured")
    try:
        result = await _bg(svc.promote, raw_id)
    except AlreadyHandled as e:
        raise HTTPException(status_code=409, detail=str(e))
    except Exception as e:  # noqa: BLE001
        logger.exception("promote %s failed", raw_id)
        raise HTTPException(status_code=502, detail=f"Could not add it to your list: {e}")
    osvc = get_opportunity_service()
    if hasattr(osvc, "force_refresh"):
        await _bg(osvc.force_refresh)
    get_audit_log().record(action="promote_signal", entity_id=raw_id, entity_type="raw_signal",
                           outcome="accepted", changes={"Lead": result.get("lead_id")})
    return result


@api_router.post("/pipeline/waiting/{raw_id}/pass")
async def pipeline_pass(raw_id: str, body: PassBody):
    from services.promotion_service import AlreadyHandled, get_promotion_service
    from services.rejection_service import UnknownReason
    svc = get_promotion_service()
    if svc is None:
        raise HTTPException(status_code=503, detail="Airtable is not configured")
    try:
        result = await _bg(svc.pass_signal, raw_id, body.reason, body.note)
    except UnknownReason as e:
        raise HTTPException(status_code=422, detail=str(e))
    except AlreadyHandled as e:
        raise HTTPException(status_code=409, detail=str(e))
    except Exception as e:  # noqa: BLE001
        logger.exception("pass signal %s failed", raw_id)
        raise HTTPException(status_code=502, detail=f"Could not save the pass: {e}")
    get_audit_log().record(action="pass_signal", entity_id=raw_id, entity_type="raw_signal",
                           outcome="accepted", reason=result["promotion_status"])
    return result


@api_router.patch("/opportunities/{opp_id}/mission")
async def update_mission(opp_id: str, body: MissionUpdate):
    svc = get_opportunity_service()
    try:
        updated = await _bg(svc.update_mission, opp_id, body.daily_mission)
    except AirtableWriteError as e:
        raise HTTPException(status_code=e.status_code, detail=str(e))
    if not updated:
        raise HTTPException(status_code=404, detail="Opportunity not found")
    return updated


@api_router.post("/opportunities/{opp_id}/activity")
async def add_activity(opp_id: str, body: ActivityEntry):
    svc = get_opportunity_service()
    try:
        updated = await _bg(svc.add_activity, opp_id, body.type, body.note)
    except AirtableWriteError as e:
        raise HTTPException(status_code=e.status_code, detail=str(e))
    if not updated:
        raise HTTPException(status_code=404, detail="Opportunity not found")
    return updated


@api_router.patch("/opportunities/{opp_id}/fields")
async def update_fields(opp_id: str, body: FieldUpdate):
    svc = get_opportunity_service()
    # Accept empty-string values as explicit "clear" intent.
    payload = {k: v for k, v in body.model_dump(exclude_unset=True).items()}
    if not payload:
        # Silent-ignore: nothing to write, just return current DTO.
        current = await _bg(svc.get, opp_id)
        if not current:
            raise HTTPException(status_code=404, detail="Opportunity not found")
        return current
    # Validate contact fields before they reach Airtable — the frontend only
    # offers "save" on parsed values, but this is the trust boundary.
    if "phone" in payload and payload["phone"]:
        if not is_valid_phone(payload["phone"]):
            raise HTTPException(status_code=422, detail="That phone number doesn't look valid")
    if "email" in payload and payload["email"]:
        normalized = normalize_email(payload["email"])
        if not normalized or not is_valid_email(normalized):
            raise HTTPException(status_code=422, detail="That email address doesn't look valid")
        payload["email"] = normalized
    for text_key in (
        "decision_maker",
        "company",
        "clock_stage",
        "enrichment_status",
        "contact_confidence",
        "contact_readiness",
        "public_contact_evidence",
        "source_url",
        "owner",
        "owner_mailing_address",
    ):
        if text_key in payload and isinstance(payload[text_key], str):
            payload[text_key] = payload[text_key].strip()
    if "notes" in payload and isinstance(payload["notes"], str):
        payload["notes"] = payload["notes"].strip()
    if hasattr(svc, "update_fields"):
        try:
            updated = await _bg(svc.update_fields, opp_id, payload)
        except AirtableWriteError as e:
            raise HTTPException(status_code=e.status_code, detail=str(e))
    else:
        # Sample backend: apply supported keys one-by-one
        updated = await _bg(svc.get, opp_id)
        if not updated:
            raise HTTPException(status_code=404, detail="Opportunity not found")
        if "status" in payload:
            updated = await _bg(svc.update_status, opp_id, payload["status"])
        for k in (
            "ryans_decision", "next_follow_up", "outcome", "notes", "decision_maker", "company",
            "phone", "email", "clock_stage", "next_touch", "enrichment_status",
            "contact_confidence", "contact_readiness", "public_contact_evidence",
            "source_url", "owner", "owner_mailing_address",
        ):
            if k in payload and updated is not None:
                updated[k] = payload[k]
    if not updated:
        raise HTTPException(status_code=404, detail="Opportunity not found")
    return updated


@api_router.post("/opportunities/{opp_id}/result")
async def record_result(opp_id: str, body: ResultUpdate):
    """Persist a result only after Ryan explicitly confirms it in the app.

    The "sent" and "followup_sent" events also advance the four-touch
    outreach sequence (services.followup_sequence): each logged touch bumps
    `Outreach attempt` and schedules `Next followup`; touch 4 closes the lead
    as Lost. Once the sequence is complete the endpoint refuses further
    sends with a 422 — a Lost lead can't get a fifth message.
    """
    from services.followup_sequence import advance as _advance_touch, coerce_attempt as _coerce_attempt

    event = (body.event or "").strip().lower()
    channel = (body.channel or "").strip()
    if event not in {"sent", "replied", "estimate_requested", "not_interested", "no_response", "followup_sent"}:
        raise HTTPException(status_code=422, detail="Unknown result")
    if channel and channel not in {"Text", "Email", "Call", "Other"}:
        raise HTTPException(status_code=422, detail="Unknown contact method")

    svc = get_opportunity_service()
    current = await _bg(svc.get, opp_id) if hasattr(svc, "get") else None
    if not current:
        raise HTTPException(status_code=404, detail="Opportunity not found")

    if event in {"sent", "followup_sent"}:
        # The sequence needs a real `Outreach attempt` column. Without this
        # check the write layer would silently drop the attempt counter
        # (unknown fields are filtered) while still scheduling Next
        # followup — a lead stuck re-doing "Touch 1 of 4" forever. Fail
        # honestly instead: 422 with instructions to add the field by hand.
        # GEAUXleads never auto-creates it.
        require_field = getattr(svc, "_require_custom_field", None)
        if callable(require_field):
            try:
                require_field("outreach_attempt", "Outreach attempt", "Number")
            except AirtableWriteError as e:
                raise HTTPException(status_code=e.status_code, detail=str(e))

    attempt = _coerce_attempt(current.get("outreach_attempt"))

    now = datetime.now(timezone.utc).isoformat()
    updates: Dict[str, Any] = {}
    from services.airtable_service import status_after_contact as _status_after_contact
    if event == "sent":
        # A sent message means the conversation has started: Status moves
        # from New / Needs research / Ready to "Conversation started".
        if attempt >= 4:
            raise HTTPException(status_code=422, detail="All 4 outreach touches are used — the sequence is complete")
        touch = _advance_touch(attempt)
        updates = {
            "outreach_status": "Sent",
            "outreach_channel": channel or "Other",
            "message_sent_date": now,
            "date_contacted": now,
            "outreach_attempt": touch["outreach_attempt"],
            "next_follow_up": touch["next_follow_up"] or "",
        }
        new_status = _status_after_contact(current.get("status_raw"))
        if new_status:
            updates["status"] = new_status
    elif event == "followup_sent":
        # Touches 2-4, logged from the Contacted follow-up panel.
        if attempt >= 4:
            raise HTTPException(status_code=422, detail="All 4 outreach touches are used — the sequence is complete")
        touch = _advance_touch(attempt)
        updates = {
            "outreach_status": "Sent",
            "outreach_channel": channel or "Other",
            "message_sent_date": now,
            "outreach_attempt": touch["outreach_attempt"],
            "next_follow_up": touch["next_follow_up"] or "",
        }
        if touch["closes_lead"]:
            # Touch 4 was the breakup email — the sequence is over.
            updates["status"] = "Lost"
    elif event == "replied":
        updates = {
            "outreach_status": "Replied",
            "reply_classification": "Needs more information",
            "reply_summary": body.note or "Reply received",
            "date_replied": now,
        }
        new_status = _status_after_contact(current.get("status_raw"))
        if new_status:
            updates["status"] = new_status
    elif event == "estimate_requested":
        updates = {
            "outreach_status": "Estimate requested",
            "reply_classification": "Interested",
            "reply_summary": body.note or "Estimate requested",
            "date_replied": now,
        }
    elif event == "not_interested":
        updates = {
            "outreach_status": "Not interested",
            "reply_classification": "Not interested",
            "reply_summary": body.note or "Not interested",
            "date_replied": now,
        }
    elif event == "no_response":
        updates = {"outreach_status": "No response"}

    try:
        updated = await _bg(svc.update_fields, opp_id, updates) if hasattr(svc, "update_fields") else None
    except AirtableWriteError as e:
        raise HTTPException(status_code=e.status_code, detail=str(e))
    if not updated:
        raise HTTPException(status_code=404, detail="Opportunity not found")
    return updated


@api_router.get("/config")
async def config():
    from services.opportunity_service import get_last_init_error
    svc = get_opportunity_service()
    return {
        "airtable_configured": bool(
            os.environ.get("AIRTABLE_API_KEY")
            and os.environ.get("AIRTABLE_BASE_ID")
            and os.environ.get("AIRTABLE_OPPORTUNITIES_TABLE")
        ),
        "airtable_enabled": os.environ.get("AIRTABLE_ENABLED", "").lower() == "true",
        "backend": svc.backend_name,
        # Reason the Airtable init failed (401, missing table, etc.) — null
        # when Airtable is live or was never attempted.
        "airtable_init_error": get_last_init_error(),
        # Airtable identifiers used only to construct DEEPLINKS in the UI
        # (e.g. "Open in Airtable" jump-links from locked-outreach notices).
        # Not secrets — base + table IDs are visible to any authenticated
        # Airtable user on the base. API key stays server-side.
        "airtable_base_id": os.environ.get("AIRTABLE_BASE_ID") or None,
        # Without the table ID an airtable.com record link 404s, so fall back
        # to the ID the opportunity service resolved from the base schema.
        "airtable_leads_table_id": (os.environ.get("AIRTABLE_LEADS_TABLE_ID")
                                    or getattr(svc, "_table_id", None)),
    }


@api_router.get("/schema")
async def schema():
    svc = get_opportunity_service()
    if hasattr(svc, "schema_report"):
        return await _bg(svc.schema_report, )
    return {"backend": svc.backend_name, "note": "No schema — running on sample data."}


@api_router.get("/cache-status")
async def cache_status():
    svc = get_opportunity_service()
    return await _bg(svc.cache_status, )


@api_router.post("/cache-refresh")
async def cache_refresh():
    svc = get_opportunity_service()
    return await _bg(svc.force_refresh, )


# ---------- Leads / Next Best Action ----------

class LeadAction(BaseModel):
    action: str  # approve | revert_approval | hold | release_hold | skip | do_not_contact
    confirm: Optional[bool] = False
    # Supplied by the client so a double-click or a retried request approves
    # once. Derived server-side (action + lead + UTC day) when omitted.
    idempotency_key: Optional[str] = None
    actor: Optional[str] = None
    reason: Optional[str] = None
    # Warning codes the operator explicitly saw and accepted in the confirm
    # dialog. Recorded on the audit event; warnings never gate the write.
    acknowledged_warnings: Optional[List[str]] = None


class LeadMessageUpdate(BaseModel):
    message: str
    actor: Optional[str] = None


def _require_leads_service():
    svc = get_leads_service()
    if not svc:
        raise HTTPException(status_code=503, detail="Leads service not available")
    return svc


def _blocked_response(exc: OutreachBlocked) -> JSONResponse:
    """409 rather than 400: the request was well-formed, the record's current
    state is what forbids it. Carries the structured verdict so the UI can list
    every blocker instead of showing one opaque error."""
    return JSONResponse(
        status_code=409,
        content={
            "detail": "Lead is not eligible for outreach.",
            "error": "outreach_blocked",
            "eligibility": exc.result.to_dict(),
        },
    )


@api_router.get("/leads/next-best-action")
async def leads_next_best_action():
    svc = get_leads_service()
    if not svc:
        return {
            "lead": None,
            "queue": None,
            "note": "Leads service not available — set AIRTABLE_ENABLED=true and ensure the Leads table exists.",
        }
    lead = await _bg(svc.pick_next_best_action, )
    if not lead:
        return {
            "lead": None,
            "queue": await _bg(svc.queue_stats, ),
            "note": "No qualified leads remaining in the queue.",
        }
    return {"lead": lead, "queue": await _bg(svc.queue_stats, )}


@api_router.get("/leads/no-contact-review")
async def no_contact_review():
    """Preview which "No usable contact" passes would be restored.

    Read-only. Does not write Airtable and does not call a paid lookup.
    Applying the plan is backend/scripts/reevaluate_no_contact_passes.py,
    and that script does nothing unless someone passes --apply.
    """
    from services.mail_door import review_no_contact_passes

    svc = get_opportunity_service()
    rows = await _bg(svc.all)
    return review_no_contact_passes(rows)


@api_router.get("/leads/duplicates")
async def leads_duplicates():
    svc = _require_leads_service()
    return await _bg(svc.duplicates_report, )


@api_router.get("/leads/{lead_id}/eligibility")
async def leads_eligibility(lead_id: str):
    """Read-only policy verdict. The UI uses this to disable and explain the
    approve control; the server re-evaluates on write regardless."""
    svc = _require_leads_service()
    result = await _bg(svc.eligibility_for_id, lead_id)
    if result is None:
        raise HTTPException(status_code=404, detail=f"Lead {lead_id} not found")
    return result.to_dict()


@api_router.get("/leads/{lead_id}/readiness")
async def leads_readiness(lead_id: str):
    """Missing fields and risk derived from live field values. Any AI-generated
    prose is returned under `advisory_*` keys and never drives eligibility."""
    svc = _require_leads_service()
    report = await _bg(svc.readiness, lead_id)
    if report is None:
        raise HTTPException(status_code=404, detail=f"Lead {lead_id} not found")
    return report


@api_router.post("/leads/{lead_id}/action")
async def leads_action(lead_id: str, body: LeadAction):
    svc = _require_leads_service()
    if await _bg(svc.get, lead_id) is None:
        raise HTTPException(status_code=404, detail=f"Lead {lead_id} not found")
    action = (body.action or "").lower()
    if action == "approve":
        if not body.confirm:
            raise HTTPException(
                status_code=400,
                detail="Confirmation required for Approve — the operator must "
                       "acknowledge the recipient and any warnings.",
            )
        try:
            return await _bg(svc.approve, lead_id,
                               idempotency_key=body.idempotency_key,
                               actor=body.actor,
                               acknowledged_warnings=body.acknowledged_warnings)
        except OutreachBlocked as exc:
            return _blocked_response(exc)
    if action == "revert_approval":
        return await _bg(svc.revert_approval, lead_id, actor=body.actor, reason=body.reason)
    if action == "hold":
        return await _bg(svc.hold, lead_id, actor=body.actor)
    if action == "release_hold":
        if ((await _bg(svc.get, lead_id)) or {}).get("hunt_status") != "Paused":
            raise HTTPException(status_code=409, detail="Lead is not on hold (Hunt status is not Paused)")
        return await _bg(svc.release_hold, lead_id, actor=body.actor)
    if action == "skip":
        return await _bg(svc.skip, lead_id, actor=body.actor)
    if action == "do_not_contact":
        if not body.confirm:
            raise HTTPException(status_code=400,
                                detail="Confirmation required for Do Not Contact")
        return await _bg(svc.do_not_contact, lead_id, actor=body.actor)
    raise HTTPException(status_code=400, detail=f"Unknown action: {body.action}")


@api_router.patch("/leads/{lead_id}/message")
async def leads_update_message(lead_id: str, body: LeadMessageUpdate):
    svc = _require_leads_service()
    updated = await _bg(svc.update_message, lead_id, body.message, actor=body.actor)
    if not updated:
        raise HTTPException(status_code=404, detail="Message update failed")
    return updated


# ---------- Audit & ingestion diagnostics ----------

@api_router.get("/audit/events")
async def audit_events(limit: int = 50, entity_id: Optional[str] = None,
                       action: Optional[str] = None):
    """Recent decisions from the in-process sink.

    Empty after a restart — the durable record is the structured `audit ...`
    log line. See docs/INTEGRATIONS.md for swapping in a persistent sink.
    """
    events = get_audit_log().recent(limit=limit, entity_id=entity_id, action=action)
    return {"events": events, "count": len(events), "durable": False}


@api_router.get("/diagnostics/ingestion")
async def ingestion_diagnostics_report():
    svc = get_opportunity_service()
    if not hasattr(svc, "ingestion_report"):
        return {
            "backend": svc.backend_name,
            "note": "Ingestion diagnostics require the live Airtable backend.",
        }
    return await _bg(svc.ingestion_report, )


@api_router.post("/admin/reload")
async def reload_service():
    reset_opportunity_service()
    reset_leads_service()
    svc = get_opportunity_service()
    get_leads_service()
    return {"ok": True, "backend": svc.backend_name}


# ============================================================================
# Airtable webhook receiver + live SSE stream
# ============================================================================

async def _handle_ping_background():
    """Fetch payloads, invalidate caches, broadcast to SSE subscribers."""
    mgr = get_webhook_manager()
    if not mgr:
        return
    try:
        payloads = await mgr.fetch_payloads()
    except Exception:
        logger.exception("webhook: fetch_payloads failed")
        return
    if not payloads:
        return
    # Invalidate both service caches so the next read fetches fresh data.
    opps = get_opportunity_service()
    if hasattr(opps, "force_refresh"):
        try:
            await asyncio.to_thread(opps.force_refresh)
        except Exception:
            logger.exception("webhook: opps force_refresh failed")
    leads = get_leads_service()
    if leads and hasattr(leads, "_refresh_cache"):
        try:
            await asyncio.to_thread(leads._refresh_cache, True)
        except Exception:
            logger.exception("webhook: leads refresh failed")
    # Summarise the change types for the client.
    changed_records = set()
    for p in payloads:
        for _tbl_id, tbl in (p.get("changedTablesById") or {}).items():
            for rid in (tbl.get("changedRecordsById") or {}):
                changed_records.add(rid)
            for rid in (tbl.get("createdRecordsById") or {}):
                changed_records.add(rid)
    await mgr.broadcast({
        "type": "airtable_change",
        "payload_count": len(payloads),
        "changed_record_ids": sorted(changed_records),
        "at": datetime.now(timezone.utc).isoformat(),
    })
    # Fire Band A Slack alerts (best-effort — never blocks the SSE broadcast).
    try:
        alerter = get_slack_alerter()
        if alerter and slack_is_configured():
            opps_svc = get_opportunity_service()
            band_a = [o for o in await _bg(opps_svc.all, ) if o.get("priority_band") == "A"]
            if band_a:
                await alerter.evaluate_and_alert(band_a)
    except Exception:
        logger.exception("webhook: slack alerter failed")


@app.post("/api/airtable/webhook")
async def airtable_webhook_receiver(request: Request):
    mgr = get_webhook_manager()
    if not mgr:
        raise HTTPException(status_code=503, detail="Webhook manager not initialized")
    body = await request.body()
    signature = request.headers.get("x-airtable-content-mac") or request.headers.get("X-Airtable-Content-MAC")
    if not mgr.verify_signature(body, signature):
        logger.warning("webhook: signature verification failed")
        raise HTTPException(status_code=401, detail="Invalid signature")
    # Airtable expects a fast 200. Do the heavy lift on the event loop.
    asyncio.create_task(_handle_ping_background())
    return {"ok": True}


@api_router.get("/live/stream")
async def live_stream(request: Request):
    """SSE stream that emits an 'update' event whenever Airtable pings us."""
    mgr = get_webhook_manager()
    if not mgr:
        raise HTTPException(status_code=503, detail="Live stream not available")

    async def event_gen():
        q = await mgr.subscribe()
        try:
            # Initial hello so the client's onopen fires reliably.
            yield "event: ready\ndata: {}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    evt = await asyncio.wait_for(q.get(), timeout=25.0)
                except asyncio.TimeoutError:
                    # heartbeat keeps proxies from killing the connection
                    yield ": heartbeat\n\n"
                    continue
                yield f"event: update\ndata: {json.dumps(evt)}\n\n"
        finally:
            await mgr.unsubscribe(q)

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@api_router.get("/live/status")
async def live_status():
    mgr = get_webhook_manager()
    if not mgr:
        return {"registered": False}
    return {
        "registered": bool(mgr.webhook_id),
        "webhook_id": mgr.webhook_id,
        "table_id": mgr.table_id,
        "notification_url": mgr.notification_url,
        "cursor": mgr.cursor,
        "subscribers": len(mgr._subscribers),
    }


@api_router.post("/live/reregister")
async def live_reregister():
    """Force a fresh webhook registration (rotates the mac secret)."""
    from services.webhook_service import _manager as _cur, init_webhook_manager  # local import to reset singleton
    try:
        if _cur is not None:
            await _cur.unregister()
    except Exception:
        pass
    import services.webhook_service as ws
    ws._manager = None
    mgr = await init_webhook_manager()
    if not mgr:
        raise HTTPException(status_code=500, detail="Re-registration failed")
    return {"ok": True, "webhook_id": mgr.webhook_id}


# ============================================================================
# Slack alerts — status + manual trigger. Webhook URL is NEVER exposed.
# ============================================================================
@api_router.get("/slack/alerts/status")
async def slack_alerts_status():
    """Reports whether Slack alerts are wired up. Does NOT return the URL."""
    alerter = get_slack_alerter()
    configured = slack_is_configured()
    tracked = 0
    last_alert = None
    if alerter and configured:
        try:
            tracked = await alerter._col.count_documents({})
            last = await alerter._col.find_one(sort=[("alert_sent_at", -1)])
            if last:
                last_alert = {
                    "opportunity_id": last.get("opportunity_id"),
                    "alert_sent_at": last.get("alert_sent_at"),
                    "last_alerted_score": last.get("last_alerted_score"),
                    "last_reason": last.get("last_reason"),
                }
        except Exception:
            logger.exception("slack status query failed")
    return {
        "configured": configured,
        "score_delta_threshold": 10.0,
        "tracked_alerts_total": tracked,
        "last_alert": last_alert,
    }


# ============================================================================
# Draft a Note — Message Playbooks (Airtable, read-only) + Outreach Drafts
# (Mongo-backed CRUD) + SMS Draft (Airtable Notes field). DRAFT-ONLY.
# There is no send path in this file — never has been, never will be.
# ============================================================================
@api_router.get("/message-playbooks")
async def list_message_playbooks():
    svc = get_playbook_service()
    if not svc:
        return {"available": False, "playbooks": []}
    playbooks = await _bg(svc.list, )
    safe = [
        {
            "id": p.get("id"),
            "playbook_id": p.get("playbook_id"),
            "name": p.get("name"),
            "audience_type": p.get("audience_type"),
            "audience_slug": p.get("audience_slug"),
            "channel": p.get("channel"),
            "default_subject": p.get("default_subject"),
            "default_draft": p.get("default_draft"),
            "editable_variables": p.get("editable_variables"),
            "voice_rules": p.get("voice_rules"),
            "approval_note": p.get("approval_note"),
        }
        for p in playbooks
    ]
    return {"available": True, "playbooks": safe}


class PlaybookUpdate(BaseModel):
    default_subject: Optional[str] = None
    default_draft: Optional[str] = None


@api_router.patch("/message-playbooks/{playbook_id}")
async def update_message_playbook(playbook_id: str, payload: PlaybookUpdate):
    """Update Default Subject / Default Draft on a playbook record in
    Airtable. Restricted to those two fields — never touches Audience Type,
    Voice Rules, Status, or anything else in the table."""
    svc = get_playbook_service()
    if not svc:
        raise HTTPException(status_code=503, detail="Playbook service unavailable")
    patch = {k: v for k, v in payload.model_dump().items() if v is not None}
    if not patch:
        raise HTTPException(status_code=422, detail="No editable fields provided")
    try:
        updated = await _bg(svc.update, playbook_id, patch)
    except Exception:
        raise HTTPException(status_code=502, detail="Airtable update failed")
    if not updated:
        raise HTTPException(status_code=404, detail="Playbook not found")
    return {
        "id": updated.get("id"),
        "playbook_id": updated.get("playbook_id"),
        "name": updated.get("name"),
        "audience_type": updated.get("audience_type"),
        "audience_slug": updated.get("audience_slug"),
        "default_subject": updated.get("default_subject"),
        "default_draft": updated.get("default_draft"),
    }


class DraftCreate(BaseModel):
    opportunity_id: str
    opportunity_name: Optional[str] = None
    selected_playbook: Optional[str] = None
    subject: Optional[str] = ""
    body: Optional[str] = ""
    internal_note: Optional[str] = ""
    review_status: Optional[str] = "Draft"


class DraftUpdate(BaseModel):
    subject: Optional[str] = None
    body: Optional[str] = None
    internal_note: Optional[str] = None
    selected_playbook: Optional[str] = None
    review_status: Optional[str] = None


@api_router.get("/drafts")
async def list_drafts(opportunity_id: str):
    svc = get_draft_service()
    if not svc:
        return {"available": False, "drafts": []}
    drafts = await svc.list_for_opportunity(opportunity_id)
    return {"available": True, "drafts": drafts}


@api_router.get("/drafts/queue")
async def draft_review_queue(
    status: str = "Ready for Ryan review",
    limit: int = 200,
):
    """List every draft matching the requested review status, newest first.
    Also returns a status breakdown so the UI can show live counts."""
    svc = get_draft_service()
    if not svc:
        return {"available": False, "status": status, "drafts": [], "counts": {}}
    if status not in REVIEW_STATUSES:
        raise HTTPException(status_code=400, detail="Unknown review_status")
    drafts = await svc.list_by_status(status, limit=max(1, min(limit, 500)))
    counts = await svc.counts_by_status()
    return {
        "available": True,
        "status": status,
        "count": len(drafts),
        "counts": counts,
        "drafts": drafts,
    }


@api_router.post("/drafts")
async def create_draft(payload: DraftCreate):
    svc = get_draft_service()
    if not svc:
        raise HTTPException(status_code=503, detail="Draft store unavailable")
    return await svc.create(payload.model_dump())


@api_router.get("/drafts/{draft_id}")
async def get_draft(draft_id: str):
    svc = get_draft_service()
    if not svc:
        raise HTTPException(status_code=503, detail="Draft store unavailable")
    doc = await svc.get(draft_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Draft not found")
    return doc


@api_router.patch("/drafts/{draft_id}")
async def update_draft(draft_id: str, payload: DraftUpdate):
    svc = get_draft_service()
    if not svc:
        raise HTTPException(status_code=503, detail="Draft store unavailable")
    updates = {k: v for k, v in payload.model_dump().items() if v is not None}
    doc = await svc.update(draft_id, updates)
    if not doc:
        raise HTTPException(status_code=404, detail="Draft not found")
    return doc


@api_router.delete("/drafts/{draft_id}")
async def delete_draft(draft_id: str):
    svc = get_draft_service()
    if not svc:
        raise HTTPException(status_code=503, detail="Draft store unavailable")
    ok = await svc.delete(draft_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Draft not found")
    return {"ok": True}


# --------------------------------------------------------------------------
# Outbound call and text live further down (POST /opportunities/{id}/call
# and /text). Both require the app password. Twilio's own webhooks are
# signed and do not use that password. Nothing sends on a timer.
# --------------------------------------------------------------------------


# ============================================================================
# Contact-handoff log — every tap of the Text/Email buttons on any device
# logs ONE event immediately. Because Mail on iPhone / laptop uses whichever
# account is the OS default, we can't observe the actual send — we log the
# INTENT-TO-HANDOFF client-side. No messaging API is called.
# ============================================================================
class HandoffCreate(BaseModel):
    opportunity_id: str
    opportunity_name: Optional[str] = None
    channel: str  # "text" | "email"
    recipient: Optional[str] = None


@api_router.post("/opportunities/{opp_id}/handoff")
async def log_handoff(opp_id: str, payload: HandoffCreate, request: Request):
    svc = get_handoff_service()
    if not svc:
        raise HTTPException(status_code=503, detail="Handoff log unavailable")
    if payload.opportunity_id and payload.opportunity_id != opp_id:
        raise HTTPException(status_code=422, detail="opportunity_id mismatch")
    if payload.channel not in ("text", "email"):
        raise HTTPException(status_code=422, detail="channel must be 'text' or 'email'")
    try:
        rec = await svc.create(
            {
                "opportunity_id": opp_id,
                "opportunity_name": payload.opportunity_name,
                "channel": payload.channel,
                "recipient": payload.recipient,
            },
            user_agent=request.headers.get("user-agent"),
        )
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    return rec


@api_router.get("/opportunities/{opp_id}/handoffs")
async def list_handoffs_for(opp_id: str, limit: int = 50):
    svc = get_handoff_service()
    if not svc:
        return {"available": False, "handoffs": []}
    handoffs = await svc.list_for_opportunity(opp_id, limit=limit)
    return {"available": True, "handoffs": handoffs}


@api_router.get("/handoffs/recent")
async def list_recent_handoffs(limit: int = 100):
    svc = get_handoff_service()
    if not svc:
        return {"available": False, "handoffs": []}
    handoffs = await svc.list_recent(limit=limit)
    return {"available": True, "handoffs": handoffs}


# ============================================================================
# Follow-up sequencing — the four-touch outreach sequence, driven by Airtable.
# A Contacted lead is due when its `Next followup` date is today or earlier
# and it has touches remaining (`Outreach attempt` < 4). Each item carries
# the next touch spec (attempt number, channel, label) so the UI can say
# "Touch 2 of 4 — Call + text" instead of just "nudge".
#
# Replaces the old time-elapsed buckets (email >= 5d, text >= 3d), which read
# a Mongo handoff log that nothing writes to — the log stayed empty, so the
# old endpoint never surfaced anything. State now lives in Airtable, which is
# also what the Missions page reads (`Next followup` <= today).
# ============================================================================
@api_router.get("/follow-ups/due")
async def follow_ups_due(limit: int = 20):
    """Contacted leads due for their next touch in the 4-touch sequence."""
    from services.followup_sequence import due_for_touch

    osvc = get_opportunity_service()
    if not osvc:
        return {"available": False, "items": []}

    all_ops = await _bg(osvc.all, ) if hasattr(osvc, "all") else []
    out: List[Dict[str, Any]] = []
    for opp in all_ops:
        opp_id = opp.get("id")
        if not opp_id:
            continue
        queue = (opp.get("current_queue") or "").strip()
        if queue != "Contacted":
            continue
        status = (opp.get("status") or "").strip()
        if status in {"Won", "Lost", "Disqualified"}:
            continue
        touch = due_for_touch(opp)
        if not touch:
            continue
        out.append({
            "opportunity_id": opp_id,
            "opportunity": {
                "id": opp_id,
                "name": opp.get("name"),
                "status": status,
                "current_queue": "Contacted",
                "lane": opp.get("lane"),
                "priority_band": opp.get("priority_band"),
                "priority_score": opp.get("priority_score"),
                "estimated_value": opp.get("estimated_value"),
                "contact_phone": resolved_phone(opp),
                "contact_email": resolved_email(opp),
                "first_message": opp.get("first_message") or opp.get("first_contact_message"),
                "outreach_attempt": opp.get("outreach_attempt"),
                "next_follow_up": opp.get("next_follow_up"),
            },
            "touch": touch,
            "bucket": "follow_up",
            "reason": f"Touch {touch['attempt']} of {touch['of']} — {touch['label']} due",
        })

    out.sort(key=lambda r: (
        -(r["opportunity"].get("priority_score") or 0),
        r["touch"]["attempt"],
    ))
    return {"available": True, "items": out[: max(1, min(limit, 100))]}


# ============================================================================
# Monthly KPIs — "Won this month" + active pipeline value, so Ryan can see
# how the business is trending at a glance. Uses `last_reviewed` when set,
# else `created_time`, as the "settled at" proxy. All-time Won is included
# as a stable fallback for periods with few dated records.
# ============================================================================
# ============================================================================
# Reverse Lookup — GET /api/opportunities/by-phone/{number}
# Normalizes an incoming phone (strips +1, spaces, dashes, parens) then finds
# the record whose Contact phone / Phone number best matches the same 10-digit
# tail. Ryan taps a Shortcut on his phone → app opens straight to this record.
# Read-only. Zero writes.
# ============================================================================
@api_router.get("/opportunities/by-phone/{number}")
async def find_by_phone(number: str):
    from services.opportunity_service import get_opportunity_service

    def _digits(v: Any) -> str:
        return "".join(ch for ch in str(v or "") if ch.isdigit())

    query = _digits(number)
    if len(query) < 7:
        raise HTTPException(status_code=400, detail="Phone must have at least 7 digits")
    tail = query[-10:]  # normalize to last 10 digits (drops +1 country code)

    osvc = get_opportunity_service()
    all_ops = await _bg(osvc.all, ) if hasattr(osvc, "all") else []

    matches = []
    for o in all_ops:
        for key in ("contact_phone", "phone", "phone_number", "phone_alt"):
            candidate = _digits(o.get(key))
            if candidate and (candidate.endswith(tail) or tail.endswith(candidate[-10:])):
                matches.append(o)
                break

    if not matches:
        raise HTTPException(status_code=404, detail=f"No record matches {number}")

    # Prefer the highest-priority Ready-to-Contact match, then Contacted, then
    # anything else. Ryan wants the most actionable card, not the newest one.
    priority = {"Ready to Contact": 0, "Contacted": 1}
    matches.sort(key=lambda o: (
        priority.get((o.get("current_queue") or "").strip(), 9),
        -(o.get("governed_priority_score") or 0),
    ))
    return matches[0]


# ============================================================================
# Landlord Portfolio Roll-Up — GET /api/opportunities/{opp_id}/portfolio
# When viewing a landlord record, return every other landlord record that
# shares the same contact identity (email > phone tail > decision_maker name).
# Two records "belong to the same landlord" if any of these match:
#   • normalized email (case-insensitive, trimmed)
#   • last 10 digits of phone/phone_alt
#   • decision_maker string equality (case-insensitive, whitespace-trimmed)
# The current record is INCLUDED in the response with `is_current=true` so
# the UI can highlight it in the property list.
# Read-only. Zero writes.
# ============================================================================
@api_router.get("/opportunities/{opp_id}/portfolio")
async def landlord_portfolio(opp_id: str):
    from services.opportunity_service import get_opportunity_service

    def _digits_tail(v: Any) -> Optional[str]:
        d = "".join(ch for ch in str(v or "") if ch.isdigit())
        return d[-10:] if len(d) >= 7 else None

    def _norm_email(v: Any) -> Optional[str]:
        e = str(v or "").strip().lower()
        return e if "@" in e else None

    def _norm_name(v: Any) -> Optional[str]:
        n = " ".join(str(v or "").strip().lower().split())
        return n or None

    osvc = get_opportunity_service()
    current = await _bg(osvc.get, opp_id) if hasattr(osvc, "get") else None
    if not current:
        raise HTTPException(status_code=404, detail=f"No opportunity {opp_id}")

    # Roll-up is landlord-only. Non-landlord records return an empty portfolio
    # so the frontend can call this endpoint unconditionally.
    if (current.get("lane") or "").lower() != "landlord":
        return {
            "portfolio": [],
            "match_key": None,
            "count": 0,
            "total_value_numeric": 0.0,
            "priced_count": 0,
            "unpriced_count": 0,
        }

    current_email = _norm_email(resolved_email(current))
    current_phone_tail = _digits_tail(resolved_phone(current))
    current_name = _norm_name(current.get("decision_maker"))

    def _is_sibling(o: Dict[str, Any]) -> Optional[str]:
        """Returns the match-key type ("email", "phone", "name") or None."""
        if (o.get("lane") or "").lower() != "landlord":
            return None
        if current_email and _norm_email(resolved_email(o)) == current_email:
            return "email"
        if current_phone_tail and _digits_tail(resolved_phone(o)) == current_phone_tail:
            return "phone"
        if current_name and _norm_name(o.get("decision_maker")) == current_name:
            return "name"
        return None

    all_ops = await _bg(osvc.all, ) if hasattr(osvc, "all") else []
    siblings: List[Dict[str, Any]] = []
    match_key: Optional[str] = None
    for o in all_ops:
        m = _is_sibling(o)
        if not m:
            continue
        match_key = match_key or m
        siblings.append({
            "id": o.get("id"),
            "name": o.get("name"),
            "project_address": o.get("project_address"),
            "current_queue": o.get("current_queue"),
            "governed_priority_score": o.get("governed_priority_score"),
            "portfolio_size": o.get("portfolio_size"),
            "turnover_cadence": o.get("turnover_cadence"),
            "last_turnover_check": o.get("last_turnover_check"),
            "date_contacted": o.get("date_contacted"),
            "estimated_value": o.get("estimated_value"),
            "is_current": o.get("id") == opp_id,
        })

    # Highest-score first, current record floats to top for anchor context.
    siblings.sort(key=lambda r: (
        not r["is_current"],
        -(r.get("governed_priority_score") or 0),
    ))

    # Combined "Possible work value" — sums only numeric `estimated_value`
    # across the portfolio. Records with string fallbacks ("Not estimated
    # yet") are counted as unpriced. Never invents a number.
    total_numeric = 0.0
    priced_count = 0
    for r in siblings:
        raw = r.get("estimated_value")
        try:
            n = float(raw) if raw is not None else 0.0
        except (TypeError, ValueError):
            n = 0.0
        if n > 0:
            total_numeric += n
            priced_count += 1

    return {
        "portfolio": siblings,
        "match_key": match_key,
        "count": len(siblings),
        "total_value_numeric": total_numeric,
        "priced_count": priced_count,
        "unpriced_count": len(siblings) - priced_count,
    }


# ============================================================================
# Discovery — Property Manager Discovery Queue
# ----------------------------------------------------------------------------
# The Airtable base has a separate "Property Manager Discovery Queue" table
# (owned by Claude + Make). GEAUXleads is a strictly-read viewer of this
# table. Ryan uses the Discovery UI to triage "Worth a look" candidates and
# do native call/website handoff — any promote-to-Leads write happens on the
# Airtable side (Claude owns that flow).
# ============================================================================
@api_router.get("/discovery/property-managers")
async def discovery_property_managers(status: str = "worth_a_look"):
    """List property management companies from the discovery queue."""
    from services.discovery_service import list_property_managers, property_manager_status_counts
    from services.discovery_handoff_service import (
        get_discovery_handoff_service,
        FEED_PROPERTY_MANAGERS,
        is_actionable_property_manager,
    )

    items = await _bg(list_property_managers, status=status)
    counts = await _bg(property_manager_status_counts)

    handoff = get_discovery_handoff_service()
    fresh_ids: set = set()
    if handoff:
        try:
            actionable_ids = [i["id"] for i in items if is_actionable_property_manager(i)]
            fresh_ids = await handoff.mark_fresh(FEED_PROPERTY_MANAGERS, actionable_ids)
        except Exception:
            # Mongo unreachable (Atlas never fixed) — degrade gracefully:
            # the lists still work, just without 'freshly actionable' badges.
            logger.exception("discovery handoff mark_fresh failed (property managers)")
    for item in items:
        item["is_freshly_actionable"] = item["id"] in fresh_ids
    # Float freshly-actionable rows to the top so operator sees the newest
    # contacts at first glance.
    items.sort(key=lambda i: (not i.get("is_freshly_actionable"),))

    return {
        "items": items,
        "count": len(items),
        "status_filter": status,
        "status_counts": counts,
        "freshly_actionable_count": len(fresh_ids),
    }


@api_router.get("/discovery/real-estate-agents")
async def discovery_real_estate_agents(status: str = "all"):
    """List real-estate agents from the outreach queue."""
    from services.discovery_service import (
        list_real_estate_agents,
        real_estate_agent_status_counts,
    )
    from services.discovery_handoff_service import (
        get_discovery_handoff_service,
        FEED_REAL_ESTATE_AGENTS,
        is_actionable_agent,
    )

    items = await _bg(list_real_estate_agents, status=status)
    counts = await _bg(real_estate_agent_status_counts)

    handoff = get_discovery_handoff_service()
    fresh_ids: set = set()
    if handoff:
        try:
            actionable_ids = [i["id"] for i in items if is_actionable_agent(i)]
            fresh_ids = await handoff.mark_fresh(FEED_REAL_ESTATE_AGENTS, actionable_ids)
        except Exception:
            # Mongo unreachable (Atlas never fixed) — degrade gracefully:
            # the lists still work, just without 'freshly actionable' badges.
            logger.exception("discovery handoff mark_fresh failed (real-estate agents)")
    for item in items:
        item["is_freshly_actionable"] = item["id"] in fresh_ids
    items.sort(key=lambda i: (not i.get("is_freshly_actionable"),))

    return {
        "items": items,
        "count": len(items),
        "status_filter": status,
        "status_counts": counts,
        "freshly_actionable_count": len(fresh_ids),
    }


@api_router.get("/discovery/landlords")
async def discovery_landlords(status: str = "not_contacted", ids: Optional[str] = None):
    """List STR-license landlord property owners (mail-only outreach)."""
    from services.discovery_service import list_landlords, landlord_status_counts

    id_list = [i.strip() for i in ids.split(",")] if ids else None
    items = await _bg(list_landlords, status=status, ids=id_list)
    counts = await _bg(landlord_status_counts)
    return {
        "items": items,
        "count": len(items),
        "status_filter": status,
        "status_counts": counts,
    }


@api_router.get("/discovery/trade-partners")
async def discovery_trade_partners(status: str = "all"):
    """List B2B trade partners (remodelers, designers, architects, showrooms).

    Read-only. Contact details come back only for records Ryan set to
    "Ready to pitch"; nothing here sends or schedules anything."""
    from services.discovery_service import list_trade_partners, trade_partner_status_counts

    items = await _bg(list_trade_partners, status=status)
    counts = await _bg(trade_partner_status_counts)
    return {
        "items": items,
        "count": len(items),
        "status_filter": status,
        "status_counts": counts,
    }


@api_router.get("/discovery/investors")
async def discovery_investors(status: str = "all"):
    """List real estate investors / LLC entities."""
    from services.discovery_service import list_investors, investor_status_counts
    from services.discovery_handoff_service import (
        get_discovery_handoff_service,
        FEED_INVESTORS,
        is_actionable_investor,
    )

    items = await _bg(list_investors, status=status)
    counts = await _bg(investor_status_counts)

    handoff = get_discovery_handoff_service()
    fresh_ids: set = set()
    if handoff:
        try:
            actionable_ids = [i["id"] for i in items if is_actionable_investor(i)]
            fresh_ids = await handoff.mark_fresh(FEED_INVESTORS, actionable_ids)
        except Exception:
            # Mongo unreachable (Atlas never fixed) — degrade gracefully:
            # the lists still work, just without 'freshly actionable' badges.
            logger.exception("discovery handoff mark_fresh failed (investors)")
    for item in items:
        item["is_freshly_actionable"] = item["id"] in fresh_ids
    items.sort(key=lambda i: (not i.get("is_freshly_actionable"),))

    return {
        "items": items,
        "count": len(items),
        "status_filter": status,
        "status_counts": counts,
        "freshly_actionable_count": len(fresh_ids),
    }


# ============================================================================
# Learning loop — reads through the opportunity list to compute reply-rate and
# win-rate patterns per governed dimension (Money Signal, Premium Fit, etc.).
# Zero writes. Zero LLM calls. Ryan sees the top ranked pattern on Home.
# ============================================================================
@api_router.get("/learning/insights")
async def learning_insights(limit: int = 3):
    from services.learning_service import compute_insights
    osvc = get_opportunity_service()
    all_ops = await _bg(osvc.all, ) if hasattr(osvc, "all") else []
    return compute_insights(all_ops, limit=max(1, min(limit, 10)))


# ============================================================================
# Morning Brief — Ryan's 7am glance email + in-app panel. Composes the same
# dict two ways: as JSON for the frontend MorningBrief component, and as
# inline-styled HTML for the scheduled email send. The cron endpoint is
# Bearer-authed and enqueues the work in a background task so the platform
# scheduler gets its immediate 2xx ack (per skill contract).
# ============================================================================
@api_router.get("/morning-brief/preview")
async def morning_brief_preview():
    from services.morning_brief_service import compose_brief
    osvc = get_opportunity_service()
    hsvc = get_handoff_service()
    return await compose_brief(opportunity_service=osvc, handoff_service=hsvc)


async def _deliver_morning_brief(force: bool = False) -> Dict[str, Any]:
    """Compose + send the brief. Isolated so both the cron worker and the
    on-demand /send-now endpoint can call it. Never raises — logs and
    returns a status dict instead so a transient failure doesn't crash
    the cron worker or the manual test button.

    The cron fires hourly (America/Chicago); this function no-ops unless
    the current Chicago hour matches settings.brief_hour and delivery is
    enabled. `force=True` bypasses those checks — used by the manual
    Settings "Send now" button so Ryan can test-fire outside his window.
    """
    from services.morning_brief_service import compose_brief, render_brief_html
    from services.email_service import send_outreach_email, EmailSendError

    osvc = get_opportunity_service()
    hsvc = get_handoff_service()
    usvc = get_user_settings_service()

    settings = await usvc.get() if usvc else USER_SETTINGS_DEFAULTS
    if not force:
        if not settings.get("brief_enabled", True):
            return {"sent": False, "reason": "brief disabled in settings"}
        # America/Chicago local hour gate. Zoneinfo is stdlib; a bad env or
        # missing tzdata falls back to UTC hour so we never crash the cron.
        try:
            from zoneinfo import ZoneInfo
            now_local = datetime.now(ZoneInfo("America/Chicago"))
        except Exception:
            now_local = datetime.now(timezone.utc)
        want_hour = int(settings.get("brief_hour", 7))
        if now_local.hour != want_hour:
            return {"sent": False, "reason": f"hour {now_local.hour} != brief_hour {want_hour}"}

    brief = await compose_brief(opportunity_service=osvc, handoff_service=hsvc)
    recipient = (settings.get("sender_email") or "").strip()
    if not recipient:
        return {"sent": False, "reason": "no recipient in user_settings"}

    app_base = os.environ.get("PUBLIC_BACKEND_URL") or ""
    html_body = render_brief_html(brief, app_base_url=app_base.rstrip("/"))
    subject = f'Morning brief · {brief["counts"].get("total", 0)} things for today'
    try:
        result = await send_outreach_email(
            recipient_email=recipient,
            subject=subject,
            html_body=html_body,
        )
        return {"sent": True, "recipient": recipient, "email_id": result.get("id"),
                "counts": brief["counts"]}
    except EmailSendError as e:
        logger.error("Morning brief send failed: %s", e)
        return {"sent": False, "reason": str(e), "counts": brief["counts"]}


@api_router.post("/morning-brief/send-now")
async def morning_brief_send_now():
    """Send the brief now. The phone password (checked on every route)
    is what keeps a stranger from firing it. Ryan taps this while signed in.
    """
    # Manual test-fire bypasses the hour gate so Ryan can preview delivery
    # regardless of what time it is.
    return await _deliver_morning_brief(force=True)


def _cron_guard(supplied: Optional[str]) -> None:
    """Refuse the morning job unless WEBHOOK_CRON_SECRET matches.

    The phone password is checked separately, on every route. This is
    the second key, so signing into the website cannot start the batch.
    """
    from services.access_control import cron_failure
    failure = cron_failure(supplied)
    if failure:
        status = 503 if failure.get("error") == "cron_secret_not_configured" else 401
        raise HTTPException(status_code=status, detail=failure["detail"])


@api_router.post("/cron/morning-brief")
async def cron_morning_brief(
    background: BackgroundTasks,
    x_cron_secret: Optional[str] = Header(None, alias="X-Cron-Secret"),
):
    # Cron endpoints must ack 2xx immediately; enqueue/background the actual work.
    _cron_guard(x_cron_secret)
    background.add_task(_deliver_morning_brief)
    return {"accepted": True}


@api_router.get("/kpis/monthly")
async def monthly_kpis():
    from datetime import datetime, timezone as _tz
    osvc = get_opportunity_service()
    all_ops = await _bg(osvc.all, ) if hasattr(osvc, "all") else []

    now = datetime.now(_tz.utc)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

    def _settled_at(o):
        raw = o.get("last_reviewed") or o.get("created_time") or ""
        try:
            return datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        except Exception:
            return None

    won_month = 0
    won_month_value = 0.0
    won_all_time = 0
    won_all_time_value = 0.0
    active_count = 0
    active_value = 0.0
    ESTIMATE_STATUSES = {"Estimate requested", "Estimate sent"}
    est_out_count = 0
    est_out_value = 0.0

    for o in all_ops:
        status = (o.get("status") or "").strip()
        value = float(o.get("estimated_value") or 0)
        if status == "Won":
            won_all_time += 1
            won_all_time_value += value
            settled = _settled_at(o)
            if settled and settled >= month_start:
                won_month += 1
                won_month_value += value
        elif status not in ("Lost", "Disqualified"):
            active_count += 1
            active_value += value
            if status in ESTIMATE_STATUSES:
                est_out_count += 1
                est_out_value += value

    return {
        "month_start": month_start.isoformat(),
        "won_this_month": {
            "count": won_month,
            "value": round(won_month_value, 2),
        },
        "won_all_time": {
            "count": won_all_time,
            "value": round(won_all_time_value, 2),
        },
        "active_pipeline": {
            "count": active_count,
            "value": round(active_value, 2),
        },
        "estimates_out": {
            "count": est_out_count,
            "value": round(est_out_value, 2),
        },
    }


# ============================================================================
# User settings — Ryan's per-account preferences (e.g. which sender email
# should appear in mailto: drafts). Stored in Mongo so the value survives
# preview reloads. Purely preference data; no credentials, no provider config.
# ============================================================================
class UserSettingsPatch(BaseModel):
    sender_email: Optional[str] = None
    sender_name: Optional[str] = None
    sender_phone: Optional[str] = None
    sender_mailing_address: Optional[str] = None
    email_provider: Optional[str] = None
    daily_outreach_target: Optional[int] = None
    # "auto" or 1-5 seconds: how long the AI closer waits after the caller stops talking.
    ai_call_speech_wait: Optional[Any] = None
    # "relay" (ConversationRelay) or "classic" (<Gather>).
    ai_call_voice_engine: Optional[str] = None


@api_router.get("/settings/user")
async def get_user_settings():
    svc = get_user_settings_service()
    if not svc:
        return {"settings": dict(USER_SETTINGS_DEFAULTS), "persisted": False}
    try:
        settings = await svc.get()
    except Exception:  # noqa: BLE001
        logger.exception("user settings read failed — returning defaults")
        return {"settings": dict(USER_SETTINGS_DEFAULTS), "persisted": False}
    persisted = getattr(svc, "store_available", True)
    return {"settings": settings, "persisted": persisted}


@api_router.patch("/settings/user")
async def update_user_settings(patch: UserSettingsPatch):
    svc = get_user_settings_service()
    if not svc:
        raise HTTPException(status_code=503, detail="Settings store unavailable")
    try:
        settings = await svc.update(patch.model_dump(exclude_unset=True))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    except AirtableSettingsError as e:
        raise HTTPException(status_code=503, detail=str(e))
    return {"settings": settings, "persisted": True}



# ─── Twilio Lookup (Number Intelligence) ─────────────────────────────────
# Read-only. Never sends messages. Feature-flagged: when
# TWILIO_ACCOUNT_SID / TWILIO_AUTH_TOKEN are absent, the routes return
# 503 cleanly and the frontend hides the enrichment card.
from services.twilio_lookup_service import (
    lookup_async as _twilio_lookup_async,
    TwilioLookupError as _TwilioLookupError,
    get_twilio_lookup_service as _get_twilio_lookup_service,
    twilio_lookup_config_error as _twilio_lookup_config_error,
)


@app.get("/api/lookup/twilio/status")
async def twilio_lookup_status():
    """Report whether Twilio Lookup is configured, without leaking creds."""
    svc = _get_twilio_lookup_service()
    return {
        "enabled": svc is not None,
        "error": _twilio_lookup_config_error() if svc is None else None,
    }


@app.get("/api/lookup/twilio/{number}")
async def twilio_lookup(number: str):
    try:
        return await _twilio_lookup_async(number)
    except _TwilioLookupError as e:
        raise HTTPException(status_code=e.status_code, detail=str(e))


# ─── Auto-fill Contact — write email/phone onto a Real Estate Agent row.
# The ONLY write route GEAUXleads has into any Discovery table. Never
# touches governed fields (Outreach Gate, Contact Enrichment Status,
# etc.) — Claude/Make still own those. Cache is invalidated on success
# so the next agent-list fetch reflects the new contact immediately.
class AgentEnrichRequest(BaseModel):
    email: Optional[str] = None
    phone: Optional[str] = None


@app.post("/api/discovery/real-estate-agents/{record_id}/enrich")
async def enrich_agent_contact(record_id: str, req: AgentEnrichRequest):
    from services.discovery_service import enrich_real_estate_agent, MissingAirtableColumn
    try:
        return await asyncio.to_thread(
            enrich_real_estate_agent,
            record_id,
            req.email,
            req.phone,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except MissingAirtableColumn as e:
        # Never auto-create the column — report it so the schema owner fixes it.
        raise HTTPException(status_code=409, detail=str(e))
    except RuntimeError as e:
        msg = str(e)
        # Any other Airtable-side failure.
        raise HTTPException(status_code=502, detail=msg[:280])


# ─── Local archive + CSV export + telemetry ─────────────────────────────
from services import local_state_service as _local_state
from services import csv_export_service as _csv_export
from fastapi.responses import Response


_ARCHIVE_UNAVAILABLE = ("Archive is unavailable: this server has no MongoDB connection "
                        "(MONGO_URL / DB_NAME not set).")


class LocalArchiveRequest(BaseModel):
    record_ids: List[str]


@app.get("/api/local-state/{feed}/archived")
async def get_archived(feed: str):
    # Without MongoDB nothing can be archived, so nothing is hidden.
    if not _local_state.is_configured():
        return {"feed": feed, "archived_ids": [], "available": False}
    try:
        ids = await _local_state.list_archived(feed)
        return {"feed": feed, "archived_ids": ids}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/local-state/{feed}/archive")
async def archive_local(feed: str, req: LocalArchiveRequest):
    if not _local_state.is_configured():
        raise HTTPException(status_code=503, detail=_ARCHIVE_UNAVAILABLE)
    try:
        n = await _local_state.archive_many(feed, req.record_ids)
        return {"feed": feed, "archived": n}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/local-state/{feed}/unarchive")
async def unarchive_local(feed: str, req: LocalArchiveRequest):
    if not _local_state.is_configured():
        raise HTTPException(status_code=503, detail=_ARCHIVE_UNAVAILABLE)
    try:
        n = await _local_state.unarchive_many(feed, req.record_ids)
        return {"feed": feed, "unarchived": n}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


class TelemetryEvent(BaseModel):
    event: str
    payload: Optional[Dict[str, Any]] = None


@app.post("/api/telemetry/event")
async def telemetry_event(evt: TelemetryEvent):
    if os.environ.get("BLOODHOUND_TELEMETRY_ENABLED", "").lower() != "true":
        return {"stored": False}
    try:
        from motor.motor_asyncio import AsyncIOMotorClient
        c = AsyncIOMotorClient(os.environ["MONGO_URL"])[os.environ["DB_NAME"]]["bloodhound_events"]
        await c.insert_one({
            "event": evt.event[:80],
            "payload": evt.payload or {},
            "at": datetime.now(timezone.utc).isoformat(),
        })
        return {"stored": True}
    except Exception:
        return {"stored": False}


def _csv_response(feed: str, rows):
    body = _csv_export.build_csv(feed, rows)
    return Response(
        content=body,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{_csv_export.filename_for(feed)}"',
            "Cache-Control": "no-store",
        },
    )


@app.get("/api/exports/opportunities.csv")
async def export_opportunities_csv(
    source: Optional[str] = None,
    status: Optional[str] = None,
    priority_band: Optional[str] = None,
    daily_mission: Optional[str] = None,
    project_type: Optional[str] = None,
    min_score: Optional[float] = None,
    q: Optional[str] = None,
    lane: Optional[str] = None,
    sort: Optional[str] = "lead_score",
    view: Optional[str] = None,
):
    """Export the CURRENTLY-FILTERED opportunities view. Accepts the same
    query params as GET /api/opportunities so the CSV always matches what
    the operator sees on-screen."""
    svc = get_opportunity_service()
    rows = await _bg(
        svc.list,
        source=source, status=status, priority_band=priority_band,
        daily_mission=daily_mission, project_type=project_type,
        min_score=min_score, q=q, lane=lane, sort=sort, view=view,
    ) if svc else []
    return _csv_response("leads", rows)


@app.get("/api/exports/discovery/{feed}.csv")
async def export_discovery_csv(feed: str):
    from services.discovery_service import (
        list_property_managers, list_real_estate_agents,
        list_landlords, list_investors, list_trade_partners,
    )
    mapping = {
        "property-managers": ("property_managers", list_property_managers),
        "real-estate-agents": ("re_agents", list_real_estate_agents),
        "landlords": ("landlords", list_landlords),
        "investors": ("investors", list_investors),
        "trade-partners": ("trade_partners", list_trade_partners),
    }
    if feed not in mapping:
        raise HTTPException(status_code=404, detail="unknown feed")
    key, fn = mapping[feed]
    result = await _bg(fn, status="all") if fn.__code__.co_argcount else await _bg(fn)
    items = result.get("items", []) if isinstance(result, dict) else (result or [])
    return _csv_response(key, items)


# ─── Draft safety audit ────────────────────────────────────────────────
# Scans every opportunity for message-shaped fields that would fail the
# frontend `looksLikeAIPrompt` guard — meaning: if Ryan had tapped
# Email Now on that record, an unrendered AI prompt or template stub
# would have flowed into the mailto body. Read-only; touches nothing.
# ============================================================================
@app.get("/api/audit/draft-safety")
async def audit_draft_safety():
    from services.draft_safety import looks_like_ai_prompt
    svc = get_opportunity_service()
    all_ops = (await _bg(svc.all)) if (svc and hasattr(svc, "all")) else []
    # Every Airtable field the composer trusts as part of a mailto: draft.
    # Body sources — piped straight into the email body:
    BODY_FIELDS = ("first_message", "first_contact_message", "current_recommendation")
    # Subject sources — piped into the subject line:
    SUBJECT_FIELDS = ("first_message_subject",)
    # Salutation sources — piped into "Hi X," at the top of the body. A bad
    # value here becomes literally "Hi You are a Claude assistant,".
    NAME_FIELDS = ("decision_maker", "contact_name")
    ALL_FIELDS = BODY_FIELDS + SUBJECT_FIELDS + NAME_FIELDS
    offenders = []
    reason_counts: Dict[str, int] = {}
    field_counts: Dict[str, int] = {}
    for o in all_ops:
        for field in ALL_FIELDS:
            val = o.get(field)
            if not val:
                continue
            trip, reason = looks_like_ai_prompt(val)
            if not trip:
                continue
            reason_counts[reason] = reason_counts.get(reason, 0) + 1
            field_counts[field] = field_counts.get(field, 0) + 1
            offenders.append({
                "id": o.get("id"),
                "name": o.get("name"),
                "field": field,
                "reason": reason,
                "sample": (str(val).strip()[:220]),
                "current_queue": o.get("current_queue"),
                "outreach_status": o.get("outreach_status"),
                "outreach_sent": bool(o.get("flag_outreach_sent") or o.get("outreach_sent")),
                "message_sent_date": o.get("message_sent_date"),
            })
    sent_offenders = [x for x in offenders if x["outreach_sent"]]
    return {
        "scanned": len(all_ops),
        "fields_checked": list(ALL_FIELDS),
        "offender_count": len(offenders),
        "reason_counts": reason_counts,
        "field_counts": field_counts,
        "sent_with_bad_body_count": len(sent_offenders),
        "sent_with_bad_body": sent_offenders,
        "offenders": offenders,
    }



# ─── Perplexity research routes ─────────────────────────────────────────
# Feature-flagged: when PERPLEXITY_API_KEY is not set, /api/research
# returns 503 cleanly and the frontend hides the research buttons.
from services.perplexity_service import (
    research_async as _pplx_research_async,
    PerplexityError as _PerplexityError,
    get_perplexity_service as _get_pplx_service,
    perplexity_config_error as _pplx_config_error,
)
from services import research_cache_service as _research_cache


class ResearchRequest(BaseModel):
    research_type: str  # decision_maker | permit_explainer | landlord_background | re_agent_background | owner_contact | general
    record_id: str
    query: str
    force_refresh: Optional[bool] = False


@app.get("/api/research/status")
async def research_status():
    """Report whether Perplexity is configured, without leaking the key."""
    svc = _get_pplx_service()
    return {
        "enabled": svc is not None,
        "error": _pplx_config_error() if svc is None else None,
    }


@app.post("/api/research")
async def create_research(req: ResearchRequest):
    if req.research_type not in (
        "decision_maker",
        "permit_explainer",
        "landlord_background",
        "re_agent_background",
        "owner_contact",
        "homeowner_lookup",
        "contact_finder",
        "general",
    ):
        raise HTTPException(status_code=400, detail="unknown research_type")

    async def _save_name(result: Dict[str, Any]) -> Dict[str, Any]:
        """Write a parsed name onto the lead. One attempt, no paid retry."""
        if req.research_type not in ("decision_maker", "owner_contact"):
            return result
        answer = (result or {}).get("answer") or ""
        if not answer or not req.record_id:
            return result
        try:
            from services.contact_research import build_name_updates
            svc = get_opportunity_service()
            opp = await _bg(svc.get, req.record_id)
            if not opp:
                return result
            updates = build_name_updates(
                opp, answer, force=bool(req.force_refresh)
            )
            if not updates:
                return result
            await _bg(svc.update_fields, req.record_id, updates)
            return {**result, "saved_fields": sorted(updates)}
        except Exception:  # noqa: BLE001
            logger.exception("research name save failed for %s", req.record_id)
            return result

    # Serve from Mongo cache unless the caller asked for a fresh call.
    # A cache hit is not a paid call. If the cached answer carries a
    # DECISION_MAKER / NAME line, we still save it when the field is empty.
    if not req.force_refresh:
        try:
            cached = await _research_cache.get_cached(req.research_type, req.record_id)
            if cached:
                return await _save_name(cached)
        except Exception:  # noqa: BLE001
            logger.exception("research cache read failed — falling through to Perplexity")

    try:
        result = await _pplx_research_async(req.research_type, req.query)
    except _PerplexityError as e:
        # The SDK is built with max_retries=0. Do not call it again here.
        headers = {"Retry-After": e.retry_after} if e.retry_after else None
        raise HTTPException(status_code=e.status_code, detail=str(e), headers=headers)

    try:
        await _research_cache.set_cached(req.research_type, req.record_id, result)
    except Exception:  # noqa: BLE001
        logger.exception("research cache write failed — returning result anyway")

    return await _save_name(result)


# ─── On-demand agent triggers (Make webhooks) ──────────────────────────────
# These fire Make.com scenarios for a single record — no backlog, no fees
# unless Ryan taps the button. The scenario writes results back to Airtable;
# the backend returns 202 immediately and never blocks on the scenario.
def _make_webhook(name: str) -> Optional[str]:
    url = (os.environ.get(name) or "").strip()
    return url or None


async def _post_make_webhook(label: str, url: str, payload: Dict[str, Any]) -> Optional[str]:
    """POST a payload to a Make webhook. Returns None on success, else an error string."""
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.post(url, json=payload)
        if r.status_code >= 300:
            logger.warning("%s webhook non-2xx status=%s", label, r.status_code)
            return f"{label} webhook returned {r.status_code}"
    except Exception as e:  # noqa: BLE001
        logger.exception("%s webhook POST failed", label)
        return f"{label} trigger failed: {e}"
    return None


async def _resolve_daily_target_async(explicit: Optional[int] = None) -> int:
    if explicit is not None:
        try:
            return max(1, min(50, int(explicit)))
        except (TypeError, ValueError):
            pass
    try:
        svc = get_user_settings_service()
        settings = await svc.get() if svc else dict(USER_SETTINGS_DEFAULTS)
        return _daily_target(settings)
    except Exception:  # noqa: BLE001
        return 10


def _sent_today(opp: Dict[str, Any], today: str) -> bool:
    val = (opp.get("message_sent_date") or opp.get("date_contacted") or "")[:10]
    return bool(val) and val >= today


async def _outreach_queue(svc, target: int, today: str):
    """Today's outreach queue: Ready-to-Contact leads not yet contacted today,
    top `target` by governed priority score. Returns (items, sent_today_count).

    sent_today counts every touch logged today — first contacts AND follow-up
    touches 2-4 on Contacted records (both write message_sent_date). The
    daily 10 is a workload target, not a first-contact-only target.
    """
    from services.followup_sequence import touches_logged_today as _touches_today
    all_opps = await _bg(svc.list)
    sent_today = _touches_today(all_opps, today)
    candidates = [
        o for o in all_opps
        if o.get("current_queue") == "Ready to Contact" and not _sent_today(o, today)
    ]

    def _score(o):
        s = o.get("governed_priority_score")
        return s if isinstance(s, (int, float)) else -1

    candidates.sort(key=lambda o: (_score(o), str(o.get("id") or "")), reverse=True)
    return candidates[:target], sent_today


def _outreach_write_payload(opp: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "record_id": opp.get("id"),
        "opportunity_id": opp.get("opportunity_id"),
        "name": opp.get("name"),
        "company": opp.get("company"),
        "decision_maker": opp.get("decision_maker"),
        "website": opp.get("website") or opp.get("website_alt"),
        "project_address": opp.get("project_address"),
        "project_type": opp.get("project_type"),
        "permit_description": opp.get("permit_description"),
        "phone": resolved_phone(opp),
        "email": resolved_email(opp),
        "evidence_summary": opp.get("evidence_summary"),
        "outreach_angle": opp.get("outreach_angle"),
        "triggered_at": datetime.now(timezone.utc).isoformat(),
        "triggered_by": "geauxleads-app",
    }


@api_router.get("/outreach/queue")
async def outreach_queue(target: Optional[int] = None):
    """Today's outreach queue: top `target` Ready-to-Contact leads not yet
    contacted today, plus progress counts. Target comes from the query param,
    else Ryan's persisted daily_outreach_target setting, else 10."""
    svc = get_opportunity_service()
    n = await _resolve_daily_target_async(target)
    today = datetime.now(timezone.utc).date().isoformat()
    items, sent_today = await _outreach_queue(svc, n, today)
    return {
        "target": n,
        "sent_today": sent_today,
        "remaining": len(items),
        "items": [
            {**o, "has_first_message": bool(o.get("first_message") or o.get("first_contact_message"))}
            for o in items
        ],
    }


@api_router.post("/outreach/prepare")
async def outreach_prepare(target: Optional[int] = None):
    """Morning prep for the daily outreach queue. For each lead in today's
    queue missing a first message, fires the outreach-writer Make webhook
    (one tap per record, same as the in-app button). Never sends anything —
    it only ensures drafts exist before Ryan works the queue."""
    webhook = _make_webhook("OUTREACH_WRITER_WEBHOOK")
    if not webhook:
        raise HTTPException(
            status_code=503,
            detail="Outreach writer is not configured (OUTREACH_WRITER_WEBHOOK missing)",
        )
    svc = get_opportunity_service()
    n = await _resolve_daily_target_async(target)
    today = datetime.now(timezone.utc).date().isoformat()
    items, _ = await _outreach_queue(svc, n, today)
    triggered, already, errors = 0, 0, []
    for opp in items:
        if opp.get("first_message") or opp.get("first_contact_message"):
            already += 1
            continue
        err = await _post_make_webhook(
            "outreach-writer", webhook, _outreach_write_payload(opp)
        )
        if err:
            errors.append({"id": opp.get("id"), "name": opp.get("name"), "error": err})
        else:
            triggered += 1
    try:
        get_audit_log().record(
            action="outreach_prepare",
            entity_id="daily",
            outcome="accepted",
            entity_type="batch",
            reason=f"Outreach prep: {triggered} writers triggered, {already} already had messages (target {n})",
        )
    except Exception:  # noqa: BLE001
        logger.exception("audit record failed — continuing anyway")
    return {
        "ok": True,
        "target": n,
        "queued": len(items),
        "writers_triggered": triggered,
        "already_had_message": already,
        "errors": errors,
    }


@api_router.get("/digest/fresh-intel")
async def fresh_intel(limit: int = 20):
    """Leads the daily review agent flagged with new info since last enhancement.

    The Make daily-review scenario sets the flag + summary + date on the
    record; this endpoint surfaces them newest-first for the Fresh Intel
    section. The flag is cleared when the user re-runs the portfolio check.
    """
    from services.field_norm import strip_own_contact_sentences

    svc = get_opportunity_service()
    items = [
        o for o in await _bg(svc.list, )
        if o.get("flag_new_info") and o.get("status") not in ("dead", "do_not_contact")
    ]
    items.sort(key=lambda o: str(o.get("new_info_date") or ""), reverse=True)
    cap = max(1, min(limit, 50))
    out = []
    for o in items:
        raw_summary = o.get("new_info_summary")
        if raw_summary:
            summary = strip_own_contact_sentences(raw_summary)
            if not summary:
                continue
        else:
            summary = raw_summary
        out.append({
            "id": o.get("id"),
            "name": o.get("name"),
            "company": o.get("company"),
            "lane": o.get("lane"),
            "status": o.get("status"),
            "new_info_summary": summary,
            "new_info_date": o.get("new_info_date"),
        })
        if len(out) >= cap:
            break
    return {"items": out, "count": len(out)}


@api_router.post("/digest/fresh-intel/run")
async def run_fresh_intel_review():
    """Trigger the daily lead review directly (no Make scenario).

    Scans leads for new info, flags them, auto-enhances at most 3.
    Designed to run on a schedule; also tappable manually.
    """
    from services.daily_reviewer_service import run_daily_review

    svc = get_opportunity_service()
    from services.enrichment_batch import enrich_and_persist, run_for_service

    researched: set = set()

    async def auto_enhance(opp_id: str):
        # Contact Finder for this lead, under the same skip rules as the
        # batch (ready for research / needs a public contact, not checked
        # recently). One attempt. A failure is written on the lead.
        opp = await _bg(svc.get, opp_id)
        if not opp:
            return
        await enrich_and_persist(svc, opp, force=False, seen=researched)

    try:
        stats = await run_daily_review(svc, auto_enhance_fn=auto_enhance)
    except Exception as e:  # noqa: BLE001
        logger.exception("daily review failed")
        raise HTTPException(status_code=502, detail=f"Daily review failed: {e}")

    # The review itself is a paid scan. If it died on consecutive
    # failures, do not start another paid batch on top of the outage.
    if not stats.get("stopped_early"):
        try:
            stats["enrichment"] = await run_for_service(svc, seen=researched)
        except Exception:  # noqa: BLE001
            logger.exception("enrichment batch after fresh intel failed")
            stats["enrichment"] = {"ok": False, "error": "batch failed"}
    else:
        stats["enrichment"] = {
            "ok": False,
            "skipped": "review stopped after consecutive paid-call failures",
        }

    try:
        get_audit_log().record(
            action="daily_review_completed",
            entity_id="system",
            outcome="accepted",
            reason=f"Scanned {stats['scanned']}, flagged {stats['flagged']}, enhanced {stats['auto_enhanced']}",
        )
    except Exception:  # noqa: BLE001
        pass

    return {"ok": True, **stats}


@api_router.post("/opportunities/{opp_id}/portfolio-check")
async def trigger_portfolio_check(opp_id: str):
    webhook = _make_webhook("PORTFOLIO_CHECK_WEBHOOK")
    if not webhook:
        raise HTTPException(
            status_code=503,
            detail="Portfolio check is not configured (PORTFOLIO_CHECK_WEBHOOK missing)",
        )
    svc = get_opportunity_service()
    opp = await _bg(svc.get, opp_id)
    if not opp:
        raise HTTPException(status_code=404, detail="Opportunity not found")

    payload = {
        "record_id": opp.get("id"),
        "opportunity_id": opp.get("opportunity_id"),
        "name": opp.get("name"),
        "company": opp.get("company"),
        "website": opp.get("website") or opp.get("website_alt"),
        "instagram": opp.get("instagram") or opp.get("instagram_alt"),
        "project_address": opp.get("project_address"),
        "project_type": opp.get("project_type"),
        "permit_number": opp.get("permit_number"),
        "phone": resolved_phone(opp),
        "email": resolved_email(opp),
        "triggered_at": datetime.now(timezone.utc).isoformat(),
        "triggered_by": "geauxleads-app",
    }
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.post(webhook, json=payload)
        if r.status_code >= 300:
            logger.warning("portfolio-check webhook non-2xx status=%s", r.status_code)
            raise HTTPException(
                status_code=502,
                detail=f"Portfolio check trigger failed (webhook returned {r.status_code})",
            )
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        logger.exception("portfolio-check webhook POST failed")
        raise HTTPException(status_code=502, detail=f"Portfolio check trigger failed: {e}")

    try:
        get_audit_log().record(
            action="portfolio_check_triggered",
            entity_id=opp_id,
            outcome="accepted",
            reason=f"Portfolio check triggered for {opp.get('name')}",
        )
    except Exception:  # noqa: BLE001
        logger.exception("audit record failed — continuing anyway")

    # Clear any daily-review "new info" flag — the user just acted on it, so
    # the lead drops out of the Fresh Intel digest. Best effort: never fail
    # the trigger because the flag clear failed.
    try:
        await _bg(svc.update_fields, opp_id, {
            "flag_new_info": False,
            "new_info_summary": "",
            "new_info_date": "",
        })
    except Exception:  # noqa: BLE001
        logger.exception("failed to clear new-info flag — continuing anyway")

    return {"ok": True, "status": "triggered",
            "message": "Portfolio check running — real web search takes 15-30 seconds."}


async def _trigger_record_agent(opp_id: str, env_name: str, label: str,
                                audit_action: str) -> Dict[str, Any]:
    """POST {"record_id": ...} to an on-demand Make agent for one lead.

    The Make scenario does the work and writes results back to Airtable; this
    returns as soon as Make accepts the request. Nothing is ever sent to the
    lead. The webhook URL lives only in the backend env var `env_name`.
    """
    webhook = _make_webhook(env_name)
    if not webhook:
        raise HTTPException(status_code=503,
                            detail=f"{label} is not configured ({env_name} missing)")
    svc = get_opportunity_service()
    opp = await _bg(svc.get, opp_id)
    if not opp:
        raise HTTPException(status_code=404, detail="Opportunity not found")
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.post(webhook, json={"record_id": opp.get("id")})
    except Exception as e:  # noqa: BLE001
        logger.exception("%s webhook POST failed", label)
        raise HTTPException(status_code=502, detail=f"{label} trigger failed: {e}")
    if r.status_code >= 300:
        logger.warning("%s webhook non-2xx status=%s", label, r.status_code)
        raise HTTPException(status_code=502,
                            detail=f"{label} trigger failed (webhook returned {r.status_code})")
    try:
        get_audit_log().record(action=audit_action, entity_id=opp_id, outcome="accepted",
                               reason=f"{label} triggered for {opp.get('name')}")
    except Exception:  # noqa: BLE001
        logger.exception("audit record failed — continuing anyway")
    return {"ok": True, "status": "triggered", "message": f"{label} running."}


async def _run_enrichment_batch(svc, dry_run: bool = False):
    """Run one enrichment batch and audit-log the result.

    Runs in the background for real runs, inline for dry runs. Returns the
    batch stats; on an unexpected failure it audit-logs the error and
    returns an error dict instead of raising, because a background task
    has no caller to receive an HTTP error.
    """
    from services.enrichment_batch import run_for_service

    try:
        stats = await run_for_service(svc, dry_run=dry_run)
    except Exception as e:  # noqa: BLE001
        logger.exception("enrichment batch failed")
        try:
            get_audit_log().record(
                action="enrichment_batch",
                entity_id="system",
                outcome="error",
                reason=f"Enrichment dry_run={dry_run} failed: {e}",
            )
        except Exception:  # noqa: BLE001
            pass
        return {"ok": False, "error": str(e)}
    try:
        get_audit_log().record(
            action="enrichment_batch",
            entity_id="system",
            outcome="accepted" if stats.get("ok", True) else "error",
            reason=(
                f"Enrichment dry_run={dry_run} processed={stats.get('processed')} "
                f"found={stats.get('contact_found')} failed={stats.get('failed')} "
                f"stopped={stats.get('stopped_early')}"
            ),
        )
    except Exception:  # noqa: BLE001
        pass
    return stats


@api_router.post("/enrichment/run")
async def run_enrichment(
    background_tasks: BackgroundTasks,
    dry_run: bool = False,
    x_cron_secret: Optional[str] = Header(None, alias="X-Cron-Secret"),
):
    """Research leads that are Ready for research or Needs Public Contact.

    The morning cron is the caller. It must send the phone password and
    X-Cron-Secret. One Perplexity call per lead, up to ENRICHMENT_DAILY_CAP
    per day (default 10). A failed call is not retried; three failures in
    a row stop the run. `dry_run=true` lists who would be researched and
    spends nothing, and answers inline. A real run answers immediately
    with {"status": "triggered"} and researches in the background, because
    the full batch (up to 10 leads at ~90s of research each) takes longer
    than the cron's 600s wait. Drafts a first message when a lead becomes
    Contact Ready. Nothing is sent. The 25-lead Fresh Intel scan is not on
    this schedule.
    """
    _cron_guard(x_cron_secret)
    svc = get_opportunity_service()
    if dry_run:
        stats = await _run_enrichment_batch(svc, dry_run=True)
        if not stats.get("ok", True):
            raise HTTPException(status_code=502, detail=f"Enrichment batch failed: {stats.get('error')}")
        return stats
    background_tasks.add_task(_run_enrichment_batch, svc, False)
    return {"ok": True, "status": "triggered", "message": "Enrichment batch running."}


@api_router.post("/public-intake/run")
async def run_public_intake_route(
    dry_run: bool = False,
    x_cron_secret: Optional[str] = Header(None, alias="X-Cron-Secret"),
):
    """File high-fit New Orleans permits and City Planning cases.

    Free city open data only. No paid lookup, and a failed pull is not
    retried. The morning cron is the caller. `dry_run=true` ranks the
    leads and writes nothing. A real run writes at most
    PUBLIC_INTAKE_DAILY_CAP new leads (default 12) into the existing
    Leads and Raw Signals fields.
    """
    _cron_guard(x_cron_secret)
    from services.public_intake_service import airtable_store_from_env, run_public_intake

    store = await _bg(airtable_store_from_env)
    if store is None and not dry_run:
        raise HTTPException(status_code=503, detail="Airtable is not configured")
    result = await _bg(run_public_intake, dry_run=dry_run, store=store)
    if not result.get("ok", True):
        raise HTTPException(status_code=502, detail=result.get("error") or "Public intake failed")
    try:
        get_audit_log().record(
            action="public_intake",
            entity_id="system",
            outcome="accepted",
            reason=(
                f"Public intake dry_run={dry_run} created={result.get('created')} "
                f"candidates={result.get('candidates')} failed={result.get('failed')}"
            ),
        )
    except Exception:  # noqa: BLE001
        logger.exception("audit record failed — continuing anyway")
    if not dry_run and result.get("created") and hasattr(get_opportunity_service(), "force_refresh"):
        await _bg(get_opportunity_service().force_refresh)
    return result


@api_router.post("/opportunities/{opp_id}/find-contact")
async def trigger_find_contact(opp_id: str):
    """Contact Finder: one lookup, then write the contact onto the lead.

    Residential permits use the homeowner lookup (owner, mailing address,
    public phone/email). A failed call is marked Research failed and is
    not retried. Returns immediately; the button polls until Notes or
    the contact fields change. Nothing is sent to the lead.
    """
    from services.enrichment_batch import enrich_and_persist

    svc = get_opportunity_service()
    opp = await _bg(svc.get, opp_id)
    if not opp:
        raise HTTPException(status_code=404, detail="Opportunity not found")

    async def _run():
        try:
            result = await enrich_and_persist(svc, opp, force=True)
        except Exception as e:  # noqa: BLE001
            logger.exception("Contact Finder failed for %s", opp_id)
            try:
                get_audit_log().record(
                    action="find_contact_failed",
                    entity_id=opp_id,
                    outcome="error",
                    reason=f"Contact Finder failed: {e}",
                )
            except Exception:  # noqa: BLE001
                pass
            return
        outcome = (result or {}).get("outcome")
        action = "find_contact_failed" if outcome == "failed" else "find_contact_triggered"
        try:
            get_audit_log().record(
                action=action,
                entity_id=opp_id,
                outcome="error" if outcome == "failed" else "accepted",
                reason=f"Contact Finder {outcome} for {opp.get('name')}",
            )
        except Exception:  # noqa: BLE001
            logger.exception("audit record failed — continuing anyway")

    asyncio.create_task(_run())
    return {"ok": True, "status": "triggered", "message": "Contact finder running."}


@api_router.post("/opportunities/{opp_id}/recheck")
async def trigger_lead_recheck(opp_id: str):
    """Lead Re-check agent: looks for genuinely new public info and fills
    New info flag / New info summary / New info date."""
    return await _trigger_record_agent(opp_id, "LEAD_RECHECK_WEBHOOK",
                                       "Lead re-check", "lead_recheck_triggered")


@api_router.post("/opportunities/{opp_id}/outreach-write")
async def trigger_outreach_write(opp_id: str):
    """Generate an outreach draft directly (no Make webhook).

    Builds the prompt from the opportunity, calls OpenAI, stores the draft
    plus the full recipe (prompt + inputs) in Airtable, and returns everything
    immediately so the frontend can show it inline — no polling, no refresh.
    """
    from services.outreach_draft_service import generate_draft, recipe_to_field

    svc = get_opportunity_service()
    opp = await _bg(svc.get, opp_id)
    if not opp:
        raise HTTPException(status_code=404, detail="Opportunity not found")

    try:
        result = await generate_draft(opp)
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:  # noqa: BLE001
        logger.exception("outreach draft generation failed")
        raise HTTPException(status_code=502, detail=f"Draft generation failed: {e}")

    # Store draft + recipe in Airtable (snake_case keys map via WRITE_ALIAS).
    try:
        await _bg(
            svc.update_fields,
            opp_id,
            {
                "draft_outreach_body": result["draft"],
                "draft_outreach_subject": result["subject"],
                "draft_outreach_generated_at": datetime.now(timezone.utc).isoformat(),
                "draft_recipe": recipe_to_field(result["recipe"]),
            },
        )
    except Exception:  # noqa: BLE001
        logger.exception("failed to store draft in Airtable — returning anyway")

    try:
        get_audit_log().record(
            action="outreach_write_generated",
            entity_id=opp_id,
            outcome="accepted",
            reason=f"Draft generated directly for {opp.get('name')}",
        )
    except Exception:  # noqa: BLE001
        logger.exception("audit record failed — continuing anyway")

    return {
        "ok": True,
        "status": "ready",
        "draft": result["draft"],
        "subject": result["subject"],
        "recipe": result["recipe"],
        "message": "Draft ready.",
    }


@api_router.post("/opportunities/{opp_id}/gmail-draft")
async def create_gmail_draft(opp_id: str, request: Request):
    """Create a Gmail draft with the outreach photo inline in the HTML body.

    Uses the stored draft (or generates one), builds an HTML email with the
    finished-bathroom photo CID-embedded, and appends it to Gmail Drafts via
    IMAP. Ryan opens his mail app and taps Send. Nothing sends automatically.
    """
    from services.gmail_draft_service import create_draft as gmail_create_draft

    svc = get_opportunity_service()
    opp = await _bg(svc.get, opp_id)
    if not opp:
        raise HTTPException(status_code=404, detail="Opportunity not found")

    # WYSIWYG: prefer the exact copy the client just showed on screen (the
    # composed draft body/subject). Without this, follow-up touches would
    # draft the stored FIRST-touch message instead of the follow-up text the
    # panel displays. Falls back to the stored fields for older clients.
    posted = {}
    try:
        posted = await request.json()
    except Exception:  # noqa: BLE001
        posted = {}
    if not isinstance(posted, dict):
        posted = {}
    posted_body = (posted.get("body") or "").strip()
    posted_subject = (posted.get("subject") or "").strip()

    # Use the stored draft if present, else the first-message field.
    body = posted_body or (
        opp.get("draft_outreach_body")
        or opp.get("first_message")
        or opp.get("first_contact_message")
        or ""
    ).strip()
    subject = posted_subject or (
        opp.get("draft_outreach_subject") or f"Quick intro — {opp.get('name') or 'your project'}"
    ).strip()
    # Contact email first. The deprecated Email column is the fallback,
    # and only when Contact email is blank. Same order as the button.
    to_email = resolved_email(opp) or ""
    if not body:
        raise HTTPException(status_code=400, detail="No draft text available — generate one first")
    from services.draft_safety import soften_draft_claims
    from services.canspam import ensure_canspam
    body = ensure_canspam(soften_draft_claims(body))
    if not to_email:
        raise HTTPException(status_code=400, detail="No email address on this record")

    try:
        result = await _bg(gmail_create_draft, to_email, subject, body, True)
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:  # noqa: BLE001
        logger.exception("gmail draft creation failed")
        raise HTTPException(status_code=502, detail=f"Draft creation failed: {e}")

    try:
        get_audit_log().record(
            action="gmail_draft_created",
            entity_id=opp_id,
            outcome="accepted",
            reason=f"Gmail draft with inline photo for {opp.get('name')}",
        )
    except Exception:  # noqa: BLE001
        pass

    return {"ok": True, **result}


@api_router.post("/opportunities/{opp_id}/send-email")
async def send_email_now(opp_id: str, request: Request):
    """One-press email send from Ryan's Gmail, logged as a touch automatically.

    The app posts the exact copy shown on screen (WYSIWYG, same as the
    gmail-draft endpoint). The backend sends it via SMTP with the stored
    Gmail App Password — no mail app opens on Ryan's phone. ONLY after
    SMTP accepts the message does the endpoint apply the same Airtable
    updates as the /result "sent" / "followup_sent" events (attempt + 1,
    next follow-up, touch 4 closes as Lost). An SMTP failure returns 502
    and logs nothing, so a failed send can never look like a sent touch.
    Refuses with 422 once all 4 touches are used, same as /result.
    Refuses with 409 when the lead is marked Do Not Contact, the same
    rule approve uses. Nothing is sent in that case.
    """
    from services.followup_sequence import advance as _advance_touch, coerce_attempt as _coerce_attempt
    from services.gmail_send_service import send_email as gmail_send

    svc = get_opportunity_service()
    opp = await _bg(svc.get, opp_id)
    if not opp:
        raise HTTPException(status_code=404, detail="Opportunity not found")

    from services.outreach_policy import do_not_contact_message
    banned = do_not_contact_message(opp)
    if banned:
        raise HTTPException(status_code=409, detail=banned)

    posted = {}
    try:
        posted = await request.json()
    except Exception:  # noqa: BLE001
        posted = {}
    if not isinstance(posted, dict):
        posted = {}
    posted_body = (posted.get("body") or "").strip()
    posted_subject = (posted.get("subject") or "").strip()

    body = posted_body or (
        opp.get("draft_outreach_body")
        or opp.get("first_message")
        or opp.get("first_contact_message")
        or ""
    ).strip()
    subject = posted_subject or (
        opp.get("draft_outreach_subject") or f"Quick intro — {opp.get('name') or 'your project'}"
    ).strip()
    # Contact email first. The deprecated Email column is the fallback,
    # and only when Contact email is blank. Same order as the button.
    to_email = resolved_email(opp) or ""
    if not body:
        raise HTTPException(status_code=400, detail="No draft text available — generate one first")
    from services.draft_safety import soften_draft_claims
    from services.canspam import ensure_canspam
    body = ensure_canspam(soften_draft_claims(body))
    if not to_email or not is_valid_email(to_email):
        raise HTTPException(status_code=400, detail="No email address on this record")
    from services.outreach_policy import trade_block_message
    off_trade = trade_block_message(opp, body)
    if off_trade:
        raise HTTPException(status_code=409, detail=off_trade)

    attempt = _coerce_attempt(opp.get("outreach_attempt"))
    if attempt >= 4:
        raise HTTPException(status_code=422, detail="All 4 outreach touches are used — the sequence is complete")

    try:
        sent = await _bg(gmail_send, to_email, subject, body, True)
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:  # noqa: BLE001
        logger.exception("gmail send failed")
        raise HTTPException(status_code=502, detail=f"Email send failed: {e}")

    # SMTP accepted the message — now log the touch, mirroring /result.
    touch = _advance_touch(attempt)
    now = datetime.now(timezone.utc).isoformat()
    updates: Dict[str, Any] = {
        "outreach_status": "Sent",
        "outreach_channel": "Email",
        "message_sent_date": now,
        "outreach_attempt": touch["outreach_attempt"],
        "next_follow_up": touch["next_follow_up"] or "",
    }
    if attempt == 0:
        updates["date_contacted"] = now
    from services.airtable_service import status_after_contact as _status_after_contact
    _new_status = _status_after_contact(opp.get("status_raw"))
    if _new_status:
        updates["status"] = _new_status
    if touch["closes_lead"]:
        updates["status"] = "Lost"

    try:
        updated = await _bg(svc.update_fields, opp_id, updates) if hasattr(svc, "update_fields") else None
    except AirtableWriteError as e:
        # The email went out but the log write failed — say so honestly
        # instead of pretending the touch was recorded.
        raise HTTPException(status_code=502, detail=f"Email sent, but logging the touch failed: {e}")
    if not updated:
        raise HTTPException(status_code=404, detail="Opportunity not found")

    try:
        get_audit_log().record(
            action="email_sent",
            entity_id=opp_id,
            outcome="accepted",
            reason=f"One-press Gmail send to {to_email} (touch {touch['outreach_attempt']})",
        )
    except Exception:  # noqa: BLE001
        pass

    return {"ok": True, "sent": sent, "opportunity": updated}


# ============================================================================
# Missed-call text — POST /api/twilio/voice/missed-call
# Ryan's cell forwards unanswered calls to a Twilio number; Twilio posts the
# call here. Twilio cannot send the app password, so the password middleware
# lets this one path through and THIS route refuses anything without a valid
# X-Twilio-Signature. TwiML goes back at once. Ryan's text waits until the
# caller has talked, left a voicemail, or hung up.
# ============================================================================
@api_router.post("/twilio/voice/missed-call")
async def twilio_missed_call(request: Request, background: BackgroundTasks):
    from urllib.parse import parse_qsl
    from fastapi.responses import Response
    from services import missed_call_service as mcs

    if mcs.config_error():
        logger.warning("Missed-call webhook hit but not configured: %s", mcs.config_error())
        return JSONResponse(status_code=503, content={"ok": False, "error": "missed_call_not_configured"})
    raw = (await request.body()).decode("utf-8", "replace")
    params = dict(parse_qsl(raw, keep_blank_values=True))
    url = mcs.webhook_url(str(request.url), request.headers)
    if not mcs.signature_valid(url, params, request.headers.get("x-twilio-signature", "")):
        return JSONResponse(status_code=403, content={"ok": False, "error": "bad_signature"})

    from services import phone_secretary_service as secretary

    # Remember the call before TwiML goes back. The text to Ryan waits until
    # the caller has talked, left a message, or hung up.
    secretary.remember_call(params)
    if mcs.first_time_seen(params.get("CallSid", "")):
        background.add_task(secretary.arm_status_callback, params.get("CallSid", ""))
    return Response(content=mcs.twiml_response(), media_type="application/xml")


def _log_secretary_outcome(step: str, outcome: Any) -> None:
    """One log line per finished call step, so a missing caller text shows why
    (deferred, non-lead, cooldown...) whichever webhook finished the call."""
    if not isinstance(outcome, dict):
        return
    logger.info(
        "Secretary %s: outcome=%s caller_sms=%s lead=%s",
        step, outcome.get("outcome"), outcome.get("caller_sms"), bool(outcome.get("lead_id")),
    )


def _secretary_authorized(request: Request, params: Dict[str, str]) -> bool:
    from services.missed_call_service import public_webhook_url, signature_valid
    url = public_webhook_url(
        request.url.path, request.url.query, str(request.url), request.headers,
    )
    return signature_valid(url, params, request.headers.get("x-twilio-signature", ""))


def _secretary_deps():
    """Lead list, research, and the opportunity service for a finished call."""
    from services.perplexity_service import research_async as research

    svc = get_opportunity_service()

    async def load_leads():
        return await _bg(svc.all) if hasattr(svc, "all") else []

    return load_leads, research, svc


@api_router.post("/twilio/voice/missed-call/turn")
async def twilio_secretary_turn(request: Request, background: BackgroundTasks):
    """Caller finished a sentence. Answer in one or two lines, or take a message."""
    from services import missed_call_service as mcs
    from services import phone_secretary_service as secretary

    if mcs.config_error():
        return JSONResponse(status_code=503, content={"ok": False, "error": "missed_call_not_configured"})
    params = await _twilio_form(request)
    if not _secretary_authorized(request, params):
        return JSONResponse(status_code=403, content={"ok": False, "error": "bad_signature"})
    try:
        twiml, reason = await secretary.handle_turn(params)
    except Exception as exc:  # noqa: BLE001 - the caller still gets a voicemail
        logger.warning("Secretary turn failed, taking a message: %s", type(exc).__name__)
        twiml, reason = secretary.record_twiml(), None
    if reason:
        load_leads, research, svc = _secretary_deps()
        session = secretary.remember_call(params)

        async def _finish():
            try:
                outcome = await secretary.finalize(
                    session, params, reason,
                    load_leads=load_leads, research=research, svc=svc,
                )
                _log_secretary_outcome("turn", outcome)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Secretary finish failed: %s", type(exc).__name__)

        background.add_task(_finish)
    return _xml(twiml)


@api_router.post("/twilio/voice/missed-call/recording")
async def twilio_secretary_recording(request: Request, background: BackgroundTasks):
    """Voicemail landed. Thank them, then log it and text Ryan."""
    from services import missed_call_service as mcs
    from services import phone_secretary_service as secretary

    if mcs.config_error():
        return JSONResponse(status_code=503, content={"ok": False, "error": "missed_call_not_configured"})
    params = await _twilio_form(request)
    if not _secretary_authorized(request, params):
        return JSONResponse(status_code=403, content={"ok": False, "error": "bad_signature"})
    session = secretary.take_recording(params)
    load_leads, research, svc = _secretary_deps()

    async def _finish():
        try:
            outcome = await secretary.finalize(
                session, params, "voicemail",
                load_leads=load_leads, research=research, svc=svc,
            )
            _log_secretary_outcome("recording", outcome)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Secretary recording finish failed: %s", type(exc).__name__)

    background.add_task(_finish)
    return _xml(secretary.thanks_twiml())


@api_router.post("/twilio/voice/missed-call/transcription")
async def twilio_secretary_transcription(request: Request, background: BackgroundTasks):
    """Late voicemail transcript. Updates the lead; texts Ryan only if he has not heard it."""
    from services import missed_call_service as mcs
    from services import phone_secretary_service as secretary

    if mcs.config_error():
        return JSONResponse(status_code=503, content={"ok": False, "error": "missed_call_not_configured"})
    params = await _twilio_form(request)
    if not _secretary_authorized(request, params):
        return JSONResponse(status_code=403, content={"ok": False, "error": "bad_signature"})
    session = secretary.take_recording(params)
    load_leads, research, svc = _secretary_deps()

    async def _finish():
        try:
            await secretary.finalize(
                session, params, "transcription",
                load_leads=load_leads, research=research, svc=svc,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Secretary transcription finish failed: %s", type(exc).__name__)

    background.add_task(_finish)
    return _xml(secretary.thanks_twiml())


@api_router.post("/twilio/voice/missed-call/status")
async def twilio_secretary_status(request: Request, background: BackgroundTasks):
    """Call ended. Early hangups are texted from here; a finished talk is not texted twice."""
    from services import missed_call_service as mcs
    from services import phone_secretary_service as secretary

    if mcs.config_error():
        return JSONResponse(status_code=503, content={"ok": False, "error": "missed_call_not_configured"})
    params = await _twilio_form(request)
    if not _secretary_authorized(request, params):
        return JSONResponse(status_code=403, content={"ok": False, "error": "bad_signature"})
    load_leads, research, svc = _secretary_deps()

    async def _finish():
        try:
            outcome = await secretary.handle_status(
                params, load_leads=load_leads, research=research, svc=svc,
            )
            _log_secretary_outcome("status", outcome)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Secretary status failed: %s", type(exc).__name__)

    background.add_task(_finish)
    return {"ok": True}


@api_router.get("/twilio/missed-call/status")
async def twilio_missed_call_status():
    """Behind the app password. Free Twilio account read; sends no text."""
    from services import missed_call_service as mcs
    from services import phone_secretary_service as secretary
    from services import voice_audio
    out = await _bg(mcs.credentials_check)
    if isinstance(out, dict):
        lines = secretary.fixed_lines()
        out["voice_audio"] = voice_audio.status(lines)
        mode = secretary.phone_mode()
        out["phone_mode"] = mode
        out["record_calls"] = secretary.record_calls()
        greeting = lines[0] if mode == "voicemail" else lines[1]
        out["voice_audio"]["greeting_url"] = voice_audio.audio_url(greeting)
    return out


@api_router.get("/twilio/voice/audio/{name}")
async def twilio_voice_audio(name: str):
    """Cached secretary audio for Twilio <Play>. Public: Twilio fetches it
    without the app password. Keys are salted hashes, so lines cannot be
    listed or guessed; unknown keys are 404."""
    from fastapi.responses import Response
    from services import voice_audio

    key = name[:-4] if name.endswith(".mp3") else name
    data = voice_audio.get_audio(key)
    if data is None:
        return JSONResponse(status_code=404, content={"ok": False, "error": "not_found"})
    return Response(content=data, media_type="audio/mpeg",
                    headers={"Cache-Control": "public, max-age=86400"})


# ============================================================================
# Outbound call + text. The button and a script both POST here with
# x-app-password. Twilio's callbacks cannot send that password; they are
# listed in TWILIO_SIGNED_PATHS and checked with X-Twilio-Signature.
# ============================================================================
class OutboundCallBody(BaseModel):
    mode: str = "bridge"


class OutboundTextBody(BaseModel):
    body: str = ""


_REFUSED_STATUS = {
    "bad_mode": 422,
    "empty_body": 422,
    "unsafe_body": 422,
    "too_long": 422,
}


def _raise_refused(exc) -> None:
    raise HTTPException(
        status_code=_REFUSED_STATUS.get(exc.code, 403),
        detail={"ok": False, "error": exc.code, "message": exc.message},
    )


async def _twilio_form(request: Request) -> Dict[str, str]:
    from urllib.parse import parse_qsl
    raw = (await request.body()).decode("utf-8", "replace")
    return dict(parse_qsl(raw, keep_blank_values=True))


def _twilio_authorized(request: Request, params: Dict[str, str]) -> bool:
    from services.outbound_contact import public_url, signature_ok
    url = public_url(request.url.path, request.url.query)
    if not url:
        return False
    return signature_ok(url, params, request.headers.get("x-twilio-signature", ""))


def _xml(body: str) -> Response:
    return Response(content=body, media_type="application/xml")


async def _load_lead(opp_id: str):
    svc = get_opportunity_service()
    try:
        opp = await _bg(svc.get, opp_id) if hasattr(svc, "get") else None
    except Exception as exc:  # noqa: BLE001
        logger.warning("Lead read failed for %s: %s", opp_id, type(exc).__name__)
        raise HTTPException(status_code=502, detail="Couldn't load that lead.")
    return svc, opp


@api_router.post("/opportunities/{opp_id}/call")
async def place_outbound_call(opp_id: str, body: OutboundCallBody):
    """Call a lead. Default mode is bridge: Ryan's phone rings first."""
    from services import outbound_call_service as calls
    from services.outbound_contact import (
        ContactRefused, ProviderError, assert_call_allowed, call_note, config_error, remember, safe_sid,
    )

    err = config_error(need_owner=True)
    if err:
        raise HTTPException(status_code=503, detail={"ok": False, "error": "not_configured", "message": err})
    svc, opp = await _load_lead(opp_id)
    if not opp:
        raise HTTPException(status_code=404, detail="Opportunity not found")
    mode = (body.mode or "bridge").strip().lower()
    try:
        assert_call_allowed(opp, mode)
    except ContactRefused as exc:
        _raise_refused(exc)
    try:
        placed = await _bg(calls.place_call, opp, mode)
    except ProviderError as exc:
        raise HTTPException(status_code=502, detail={"ok": False, "error": "call_failed", "message": exc.message})
    note = call_note(mode=placed["mode"], sid=placed["sid"], status=placed["status"])
    status_token = note.split("status=", 1)[-1].split()[0]
    logged = await _bg(
        remember, svc, opp_id, "call", note,
        f"sid={safe_sid(placed['sid'])} status={status_token}",
    )
    return {
        "ok": True,
        "mode": placed["mode"],
        "call_sid": placed["sid"],
        "status": placed["status"],
        "activity_logged": logged,
    }


@api_router.post("/opportunities/{opp_id}/text")
async def place_outbound_text(opp_id: str, body: OutboundTextBody):
    """Text a lead from the shop number. A script sends x-app-password and JSON {"body": "..."}."""
    from services import outbound_sms_service as texts
    from services.outbound_contact import (
        ContactRefused, ProviderError, assert_text_allowed, config_error, remember, safe_sid, text_note,
    )

    err = config_error(need_owner=False)
    if err:
        raise HTTPException(status_code=503, detail={"ok": False, "error": "not_configured", "message": err})
    svc, opp = await _load_lead(opp_id)
    if not opp:
        raise HTTPException(status_code=404, detail="Opportunity not found")
    try:
        assert_text_allowed(opp)
    except ContactRefused as exc:
        _raise_refused(exc)
    try:
        sent = await _bg(texts.send_text, opp, body.body)
    except ContactRefused as exc:
        _raise_refused(exc)
    except ProviderError as exc:
        raise HTTPException(status_code=502, detail={"ok": False, "error": "text_failed", "message": exc.message})
    note = text_note(sid=sent["sid"], status=sent["status"], body=sent["body"])
    status_token = note.split("status=", 1)[-1].split()[0]
    logged = await _bg(
        remember, svc, opp_id, "text", note,
        f"sid={safe_sid(sent['sid'])} status={status_token}",
    )
    return {
        "ok": True,
        "message_sid": sent["sid"],
        "status": sent["status"],
        "body": sent["body"],
        "activity_logged": logged,
    }


def _query_lead(request: Request):
    from services.outbound_contact import safe_id
    return safe_id(request.query_params.get("lead_id", ""))


@api_router.post("/twilio/voice/outbound/bridge")
async def twilio_outbound_bridge(request: Request):
    from services import outbound_call_service as calls
    from services.outbound_contact import call_note, remember, safe_sid

    params = await _twilio_form(request)
    if not _twilio_authorized(request, params):
        return JSONResponse(status_code=403, content={"ok": False, "error": "bad_signature"})
    svc = get_opportunity_service()
    lead_id = _query_lead(request)
    opp = await _bg(svc.get, lead_id) if lead_id and hasattr(svc, "get") else None
    if not opp:
        return _xml(calls.bridge_twiml({}, "human"))
    answered = params.get("AnsweredBy") or ""
    if answered.lower().startswith("machine") or answered.lower() == "fax":
        note = call_note(
            mode="bridge", sid=params.get("CallSid") or "", status="owner_voicemail",
        )
        await _bg(remember, svc, lead_id, "call", note, f"sid={safe_sid(params.get('CallSid') or '')} status=owner_voicemail")
    return _xml(calls.bridge_twiml(opp, answered))


@api_router.post("/twilio/voice/outbound/message")
async def twilio_outbound_message(request: Request):
    from services import outbound_call_service as calls
    from services.outbound_contact import call_note, remember, safe_sid

    params = await _twilio_form(request)
    if not _twilio_authorized(request, params):
        return JSONResponse(status_code=403, content={"ok": False, "error": "bad_signature"})
    svc = get_opportunity_service()
    lead_id = _query_lead(request)
    opp = await _bg(svc.get, lead_id) if lead_id and hasattr(svc, "get") else None
    if not opp:
        return _xml('<?xml version="1.0" encoding="UTF-8"?><Response><Hangup/></Response>')
    answered = params.get("AnsweredBy") or ""
    if answered.lower().startswith("machine") or answered.lower() == "fax":
        note = call_note(mode="message", sid=params.get("CallSid") or "", status="voicemail")
        await _bg(remember, svc, lead_id, "call", note, f"sid={safe_sid(params.get('CallSid') or '')} status=voicemail")
    return _xml(calls.message_twiml(opp, answered))


@api_router.post("/twilio/voice/outbound/gather")
async def twilio_outbound_gather(request: Request):
    from services import outbound_call_service as calls

    params = await _twilio_form(request)
    if not _twilio_authorized(request, params):
        return JSONResponse(status_code=403, content={"ok": False, "error": "bad_signature"})
    svc = get_opportunity_service()
    lead_id = _query_lead(request)
    opp = await _bg(svc.get, lead_id) if lead_id and hasattr(svc, "get") else None
    return _xml(calls.gather_twiml(opp or {}, params.get("Digits") or ""))


@api_router.post("/twilio/voice/outbound/whisper")
async def twilio_outbound_whisper(request: Request):
    from services import outbound_call_service as calls

    params = await _twilio_form(request)
    if not _twilio_authorized(request, params):
        return JSONResponse(status_code=403, content={"ok": False, "error": "bad_signature"})
    svc = get_opportunity_service()
    lead_id = _query_lead(request)
    opp = await _bg(svc.get, lead_id) if lead_id and hasattr(svc, "get") else None
    return _xml(calls.whisper_twiml(opp or {}))


@api_router.post("/twilio/voice/outbound/status")
async def twilio_outbound_call_status(request: Request):
    from services.outbound_contact import call_note, remember, safe_sid

    params = await _twilio_form(request)
    if not _twilio_authorized(request, params):
        return JSONResponse(status_code=403, content={"ok": False, "error": "bad_signature"})
    lead_id = _query_lead(request)
    mode = (request.query_params.get("mode") or "bridge").strip().lower()
    if mode not in ("bridge", "message"):
        mode = "bridge"
    svc = get_opportunity_service()
    note = call_note(
        mode=mode,
        sid=params.get("CallSid") or "",
        status=params.get("CallStatus") or "",
        duration=params.get("CallDuration"),
    )
    status_token = note.split("status=", 1)[-1].split()[0]
    logged = False
    if lead_id and hasattr(svc, "add_activity"):
        logged = await _bg(
            remember, svc, lead_id, "call", note,
            f"sid={safe_sid(params.get('CallSid') or '')} status={status_token}",
        )
    return {"ok": True, "logged": logged}


@api_router.post("/twilio/sms/status")
async def twilio_outbound_sms_status(request: Request):
    from services.outbound_contact import remember, safe_sid, text_note

    params = await _twilio_form(request)
    if not _twilio_authorized(request, params):
        return JSONResponse(status_code=403, content={"ok": False, "error": "bad_signature"})
    lead_id = _query_lead(request)
    svc = get_opportunity_service()
    note = text_note(sid=params.get("MessageSid") or params.get("SmsSid") or "", status=params.get("MessageStatus") or "")
    status_token = note.split("status=", 1)[-1].split()[0]
    logged = False
    if lead_id and hasattr(svc, "add_activity"):
        logged = await _bg(
            remember, svc, lead_id, "text", note,
            f"sid={safe_sid(params.get('MessageSid') or params.get('SmsSid') or '')} status={status_token}",
        )
    return {"ok": True, "logged": logged}


@api_router.post("/twilio/sms/inbound")
async def twilio_sms_inbound(request: Request):
    from services import outbound_sms_service as texts

    params = await _twilio_form(request)
    if not _twilio_authorized(request, params):
        return JSONResponse(status_code=403, content={"ok": False, "error": "bad_signature"})
    svc = get_opportunity_service()
    leads = await _bg(svc.all) if hasattr(svc, "all") else []
    await _bg(texts.handle_inbound, params, leads, svc)
    return _xml(texts.EMPTY_TWIML)


# ============================================================================
# Missed-call queue (services/missed_call_queue.py). Behind the app password.
# A missed call is parked, not a lead. A person turns a parked number into a
# Lead here (or the caller texts a project and it happens on its own).
# ============================================================================
class MissedCallQualifyBody(BaseModel):
    phone: str
    name: Optional[str] = None
    project: Optional[str] = None
    note: Optional[str] = None


@api_router.post("/missed-calls/qualify")
async def missed_call_qualify(body: MissedCallQualifyBody):
    """Mark a parked missed-call number qualified: creates its Lead (Warm, or Hot
    when a project is given). Refuses blocklisted and opted-out numbers."""
    from services import phone_secretary_service as secretary
    from services.field_norm import phone_digits

    digits = phone_digits(body.phone)
    digits = digits[-10:] if digits else ""
    svc = get_opportunity_service()
    leads = await _bg(svc.all) if hasattr(svc, "all") else []
    result = await _bg(
        lambda: secretary.qualify_number(
            digits, leads, name=body.name or "", project=body.project or "", note=body.note or "",
        )
    )
    if not result.get("ok"):
        return JSONResponse(status_code=422, content=result)
    return result


@api_router.get("/missed-calls/blocklist")
async def missed_call_blocklist():
    """Numbers that never create a record (defaults plus MISSED_CALL_BLOCKLIST)."""
    from services.missed_call_queue import blocklist_digits

    return {"count": len(blocklist_digits()), "numbers": sorted(blocklist_digits())}


# ============================================================================
# Same-day lock-in (services/lockin_service.py). Behind the app password.
# ============================================================================
class LockinBookedBody(BaseModel):
    lead_id: Optional[str] = None
    phone: Optional[str] = None
    name: Optional[str] = None
    slot_iso: str
    source: str = "sms"          # book | sms | ai call
    dry_run: bool = False


class LockinDepositBody(BaseModel):
    start_iso: Optional[str] = None
    amount_text: Optional[str] = None   # Money Man supplies this; never baked in
    send: bool = False


def _parse_slot(value: str):
    from datetime import datetime
    from services.lockin_service import CHICAGO
    try:
        when = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(status_code=422, detail="slot_iso must be an ISO time like 2026-12-08T10:00:00-06:00")
    return when if when.tzinfo else when.replace(tzinfo=CHICAGO)


@api_router.post("/lockin/booked")
async def lockin_booked(body: LockinBookedBody):
    """A lead just booked (the /book page, a text, or a call). Texts the confirmation
    (address + 2-3 photos), logs the visit, and schedules the day-before and 2-hour texts."""
    from services import lockin_service as lock
    from services.field_norm import phone_digits
    from services.missed_call_service import match_leads

    slot = _parse_slot(body.slot_iso)
    svc = get_opportunity_service()
    lead = None
    if body.lead_id:
        _svc, lead = await _load_lead(body.lead_id)
    if not lead and body.phone:
        digits = (phone_digits(body.phone) or "")[-10:]
        leads = await _bg(svc.all) if hasattr(svc, "all") else []
        found = match_leads(digits, leads)
        lead = found[0] if found else None
        if not lead and digits and not body.dry_run:
            from services import phone_secretary_service as sec
            from datetime import datetime
            session = sec.CallSession("", "+1" + digits, digits)
            session.name = (body.name or "")[:80]
            session.project = "walkthrough booking"
            session.spoke = True
            fields = sec.lead_fields(session, datetime.now(sec.NEW_ORLEANS))
            fields["Notes"] = f"Booked a walkthrough ({body.source})."
            new_id = await _bg(sec.create_inbound_lead, fields)
            lead = {"id": new_id or "", "contact_phone": "+1" + digits, "contact_name": body.name or "",
                    "activity_log_raw": ""}
        elif not lead:
            lead = {"id": "", "contact_phone": "+1" + digits, "contact_name": body.name or "", "activity_log_raw": ""}
    if not lead:
        raise HTTPException(status_code=404, detail="Give lead_id or phone")
    return await _bg(lambda: lock.register_booking(lead, slot, source=body.source, svc=svc, dry_run=body.dry_run))


@api_router.post("/lockin/tick")
async def lockin_tick(dry_run: bool = False):
    """Run the day-before / 2-hour / no-YES pass now. The app also runs it every 5 minutes."""
    from services import lockin_service as lock
    svc = get_opportunity_service()
    leads = await _bg(svc.all) if hasattr(svc, "all") else []
    return {"actions": await _bg(lambda: lock.tick(leads, svc=svc, dry_run=dry_run)), "dry_run": dry_run}


@api_router.post("/followup-clock/tick")
async def followup_clock_tick(dry_run: bool = False):
    """Run the warm-lead follow-up pass now. The app also runs it weekdays at 10 AM CT.

    dry_run=true writes nothing and contacts nobody. Live sends stay off until
    FOLLOWUP_CLOCK_START_DATE (default 2026-12-04) and when FOLLOWUP_CLOCK_TICKS=off.
    """
    from services import followup_clock_service as clock
    svc = get_opportunity_service()
    leads = await _bg(svc.all) if hasattr(svc, "all") else []
    actions = await _bg(lambda: clock.tick(leads, svc=svc, dry_run=dry_run))
    return {
        "actions": actions,
        "dry_run": dry_run,
        "enabled": clock.ticks_enabled(),
        "start_date": clock.start_date().isoformat(),
    }


@api_router.post("/lockin/deposit-text/{opp_id}")
async def lockin_deposit_text(opp_id: str, body: LockinDepositBody):
    """After a quote: the 50% Venmo / Cash App deposit text. No dollar amount is built in.
    Without amount_text it only previews the placeholder text; it will not send."""
    from services import lockin_service as lock
    svc, lead = await _load_lead(opp_id)
    if not lead:
        raise HTTPException(status_code=404, detail="Opportunity not found")
    start = _parse_slot(body.start_iso) if body.start_iso else None
    text = lock.deposit_request_template(lead, start, body.amount_text)
    out = {"text": text, "sent": False, "blocked": lock.deposit_text_ready(text)}
    if body.send and not out["blocked"]:
        block = lock.text_block_reason(lead, lock._digits(lead))
        if block:
            out["blocked"] = block
        else:
            sid = await _bg(lambda: lock._send(lead, text, "Deposit request (50% Venmo/Cash App)", None))
            out["sent"] = bool(sid)
            if sid and start:
                await _bg(lambda: lock._mark(svc, opp_id, lock.K_DEPOSIT, start))
    return out


# ============================================================================
# AI follow-up calls (services/ai_call_service.py). Off unless AI_CALLS=test|on.
# Placing a call needs the app password; Twilio callbacks are signature-checked.
# ============================================================================
class AICallTestBody(BaseModel):
    project: str = "tub to shower"
    name: str = "Ryan"


class AICallSimBody(BaseModel):
    lead_id: Optional[str] = None
    lead: Optional[Dict[str, Any]] = None
    lines: List[str] = []


@api_router.get("/ai-calls/status")
async def ai_calls_status():
    from services import ai_call_service as ai
    return ai.status()


@api_router.post("/ai-calls/lead/{opp_id}")
async def ai_call_lead(opp_id: str):
    from services import ai_call_service as ai
    _svc, opp = await _load_lead(opp_id)
    if not opp:
        raise HTTPException(status_code=404, detail="Opportunity not found")
    try:
        return await ai.start_call(opp)
    except ValueError as exc:
        raise HTTPException(status_code=403, detail={"ok": False, "error": "refused", "message": str(exc)})


@api_router.post("/ai-calls/test")
async def ai_call_test(body: AICallTestBody):
    """Calls Ryan's own phone (OWNER_PHONE) as a pretend lead. Nothing is written to Airtable."""
    from services import ai_call_service as ai
    lead = {"id": "test", "decision_maker": body.name[:40], "opportunity_type": body.project[:60],
            "notes": "Test call placed from /api/ai-calls/test."}
    try:
        return await ai.start_call(lead, test=True)
    except ValueError as exc:
        raise HTTPException(status_code=403, detail={"ok": False, "error": "refused", "message": str(exc)})


@api_router.post("/ai-calls/simulate")
async def ai_call_simulate(body: AICallSimBody):
    """Dry run: the real assistant and price book, typed customer lines, no call, no texts, no writes."""
    from services import ai_call_service as ai
    lead = dict(body.lead or {})
    if body.lead_id:
        _svc, opp = await _load_lead(body.lead_id)
        if not opp:
            raise HTTPException(status_code=404, detail="Opportunity not found")
        lead = opp
    return await ai.simulate(lead, [str(line) for line in body.lines][:14])


async def _ai_call_params(request: Request):
    from services import ai_call_service as ai
    params = await _twilio_form(request)
    if not _twilio_authorized(request, params):
        return None, None
    return params, ai.get_session(request.query_params.get("t") or "")


@api_router.post("/twilio/voice/ai-call/answer")
async def twilio_ai_call_answer(request: Request):
    from services import ai_call_service as ai
    params, session = await _ai_call_params(request)
    if params is None:
        return JSONResponse(status_code=403, content={"ok": False, "error": "bad_signature"})
    return _xml(ai.answer_twiml(session))


@api_router.post("/twilio/voice/ai-call/turn")
async def twilio_ai_call_turn(request: Request):
    from services import ai_call_service as ai
    params, session = await _ai_call_params(request)
    if params is None:
        return JSONResponse(status_code=403, content={"ok": False, "error": "bad_signature"})
    try:
        twiml = await ai.start_turn(session, params.get("SpeechResult") or "")
    except Exception as exc:  # noqa: BLE001 - the person still hears a polite goodbye
        logger.warning("AI call turn failed: %s", type(exc).__name__)
        twiml = ai.end_twiml(ai._FALLBACK_LINE)
    return _xml(twiml)


@api_router.post("/twilio/voice/ai-call/relay-done")
async def twilio_ai_call_relay_done(request: Request):
    """<Connect><ConversationRelay> ended. Falls back to the classic path if it never started."""
    from services import relay_call
    params, session = await _ai_call_params(request)
    if params is None:
        return JSONResponse(status_code=403, content={"ok": False, "error": "bad_signature"})
    return _xml(relay_call.done_twiml(session, params))


@api_router.websocket("/twilio/voice/ai-call/relay")
async def twilio_ai_call_relay(ws: WebSocket):
    """ConversationRelay socket: caller text in, reply text out. Signature-checked handshake."""
    from services import ai_call_service as ai
    from services import relay_call

    if not relay_call.signature_ok(ws.url.path, ws.url.query, ws.headers.get("x-twilio-signature", "")):
        logger.warning("AI relay socket refused: bad signature")
        await ws.close(code=1008)
        return
    session = ai.get_session(ws.query_params.get("t") or "")
    if session is None:
        await ws.close(code=1008)
        return
    await ws.accept()
    convo = relay_call.RelayConversation(session, ws.send_json)
    try:
        while True:
            await convo.handle(await ws.receive_json())
    except WebSocketDisconnect:
        pass
    except Exception as exc:  # noqa: BLE001
        logger.warning("AI relay socket error: %s", type(exc).__name__)
    finally:
        await convo.close()


@api_router.post("/twilio/voice/ai-call/reply")
async def twilio_ai_call_reply(request: Request):
    """Where a filler redirects: the answer the model has been working on since /turn."""
    from services import ai_call_service as ai
    params, session = await _ai_call_params(request)
    if params is None:
        return JSONResponse(status_code=403, content={"ok": False, "error": "bad_signature"})
    try:
        twiml = await ai.finish_turn(session)
    except Exception as exc:  # noqa: BLE001
        logger.warning("AI call reply failed: %s", type(exc).__name__)
        twiml = ai.end_twiml(ai._FALLBACK_LINE)
    return _xml(twiml)


@api_router.post("/twilio/voice/ai-call/amd")
async def twilio_ai_call_amd(request: Request):
    from services import ai_call_service as ai
    params, session = await _ai_call_params(request)
    if params is None:
        return JSONResponse(status_code=403, content={"ok": False, "error": "bad_signature"})
    await _bg(ai.handle_amd, session, params)
    return {"ok": True}


@api_router.post("/twilio/voice/ai-call/status")
async def twilio_ai_call_status(request: Request, background: BackgroundTasks):
    from services import ai_call_service as ai
    params, session = await _ai_call_params(request)
    if params is None:
        return JSONResponse(status_code=403, content={"ok": False, "error": "bad_signature"})
    status_value = str(params.get("CallStatus") or "").lower()
    if session is not None and status_value in {"completed", "busy", "failed", "no-answer", "canceled"}:
        svc = get_opportunity_service()

        async def _finish():
            try:
                await ai.finalize(session, params, svc=svc)
            except Exception as exc:  # noqa: BLE001
                logger.warning("AI call finalize failed: %s", type(exc).__name__)

        background.add_task(_finish)
    return {"ok": True}


# Registered last: include_router copies api_router's routes at call time,
# so any @api_router route defined below an earlier call was never served
# (outreach queue, fresh-intel, portfolio-check, outreach-write all 404'd).
api_router.include_router(intake_routes.router)
api_router.include_router(quote_routes.router)
app.include_router(api_router)


@app.middleware("http")
async def require_app_password(request: Request, call_next):
    """Lock app routes; health and individually authenticated callbacks are exempt.

    Missing APP_PASSWORD fails closed (503) so a deploy without the
    setting cannot leave the lead list public. The phone screen reads
    that 503 and shows the Render steps.
    """
    if request.method == "OPTIONS":
        return await call_next(request)
    path = request.url.path
    if not path.startswith("/api/") or path.rstrip("/") in ("/api/health", "/api/health/deep"):
        return await call_next(request)
    if intake_routes.password_exempt(path):
        return await call_next(request)
    if path.startswith(quote_routes.PREFIX):
        if quote_routes.public_path(path, request.method):
            return await call_next(request)
        return quote_routes.not_found()
    from services.access_control import (
        is_lockin_booked_path, is_twilio_signed_path, lockin_webhook_ok,
        password_failure, presented_app_password,
    )
    if request.method in ("GET", "HEAD") and path.startswith("/api/twilio/voice/audio/"):
        # Twilio <Play> fetches cached secretary audio without a password.
        # Only salted, unguessable keys are served (see voice_audio.py).
        return await call_next(request)
    if request.method == "POST" and is_twilio_signed_path(path):
        # The route itself rejects a missing or wrong X-Twilio-Signature.
        return await call_next(request)
    if request.method == "POST" and is_lockin_booked_path(path) and lockin_webhook_ok(request.headers):
        # The website books a visit with LOCKIN_WEBHOOK_SECRET. App password still works too.
        return await call_next(request)
    supplied = presented_app_password(request.headers, request.query_params, path)
    failure = password_failure(supplied)
    if failure:
        status = 503 if failure.get("error") == "password_not_configured" else 401
        return JSONResponse(status_code=status, content=failure)
    return await call_next(request)


app.add_middleware(
    CORSMiddleware,
    allow_credentials=True,
    allow_origins=os.environ.get('CORS_ORIGINS', '*').split(','),
    allow_methods=["*"],
    allow_headers=["*"],
)
