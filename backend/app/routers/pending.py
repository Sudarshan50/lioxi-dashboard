from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_admin
from app.schemas.submit import (
    PendingApproveAccepted,
    PendingApproveRequest,
    PendingBatchApproveRequest,
    PendingBatchApproveResponse,
    PendingBatchDeclineRequest,
    PendingBatchDeclineResponse,
    PendingBatchSkipped,
    PendingDeclineResponse,
    PendingGrantsResponse,
    PendingListResponse,
)
from app.services.pending_grants import refresh_pending_grants, stored_pending_grants, summarize_pending_public
from app.services.incubation_service import (
    IncubationError,
    attach_pending_incubation,
    incubation_account_for_submit,
    remember_incubation_error,
    start_incubation_for_submit,
    talk_account,
)
from app.services.submit_service import (
    SubmitError,
    enqueue_approve,
    enqueue_approve_many,
    get_request_by_id,
    list_pending,
    pending_public,
    reject_many,
    reject_request,
)

router = APIRouter(prefix="/api/pending", tags=["pending"], dependencies=[Depends(get_current_admin)])


@router.get("", response_model=PendingListResponse)
async def pending_list(db: AsyncSession = Depends(get_db)) -> PendingListResponse:
    rows = await list_pending(db)
    public = [pending_public(row) for row in rows]
    from app.services.join_enrollee_service import banned_detail, banned_keys, is_banned_owner

    keys = await banned_keys(db)
    for item in public:
        item.banned = is_banned_owner(keys, item.person_associated, item.group_tag)
        if item.banned:
            item.can_retry_deploy = False
            if not item.error_message:
                item.error_message = banned_detail(item.person_associated, item.group_tag)
    await attach_pending_incubation(db, public, rows)
    return PendingListResponse(
        requests=public,
        pending_count=sum(1 for row in public if row.status == "pending_approval"),
        failed_count=sum(1 for row in public if row.status == "failed"),
        grant_summary=summarize_pending_public(public),
    )


@router.get("/grants", response_model=PendingGrantsResponse)
async def pending_grants(db: AsyncSession = Depends(get_db)) -> PendingGrantsResponse:
    return await stored_pending_grants(db)


@router.post("/grants/refresh", response_model=PendingGrantsResponse)
async def pending_grants_refresh(db: AsyncSession = Depends(get_db)) -> PendingGrantsResponse:
    return await refresh_pending_grants(db)


@router.post("/decline-batch", response_model=PendingBatchDeclineResponse)
async def pending_decline_batch(
    payload: PendingBatchDeclineRequest,
    db: AsyncSession = Depends(get_db),
) -> PendingBatchDeclineResponse:
    try:
        declined, skipped = await reject_many(db, payload.ids, group=payload.group)
    except SubmitError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return PendingBatchDeclineResponse(
        ok=True,
        declined=declined,
        skipped=[PendingBatchSkipped(id=item_id, error=error) for item_id, error in skipped],
    )


@router.post("/{request_id}/reject", response_model=PendingDeclineResponse)
@router.post("/{request_id}/decline", response_model=PendingDeclineResponse)
async def pending_reject(request_id: int, db: AsyncSession = Depends(get_db)) -> PendingDeclineResponse:
    try:
        deleted_id, subscription_id = await reject_request(db, request_id)
    except SubmitError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return PendingDeclineResponse(ok=True, deleted_id=deleted_id, subscription_id=subscription_id)


@router.post("/approve-batch", response_model=PendingBatchApproveResponse)
async def pending_approve_batch(
    payload: PendingBatchApproveRequest,
    db: AsyncSession = Depends(get_db),
) -> PendingBatchApproveResponse:
    try:
        started, skipped = await enqueue_approve_many(
            db,
            payload.ids,
            retry=payload.retry,
            new_api_priority=payload.new_api_priority,
            new_api_weight=payload.new_api_weight,
            group=payload.group,
        )
    except SubmitError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return PendingBatchApproveResponse(
        ok=True,
        started=started,
        skipped=[PendingBatchSkipped(id=item_id, error=error) for item_id, error in skipped],
    )


@router.post("/{request_id}/approve", response_model=PendingApproveAccepted)
async def pending_approve(
    request_id: int,
    payload: PendingApproveRequest | None = None,
    db: AsyncSession = Depends(get_db),
) -> PendingApproveAccepted:
    body = payload or PendingApproveRequest()
    try:
        row = await enqueue_approve(
            db,
            request_id,
            new_api_priority=body.new_api_priority,
            new_api_weight=body.new_api_weight,
        )
    except SubmitError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return PendingApproveAccepted(ok=True, request_id=row.id, status=row.status)


@router.post("/{request_id}/incubation")
async def pending_start_incubation(request_id: int, db: AsyncSession = Depends(get_db)) -> dict:
    row = await get_request_by_id(db, request_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Pending request not found.")
    from app.services.join_enrollee_service import banned_detail, owner_banned

    if await owner_banned(db, row.person_associated, row.group_tag):
        raise HTTPException(status_code=400, detail=banned_detail(row.person_associated, row.group_tag))
    try:
        return await start_incubation_for_submit(db, row)
    except IncubationError as exc:
        if not await owner_banned(db, row.person_associated, row.group_tag):
            await remember_incubation_error(db, row, str(exc))
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        detail = str(exc)[:400] or "Incubation failed."
        if not await owner_banned(db, row.person_associated, row.group_tag):
            await remember_incubation_error(db, row, detail)
        raise HTTPException(status_code=400, detail=detail) from exc


@router.post("/{request_id}/incubation-talk")
async def pending_incubation_talk(request_id: int, db: AsyncSession = Depends(get_db)) -> dict:
    row = await get_request_by_id(db, request_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Pending request not found.")
    from app.services.join_enrollee_service import banned_detail, owner_banned

    if await owner_banned(db, row.person_associated, row.group_tag):
        raise HTTPException(status_code=400, detail=banned_detail(row.person_associated, row.group_tag))
    account = await incubation_account_for_submit(db, row.subscription_id, row.client_id)
    if account is None:
        detail = "This pending account is not under incubation."
        await remember_incubation_error(db, row, detail)
        raise HTTPException(status_code=400, detail=detail)
    result = await talk_account(db, account)
    if not result["ok"]:
        if not await owner_banned(db, row.person_associated, row.group_tag):
            await remember_incubation_error(db, row, str(result.get("detail") or "Incubation chat failed."))
        raise HTTPException(status_code=400, detail=result["detail"])
    return result
