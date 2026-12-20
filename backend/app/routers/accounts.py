from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.crypto import SecretBox, get_secret_box
from app.database import get_db
from app.dependencies import get_current_admin, get_sync_orchestrator
from app.repositories.account_repository import AccountRepository
from app.schemas.account import (
    AccountApiKeyResponse,
    AccountBannedRequest,
    AccountCreateRequest,
    ChannelCard,
    AccountDiscoverDeploymentsRequest,
    AccountDiscoverRequest,
    AccountResourceDeploymentsRequest,
    AccountResponse,
    AccountUpdateRequest,
    DeploymentResponse,
    DiscoveredResourceResponse,
    FoundryDeployRequest,
    FoundryModelResponse,
    QuotaWatchRequest,
    SyncAllResponse,
)
from app.services.account_service import (
    AccountNotFoundError,
    AccountService,
    AccountValidationError,
    DuplicateAccountError,
)
from app.services.channel_cards import cards_by_host
from app.services.new_api_service import NewApiError, set_account_channel_status, set_gateway_status
from app.services.sync_orchestrator import SyncOrchestrator

router = APIRouter(prefix="/api/accounts", tags=["accounts"], dependencies=[Depends(get_current_admin)])


def _service(db: AsyncSession = Depends(get_db), secret_box: SecretBox = Depends(get_secret_box)) -> AccountService:
    return AccountService(AccountRepository(db), secret_box)


@router.post("/discover", response_model=list[DiscoveredResourceResponse])
async def discover_resources(payload: AccountDiscoverRequest, service: AccountService = Depends(_service)):
    try:
        return await service.discover(payload)
    except Exception as exc:  # noqa: BLE001 - surface Azure auth/network errors to the admin UI
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/discover-deployments", response_model=list[DeploymentResponse])
async def discover_deployments(payload: AccountDiscoverDeploymentsRequest, service: AccountService = Depends(_service)):
    try:
        return await service.discover_deployments(payload)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=str(exc)) from exc


async def _refuse_banned(db: AsyncSession, account) -> None:
    from app.services.join_enrollee_service import account_banned, banned_detail

    if await account_banned(db, account):
        raise HTTPException(status_code=400, detail=banned_detail(account.owner_tag, account.group_tag))


async def _public_account(db: AsyncSession, account) -> AccountResponse:
    from app.services.foundry_store import list_for_accounts
    from app.services.join_enrollee_service import account_banned

    item = AccountResponse.model_validate(account)
    item.foundry_models = [
        FoundryModelResponse.model_validate(row) for row in (await list_for_accounts(db, [account.id])).get(account.id, [])
    ]
    item.has_foundry = bool(item.foundry_models)
    item.quota_watch = bool(account.quota_watch)
    item.incubation = bool(account.incubation)
    item.banned = await account_banned(db, account)
    return item


@router.get("", response_model=list[AccountResponse])
async def list_accounts(service: AccountService = Depends(_service), db: AsyncSession = Depends(get_db)):
    from app.services.foundry_store import list_for_accounts
    from app.services.join_enrollee_service import banned_keys, is_banned_owner

    accounts = await service.list_accounts()
    cards = await cards_by_host()
    summaries = await list_for_accounts(db, [account.id for account in accounts])
    keys = await banned_keys(db)
    rows: list[AccountResponse] = []
    for account in accounts:
        item = AccountResponse.model_validate(account)
        host = (account.resource_name or "").strip().lower()
        item.channel_cards = [ChannelCard.model_validate(card) for card in cards.get(host, [])]
        item.gpt_deployed = any(card.role == "gpt" for card in item.channel_cards)
        item.foundry_models = [FoundryModelResponse.model_validate(row) for row in summaries.get(account.id, [])]
        item.has_foundry = bool(item.foundry_models)
        item.quota_watch = bool(account.quota_watch)
        item.incubation = bool(account.incubation)
        item.banned = is_banned_owner(keys, account.owner_tag, account.group_tag)
        rows.append(item)
    return rows


