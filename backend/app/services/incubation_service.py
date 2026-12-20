"""Keep incubation accounts talking to a deployed model so the subscription shows usage."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any
from urllib.parse import quote

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AzureApiError
from app.models.provider_account import ProviderAccount
from app.repositories.account_repository import AccountRepository
from app.services.foundry_catalog import KIMI_FALLBACK, PORTAL_GPT_MODELS, REGION_ORDER, stack_attempts
from app.services.foundry_store import list_for_accounts
from app.services.gpt_catalog import GPT_MODELS_API_VERSION, GPT_USAGES_API_VERSION
from app.services.openai_key_store import decrypt_openai_api_key

logger = logging.getLogger(__name__)

INCUBATION_GROUP_NAME = "Incubation"
INCUBATION_JOB_ID = "incubation-talk"
INCUBATION_QUOTA_JOB_ID = "incubation-quota"
NO_STACK_REASON = "No region has the full GPT stack, FW-Kimi-K3, or Kimi-K3.1-Pro quota."
BASIC_MODELS = (
    "gpt-4.1-mini",
    "gpt-4o-mini",
    "gpt-4.1-nano",
    "gpt-5-mini",
    "gpt-5-nano",
    "gpt-4o",
    "o4-mini",
)
INCUBATION_CAPACITY = 10
INCUBATION_START_CONCURRENCY = 2
INCUBATION_TALK_CONCURRENCY = 3
_start_slots = asyncio.Semaphore(INCUBATION_START_CONCURRENCY)
_talk_slots = asyncio.Semaphore(INCUBATION_TALK_CONCURRENCY)
_starting_subs: set[str] = set()
INCUBATION_REGIONS = (
    *REGION_ORDER,
    "westus",
    "westus3",
    "swedencentral",
    "southcentralus",
    "westeurope",
    "uksouth",
    "australiaeast",
    "japaneast",
    "canadaeast",
    "francecentral",
)
_starting_submits: set[int] = set()


def incubation_start_active(request_id: int) -> bool:
    return request_id in _starting_submits


async def _hold_quota_watch(session: AsyncSession, account: ProviderAccount) -> None:
    if account.quota_watch:
        account.quota_watch = False
        await AccountRepository(session).save(account)


class IncubationError(Exception):
    pass
CHAT_GPT = "2025-04-01-preview"
CHAT_KIMI = "2024-10-21"
_PROMPTS = (
    "Reply with one short sentence about today's weather.",
    "Name one everyday use of a small language model.",
    "Write a one-line greeting.",
)


def openai_host(endpoint: str) -> str:
    return (
        (endpoint or "")
        .replace(".cognitiveservices.azure.com", ".openai.azure.com")
        .replace(".services.ai.azure.com", ".openai.azure.com")
        .rstrip("/")
    )


def talk_should_stop(status_code: int, body: str) -> bool:
    text = (body or "").lower()
    if status_code in {401, 403}:
        return True
    return "unusual activity" in text or "subscription is disabled" in text or "billing" in text and "disabled" in text


def pick_talk_model(rows: list) -> str | None:
    live = [
        row
        for row in rows
        if str(getattr(row, "state", "") or "").lower() == "succeeded" and getattr(row, "model_name", None)
    ]
    if not live:
        return None
    preferred = ("gpt-4.1-mini", "gpt-4o-mini", "gpt-4.1-nano", "gpt-5-mini", "gpt-5-nano")
    by_name = {str(row.model_name): row for row in live}
    for name in preferred:
        if name in by_name:
            return name
    return str(live[0].model_name)


def usage_limits(usages: Any) -> dict[str, int]:
    rows = usages.get("value") if isinstance(usages, dict) else usages
    limits: dict[str, int] = {}
    for item in rows or []:
        if not isinstance(item, dict):
            continue
        name = str(((item.get("name") or {}).get("value") or "")).strip()
        if not name:
            continue
        try:
            limits[name] = int(float(item.get("limit") or 0))
        except (TypeError, ValueError):
            continue
    return limits


def quota_increases(before: dict[str, int], after: dict[str, int]) -> list[tuple[str, int, int]]:
    changed: list[tuple[str, int, int]] = []
    for name, new_limit in after.items():
        old_limit = int(before.get(name) or 0)
        if new_limit > old_limit:
            changed.append((name, old_limit, new_limit))
    changed.sort(key=lambda item: item[2] - item[1], reverse=True)
    return changed


def no_stack_failure(attempts: list | None, error_message: str | None) -> bool:
    reasons = [str(error_message or "")]
    for item in attempts or []:
        if isinstance(item, dict):
            reasons.append(str(item.get("reason") or ""))
        else:
            reasons.append(str(item))
    return any(NO_STACK_REASON in reason for reason in reasons)


def cap_incubation_plan(plan: dict[str, Any], ceiling: int = INCUBATION_CAPACITY) -> dict[str, Any]:
    capped = dict(plan)
    full = int(capped.get("capacity") or 0)
    capacity = min(ceiling, full) if full > 0 else 0
    capped["capacity"] = capacity
    if full > 0 and capacity != full:
        capped["tpm"] = int(capped.get("tpm") or 0) * capacity // full
        capped["rpm"] = int(capped.get("rpm") or 0) * capacity // full
    return capped


def _norm_model(value: str) -> str:
    return value.lower().replace("-", "").replace(".", "").replace("_", "")


def usage_may_have_model(usages: Any, model_name: str) -> bool:
    rows = usages.get("value") if isinstance(usages, dict) else usages
    wanted = _norm_model(model_name)
    for item in rows or []:
        if not isinstance(item, dict):
            continue
        raw = item.get("name")
        name = str(raw.get("value") if isinstance(raw, dict) else raw or "")
        lowered = name.lower()
        if "finetune" in lowered:
            continue
        if "globalstandard" not in lowered and "datazonestandard" not in lowered:
            continue
        parts = name.split(".")
        token = ".".join(parts[2:]) if len(parts) >= 3 else parts[-1]
        if _norm_model(token) != wanted:
            continue
        try:
            limit = int(float(item.get("limit") or 0))
            used = int(float(item.get("currentValue") or 0))
        except (TypeError, ValueError):
            continue
        if limit - used >= 1:
            return True
    return False


def choose_basic_plan(
    snapshots: list[tuple[str, list, Any]],
    prefer_region: str | None = None,
) -> dict[str, Any] | None:
    from app.services.foundry_catalog import plan_named

    by_region = {region: (catalog, usages) for region, catalog, usages in snapshots}
    regions = list(dict.fromkeys(INCUBATION_REGIONS))
    preferred = (prefer_region or "").replace(" ", "").lower()
    if preferred in regions:
        regions = [preferred, *[region for region in regions if region != preferred]]
    for name in BASIC_MODELS:
        for region in regions:
            pair = by_region.get(region)
            if pair is None:
                continue
            plan = plan_named(pair[0], pair[1], name)
            if plan.get("available") and int(plan.get("capacity") or 0) >= 1:
                chosen = dict(plan)
                chosen["region"] = region
                chosen["name"] = name
                return chosen
    return None


def stack_label(attempts: list) -> str:
    if not attempts:
        return "none"
    first = attempts[0]
    models = ",".join(first.models[:1]) if getattr(first, "models", None) else ""
    return f"{first.kind}:{first.region}:{models}"


def parse_snapshot(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def _is_kimi(name: str) -> bool:
    return name.startswith("Kimi") or name.startswith("FW-Kimi")


async def talk_once(account: ProviderAccount, model_name: str, api_key: str) -> tuple[int, str]:
    host = openai_host(account.endpoint)
    kimi = _is_kimi(model_name)
    api = CHAT_KIMI if kimi else CHAT_GPT
    url = f"{host}/openai/deployments/{quote(model_name, safe='')}/chat/completions?api-version={api}"
    body = {
        "messages": [{"role": "user", "content": _PROMPTS[account.id % len(_PROMPTS)]}],
        "max_completion_tokens": 24,
    }
    if kimi:
        body = {
            "messages": [{"role": "user", "content": _PROMPTS[account.id % len(_PROMPTS)]}],
            "max_tokens": 24,
        }
    async with httpx.AsyncClient(timeout=60) as client:
        resp = await client.post(url, headers={"api-key": api_key, "content-type": "application/json"}, json=body)
        if kimi and resp.status_code >= 400 and "max_tokens" in (resp.text or ""):
            body["max_completion_tokens"] = body.pop("max_tokens")
            resp = await client.post(url, headers={"api-key": api_key, "content-type": "application/json"}, json=body)
    return resp.status_code, resp.text or ""


async def talk_account(session: AsyncSession, account: ProviderAccount) -> dict[str, Any]:
    from app.services.join_enrollee_service import account_banned, banned_detail

    if await account_banned(session, account):
        return {
            "ok": False,
            "talked": 0,
            "failed": 1,
            "model_name": None,
            "detail": banned_detail(account.owner_tag, account.group_tag),
        }
    async with _talk_slots:
        return await _talk_account(session, account)


async def _talk_account(session: AsyncSession, account: ProviderAccount) -> dict[str, Any]:
    summaries = await list_for_accounts(session, [account.id])
    model_name = pick_talk_model(summaries.get(account.id, []))
    key = decrypt_openai_api_key(account) or ""
    if not model_name or not key:
        return {"ok": False, "talked": 0, "failed": 1, "model_name": model_name, "detail": "Missing model or API key."}
    try:
        status, body = await talk_once(account, model_name, key)
    except httpx.HTTPError as exc:
        return {"ok": False, "talked": 0, "failed": 1, "model_name": model_name, "detail": str(exc)[:200]}
    if status == 200 and "choices" in body:
        return {"ok": True, "talked": 1, "failed": 0, "model_name": model_name, "detail": f"{model_name} answered."}
    if talk_should_stop(status, body):
        account.blocked = True
        account.incubation = False
        await AccountRepository(session).save(account)
    return {
        "ok": False,
        "talked": 0,
        "failed": 1,
        "model_name": model_name,
        "detail": f"{model_name} chat returned HTTP {status}.",
    }


async def _talk_one_account(account_id: int) -> dict[str, int]:
    from app.database import SessionLocal

    async with SessionLocal() as session:
        account = await AccountRepository(session).get(account_id)
        if account is None or not account.incubation or account.blocked:
            return {"talked": 0, "failed": 0}
        from app.services.join_enrollee_service import account_banned

        if await account_banned(session, account):
            return {"talked": 0, "failed": 0}
        result = await talk_account(session, account)
        if result["ok"]:
            logger.info("Incubation talk ok %s %s", account.name, result.get("model_name"))
        else:
            logger.info("Incubation talk %s: %s", account.name, result.get("detail"))
            await remember_incubation_error_for_account(
                session,
                account,
                str(result.get("detail") or "Incubation chat failed."),
            )
        return {"talked": int(result["talked"]), "failed": int(result["failed"])}


async def talk_incubation_accounts(session: AsyncSession) -> dict[str, int]:
    account_ids = [
        row.id
        for row in await AccountRepository(session).list_all()
        if row.incubation and not row.blocked and not getattr(row, "banned", False)
    ]
    if not account_ids:
        return {"talked": 0, "failed": 0}
    talked = 0
    failed = 0
    for start in range(0, len(account_ids), INCUBATION_TALK_CONCURRENCY):
        batch = account_ids[start : start + INCUBATION_TALK_CONCURRENCY]
        results = await asyncio.gather(*[_talk_one_account(account_id) for account_id in batch], return_exceptions=True)
        for result in results:
            if isinstance(result, Exception):
                logger.error("Incubation talk failed: %s", result)
                failed += 1
                continue
            talked += int(result["talked"])
            failed += int(result["failed"])
    return {"talked": talked, "failed": failed}


async def incubation_account_for_submit(session: AsyncSession, subscription_id: str | None, client_id: str | None) -> ProviderAccount | None:
    wanted_sub = (subscription_id or "").lower()
    matches = [
        row
        for row in await AccountRepository(session).list_all()
        if row.incubation
        and (row.subscription_id or "").lower() == wanted_sub
        and (not client_id or row.client_id == client_id)
    ]
    if not matches:
        return None
    return max(matches, key=lambda item: item.id)


async def remember_incubation_error(session: AsyncSession, row, reason: str) -> None:
    from app.services.submit_service import record_incubation_attempt

    if row is None:
        return
    try:
        record_incubation_attempt(row, reason)
        await session.commit()
    except Exception:
        await session.rollback()
        logger.exception("Could not store the incubation error for submit %s", getattr(row, "id", None))


async def remember_incubation_error_for_account(session: AsyncSession, account: ProviderAccount, reason: str) -> None:
    from sqlalchemy import select

    from app.models.sp_submit_request import SpSubmitRequest

    wanted = (account.subscription_id or "").lower()
    if not wanted:
        return
    rows = (
        await session.execute(
            select(SpSubmitRequest).where(SpSubmitRequest.status == "pending_approval")
        )
    ).scalars()
    match = next(
        (
            row
            for row in rows
            if (row.subscription_id or "").lower() == wanted
            and (not account.client_id or row.client_id == account.client_id)
        ),
        None,
    )
    await remember_incubation_error(session, match, reason)


async def attach_pending_incubation(session: AsyncSession, rows: list, submits: list | None = None) -> None:
    accounts = [row for row in await AccountRepository(session).list_all() if row.incubation]
    clients = {
        item.id: (item.subscription_id, item.client_id)
        for item in (submits or [])
    }
    for row in rows:
        subscription_id, client_id = clients.get(row.id, (row.subscription_id, None))
        account = next(
            (
                item
                for item in accounts
                if (item.subscription_id or "").lower() == (subscription_id or "").lower()
                and (not client_id or item.client_id == client_id)
            ),
            None,
        )
        row.incubation_starting = incubation_start_active(row.id)
        if account is not None:
            row.incubation = True
            row.can_start_incubation = False
            continue
        row.can_start_incubation = bool(
            getattr(row, "can_retry_deploy", False)
            and row.status == "pending_approval"
            and not getattr(row, "banned", False)
            and no_stack_failure(getattr(row, "deploy_attempts", None), getattr(row, "error_message", None))
        )


async def _region_snapshot(account: ProviderAccount) -> tuple[dict[str, int], str]:
    from app.services.gpt_deploy_service import _arm_client, _credentials

    creds = _credentials(account)
    arm = _arm_client()
    regions = list(dict.fromkeys([*(REGION_ORDER), (account.location or "").replace(" ", "").lower()]))
    limits: dict[str, int] = {}
    snapshots: list[tuple[str, list, Any]] = []
    failed_regions: list[str] = []
    for region in regions:
        if not region:
            continue
        base = f"/subscriptions/{account.subscription_id}/providers/Microsoft.CognitiveServices/locations/{region}"
        try:
            usage_rows = await arm.get_all_pages(
                creds, f"{base}/usages", params={"api-version": GPT_USAGES_API_VERSION}
            )
            catalog_rows = []
            watched = (*PORTAL_GPT_MODELS, *KIMI_FALLBACK)
            if any(usage_may_have_model(usage_rows, name) for name in watched):
                catalog_rows = await arm.get_all_pages(
                    creds, f"{base}/models", params={"api-version": GPT_MODELS_API_VERSION}
                )
        except AzureApiError as exc:
            logger.info("Incubation quota skipped %s %s: %s", account.name, region, exc)
            failed_regions.append(region)
            continue
        snapshots.append((region, catalog_rows or [], usage_rows or []))
        for name, limit in usage_limits(usage_rows).items():
            limits[f"{region}|{name}"] = limit
    if failed_regions or not snapshots:
        raise IncubationError("Quota check failed. A region did not return usage meters.")
    return limits, stack_label(stack_attempts(snapshots))


async def check_incubation_quotas(session: AsyncSession) -> dict[str, int]:
    from app.services.foundry_onboard import raise_watched_accounts
    from app.services.notification_log import KIND_QUOTA_UPGRADE, add_log, prune
    from app.services.service_principal_store import emails_by_subscription

    accounts = [
        row
        for row in await AccountRepository(session).list_all()
        if row.incubation and not row.blocked and not getattr(row, "banned", False)
    ]
    emails = await emails_by_subscription(session)
    notified = 0
    checked = 0
    watched_ids: set[int] = set()
    for account in accounts:
        try:
            limits, stack = await _region_snapshot(account)
        except Exception as exc:
            logger.exception("Incubation quota check failed for %s", account.name)
            await remember_incubation_error_for_account(
                session,
                account,
                f"Quota check failed. {str(exc)[:300]}",
            )
            continue
        checked += 1
        previous = parse_snapshot(account.quota_snapshot)
        old_limits = previous.get("limits") if isinstance(previous.get("limits"), dict) else {}
        old_stack = str(previous.get("stack") or "none")
        account.quota_snapshot = json.dumps({"limits": limits, "stack": stack}, separators=(",", ":"))
        await AccountRepository(session).save(account)
        if not previous:
            if account.quota_watch:
                watched_ids.add(account.id)
            continue
        increases = quota_increases({str(k): int(v) for k, v in old_limits.items()}, limits)
        details: list[str] = []
        if increases:
            bits = [f"{name.split('|', 1)[-1]} {old} → {new}" for name, old, new in increases[:3]]
            details.append("Quota upgraded: " + "; ".join(bits))
        if stack != "none" and stack != old_stack:
            details.append(f"Deploy stack now available: {stack}")
        for detail in details:
            await add_log(
                session,
                kind=KIND_QUOTA_UPGRADE,
                status="ok",
                email=emails.get((account.subscription_id or "").lower()),
                owner_tag=account.owner_tag,
                account_name=account.name,
                resource_name=account.resource_name,
                subscription_id=account.subscription_id,
                detail=detail,
            )
            notified += 1
        if account.quota_watch:
            watched_ids.add(account.id)
    if notified:
        await session.commit()
        await prune(session)
        await session.commit()
    if watched_ids:
        await raise_watched_accounts(session, watched_ids)
    return {"checked": checked, "notified": notified}


async def run_incubation_talk() -> None:
    from app.database import SessionLocal

    async with SessionLocal() as session:
        await talk_incubation_accounts(session)


async def run_incubation_quota_watch() -> None:
    from app.database import SessionLocal

    async with SessionLocal() as session:
        await check_incubation_quotas(session)


def _group_from_resource_id(resource_id: str) -> str:
    parts = [part for part in (resource_id or "").split("/") if part]
    for index, part in enumerate(parts):
        if part.lower() == "resourcegroups" and index + 1 < len(parts):
            return parts[index + 1]
    return ""


def _incubation_region_order(prefer_region: str | None) -> list[str]:
    regions = list(dict.fromkeys(INCUBATION_REGIONS))
    preferred = (prefer_region or "").replace(" ", "").lower()
    if preferred in regions:
        return [preferred, *[region for region in regions if region != preferred]]
    return regions


async def find_basic_plan(arm, creds, subscription_id: str, prefer_region: str | None = None) -> dict[str, Any] | None:
    """Read small usage meters first. Download a region catalog only when a basic meter has room."""
    snapshots: list[tuple[str, list, Any]] = []
    saw_usages = False
    incomplete = False
    for region in _incubation_region_order(prefer_region):
        base = f"/subscriptions/{subscription_id}/providers/Microsoft.CognitiveServices/locations/{region}"
        try:
            usages = await arm.get_all_pages(creds, f"{base}/usages", params={"api-version": GPT_USAGES_API_VERSION})
        except AzureApiError as exc:
            logger.info("Incubation usage skipped for %s %s: %s", subscription_id, region, exc)
            incomplete = True
            continue
        saw_usages = True
        if not any(usage_may_have_model(usages, name) for name in BASIC_MODELS):
            continue
        try:
            catalog = await arm.get_all_pages(creds, f"{base}/models", params={"api-version": GPT_MODELS_API_VERSION})
        except AzureApiError as exc:
            logger.info("Incubation catalog skipped for %s %s: %s", subscription_id, region, exc)
            incomplete = True
            continue
        snapshots.append((region, catalog or [], usages or []))
    if incomplete or not saw_usages:
        raise IncubationError("Could not read Azure quota for this subscription.")
    return choose_basic_plan(snapshots, prefer_region)


async def _list_cognitive_accounts(arm, creds, subscription_id: str) -> list[dict]:
    try:
        rows = await arm.get_all_pages(
            creds,
            f"/subscriptions/{subscription_id}/providers/Microsoft.CognitiveServices/accounts",
            params={"api-version": "2023-05-01"},
        )
    except AzureApiError as exc:
        raise IncubationError(f"Could not list Foundry resources. {exc}") from exc
    return [row for row in rows or [] if isinstance(row, dict)]


async def _ensure_incubation_group(session: AsyncSession, account_id: int) -> None:
    from app.models.account_group import AccountGroup
    from app.repositories.account_group_repository import AccountGroupRepository

    from sqlalchemy.exc import IntegrityError

    from app.models.account_group_member import AccountGroupMember

    repo = AccountGroupRepository(session)
    group = await repo.get_by_name(INCUBATION_GROUP_NAME)
    if group is None:
        try:
            group = await repo.create(AccountGroup(name=INCUBATION_GROUP_NAME))
        except IntegrityError:
            await session.rollback()
            group = await repo.get_by_name(INCUBATION_GROUP_NAME)
    if group is None:
        raise IncubationError("Could not open the Incubation group.")
    members = await repo.member_account_ids(group.id)
    if account_id in members:
        return
    session.add(AccountGroupMember(account_group_id=group.id, provider_account_id=account_id))
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()


async def _account_for_incubation(session, row, secret: str, arm, creds, region: str) -> ProviderAccount:
    from app.services.foundry_onboard import (
        FoundryOnboardError,
        _create_resource,
        _ensure_provisioned,
        _matching_account,
        _open_foundry_account,
        _pick_group,
        _remember_endpoint,
        _wait_resource,
    )

    portal = await _matching_account(session, row)
    accounts = await _list_cognitive_accounts(arm, creds, row.subscription_id or "")
    in_region: list[dict] = []
    creating: list[dict] = []
    for item in accounts:
        location = str(item.get("location") or "").replace(" ", "").lower()
        if location != region:
            continue
        state = str((item.get("properties") or {}).get("provisioningState") or "").lower()
        if state == "succeeded":
            in_region.append(item)
        elif state not in {"failed", "canceled"}:
            creating.append(item)

    chosen = None
    if portal is not None:
        for item in in_region:
            if str(item.get("name") or "") == (portal.resource_name or ""):
                chosen = item
                break
    if chosen is None and in_region:
        chosen = in_region[0]
    if chosen is None and creating:
        chosen = creating[0]

    if chosen is not None:
        resource_name = str(chosen.get("name") or "")
        resource_id = str(chosen.get("id") or "")
        group = _group_from_resource_id(resource_id)
        endpoint = str((chosen.get("properties") or {}).get("endpoint") or f"https://{resource_name}.cognitiveservices.azure.com/")
        if portal is None:
            portal = await _open_foundry_account(session, row, secret, resource_name, group, endpoint, region)
        else:
            portal.resource_name = resource_name
            portal.resource_group = group or portal.resource_group
            portal.resource_id = resource_id
            portal.location = region
            portal.endpoint = endpoint
            if secret and not portal.client_secret_encrypted:
                from app.core.crypto import get_secret_box

                portal.client_secret_encrypted = get_secret_box().encrypt(secret)
            await AccountRepository(session).save(portal)
        await _hold_quota_watch(session, portal)
        try:
            await _ensure_provisioned(session, portal, arm, creds)
        except FoundryOnboardError as exc:
            await _hold_quota_watch(session, portal)
            raise IncubationError(str(exc)) from exc
        return portal

    portal = await _matching_account(session, row)
    if portal is not None and (portal.resource_id or "").strip() and (portal.location or "").replace(" ", "").lower() == region:
        await _hold_quota_watch(session, portal)
        try:
            await _ensure_provisioned(session, portal, arm, creds)
        except FoundryOnboardError as exc:
            await _hold_quota_watch(session, portal)
            raise IncubationError(str(exc)) from exc
        return portal
    group = await _pick_group(arm, creds, row.subscription_id or "", region)
    try:
        resource_name, resource_id = await _create_resource(arm, creds, row.subscription_id or "", group, region)
    except FoundryOnboardError as exc:
        raise IncubationError(str(exc)) from exc
    endpoint = f"https://{resource_name}.cognitiveservices.azure.com/"
    if portal is None:
        portal = await _open_foundry_account(session, row, secret, resource_name, group, endpoint, region)
    else:
        portal.resource_name = resource_name
        portal.resource_group = group
        portal.resource_id = resource_id
        portal.location = region
        portal.endpoint = endpoint
        await AccountRepository(session).save(portal)
    portal.resource_id = resource_id
    await _hold_quota_watch(session, portal)
    try:
        ready = await _wait_resource(arm, creds, resource_id, resource_name)
    except FoundryOnboardError as exc:
        await _hold_quota_watch(session, portal)
        raise IncubationError(str(exc)) from exc
    await _remember_endpoint(session, portal, ready)
    return portal


async def start_incubation_for_submit(session: AsyncSession, row) -> dict[str, Any]:
    """Deploy one basic model and mark the portal account incubating. The submit stays pending."""
    subscription_id = (row.subscription_id or "").lower()
    if row.id in _starting_submits or (subscription_id and subscription_id in _starting_subs):
        raise IncubationError("Incubation is already starting for this submit.")
    _starting_submits.add(row.id)
    if subscription_id:
        _starting_subs.add(subscription_id)
    try:
        async with _start_slots:
            return await _start_incubation_for_submit(session, row)
    except IncubationError as exc:
        from app.services.join_enrollee_service import owner_banned

        if not await owner_banned(session, row.person_associated, row.group_tag):
            await remember_incubation_error(session, row, str(exc))
        raise
    finally:
        _starting_submits.discard(row.id)
        _starting_subs.discard(subscription_id)


async def _start_incubation_for_submit(session: AsyncSession, row) -> dict[str, Any]:
    from app.core.crypto import get_secret_box
    from app.providers.base import ProviderCredentials
    from app.services.foundry_catalog import plan_named
    from app.services.foundry_onboard import _index_deployments
    from app.services.gpt_deploy_service import _arm_client, _catalog_and_usage, _put_model
    from app.services.submit_service import parse_deploy_attempts

    await session.refresh(row)
    if row.status != "pending_approval":
        raise IncubationError("Only a pending submit can start incubation.")
    from app.services.join_enrollee_service import banned_detail, owner_banned

    if await owner_banned(session, row.person_associated, row.group_tag):
        raise IncubationError(banned_detail(row.person_associated, row.group_tag))
    from app.services.submit_service import _approve_has_work

    if _approve_has_work(row.id):
        raise IncubationError("This submit is being approved.")
    if not (row.client_secret_encrypted and row.client_id and row.tenant_id and row.subscription_id):
        raise IncubationError("This submit has no stored Azure identity.")
    existing = await incubation_account_for_submit(session, row.subscription_id, row.client_id)
    if existing is not None:
        return {
            "ok": True,
            "already": True,
            "account_id": existing.id,
            "model_name": None,
            "detail": "This account is already under incubation.",
        }
    if not no_stack_failure(parse_deploy_attempts(row.deploy_attempts), row.error_message):
        raise IncubationError("Incubation is only for submits that could not deploy the GPT stack or Kimi.")

    secret = get_secret_box().decrypt(row.client_secret_encrypted)
    creds = ProviderCredentials(row.tenant_id or "", row.client_id or "", secret, row.subscription_id or "")
    arm = _arm_client()
    from app.services.foundry_onboard import _matching_account

    portal = await _matching_account(session, row)
    if portal is not None and (portal.resource_id or "").strip():
        try:
            _catalog, _usages, deployments = await _catalog_and_usage(portal)
        except Exception as exc:
            raise IncubationError(f"Could not read the existing Foundry deployments. {str(exc)[:240]}") from exc
        live = _index_deployments(deployments)
        existing = next(
            (
                name
                for name in BASIC_MODELS
                if str((live.get(name) or {}).get("state") or "").lower() == "succeeded"
            ),
            None,
        )
        if existing:
            return await _complete_incubation(session, row, portal, existing, arm, creds, secret)
    prefer = (portal.location if portal else "") or ""
    plan = await find_basic_plan(arm, creds, row.subscription_id or "", prefer)
    if plan is None:
        raise IncubationError("No basic chat model has unused GlobalStandard or DataZoneStandard quota.")
    account = await _account_for_incubation(session, row, secret, arm, creds, str(plan["region"]))
    account.quota_watch = False
    await AccountRepository(session).save(account)
    catalog, usages, deployments = await _catalog_and_usage(account)
    live = _index_deployments(deployments)
    model_name = str(plan["name"])
    current = live.get(model_name)
    deployed_ok = bool(current) and str(current.get("state") or "").lower() == "succeeded"
    if not deployed_ok:
        if await owner_banned(session, row.person_associated, row.group_tag):
            raise IncubationError(banned_detail(row.person_associated, row.group_tag))
        fresh = plan_named(catalog, usages, model_name, current)
        if not fresh.get("available"):
            raise IncubationError(fresh.get("reason") or f"No quota left for {model_name}.")
        fresh["name"] = model_name
        fresh["format"] = fresh.get("format") or "OpenAI"
        try:
            shown = await _put_model(account, cap_incubation_plan(fresh))
        except Exception as exc:
            message = str(exc)
            if "unusual activity" in message.lower() or "subscription is disabled" in message.lower():
                raise IncubationError(message[:400]) from exc
            raise IncubationError(f"Could not deploy {model_name}. {message[:300]}") from exc
        state = str((shown.get("properties") or {}).get("provisioningState") or "").lower()
        if state != "succeeded":
            raise IncubationError(f"{model_name} provisioning {state or 'failed'}.")
    return await _complete_incubation(session, row, account, model_name, arm, creds, secret)


async def _complete_incubation(session, row, account, model_name: str, arm, creds, secret: str) -> dict[str, Any]:
    from app.services.foundry_onboard import (
        _list_key,
        _persist_submit,
        _ping,
        _store_key_and_attach,
        save_summary,
        summarize_account,
    )

    await _hold_quota_watch(session, account)
    key = await _list_key(arm, creds, account.resource_id)
    await _store_key_and_attach(session, account, key, account.owner_tag)
    ping = await _ping(account.endpoint, key, model_name, False)
    if ping == "unauthorized":
        key = await _list_key(arm, creds, account.resource_id)
        await _store_key_and_attach(session, account, key, account.owner_tag)
        ping = await _ping(account.endpoint, key, model_name, False)
    if ping != "ok":
        raise IncubationError(f"{model_name} did not answer a chat ping.")
    await session.refresh(row)
    if row.status != "pending_approval":
        raise IncubationError("This submit is no longer pending.")
    from app.services.join_enrollee_service import banned_detail, owner_banned

    if await owner_banned(session, row.person_associated, row.group_tag):
        raise IncubationError(banned_detail(row.person_associated, row.group_tag))
    summary = await summarize_account(account, ping=True, api_key=key)
    await save_summary(session, account.id, summary)
    try:
        limits, stack = await _region_snapshot(account)
    except Exception as exc:
        raise IncubationError("Could not store the starting quota snapshot.") from exc
    account.quota_snapshot = json.dumps({"limits": limits, "stack": stack}, separators=(",", ":"))
    account.incubation = True
    account.quota_watch = True
    account.blocked = False
    await AccountRepository(session).save(account)
    await _persist_submit(session, row, account, secret)
    await _ensure_incubation_group(session, account.id)
    talked = await talk_account(session, account)
    detail = f"{model_name} is deployed and this account is under incubation."
    if talked.get("ok"):
        detail = f"{detail} {talked.get('detail')}"
    else:
        if not await owner_banned(session, row.person_associated, row.group_tag):
            await remember_incubation_error(session, row, str(talked.get("detail") or "Incubation chat failed."))
        detail = f"{detail} {talked.get('detail') or 'The first incubation chat failed.'}"
    return {
        "ok": True,
        "already": False,
        "account_id": account.id,
        "model_name": model_name,
        "endpoint": account.endpoint,
        "talk_ok": bool(talked.get("ok")),
        "detail": detail,
    }


async def drop_incubating_portal_account(session: AsyncSession, row) -> None:
    """Remove the incubating portal row on decline. The Azure resource stays."""
    from sqlalchemy import delete

    from app.models.foundry_deployment import FoundryDeployment

    wanted_sub = (getattr(row, "subscription_id", None) or "").lower()
    wanted_client = getattr(row, "client_id", None) or ""
    account = next(
        (
            item
            for item in await AccountRepository(session).list_all()
            if getattr(item, "resource_name", None)
            and (getattr(item, "subscription_id", None) or "").lower() == wanted_sub
            and (not wanted_client or getattr(item, "client_id", None) == wanted_client)
        ),
        None,
    )
    if account is None:
        return
    account.incubation = False
    account_id = getattr(account, "id", None)
    if account_id is not None:
        await session.execute(delete(FoundryDeployment).where(FoundryDeployment.account_id == account_id))
    await session.delete(account)
