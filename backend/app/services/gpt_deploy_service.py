"""Deploy GPT models onto an existing 10k or 1k Foundry account.

Models are created on the account's current Azure resource at the highest
TPM/RPM the subscription quota allows. The classic stack is appended to the
gpt-astra pool. gpt-6.1-sol is appended to its own gpt-61-sol-proxy channel.
Both point at the same Azure resource, so NewAPI spend rolls into the account
that already owns the Kimi channel. The stop limit disables every channel on
that resource together.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.crypto import get_secret_box
from app.core.exceptions import AzureApiError
from app.database import SessionLocal
from app.models.gpt_deploy_log import GptDeployLog
from app.models.provider_account import ProviderAccount
from app.providers.azure.arm_client import AzureArmClient
from app.providers.azure.token_provider import AzureTokenProvider
from app.providers.base import ProviderCredentials
from app.runtime import AZURE_SYNC_CONCURRENCY
from app.services.account_group_service import is_10k_account, is_1k_account
from app.services.alert_service import credits_exhausted, credit_grant_usd, get_alert_config, new_api_spend, stop_at_usd
from app.services.deploy_defaults import get_deploy_defaults
from app.services.gpt_catalog import (
    GPT_61_CHANNEL_PREFIX,
    GPT_61_CHANNEL_TAG,
    GPT_61_SOL,
    GPT_AZURE_API_VERSION,
    GPT_CHANNEL_GROUP,
    GPT_CHANNEL_PREFIX,
    GPT_CHANNEL_TAG,
    GPT_CHANNEL_TYPE,
    GPT_GROUP_PATCHES,
    GPT_DEPLOY_API_VERSION,
    GPT_MODELS_API_VERSION,
    GPT_MODEL_NAMES,
    GPT_PARAM_OVERRIDE,
    GPT_PRICE_PATCHES,
    GPT_STACK_ID,
    GPT_USAGES_API_VERSION,
    channel_name_re,
    deployment_name,
    index_existing_deployments,
    merge_model_list,
    merge_price_maps,
    next_channel_name,
    plan_model,
    rates_from_deployment,
    resolve_requested_models,
    select_catalog_model,
)
from app.services.kimi_newapi import is_kimi_channel_name, openai_base_url
from app.services.new_api_service import (
    Gateway,
    NewApiAuthError,
    NewApiError,
    _gateway_lock,
    _headers,
    _host_key,
    fetch_channels,
    _channel_status,
    gateways,
    is_newapi_auth_failure,
    set_channel_status,
)
from app.services.openai_key_store import decrypt_foundry_key

logger = logging.getLogger(__name__)

# Same setting blob as the live O1 channel gpt-astra-proxy1.
GPT_SETTING = json.dumps(
    {
        "force_format": False,
        "thinking_to_content": False,
        "force_stream_upstream": False,
        "proxy": "",
        "pass_through_body_enabled": False,
        "responses_websocket_enabled": False,
        "system_prompt": "",
        "system_prompt_override": False,
    },
    separators=(",", ":"),
)
GPT_SETTINGS = json.dumps({"disable_task_polling_sleep": False}, separators=(",", ":"))

_arm: AzureArmClient | None = None
_job_lock = asyncio.Lock()
_job: dict[str, Any] | None = None


class GptDeployError(Exception):
    pass


def _arm_client() -> AzureArmClient:
    global _arm
    if _arm is None:
        _arm = AzureArmClient(AzureTokenProvider())
    return _arm


def is_gpt_tier_account(account: ProviderAccount) -> bool:
    return is_10k_account(account) or is_1k_account(account)


def grant_tier(account: ProviderAccount) -> str:
    if is_10k_account(account):
        return "10k"
    if is_1k_account(account):
        return "1k"
    return ""


def kimi_k3_live(account: ProviderAccount) -> bool:
    """Enabled Kimi K3 channel. These accounts are listed and deployed first."""
    return (
        not bool(account.blocked)
        and not bool(getattr(account, "banned", False))
        and account.new_api_status == 1
        and is_kimi_channel_name(account.new_api_name)
    )


def account_sort_key(row: dict[str, Any]) -> tuple:
    return (
        not bool(row.get("kimi_live")),
        row.get("grant_tier") != "10k",
        (row.get("name") or "").lower(),
    )


def eligibility_error(account: ProviderAccount) -> str | None:
    if account.blocked:
        return "This account is blocked."
    if getattr(account, "banned", False):
        return "This account is banned."
    if not is_gpt_tier_account(account):
        return "GPT deploy is available on 10k and 1k accounts."
    return None


def bulk_workers(count: int) -> int:
    """How many accounts deploy at once. Matches the Azure request cap."""
    return max(1, min(AZURE_SYNC_CONCURRENCY, max(count, 1)))


def job_snapshot() -> dict[str, Any]:
    if _job is None:
        return {"running": False, "total": 0, "done": 0, "failed": 0, "skipped": []}
    return {
        "running": bool(_job.get("running")),
        "job_id": _job.get("job_id"),
        "account_id": _job.get("account_id"),
        "account_name": _job.get("account_name"),
        "action": _job.get("action"),
        "error": _job.get("error"),
        "started_at": _job.get("started_at"),
        "finished_at": _job.get("finished_at"),
        "total": int(_job.get("total") or 0),
        "done": int(_job.get("done") or 0),
        "failed": int(_job.get("failed") or 0),
        "current": _job.get("current"),
        "skipped": list(_job.get("skipped") or []),
    }


def _is_family_channel(channel: dict, prefix: str, tag: str) -> bool:
    channel_tag = str(channel.get("tag") or "").strip().lower()
    name = str(channel.get("name") or "").lower()
    return channel_tag == tag or name.startswith(prefix)


def _is_gpt_pool_channel(channel: dict) -> bool:
    return _is_family_channel(channel, GPT_CHANNEL_PREFIX, GPT_CHANNEL_TAG) or _is_family_channel(
        channel, GPT_61_CHANNEL_PREFIX, GPT_61_CHANNEL_TAG
    )


def hosts_serving_model(channels: list[dict], prefix: str, tag: str, model_name: str) -> set[str]:
    """Azure resources whose channel for this family actually lists `model_name`."""
    found: set[str] = set()
    for channel in channels:
        if not _is_family_channel(channel, prefix, tag):
            continue
        listed = {part.strip() for part in str(channel.get("models") or "").split(",") if part.strip()}
        if model_name not in listed:
            continue
        host = _host_key(channel.get("base_url"))
        if host:
            found.add(host)
    return found


def models_for_tier(account: ProviderAccount, wanted: list[str]) -> tuple[list[str], list[str]]:
    """1k and 10k accounts both deploy the models that were requested."""
    del account
    return list(wanted), []


def deployment_needs_raise(current: dict | None, plan: dict | None) -> bool:
    """True when this model is already deployed and Azure now allows more TPM.

    A lower quota than the live deployment is left alone. Models that are not
    deployed are not created here.
    """
    if not current or not plan or not plan.get("available"):
        return False
    if str(current.get("state") or "Succeeded").lower() in {"failed", "canceled"}:
        return False
    try:
        current_cap = int(current.get("capacity") or 0)
        target = int(plan.get("capacity") or 0)
        target_tpm = int(plan.get("tpm") or 0)
    except (TypeError, ValueError):
        return False
    if target < 1 or current_cap < 0 or target_tpm < 1:
        return False
    if str(current.get("sku") or "") == str(plan.get("sku") or ""):
        return target > current_cap
    unit = target_tpm // target
    if unit < 1:
        unit = 1000
    return target_tpm > current_cap * unit


def deployed_models_to_raise(existing: dict[str, dict], plans: list[dict]) -> list[dict]:
    """Plans for models that already exist and can take a higher capacity."""
    by_name = {str(plan.get("name") or ""): plan for plan in plans}
    chosen: list[dict] = []
    for name in GPT_MODEL_NAMES:
        current = existing.get(name)
        plan = by_name.get(name)
        if current is not None and plan is not None and deployment_needs_raise(current, plan):
            chosen.append(plan)
    return chosen


def family_channels_by_host(channels: list[dict], prefix: str, tag: str) -> dict[str, str]:
    """Azure resource name → channel name for one GPT family."""
    found: dict[str, str] = {}
    for channel in channels:
        if not _is_family_channel(channel, prefix, tag):
            continue
        host = _host_key(channel.get("base_url"))
        name = str(channel.get("name") or "").strip()
        if host and name and host not in found:
            found[host] = name
    return found


def gpt_channels_by_host(channels: list[dict]) -> dict[str, str]:
    """Azure resource name → gpt-astra channel name."""
    return family_channels_by_host(channels, GPT_CHANNEL_PREFIX, GPT_CHANNEL_TAG)


def gpt_deployed_hosts(channels: list[dict]) -> set[str]:
    """Azure resource names that already have a gpt-astra channel."""
    return set(gpt_channels_by_host(channels))


def _account_row(
    account: ProviderAccount,
    buffer: float,
    deployed_hosts: set[str] | None = None,
    sol_hosts: set[str] | None = None,
) -> dict[str, Any]:
    host = (account.resource_name or "").strip().lower()
    return {
        "id": account.id,
        "name": account.name,
        "owner_tag": account.owner_tag or "",
        "location": account.location or "",
        "resource_name": account.resource_name or "",
        "new_api_name": account.new_api_name or "",
        "new_api_status": account.new_api_status,
        "blocked": bool(account.blocked),
        "banned": bool(getattr(account, "banned", False)),
        "grant_tier": grant_tier(account),
        "kimi_live": kimi_k3_live(account),
        "gpt_deployed": bool(host and host in (deployed_hosts or set())),
        "gpt_61_deployed": bool(host and host in (sol_hosts or set())),
        "spend_usd": new_api_spend(account),
        "grant_usd": credit_grant_usd(account),
        "stop_at_usd": stop_at_usd(account, buffer),
    }


async def _gpt_channels() -> list[dict]:
    try:
        return await fetch_channels(_o1_gateway())
    except (NewApiError, NewApiAuthError):
        logger.warning("Could not read GPT channels for the account list", exc_info=True)
        return []


async def deployed_gpt_channel_names() -> tuple[dict[str, str], dict[str, str]]:
    """Resource name → channel name for the classic stack and for gpt-6.1-sol."""
    channels = await _gpt_channels()
    return gpt_channels_by_host(channels), family_channels_by_host(
        channels, GPT_61_CHANNEL_PREFIX, GPT_61_CHANNEL_TAG
    )


async def _deployed_hosts() -> tuple[set[str], set[str]]:
    channels = await _gpt_channels()
    if not channels:
        return set(), set()
    return gpt_deployed_hosts(channels), hosts_serving_model(
        channels, GPT_61_CHANNEL_PREFIX, GPT_61_CHANNEL_TAG, GPT_61_SOL
    )


async def list_gpt_accounts(session: AsyncSession) -> list[dict[str, Any]]:
    config = await get_alert_config(session)
    buffer = float(config["overspend_buffer_usd"])
    deployed_hosts, sol_hosts = await _deployed_hosts()
    rows = list((await session.execute(select(ProviderAccount))).scalars().all())
    from app.services.join_enrollee_service import attach_account_banned

    await attach_account_banned(session, rows)
    accounts = [
        _account_row(row, buffer, deployed_hosts, sol_hosts) for row in rows if is_gpt_tier_account(row)
    ]
    accounts.sort(key=account_sort_key)
    return accounts


def _credentials(account: ProviderAccount) -> ProviderCredentials:
    secret = get_secret_box().decrypt(account.client_secret_encrypted)
    return ProviderCredentials(
        tenant_id=account.tenant_id,
        client_id=account.client_id,
        client_secret=secret,
        subscription_id=account.subscription_id,
    )


def _location(account: ProviderAccount) -> str:
    return (account.location or "eastus2").replace(" ", "").lower()


async def _catalog_and_usage(account: ProviderAccount) -> tuple[list[dict], list[dict], list[dict]]:
    credentials = _credentials(account)
    arm = _arm_client()
    location = _location(account)
    models, usages, deployments = await asyncio.gather(
        arm.get_all_pages(
            credentials,
            f"/subscriptions/{account.subscription_id}/providers/Microsoft.CognitiveServices/locations/{location}/models",
            params={"api-version": GPT_MODELS_API_VERSION},
        ),
        arm.get_all_pages(
            credentials,
            f"/subscriptions/{account.subscription_id}/providers/Microsoft.CognitiveServices/locations/{location}/usages",
            params={"api-version": GPT_USAGES_API_VERSION},
        ),
        arm.get_all_pages(
            credentials,
            f"{account.resource_id}/deployments",
            params={"api-version": GPT_DEPLOY_API_VERSION},
        ),
    )
    return models, usages, deployments


async def account_availability(session: AsyncSession, account_id: int) -> dict[str, Any]:
    account = await session.get(ProviderAccount, account_id)
    if account is None:
        raise GptDeployError("Account not found.")
    from app.services.join_enrollee_service import attach_account_banned

    await attach_account_banned(session, [account])
    config = await get_alert_config(session)
    buffer = float(config["overspend_buffer_usd"])
    payload = _account_row(account, buffer)
    error = eligibility_error(account)
    result: dict[str, Any] = {
        "account_id": account.id,
        "account_name": account.name,
        "location": account.location or "",
        "endpoint": account.endpoint or "",
        "new_api_name": payload["new_api_name"],
        "spend_usd": payload["spend_usd"],
        "grant_usd": payload["grant_usd"],
        "stop_at_usd": payload["stop_at_usd"],
        "eligible": error is None,
        "eligibility_error": error,
        "models": [],
    }
    if error:
        return result
    try:
        catalog, usages, deployments = await _catalog_and_usage(account)
    except AzureApiError as exc:
        raise GptDeployError(str(exc)[:400]) from exc
    existing = index_existing_deployments(deployments)
    plans = []
    for name in GPT_MODEL_NAMES:
        model = select_catalog_model(catalog, name)
        plans.append(plan_model(model, usages, existing.get(name)))
    result["models"] = plans
    return result


async def list_logs(session: AsyncSession, account_id: int | None = None, limit: int = 200) -> list[GptDeployLog]:
    stmt = select(GptDeployLog).order_by(GptDeployLog.id.desc()).limit(max(1, min(limit, 500)))
    if account_id is not None:
        stmt = (
            select(GptDeployLog)
            .where(GptDeployLog.account_id == account_id)
            .order_by(GptDeployLog.id.desc())
            .limit(max(1, min(limit, 500)))
        )
    return list((await session.execute(stmt)).scalars().all())


async def _write_log(
    session: AsyncSession,
    account: ProviderAccount | None,
    action: str,
    message: str,
    *,
    level: str = "info",
) -> None:
    session.add(
        GptDeployLog(
            account_id=account.id if account is not None else None,
            account_name=account.name if account is not None else "",
            action=action[:64],
            level=level[:16],
            message=message[:2000],
            created_at=datetime.now(timezone.utc),
        )
    )
    await session.commit()


def _scrub(text: str, secret: str) -> str:
    if secret and secret in text:
        return text.replace(secret, "***")
    return text


def _unique_ids(account_ids: list[int]) -> list[int]:
    seen: set[int] = set()
    ordered: list[int] = []
    for raw in account_ids:
        try:
            account_id = int(raw)
        except (TypeError, ValueError):
            continue
        if account_id in seen:
            continue
        seen.add(account_id)
        ordered.append(account_id)
    return ordered


async def start_gpt_deploy(account_ids: list[int], stack: bool, models: list[str]) -> dict[str, Any]:
    """Deploy one account or a batch. Accounts run together, up to the Azure cap."""
    try:
        wanted = resolve_requested_models(stack, models)
    except ValueError as exc:
        raise GptDeployError(str(exc)) from exc
    ids = _unique_ids(account_ids)
    if not ids:
        raise GptDeployError("Select at least one account.")
    ranked: list[tuple[int, str, bool]] = []
    skipped: list[str] = []
    async with SessionLocal() as session:
        from app.services.join_enrollee_service import attach_account_banned

        loaded: list[ProviderAccount] = []
        for account_id in ids:
            account = await session.get(ProviderAccount, account_id)
            if account is None:
                skipped.append(f"{account_id}: account not found")
                continue
            loaded.append(account)
        await attach_account_banned(session, loaded)
        for account in loaded:
            error = eligibility_error(account)
            if error:
                skipped.append(f"{account.name}: {error}")
                continue
            ranked.append((account.id, account.name, kimi_k3_live(account)))
    if not ranked:
        detail = "; ".join(skipped[:8]) or "No eligible accounts."
        raise GptDeployError(detail)
    ranked.sort(key=lambda item: (not item[2], item[1].lower()))
    ready = [(account_id, name) for account_id, name, _live in ranked]
    action = GPT_STACK_ID if stack or wanted == list(GPT_MODEL_NAMES) else ", ".join(wanted)
    workers = bulk_workers(len(ready))
    label = ready[0][1] if len(ready) == 1 else f"{len(ready)} accounts"
    global _job
    async with _job_lock:
        if _job and _job.get("running"):
            raise GptDeployError(
                f"A GPT deploy is already running ({_job.get('done') or 0}/{_job.get('total') or 0})."
            )
        _job = {
            "running": True,
            "job_id": uuid.uuid4().hex[:12],
            "account_id": ready[0][0] if len(ready) == 1 else None,
            "account_name": label,
            "action": action,
            "error": None,
            "started_at": datetime.now(timezone.utc).isoformat(),
            "finished_at": None,
            "total": len(ready),
            "done": 0,
            "failed": 0,
            "current": "",
            "skipped": skipped,
            "workers": workers,
        }
        snapshot = job_snapshot()
    asyncio.create_task(_run_batch(ready, wanted, action, workers))
    return snapshot


async def _run_batch(
    ready: list[tuple[int, str]],
    wanted: list[str],
    action: str,
    workers: int,
) -> None:
    global _job
    inflight: set[str] = set()
    progress = asyncio.Lock()

    async with SessionLocal() as session:
        names = ", ".join(name for _id, name in ready[:12])
        extra = f" and {len(ready) - 12} more" if len(ready) > 12 else ""
        await _write_log(
            session,
            None,
            action,
            f"Bulk {action} started for {len(ready)} account(s), {workers} at a time: {names}{extra}.",
        )

    async def one(account_id: int, account_name: str) -> None:
        async with progress:
            inflight.add(account_name)
            if _job is not None:
                _job["current"] = ", ".join(sorted(inflight))
        failed = False
        try:
            async with SessionLocal() as session:
                account = await session.get(ProviderAccount, account_id)
                if account is None:
                    raise GptDeployError("Account not found.")
                await _deploy(session, account, wanted, action)
        except Exception as exc:  # noqa: BLE001
            failed = True
            logger.exception("GPT deploy failed for account %s", account_id)
            message = str(exc)[:500] or "GPT deploy failed."
            try:
                async with SessionLocal() as session:
                    account = await session.get(ProviderAccount, account_id)
                    await _write_log(session, account, action, message, level="error")
            except Exception:
                logger.exception("Could not store GPT deploy error log")
        finally:
            async with progress:
                inflight.discard(account_name)
                if _job is not None:
                    _job["done"] = int(_job.get("done") or 0) + 1
                    if failed:
                        _job["failed"] = int(_job.get("failed") or 0) + 1
                    _job["current"] = ", ".join(sorted(inflight))

    try:
        semaphore = asyncio.Semaphore(workers)

        async def bounded(account_id: int, account_name: str) -> None:
            async with semaphore:
                await one(account_id, account_name)

        await asyncio.gather(*(bounded(account_id, name) for account_id, name in ready))
        if _job is not None:
            failed = int(_job.get("failed") or 0)
            total = int(_job.get("total") or 0)
            if failed:
                _job["error"] = f"{failed} of {total} accounts failed. See the log."
    except Exception as exc:  # noqa: BLE001
        logger.exception("GPT bulk deploy failed")
        if _job is not None:
            _job["error"] = str(exc)[:500] or "GPT deploy failed."
    finally:
        if _job is not None:
            _job["running"] = False
            _job["current"] = ""
            _job["finished_at"] = datetime.now(timezone.utc).isoformat()


async def _deploy(session: AsyncSession, account: ProviderAccount, wanted: list[str], action: str) -> None:
    from app.services.join_enrollee_service import account_banned, banned_detail

    if await account_banned(session, account):
        raise GptDeployError(banned_detail(account.owner_tag, account.group_tag))
    await _write_log(
        session,
        account,
        action,
        f"Starting {action} on {account.name} ({_location(account)}). "
        "Capacity is the max TPM/RPM Azure still has for each model.",
    )
    wanted, skipped = models_for_tier(account, wanted)
    if skipped:
        await _write_log(
            session,
            account,
            action,
            f"Skipped {', '.join(skipped)}.",
        )
    if not wanted:
        raise GptDeployError("Choose at least one model, or deploy the GPT stack.")
    try:
        catalog, usages, deployments = await _catalog_and_usage(account)
    except AzureApiError as exc:
        raise GptDeployError(str(exc)[:400]) from exc
    existing = index_existing_deployments(deployments)
    deployed: list[str] = []
    secret = ""
    try:
        secret = _credentials(account).client_secret
    except Exception:
        secret = ""
    for name in wanted:
        if await account_banned(session, account):
            raise GptDeployError(banned_detail(account.owner_tag, account.group_tag))
        model = select_catalog_model(catalog, name)
        plan = plan_model(model, usages, existing.get(name))
        if not plan["available"]:
            await _write_log(
                session,
                account,
                name,
                plan["reason"] or f"{name} is not available.",
                level="error",
            )
            continue
        current = existing.get(name) or {}
        already = (
            str(current.get("sku") or "") == str(plan["sku"])
            and int(current.get("capacity") or 0) >= int(plan["capacity"] or 0)
            and str(current.get("state") or "Succeeded").lower() == "succeeded"
        )
        if already:
            deployed.append(name)
            await _write_log(
                session,
                account,
                name,
                f"{name} is already at the max quota pool {plan['sku']} capacity {plan['capacity']} "
                f"({plan['tpm']:,} TPM · {plan['rpm']:,} RPM).",
            )
            continue
        try:
            shown = await _put_model(account, plan)
        except Exception as exc:  # noqa: BLE001
            await _write_log(session, account, name, _scrub(str(exc), secret)[:500], level="error")
            continue
        capacity, tpm, rpm = rates_from_deployment(shown, int(plan["capacity"] or 0))
        state = str((shown.get("properties") or {}).get("provisioningState") or "")
        if state.lower() in {"failed", "canceled"}:
            await _write_log(session, account, name, f"{name} provisioning {state or 'failed'}.", level="error")
            continue
        deployed.append(name)
        await _write_log(
            session,
            account,
            name,
            f"Deployed {name} {plan.get('version') or ''} on max quota pool {plan['sku']} "
            f"capacity {capacity} · {tpm:,} TPM · {rpm:,} RPM ({state or 'submitted'}).",
        )
        # This deployment now consumes its quota. Later models use their own meters.
        existing[name] = {
            "deployment_name": name,
            "model": name,
            "sku": plan["sku"],
            "capacity": capacity,
        }

    if not deployed:
        raise GptDeployError("No models were deployed. See the log for each model.")

    classic = [name for name in deployed if name != GPT_61_SOL]
    sol = [name for name in deployed if name == GPT_61_SOL]
    linked = True
    if classic:
        linked = await _ensure_newapi_channel(session, account, classic, action) and linked
    if sol:
        linked = (
            await _ensure_newapi_channel(
                session,
                account,
                sol,
                action,
                prefix=GPT_61_CHANNEL_PREFIX,
                tag=GPT_61_CHANNEL_TAG,
            )
            and linked
        )
    if not linked:
        raise GptDeployError("Azure deploy finished, but NewAPI was not updated. See the log.")
    await _write_log(
        session,
        account,
        action,
        f"Finished {action} on {account.name}. Models: {', '.join(deployed)}.",
    )


def _rate_units(plan: dict[str, Any]) -> tuple[int, int]:
    capacity = int(plan.get("capacity") or 0)
    if capacity < 1:
        return 1000, 1
    tpm_unit = int(plan.get("tpm") or 0) // capacity
    rpm_unit = int(plan.get("rpm") or 0) // capacity
    return tpm_unit if tpm_unit > 0 else 1000, rpm_unit if rpm_unit > 0 else 1


async def raise_deployed_gpt(account: ProviderAccount) -> dict[str, Any]:
    """Raise GPT models that are already on this account up to the current quota.

    Missing models stay missing. A deployment that is already above the meter
    is not scaled down.
    """
    if getattr(account, "banned", False):
        return {"lookup_error": None, "raised": [], "failed": []}
    try:
        catalog, usages, deployments = await _catalog_and_usage(account)
    except AzureApiError as exc:
        return {"lookup_error": str(exc)[:400], "raised": [], "failed": []}
    existing = index_existing_deployments(deployments)
    plans = [
        plan_model(select_catalog_model(catalog, name), usages, existing.get(name))
        for name in GPT_MODEL_NAMES
        if name in existing
    ]
    secret = ""
    try:
        secret = _credentials(account).client_secret
    except Exception:
        secret = ""
    raised: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    for plan in deployed_models_to_raise(existing, plans):
        name = str(plan["name"])
        current = existing[name]
        before_cap = int(current.get("capacity") or 0)
        tpm_unit, rpm_unit = _rate_units(plan)
        before = {
            "name": name,
            "before_capacity": before_cap,
            "before_tpm": before_cap * tpm_unit,
            "before_rpm": before_cap * rpm_unit,
        }
        try:
            shown = await _put_model(account, plan)
        except Exception as exc:  # noqa: BLE001
            failed.append(
                {
                    **before,
                    "tpm": plan.get("tpm"),
                    "rpm": plan.get("rpm"),
                    "error": _scrub(str(exc), secret)[:500],
                }
            )
            continue
        capacity, tpm, rpm = rates_from_deployment(shown, int(plan["capacity"] or 0))
        state = str((shown.get("properties") or {}).get("provisioningState") or "")
        if state.lower() in {"failed", "canceled"}:
            failed.append({**before, "tpm": tpm, "rpm": rpm, "error": f"{name} provisioning {state or 'failed'}."})
            continue
        if capacity <= before_cap and tpm <= int(before["before_tpm"]):
            continue
        raised.append({**before, "capacity": capacity, "tpm": tpm, "rpm": rpm})
        existing[name] = {
            **current,
            "sku": plan["sku"],
            "capacity": capacity,
            "state": state or "Succeeded",
        }
    return {"raised": raised, "failed": failed}


async def _put_model(account: ProviderAccount, plan: dict[str, Any]) -> dict:
    name = deployment_name(str(plan["name"]))
    path = f"{account.resource_id}/deployments/{quote(name, safe='')}"
    body = {
        "sku": {"name": plan["sku"], "capacity": int(plan["capacity"])},
        "properties": {
            "model": {
                "format": plan.get("format") or "OpenAI",
                "name": name,
                "version": plan.get("version") or "",
            }
        },
    }
    credentials = _credentials(account)
    arm = _arm_client()
    shown: dict | None = None
    for attempt in range(4):
        try:
            shown = await arm.put(credentials, path, body, params={"api-version": GPT_DEPLOY_API_VERSION})
            break
        except AzureApiError as exc:
            busy = "(409)" in str(exc) or "another operation is being performed" in str(exc).lower()
            if not busy or attempt == 3:
                raise
            await asyncio.sleep(5 * (attempt + 1))
    return await _wait_deployment(credentials, path, shown or {})


async def _wait_deployment(credentials: ProviderCredentials, path: str, shown: dict) -> dict:
    state = str((shown.get("properties") or {}).get("provisioningState") or "")
    if state.lower() in {"succeeded", "failed", "canceled"}:
        return shown
    arm = _arm_client()
    last = shown
    for _ in range(36):
        await asyncio.sleep(5)
        try:
            last = await arm.get(credentials, path, params={"api-version": GPT_DEPLOY_API_VERSION})
        except AzureApiError as exc:
            if "(404)" in str(exc):
                continue
            raise
        state = str((last.get("properties") or {}).get("provisioningState") or "")
        if state.lower() in {"succeeded", "failed", "canceled"}:
            return last
    return last


def _o1_gateway() -> Gateway:
    for gateway in gateways():
        if gateway.label == "O1":
            return gateway
    raise NewApiError("O1 NewAPI is not configured (NEW_API_SYSTEM_TOKEN).")


def match_named_channel(
    channels: list[dict],
    host: str | None,
    prefix: str,
    tag: str,
    model_names: list[str] | None = None,
) -> dict | None:
    """Prefer the family channel that already lists one of the models being deployed."""
    if not host:
        return None
    pattern = channel_name_re(prefix)
    wanted = {name for name in (model_names or []) if name}
    first: dict | None = None
    for channel in channels:
        if _host_key(channel.get("base_url")) != host:
            continue
        channel_tag = (channel.get("tag") or "").strip().lower()
        name = str(channel.get("name") or "")
        if not (channel_tag == tag or pattern.match(name) or name.lower().startswith(prefix)):
            continue
        listed = {part.strip() for part in str(channel.get("models") or "").split(",") if part.strip()}
        if wanted and wanted.intersection(listed):
            return channel
        if first is None:
            first = channel
    return first


def match_gpt_channel(channels: list[dict], host: str | None) -> dict | None:
    return match_named_channel(channels, host, GPT_CHANNEL_PREFIX, GPT_CHANNEL_TAG)


def desired_channel_status(account: ProviderAccount, exhausted: bool) -> int:
    """Off when the account is already stopped, so a new channel cannot outlive the limit."""
    if exhausted or account.blocked or getattr(account, "banned", False) or account.new_api_status == 2:
        return 2
    return 1


async def _ensure_newapi_channel(
    session: AsyncSession,
    account: ProviderAccount,
    model_names: list[str],
    action: str,
    *,
    prefix: str = GPT_CHANNEL_PREFIX,
    tag: str = GPT_CHANNEL_TAG,
) -> bool:
    from app.services.join_enrollee_service import attach_account_banned

    await attach_account_banned(session, [account])
    config = await get_alert_config(session)
    buffer = float(config["overspend_buffer_usd"])
    exhausted = credits_exhausted(account, buffer)
    status = desired_channel_status(account, exhausted)
    try:
        gateway = _o1_gateway()
    except NewApiError as exc:
        await _write_log(session, account, "newapi", str(exc), level="error")
        return False

    host = (account.resource_name or "").strip().lower()
    base_url = openai_base_url(account.endpoint, account.resource_name)
    api_key = await decrypt_foundry_key(session, account.subscription_id, account.resource_name)
    if not api_key:
        await _write_log(
            session,
            account,
            "newapi",
            f"Azure deploy succeeded, but there is no stored Foundry key so the {prefix} channel was not added.",
            level="error",
        )
        return False

    defaults = await get_deploy_defaults(session)
    async with _gateway_lock:
        try:
            await ensure_gpt_newapi_fixes(gateway)
        except (NewApiError, NewApiAuthError) as exc:
            await _write_log(session, account, "newapi", str(exc)[:400], level="error")
        channels = await fetch_channels(gateway)
        existing = match_named_channel(channels, host, prefix, tag, model_names)
        models = merge_model_list((existing or {}).get("models"), model_names)
        try:
            if existing is None:
                name = await _create_gpt_channel(
                    gateway,
                    channels,
                    name_hint=next_channel_name(channels, prefix),
                    prefix=prefix,
                    tag=tag,
                    api_key=api_key,
                    base_url=base_url,
                    models=models,
                    priority=defaults["priority"],
                    weight=defaults["weight"],
                    status=status,
                    remark="",
                )
                if status != 1:
                    refreshed = await fetch_channels(gateway)
                    created = next((item for item in refreshed if item.get("name") == name), None)
                    if created and created.get("id") is not None and created.get("status") != status:
                        await set_channel_status(gateway, int(created["id"]), status)
                await _write_log(
                    session,
                    account,
                    "newapi",
                    _spend_message(account, name, models, status, created=True, tag=tag),
                )
                return True
            changed = await _update_gpt_channel(
                gateway,
                existing,
                models=models,
                base_url=base_url,
                api_key=api_key,
                status=status,
                priority=defaults["priority"],
                weight=defaults["weight"],
                tag=tag,
            )
            name = str(existing.get("name") or "")
            if changed:
                await _write_log(
                    session, account, "newapi", _spend_message(account, name, models, status, created=False, tag=tag)
                )
            else:
                await _write_log(
                    session,
                    account,
                    "newapi",
                    f"{name} already lists {models} and spend stays on {account.name}.",
                )
            return True
        except (NewApiError, NewApiAuthError) as exc:
            await _write_log(session, account, "newapi", str(exc)[:400], level="error")
            return False


def _spend_message(
    account: ProviderAccount,
    channel_name: str,
    models: str,
    status: int,
    created: bool,
    tag: str = GPT_CHANNEL_TAG,
) -> str:
    verb = "Created" if created else "Updated"
    gate = "enabled" if status == 1 else "left disabled"
    same = account.new_api_name or account.name
    return (
        f"{verb} O1 channel {channel_name} (tag {tag}, group {GPT_CHANNEL_GROUP}) "
        f"with {models}. It uses the same Azure resource as {same}, so its NewAPI spend is added "
        f"under {account.name}. When that combined spend hits the stop limit, Kimi and GPT channels "
        f"on this resource are disabled together. Channel is {gate}."
    )


def _channel_fields(
    *,
    name: str,
    base_url: str,
    models: str,
    priority: int,
    weight: int,
    status: int,
    remark: str,
    api_key: str | None = None,
    channel_id: int | None = None,
    tag: str = GPT_CHANNEL_TAG,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "type": GPT_CHANNEL_TYPE,
        "name": name,
        "base_url": base_url,
        "other": GPT_AZURE_API_VERSION,
        "models": models,
        "group": GPT_CHANNEL_GROUP,
        "tag": tag,
        "model_mapping": "",
        "priority": priority,
        "weight": weight,
        "auto_ban": 1,
        "status": status,
        "setting": GPT_SETTING,
        "settings": GPT_SETTINGS,
        "param_override": GPT_PARAM_OVERRIDE,
        "openai_organization": "",
        "test_model": "",
        "status_code_mapping": "",
        "header_override": "",
        "remark": remark,
    }
    if channel_id is not None:
        body["id"] = channel_id
    if api_key:
        body["key"] = api_key
    return body


async def _create_gpt_channel(
    gateway: Gateway,
    channels: list[dict],
    *,
    name_hint: str,
    api_key: str,
    base_url: str,
    models: str,
    priority: int,
    weight: int,
    status: int,
    remark: str,
    prefix: str = GPT_CHANNEL_PREFIX,
    tag: str = GPT_CHANNEL_TAG,
) -> str:
    name = name_hint
    pattern = channel_name_re(prefix)
    last_error = f"Could not allocate a {prefix} channel name."
    for _ in range(8):
        taken = any(str(channel.get("name") or "") == name for channel in channels)
        if taken:
            match = pattern.match(name)
            number = int(match.group(1)) + 1 if match else 0
            name = f"{prefix}{number}"
            continue
        body = {
            "mode": "single",
            "channel": _channel_fields(
                name=name,
                base_url=base_url,
                models=models,
                priority=priority,
                weight=weight,
                status=status,
                remark=remark,
                api_key=api_key,
                tag=tag,
            ),
        }
        try:
            await _post_channel(gateway, body)
            return name
        except NewApiError as exc:
            last_error = str(exc)
            lowered = last_error.lower()
            if any(token in lowered for token in ("exist", "duplicate", "unique", "已存在", "重复", "名称")):
                channels = await fetch_channels(gateway)
                name = next_channel_name(channels, prefix)
                continue
            raise
    raise NewApiError(last_error)


async def _update_gpt_channel(
    gateway: Gateway,
    channel: dict,
    *,
    models: str,
    base_url: str,
    api_key: str,
    status: int,
    priority: int,
    weight: int,
    tag: str = GPT_CHANNEL_TAG,
) -> bool:
    current_models = merge_model_list(channel.get("models"), [])
    same_models = current_models == models
    same_url = _host_key(channel.get("base_url")) == _host_key(base_url)
    current_status = _channel_status(channel.get("status"))
    override_ok = "max_completion_tokens" in str(channel.get("param_override") or "")
    group_ok = str(channel.get("group") or "") == GPT_CHANNEL_GROUP
    remark_ok = not str(channel.get("remark") or "").strip()
    tag_ok = str(channel.get("tag") or "").strip().lower() == tag.lower()
    if same_models and same_url and current_status == status and override_ok and group_ok and remark_ok and tag_ok:
        return False
    body = _channel_fields(
        name=str(channel.get("name") or ""),
        base_url=base_url,
        models=models,
        priority=int(channel.get("priority") if channel.get("priority") is not None else priority),
        weight=int(channel.get("weight") if channel.get("weight") is not None else weight),
        status=status,
        remark="",
        api_key=api_key,
        channel_id=channel.get("id"),
        tag=tag,
    )
    # Status is changed through the dedicated status endpoint. Including it here
    # makes O1 reject the update.
    body.pop("status", None)
    await _put_channel(gateway, body)
    if current_status != status and channel.get("id") is not None:
        await set_channel_status(gateway, int(channel["id"]), status)
    return True


async def _post_channel(gateway: Gateway, body: dict) -> None:
    import httpx

    async with httpx.AsyncClient(timeout=30, proxy=gateway.proxy) as client:
        response = await client.post(f"{gateway.base_url}/api/channel/", headers=_headers(gateway), json=body)
    _raise_channel(response, "create")


async def _put_channel(gateway: Gateway, body: dict) -> None:
    import httpx

    async with httpx.AsyncClient(timeout=30, proxy=gateway.proxy) as client:
        response = await client.put(f"{gateway.base_url}/api/channel/", headers=_headers(gateway), json=body)
    _raise_channel(response, "update")


def _option_map(raw: str | None) -> dict:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _channel_needs_token_fix(channel: dict) -> bool:
    if not _is_gpt_pool_channel(channel):
        return False
    group_ok = str(channel.get("group") or "") == GPT_CHANNEL_GROUP
    remark_ok = not str(channel.get("remark") or "").strip()
    override_ok = "max_completion_tokens" in str(channel.get("param_override") or "")
    return not (group_ok and remark_ok and override_ok)


async def ensure_gpt_newapi_fixes(gateway: Gateway) -> None:
    """Fill missing GPT prices and rewrite max_tokens on GPT channels."""
    import httpx

    async with httpx.AsyncClient(timeout=40, proxy=gateway.proxy) as client:
        response = await client.get(f"{gateway.base_url}/api/option/", headers=_headers(gateway))
        try:
            payload = response.json()
        except ValueError as exc:
            raise NewApiError(f"O1 option list returned non-JSON ({response.status_code})") from exc
        if response.status_code != 200 or payload.get("success") is False:
            raise NewApiError(f"O1 option list failed: {(payload.get('message') or response.text)[:200]}")
        rows = payload.get("data") or []
        stored = {
            str(item.get("key")): item.get("value")
            for item in rows
            if isinstance(item, dict) and item.get("key")
        }
        patches = {**GPT_PRICE_PATCHES, **GPT_GROUP_PATCHES}
        for key, patch in patches.items():
            raw = stored.get(key)
            if raw is None or raw == "":
                current = {}
            elif not isinstance(raw, str):
                continue
            else:
                current = _option_map(raw)
                if not current and raw.strip() not in {"", "{}"}:
                    continue
            merged = merge_price_maps(current, patch)
            if merged == current:
                continue
            written = json.dumps(merged, separators=(",", ":"))
            put = await client.put(
                f"{gateway.base_url}/api/option/",
                headers=_headers(gateway),
                json={"key": key, "value": written},
            )
            try:
                body = put.json()
            except ValueError as exc:
                raise NewApiError(f"O1 option update returned non-JSON ({put.status_code})") from exc
            if put.status_code != 200 or body.get("success") is False:
                raise NewApiError(f"O1 option {key} update failed: {(body.get('message') or put.text)[:200]}")

    channels = await fetch_channels(gateway)
    for channel in channels:
        if not _channel_needs_token_fix(channel):
            continue
        body = _channel_fields(
            name=str(channel.get("name") or ""),
            base_url=str(channel.get("base_url") or ""),
            models=str(channel.get("models") or ""),
            priority=int(channel.get("priority") or 0),
            weight=int(channel.get("weight") or 1),
            status=int(channel.get("status") or 1),
            remark="",
            channel_id=channel.get("id"),
            tag=str(channel.get("tag") or "").strip() or GPT_CHANNEL_TAG,
        )
        body.pop("status", None)
        body["group"] = GPT_CHANNEL_GROUP
        if channel.get("other"):
            body["other"] = channel.get("other")
        if channel.get("setting"):
            body["setting"] = channel.get("setting")
        if channel.get("settings"):
            body["settings"] = channel.get("settings")
        await _put_channel(gateway, body)


def _raise_channel(response, action: str) -> None:
    try:
        payload = response.json()
    except ValueError as exc:
        if is_newapi_auth_failure(response.status_code, text=response.text[:200]):
            raise NewApiAuthError("O1", response.status_code, response.text[:200]) from exc
        raise NewApiError(f"O1 channel {action} returned non-JSON ({response.status_code})") from exc
    if not isinstance(payload, dict):
        payload = {}
    if is_newapi_auth_failure(response.status_code, payload, response.text[:200]):
        raise NewApiAuthError("O1", response.status_code, str(payload.get("message") or response.text)[:200])
    if response.status_code != 200 or payload.get("success") is False:
        raise NewApiError(f"O1 channel {action} failed: {(payload.get('message') or response.text)[:240]}")