@router.post("", response_model=AccountResponse)
async def create_account(
    payload: AccountCreateRequest,
    service: AccountService = Depends(_service),
    db: AsyncSession = Depends(get_db),
):
    try:
        account = await service.create_account(payload)
    except DuplicateAccountError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except AccountValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return await _public_account(db, account)


@router.get("/{account_id}/deployments", response_model=list[DeploymentResponse])
async def list_deployments(account_id: int, service: AccountService = Depends(_service)):
    try:
        return await service.list_deployments(account_id)
    except AccountNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/{account_id}/test")
async def test_account(account_id: int, service: AccountService = Depends(_service)):
    try:
        return await service.test_connection(account_id)
    except AccountNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/{account_id}/api-key", response_model=AccountApiKeyResponse)
async def reveal_account_api_key(account_id: int, service: AccountService = Depends(_service)):
    try:
        return await service.reveal_api_key(account_id)
    except AccountNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except AccountValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/{account_id}/rotate-key", response_model=AccountApiKeyResponse)
async def rotate_account_api_key(
    account_id: int,
    service: AccountService = Depends(_service),
    db: AsyncSession = Depends(get_db),
):
    account = await _load_account(db, account_id)
    await _refuse_banned(db, account)
    try:
        return await service.rotate_api_key(account_id)
    except AccountNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except AccountValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


async def _load_account(db: AsyncSession, account_id: int):
    account = await AccountRepository(db).get(account_id)
    if account is None:
        raise HTTPException(status_code=404, detail="Account not found.")
    return account


@router.post("/{account_id}/foundry/deploy", response_model=list[FoundryModelResponse])
async def deploy_foundry_model(account_id: int, payload: FoundryDeployRequest, db: AsyncSession = Depends(get_db)):
    from app.services.foundry_onboard import FoundryOnboardError, deploy_missing

    account = await _load_account(db, account_id)
    await _refuse_banned(db, account)
    try:
        rows = await deploy_missing(db, account, payload.model_name.strip())
    except FoundryOnboardError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return [FoundryModelResponse.model_validate(row) for row in rows]


@router.post("/{account_id}/foundry/retry", response_model=list[FoundryModelResponse])
async def retry_foundry_models(account_id: int, db: AsyncSession = Depends(get_db)):
    from app.services.foundry_onboard import FoundryOnboardError, retry_failed

    account = await _load_account(db, account_id)
    await _refuse_banned(db, account)
    try:
        rows = await retry_failed(db, account)
    except FoundryOnboardError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return [FoundryModelResponse.model_validate(row) for row in rows]


@router.post("/{account_id}/incubation-talk")
async def incubation_talk(account_id: int, db: AsyncSession = Depends(get_db)):
    from app.services.incubation_service import talk_account

    account = await AccountRepository(db).get(account_id)
    if account is None:
        raise HTTPException(status_code=404, detail="Account not found.")
    if not account.incubation:
        raise HTTPException(status_code=400, detail="This account is not under incubation.")
    await _refuse_banned(db, account)
    result = await talk_account(db, account)
    if not result["ok"]:
        from app.services.incubation_service import remember_incubation_error_for_account
        from app.services.join_enrollee_service import account_banned

        if not await account_banned(db, account):
            await remember_incubation_error_for_account(db, account, str(result.get("detail") or "Incubation chat failed."))
        raise HTTPException(status_code=400, detail=result["detail"])
    return result


@router.post("/{account_id}/quota-watch", response_model=AccountResponse)
async def set_quota_watch(account_id: int, payload: QuotaWatchRequest, db: AsyncSession = Depends(get_db)):
    repo = AccountRepository(db)
    account = await repo.get(account_id)
    if account is None:
        raise HTTPException(status_code=404, detail="Account not found.")
    if payload.enabled:
        await _refuse_banned(db, account)
    account.quota_watch = payload.enabled
    await repo.save(account)
    return await _public_account(db, account)


@router.post("/{account_id}/banned", response_model=AccountResponse)
async def set_account_banned(account_id: int, payload: AccountBannedRequest, db: AsyncSession = Depends(get_db)):
    from app.services.join_enrollee_service import EnrolleeError, set_owner_banned

    account = await AccountRepository(db).get(account_id)
    if account is None:
        raise HTTPException(status_code=404, detail="Account not found.")
    try:
        await set_owner_banned(db, account.owner_tag, account.group_tag, payload.banned)
    except EnrolleeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return await _public_account(db, account)


@router.post("/{account_id}/redeploy")
async def redeploy_account(
    account_id: int,
    service: AccountService = Depends(_service),
    db: AsyncSession = Depends(get_db),
):
    account = await _load_account(db, account_id)
    await _refuse_banned(db, account)
    try:
        return await service.queue_redeploy(account_id)
    except AccountNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except AccountValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/{account_id}/sync")
async def sync_account(account_id: int, orchestrator: SyncOrchestrator = Depends(get_sync_orchestrator)):
    return await orchestrator.sync_one(account_id)


@router.post("/sync-all", response_model=SyncAllResponse)
async def sync_all_accounts(orchestrator: SyncOrchestrator = Depends(get_sync_orchestrator)):
    return await orchestrator.sync_all()


@router.post("/newapi-sync")
async def sync_new_api_channels(orchestrator: SyncOrchestrator = Depends(get_sync_orchestrator)):
    return await orchestrator.sync_new_api_cycle()


def _validate_gateway(gateway: str | None) -> str | None:
    if gateway is not None and gateway not in ("O1", "O2"):
        raise HTTPException(status_code=422, detail="gateway must be O1 or O2")
    return gateway


@router.post("/{account_id}/channels/{channel_id}/status")
async def set_one_channel_status(
    account_id: int,
    channel_id: int,
    status: int = Query(...),
    gateway: str = Query(default="O1"),
    db: AsyncSession = Depends(get_db),
):
    if gateway not in ("O1", "O2"):
        raise HTTPException(status_code=422, detail="gateway must be O1 or O2")
    try:
        return await set_account_channel_status(db, account_id, channel_id, status, gateway)
    except NewApiError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/{account_id}/gateway-enable")
async def enable_account_gateway(account_id: int, gateway: str | None = None, db: AsyncSession = Depends(get_db)):
    try:
        result = await set_gateway_status(db, account_id, 1, _validate_gateway(gateway))
    except NewApiError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if result.get("status") != "ok":
        raise HTTPException(status_code=400, detail=_gateway_error_detail(result))
    return result


@router.post("/{account_id}/gateway-disable")
async def disable_account_gateway(account_id: int, gateway: str | None = None, db: AsyncSession = Depends(get_db)):
    try:
        result = await set_gateway_status(db, account_id, 2, _validate_gateway(gateway))
    except NewApiError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if result.get("status") != "ok":
        raise HTTPException(status_code=400, detail=_gateway_error_detail(result))
    return result


def _gateway_error_detail(result: dict) -> str:
    errors = result.get("errors") or {}
    return "; ".join(f"{label}: {message}" for label, message in errors.items()) or "Partial gateway update"


@router.post("/{account_id}/discover", response_model=list[DiscoveredResourceResponse])
async def discover_account_resources(account_id: int, service: AccountService = Depends(_service)):
    try:
        return await service.discover_for_account(account_id)
    except AccountNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/{account_id}/discover-deployments", response_model=list[DeploymentResponse])
async def discover_account_deployments(
    account_id: int,
    payload: AccountResourceDeploymentsRequest,
    service: AccountService = Depends(_service),
):
    try:
        return await service.discover_deployments_for_account(account_id, payload.resource_id)
    except AccountNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.patch("/{account_id}", response_model=AccountResponse)
async def update_account(
    account_id: int,
    payload: AccountUpdateRequest,
    service: AccountService = Depends(_service),
    db: AsyncSession = Depends(get_db),
):
    try:
        account = await service.update_account(account_id, payload)
    except AccountNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except DuplicateAccountError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except AccountValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return await _public_account(db, account)


@router.delete("/{account_id}")
async def delete_account(account_id: int, service: AccountService = Depends(_service)):
    try:
        await service.delete_account(account_id)
    except AccountNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except AccountValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"status": "deleted"}
