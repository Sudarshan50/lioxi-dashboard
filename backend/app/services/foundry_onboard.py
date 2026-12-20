"""Create a Foundry resource, deploy the GPT stack or a Kimi fallback, and record TPM/RPM."""

from __future__ import annotations

import asyncio
import logging
import secrets
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.provider_account import ProviderAccount
from app.models.sp_submit_request import SpSubmitRequest
from app.core.exceptions import AzureApiError
from app.providers.azure.arm_client import AzureArmClient
from app.providers.base import ProviderCredentials
from app.repositories.account_repository import AccountRepository
from app.services.foundry_catalog import (
    KIMI_FALLBACK,
    OFFERED_MODELS,
    REGION_ORDER,
    StackChoice,
    plan_named,
    prefer_incubation_region,
    stack_attempts,
)
from app.services.foundry_store import replace_summaries
from app.services.gpt_catalog import GPT_MODELS_API_VERSION, GPT_USAGES_API_VERSION, rates_from_deployment
from app.services.gpt_deploy_service import (
    _arm_client,
    _credentials,
    _put_model,
    deployment_needs_raise,
)
from app.services.account_service import _filled_resource, _unique_account_name
from app.services.openai_key_store import attach_stored_key, persist_foundry_api_keys
from app.services.owner_tag import apply_owner_to_account, parse_owner_tag
from app.services.service_principal_store import persist_service_principals

logger = logging.getLogger(__name__)
_raise_lock = asyncio.Lock()

ACCOUNT_API = "2023-05-01"
CHAT_GPT = "2025-04-01-preview"
CHAT_KIMI = "2024-10-21"


class FoundryOnboardError(Exception):
    pass


def _short(text: object) -> str:
    return str(text).replace("\n", " ")[:400]


def _is_kimi(name: str, model_format: str | None) -> bool:
    fmt = (model_format or "").lower()
    return fmt not in {"", "openai"} or name.startswith("Kimi") or name.startswith("FW-Kimi")


def _index_deployments(items: list[dict]) -> dict[str, dict]:
    found: dict[str, dict] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        props = item.get("properties") or {}
        model = props.get("model") or {}
        name = str(model.get("name") or item.get("name") or "")
        if not name:
            continue
        sku = item.get("sku") or {}
        capacity, tpm, rpm = rates_from_deployment(item, int(sku.get("capacity") or 0))
        found[name] = {
            "capacity": capacity,
            "tpm": tpm,
            "rpm": rpm,
            "sku": sku.get("name"),
            "version": model.get("version"),
            "format": model.get("format") or "OpenAI",
            "state": props.get("provisioningState") or "Succeeded",
        }
    return found


async def _snapshots(arm: AzureArmClient, creds: ProviderCredentials, subscription_id: str) -> list[tuple[str, list, Any]]:
    snapshots = []
    failed = False
    for region in REGION_ORDER:
        base = f"/subscriptions/{subscription_id}/providers/Microsoft.CognitiveServices/locations/{region}"
        try:
            catalog, usages = await asyncio.gather(
                arm.get_all_pages(creds, f"{base}/models", params={"api-version": GPT_MODELS_API_VERSION}),
                arm.get_all_pages(creds, f"{base}/usages", params={"api-version": GPT_USAGES_API_VERSION}),
            )
        except AzureApiError as exc:
            logger.info("Catalog skipped for %s %s: %s", subscription_id, region, _short(exc))
            failed = True
            continue
        snapshots.append((region, catalog, usages))
    if failed:
        raise FoundryOnboardError("Could not read Azure quota for this subscription.")
    return snapshots


async def _pick_group(arm: AzureArmClient, creds: ProviderCredentials, subscription_id: str, location: str) -> str:
    shown = await arm.get(
        creds,
        f"/subscriptions/{subscription_id}/resourcegroups",
        params={"api-version": "2021-04-01"},
    )
    groups = [item for item in (shown.get("value") or []) if isinstance(item, dict) and item.get("name")]
    for item in groups:
        if str(item.get("location") or "").replace(" ", "").lower() == location:
            return str(item["name"])
    if groups:
        return str(groups[0]["name"])
    name = "rg-foundry"
    await arm.put(
        creds,
        f"/subscriptions/{subscription_id}/resourcegroups/{name}",
        {"location": location},
        params={"api-version": "2021-04-01"},
    )
    return name


def _resource_path(subscription_id: str, group: str, name: str) -> str:
    return (
        f"/subscriptions/{subscription_id}/resourceGroups/{group}"
        f"/providers/Microsoft.CognitiveServices/accounts/{name}"
    )


async def _create_resource(
    arm: AzureArmClient,
    creds: ProviderCredentials,
    subscription_id: str,
    group: str,
    location: str,
) -> tuple[str, str]:
    """PUT a new account and return its name and id. The caller records that id before waiting."""
    name = secrets.token_hex(8)
    path = _resource_path(subscription_id, group, name)
    try:
        await arm.put(
            creds,
            path,
            {
                "location": location,
                "kind": "AIServices",
                "sku": {"name": "S0"},
                "properties": {"customSubDomainName": name, "publicNetworkAccess": "Enabled"},
            },
            params={"api-version": ACCOUNT_API},
        )
    except AzureApiError as exc:
        raise FoundryOnboardError(f"Could not create the Foundry resource. {_short(exc)}") from exc
    return name, path


async def _wait_resource(arm: AzureArmClient, creds: ProviderCredentials, path: str, name: str) -> str:
    """Wait until this resource is Succeeded. A Failed or Canceled resource is not replaced here."""
    for attempt in range(48):
        if attempt:
            await asyncio.sleep(5)
        try:
            shown = await arm.get(creds, path, params={"api-version": ACCOUNT_API})
        except AzureApiError:
            continue
        props = shown.get("properties") or {}
        state = str(props.get("provisioningState") or "")
        if state.lower() == "succeeded":
            return str(props.get("endpoint") or f"https://{name}.cognitiveservices.azure.com/")
        if state.lower() in {"failed", "canceled"}:
            raise FoundryOnboardError(f"The Foundry resource {name} provisioning {state}.")
    raise FoundryOnboardError("The Foundry resource did not finish provisioning.")


async def _list_key(arm: AzureArmClient, creds: ProviderCredentials, resource_id: str) -> str:
    shown = await arm.post(creds, f"{resource_id}/listKeys", {}, params={"api-version": ACCOUNT_API})
    key = str(shown.get("key1") or shown.get("Key1") or "")
    if not key:
        raise FoundryOnboardError("Azure did not return an API key for the new resource.")
    return key


def _restore_pings(rows: list[dict], known: dict[str, bool]) -> None:
    """A refresh that did not chat-ping must not mark a previously live model as failed."""
    for row in rows:
        if row.get("state") == "succeeded" and known.get(str(row.get("model_name") or "")):
            row["ping_ok"] = True


def _remember_pings(stored: list) -> dict[str, bool]:
    return {
        row.model_name: True
        for row in stored
        if row.state == "succeeded" and row.ping_ok
    }


def _stack_block(rows: list[dict], models: tuple[str, ...]) -> str | None:
    """None only when every chosen model is deployed and answered a chat ping."""
    by_name = {str(item.get("model_name") or ""): item for item in rows}
    for item in rows:
        if item.get("stop"):
            return str(item.get("error") or "Deployment stopped.")
    missing = [
        name
        for name in models
        if by_name.get(name, {}).get("state") != "succeeded" or not by_name.get(name, {}).get("ping_ok")
    ]
    if not missing:
        return None
    detail = next(
        (str(by_name[name].get("error")) for name in missing if by_name.get(name, {}).get("error")),
        "",
    )
    return detail or f"These models did not answer a chat ping: {', '.join(missing)}."


def _retry_should_replace(previous_state: str | None, new_state: str) -> bool:
    """An unavailable plan did not remove the deployment Azure already has."""
    return not (new_state == "unavailable" and previous_state == "succeeded")


def _quota_must_stop(message: str) -> bool:
    text = message.lower()
    return "unusual activity" in text or "disabled" in text


async def _ping(endpoint: str, key: str, name: str, kimi: bool) -> str:
    host = (
        endpoint.replace(".cognitiveservices.azure.com", ".openai.azure.com")
        .replace(".services.ai.azure.com", ".openai.azure.com")
        .rstrip("/")
    )
    api = CHAT_KIMI if kimi else CHAT_GPT
    url = f"{host}/openai/deployments/{quote(name, safe='')}/chat/completions?api-version={api}"
    bodies = [{"messages": [{"role": "user", "content": "ping"}], "max_completion_tokens": 16}]
    if kimi:
        bodies = [
            {"messages": [{"role": "user", "content": "ping"}], "max_tokens": 16},
            {"messages": [{"role": "user", "content": "ping"}], "max_completion_tokens": 16},
        ]
    async with httpx.AsyncClient(timeout=60) as client:
        for body in bodies:
            try:
                resp = await client.post(url, headers={"api-key": key, "content-type": "application/json"}, json=body)
            except httpx.HTTPError:
                continue
            if resp.status_code == 200 and "choices" in (resp.text or ""):
                return "ok"
            if resp.status_code == 401:
                return "unauthorized"
    return "failed"


async def _deploy_one(account: ProviderAccount, catalog: list, usages: Any, name: str, existing: dict | None = None) -> dict:
    plan = plan_named(catalog, usages, name, existing)
    if not plan.get("available"):
        return {
            "model_name": name,
            "state": "unavailable",
            "error": plan.get("reason") or "No quota.",
            "model_format": plan.get("format"),
            "model_version": plan.get("version"),
            "ping_ok": False,
        }
    try:
        shown = await _put_model(account, plan)
    except Exception as exc:
        message = _short(exc)
        return {
            "model_name": name,
            "state": "failed",
            "error": message,
            "sku": plan.get("sku"),
            "model_format": plan.get("format"),
            "model_version": plan.get("version"),
            "ping_ok": False,
            "stop": "unusual activity" in message.lower() or "disabled" in message.lower(),
        }
    state = str((shown.get("properties") or {}).get("provisioningState") or "")
    capacity, tpm, rpm = rates_from_deployment(shown, int(plan.get("capacity") or 0))
    ok = state.lower() == "succeeded"
    return {
        "model_name": name,
        "state": "succeeded" if ok else (state.lower() or "failed"),
        "sku": plan.get("sku"),
        "capacity": capacity,
        "tpm": tpm,
        "rpm": rpm,
        "model_format": plan.get("format"),
        "model_version": plan.get("version"),
        "error": "" if ok else state,
        "ping_ok": False,
    }


async def _store_key_and_attach(
    session: AsyncSession,
    account: ProviderAccount,
    api_key: str,
    owner: str | None,
) -> None:
    await persist_foundry_api_keys(
        session,
        [{
            "api_key": api_key,
            "subscription_id": account.subscription_id,
            "resource_name": account.resource_name,
            "resource_group": account.resource_group,
            "endpoint": account.endpoint,
            "owner_tag": owner,
        }],
    )
    await attach_stored_key(session, account)
    await session.commit()


async def _fake(account: ProviderAccount, location: str) -> SimpleNamespace:
    return SimpleNamespace(
        resource_id=account.resource_id,
        location=location,
        tenant_id=account.tenant_id,
        client_id=account.client_id,
        client_secret_encrypted=account.client_secret_encrypted,
        subscription_id=account.subscription_id,
        name=account.name,
    )


async def summarize_account(account: ProviderAccount, *, ping: bool = False, api_key: str = "") -> list[dict]:
    """Read live deployments and the models that can still be deployed."""
    from app.services.gpt_deploy_service import _catalog_and_usage

    catalog, usages, deployments = await _catalog_and_usage(account)
    live = _index_deployments(deployments)
    rows: list[dict] = []
    key = api_key
    if ping and not key:
        from app.services.openai_key_store import decrypt_openai_api_key

        key = decrypt_openai_api_key(account) or ""
    for name, current in live.items():
        capacity = int(current.get("capacity") or 0)
        row = {
            "model_name": name,
            "sku": current.get("sku"),
            "capacity": capacity,
            "tpm": int(current.get("tpm") if current.get("tpm") is not None else capacity * 1000),
            "rpm": int(current.get("rpm") if current.get("rpm") is not None else capacity),
            "state": "succeeded" if str(current.get("state") or "").lower() == "succeeded" else str(current.get("state") or "succeeded").lower(),
            "model_format": current.get("format"),
            "model_version": current.get("version"),
            "ping_ok": False,
            "error": None,
        }
        if ping and key and row["state"] == "succeeded":
            row["ping_ok"] = await _ping(account.endpoint, key, name, _is_kimi(name, current.get("format"))) == "ok"
        rows.append(row)
    present = {row["model_name"] for row in rows}
    for name in OFFERED_MODELS:
        if name in present:
            continue
        plan = plan_named(catalog, usages, name)
        rows.append(
            {
                "model_name": name,
                "sku": plan.get("sku"),
                "capacity": None,
                "tpm": None,
                "rpm": None,
                "state": "available" if plan.get("available") else "unavailable",
                "model_format": plan.get("format"),
                "model_version": plan.get("version"),
                "ping_ok": False,
                "error": None if plan.get("available") else plan.get("reason"),
            }
        )
    return rows


async def save_summary(session: AsyncSession, account_id: int, rows: list[dict]) -> None:
    await replace_summaries(session, account_id, rows)
    await session.commit()


async def _persist_submit(session: AsyncSession, row: SpSubmitRequest, account: ProviderAccount, secret: str) -> None:
    await persist_service_principals(
        session,
        [{
            "name": row.name or account.name,
            "account_holder": row.account_holder or "",
            "person_associated": row.person_associated or "",
            "AZURE_TENANT_ID": row.tenant_id or "",
            "AZURE_CLIENT_ID": row.client_id or "",
            "AZURE_CLIENT_SECRET": secret,
            "AZURE_SUBSCRIPTION_ID": row.subscription_id or "",
            "subscription_name": row.subscription_name or "",
        }],
        elevated_access=True,
    )


async def _matching_account(session: AsyncSession, row: SpSubmitRequest) -> ProviderAccount | None:
    """The portal account already opened for this submit, so a retry must not create another resource."""
    wanted_sub = (row.subscription_id or "").lower()
    wanted_client = row.client_id or ""
    matches = [
        item
        for item in await AccountRepository(session).list_all()
        if (item.subscription_id or "").lower() == wanted_sub
        and item.client_id == wanted_client
        and (item.resource_name or "").strip()
    ]
    if not matches:
        return None
    return max(matches, key=lambda item: item.id)


async def _remember_endpoint(session: AsyncSession, account: ProviderAccount, endpoint: str) -> None:
    if endpoint and account.endpoint != endpoint:
        account.endpoint = endpoint
        await AccountRepository(session).save(account)


async def _ensure_provisioned(
    session: AsyncSession,
    account: ProviderAccount,
    arm: AzureArmClient,
    creds: ProviderCredentials,
) -> None:
    """Finish the resource this account already recorded. A new name is used only after that one is terminal."""
    path = (account.resource_id or "").strip()
    name = account.resource_name or ""
    if not path:
        raise FoundryOnboardError("This account has no Foundry resource to resume.")
    try:
        shown = await arm.get(creds, path, params={"api-version": ACCOUNT_API})
    except AzureApiError as exc:
        if "(404)" not in str(exc):
            raise FoundryOnboardError(f"Could not read the Foundry resource. {_short(exc)}") from exc
        shown = {}
    state = str((shown.get("properties") or {}).get("provisioningState") or "").lower()
    if shown and state == "succeeded":
        endpoint = str((shown.get("properties") or {}).get("endpoint") or account.endpoint)
        await _remember_endpoint(session, account, endpoint)
        return
    if shown and state not in {"failed", "canceled"}:
        endpoint = await _wait_resource(arm, creds, path, name)
        await _remember_endpoint(session, account, endpoint)
        return
    group = account.resource_group or ""
    location = (account.location or "").replace(" ", "").lower()
    if not group or not location:
        raise FoundryOnboardError("The Foundry resource failed and this account has no region to replace it.")
    from app.services.join_enrollee_service import account_banned, banned_detail

    if await account_banned(session, account):
        raise FoundryOnboardError(banned_detail(account.owner_tag, account.group_tag))
    new_name, new_path = await _create_resource(arm, creds, account.subscription_id or "", group, location)
    account.resource_name = new_name
    account.resource_id = new_path
    account.endpoint = f"https://{new_name}.cognitiveservices.azure.com/"
    await AccountRepository(session).save(account)
    endpoint = await _wait_resource(arm, creds, new_path, new_name)
    await _remember_endpoint(session, account, endpoint)


async def _account_for_choice(
    session: AsyncSession,
    row: SpSubmitRequest,
    secret: str,
    arm: AzureArmClient,
    creds: ProviderCredentials,
    choice: StackChoice,
) -> ProviderAccount:
    """Reuse the submit's Foundry resource when it is already in this region. Otherwise open one there."""
    from app.services.join_enrollee_service import banned_detail, owner_banned

    if await owner_banned(session, row.person_associated, row.group_tag):
        raise FoundryOnboardError(banned_detail(row.person_associated, row.group_tag))
    account = await _matching_account(session, row)
    location = ((account.location if account else "") or "").replace(" ", "").lower()
    if account is not None and location == choice.region:
        if secret and not account.client_secret_encrypted:
            from app.core.crypto import get_secret_box

            account.client_secret_encrypted = get_secret_box().encrypt(secret)
            await AccountRepository(session).save(account)
        await _ensure_provisioned(session, account, arm, creds)
        return account
    group = await _pick_group(arm, creds, row.subscription_id or "", choice.region)
    resource_name, resource_id = await _create_resource(
        arm, creds, row.subscription_id or "", group, choice.region
    )
    if account is None:
        account = await _open_foundry_account(
            session,
            row,
            secret,
            resource_name,
            group,
            f"https://{resource_name}.cognitiveservices.azure.com/",
            choice.region,
        )
    else:
        account.resource_name = resource_name
        account.resource_group = group
        account.resource_id = resource_id
        account.location = choice.region
        account.endpoint = f"https://{resource_name}.cognitiveservices.azure.com/"
        await AccountRepository(session).save(account)
    endpoint = await _wait_resource(arm, creds, resource_id, resource_name)
    await _remember_endpoint(session, account, endpoint)
    return account


async def _deploy_stack(
    session: AsyncSession,
    account: ProviderAccount,
    choice: StackChoice,
) -> None:
    deployed = await _deploy_choice(session, account, choice)
    key = await _list_key(_arm_client(), _credentials(account), account.resource_id)
    for item in deployed:
        if item.get("state") == "succeeded":
            item["ping_ok"] = await _ping(
                account.endpoint,
                key,
                item["model_name"],
                _is_kimi(item["model_name"], item.get("model_format")),
            ) == "ok"
    await _store_key_and_attach(session, account, key, account.owner_tag)
    offered = await summarize_account(account, ping=False)
    merged = {item["model_name"]: item for item in offered}
    for item in deployed:
        merged[item["model_name"]] = item
    await save_summary(session, account.id, list(merged.values()))
    block = _stack_block(deployed, choice.models)
    if block:
        raise FoundryOnboardError(block)


async def onboard_submission(session: AsyncSession, row: SpSubmitRequest, secret: str) -> ProviderAccount:
    """Deploy GPT first. If that stack does not finish, try Kimi K3 and then Kimi K3.1 Pro."""
    from app.services.join_enrollee_service import banned_detail, owner_banned

    if await owner_banned(session, row.person_associated, row.group_tag):
        raise FoundryOnboardError(banned_detail(row.person_associated, row.group_tag))
    creds = ProviderCredentials(row.tenant_id or "", row.client_id or "", secret, row.subscription_id or "")
    arm = _arm_client()
    snapshots = await _snapshots(arm, creds, row.subscription_id or "")
    if not snapshots:
        raise FoundryOnboardError("Could not read Azure quota for this subscription.")
    attempts = stack_attempts(snapshots)
    current = await _matching_account(session, row)
    if current is not None and current.incubation:
        attempts = prefer_incubation_region(snapshots, attempts, current.location)
    if not attempts:
        raise FoundryOnboardError("No region has the full GPT stack, FW-Kimi-K3, or Kimi-K3.1-Pro quota.")
    reasons: list[str] = []
    for choice in attempts:
        if await owner_banned(session, row.person_associated, row.group_tag):
            raise FoundryOnboardError(banned_detail(row.person_associated, row.group_tag))
        account = None
        previous = None
        held = await _matching_account(session, row)
        if (
            held is not None
            and held.incubation
            and (held.location or "").replace(" ", "").lower() != choice.region
        ):
            previous = {
                "resource_name": held.resource_name,
                "resource_group": held.resource_group,
                "resource_id": held.resource_id,
                "location": held.location,
                "endpoint": held.endpoint,
                "openai_api_key_encrypted": held.openai_api_key_encrypted,
            }
        try:
            account = await _account_for_choice(session, row, secret, arm, creds, choice)
            await _deploy_stack(session, account, choice)
        except Exception as exc:
            if previous is not None and held is not None:
                held.resource_name = previous["resource_name"]
                held.resource_group = previous["resource_group"]
                held.resource_id = previous["resource_id"]
                held.location = previous["location"]
                held.endpoint = previous["endpoint"]
                held.openai_api_key_encrypted = previous["openai_api_key_encrypted"]
                await attach_stored_key(session, held)
                await AccountRepository(session).save(held)
                try:
                    from app.services.openai_key_store import decrypt_openai_api_key

                    restored_key = decrypt_openai_api_key(held) or ""
                    restored = await summarize_account(held, ping=True, api_key=restored_key)
                    await save_summary(session, held.id, restored)
                except Exception:
                    logger.exception("Could not restore the incubation summary for %s", held.name)
            if await owner_banned(session, row.person_associated, row.group_tag):
                raise FoundryOnboardError(banned_detail(row.person_associated, row.group_tag)) from exc
            if not isinstance(exc, FoundryOnboardError):
                raise
            reason = str(exc)
            reasons.append(f"{choice.reason} {reason}".strip())
            if _quota_must_stop(reason):
                raise FoundryOnboardError(reason) from exc
            continue
        await _persist_submit(session, row, account, secret)
        return account
    raise FoundryOnboardError(" ".join(reasons) or "Deploy failed.")


async def _open_foundry_account(
    session: AsyncSession,
    row: SpSubmitRequest,
    secret: str,
    resource_name: str,
    group: str,
    endpoint: str,
    location: str,
) -> ProviderAccount:
    from app.core.crypto import get_secret_box
    from app.services.join_group import normalize_group

    repo = AccountRepository(session)
    resource = _filled_resource(
        subscription_id=row.subscription_id or "",
        resource_name=resource_name,
        resource_group=group,
        endpoint=endpoint,
        kind="AIServices",
        location=location,
    )
    account_name = await _unique_account_name(
        repo,
        preferred=row.name or row.person_associated or resource_name,
        resource_name=resource_name,
        subscription_id=row.subscription_id or "",
    )
    account = ProviderAccount(
        name=account_name,
        provider_type="azure_openai",
        tenant_id=row.tenant_id or "",
        client_id=row.client_id or "",
        client_secret_encrypted=get_secret_box().encrypt(secret),
        subscription_id=row.subscription_id or "",
        quota_watch=True,
        group_tag=normalize_group(row.group_tag),
        **resource,
    )
    if row.credits_limit:
        account.credits_limit = float(row.credits_limit)
        account.credits_remaining = float(row.credits_remaining if row.credits_remaining is not None else row.credits_limit)
        account.credits_currency = row.credits_currency or "USD"
        account.credits_available = True
    account.owner_tag = _owner_from_submit(row)
    apply_owner_to_account(account, await repo.list_all())
    return await repo.create(account)


async def _deploy_choice(session: AsyncSession, account: ProviderAccount, choice: StackChoice) -> list[dict]:
    from app.services.gpt_deploy_service import _catalog_and_usage
    from app.services.join_enrollee_service import account_banned, banned_detail

    located = await _fake(account, choice.region or account.location)
    catalog, usages, _deployments = await _catalog_and_usage(located)
    rows: list[dict] = []
    for name in choice.models:
        if await account_banned(session, account):
            raise FoundryOnboardError(banned_detail(account.owner_tag, account.group_tag))
        row = await _deploy_one(located, catalog, usages, name)  # type: ignore[arg-type]
        rows.append(row)
        if row.get("stop"):
            break
    return rows


def _owner_from_submit(row: SpSubmitRequest) -> str | None:
    """Name tag from the submit, or the person encoded in an SB-AI account name."""
    try:
        owner = parse_owner_tag(row.person_associated)
    except ValueError:
        owner = None
    if owner:
        return owner
    raw = (row.name or "").strip()
    for prefix in ("SB-AI-", "Lioxi-", "Lioxi_"):
        if raw.startswith(prefix):
            raw = raw[len(prefix):]
            break
    try:
        return parse_owner_tag(raw.replace("_", " ").replace("-", " "))
    except ValueError:
        return None


async def adopt_existing(
    session: AsyncSession,
    row: SpSubmitRequest,
    secret: str,
    *,
    resource_name: str,
    resource_group: str,
    location: str,
) -> ProviderAccount:
    """Move a submit that already has a working Foundry resource onto the accounts page."""
    repo = AccountRepository(session)
    account = await repo.get_by_subscription_and_resource(row.subscription_id or "", resource_name)
    if account is None:
        endpoint = f"https://{resource_name}.cognitiveservices.azure.com/"
        account = await _open_foundry_account(session, row, secret, resource_name, resource_group, endpoint, location)
    else:
        from app.core.crypto import get_secret_box

        if secret and not account.client_secret_encrypted:
            account.client_secret_encrypted = get_secret_box().encrypt(secret)
        account.quota_watch = True
        if not account.owner_tag:
            account.owner_tag = _owner_from_submit(row)
        await repo.save(account)
    creds = _credentials(account)
    key = await _list_key(_arm_client(), creds, account.resource_id)
    await _store_key_and_attach(session, account, key, account.owner_tag)
    rows = await summarize_account(account, ping=True, api_key=key)
    await save_summary(session, account.id, rows)
    await _persist_submit(session, row, account, secret)
    return account


async def deploy_missing(session: AsyncSession, account: ProviderAccount, model_name: str) -> list[dict]:
    from app.services.join_enrollee_service import account_banned, banned_detail

    if await account_banned(session, account):
        raise FoundryOnboardError(banned_detail(account.owner_tag, account.group_tag))
    if model_name not in OFFERED_MODELS and model_name not in KIMI_FALLBACK:
        raise FoundryOnboardError("That model is not one of the portal GPT or Kimi models.")
    from app.services.gpt_deploy_service import _catalog_and_usage

    catalog, usages, deployments = await _catalog_and_usage(account)
    if model_name in _index_deployments(deployments):
        raise FoundryOnboardError(f"{model_name} is already deployed.")
    if await account_banned(session, account):
        raise FoundryOnboardError(banned_detail(account.owner_tag, account.group_tag))
    row = await _deploy_one(account, catalog, usages, model_name)
    if row.get("state") != "succeeded":
        raise FoundryOnboardError(row.get("error") or f"Could not deploy {model_name}.")
    key = ""
    from app.services.openai_key_store import decrypt_openai_api_key

    key = decrypt_openai_api_key(account) or ""
    if not key:
        key = await _list_key(_arm_client(), _credentials(account), account.resource_id)
        await _store_key_and_attach(session, account, key, account.owner_tag)
    from app.services.foundry_store import list_for_accounts

    known = _remember_pings((await list_for_accounts(session, [account.id])).get(account.id, []))
    ping = await _ping(account.endpoint, key, model_name, _is_kimi(model_name, row.get("model_format")))
    row["ping_ok"] = ping == "ok"
    if ping == "unauthorized":
        row["error"] = "The API key was rejected."
    current = await summarize_account(account, ping=False)
    _restore_pings(current, known)
    merged = {item["model_name"]: item for item in current}
    merged[model_name] = row
    saved = list(merged.values())
    await save_summary(session, account.id, saved)
    if not row["ping_ok"]:
        raise FoundryOnboardError(row.get("error") or f"{model_name} deployed, but the chat ping did not return choices.")
    return saved


async def retry_failed(session: AsyncSession, account: ProviderAccount) -> list[dict]:
    from app.services.foundry_store import list_for_accounts
    from app.services.gpt_deploy_service import _catalog_and_usage
    from app.services.join_enrollee_service import account_banned, banned_detail

    if await account_banned(session, account):
        raise FoundryOnboardError(banned_detail(account.owner_tag, account.group_tag))

    stored = (await list_for_accounts(session, [account.id])).get(account.id, [])
    previous = {row.model_name: row.state for row in stored}
    known = _remember_pings(stored)
    failed = [name for name, state in previous.items() if state == "failed" or (state == "succeeded" and not known.get(name))]
    if not failed:
        raise FoundryOnboardError("Nothing failed on this account.")
    catalog, usages, deployments = await _catalog_and_usage(account)
    live = _index_deployments(deployments)
    rows = []
    for name in failed:
        if await account_banned(session, account):
            raise FoundryOnboardError(banned_detail(account.owner_tag, account.group_tag))
        rows.append(await _deploy_one(account, catalog, usages, name, live.get(name)))
        if rows[-1].get("stop"):
            break
    from app.services.openai_key_store import decrypt_openai_api_key

    key = decrypt_openai_api_key(account) or ""
    if not key:
        key = await _list_key(_arm_client(), _credentials(account), account.resource_id)
    unauthorized = False
    applied: list[dict] = []
    for item in rows:
        if not _retry_should_replace(previous.get(item["model_name"]), str(item.get("state") or "")):
            continue
        if item.get("state") == "succeeded":
            ping = await _ping(account.endpoint, key, item["model_name"], _is_kimi(item["model_name"], item.get("model_format")))
            item["ping_ok"] = ping == "ok"
            if ping == "unauthorized":
                unauthorized = True
                item["error"] = "The API key was rejected."
        applied.append(item)
    if unauthorized and key:
        from app.core.crypto import get_secret_box
        from app.services.account_service import AccountService

        rotated = await AccountService(AccountRepository(session), get_secret_box()).rotate_api_key(account.id, push_newapi=False)
        new_key = str(rotated.get("api_key") or "")
        if new_key:
            for item in applied:
                if item.get("state") == "succeeded" and not item.get("ping_ok"):
                    item["ping_ok"] = await _ping(account.endpoint, new_key, item["model_name"], _is_kimi(item["model_name"], item.get("model_format"))) == "ok"
                    if item["ping_ok"]:
                        item["error"] = None
    current = await summarize_account(account, ping=False)
    _restore_pings(current, known)
    merged = {item["model_name"]: item for item in current}
    for item in applied:
        merged[item["model_name"]] = item
    saved = list(merged.values())
    await save_summary(session, account.id, saved)
    return saved


async def raise_watched_accounts(session: AsyncSession, account_ids: set[int] | None = None) -> dict[str, int]:
    """Raise TPM/RPM on accounts explicitly watched from Notifications."""
    async with _raise_lock:
        return await _raise_watched_accounts(session, account_ids)


async def _raise_watched_accounts(session: AsyncSession, account_ids: set[int] | None = None) -> dict[str, int]:
    from app.services.gpt_deploy_service import _catalog_and_usage
    from app.services.notification_log import KIND_TPM_UPGRADE, add_log, prune
    from app.services.service_principal_store import emails_by_subscription

    accounts = [
        row
        for row in await AccountRepository(session).list_all()
        if row.quota_watch and not row.blocked and not getattr(row, "banned", False) and (account_ids is None or row.id in account_ids)
    ]
    emails = await emails_by_subscription(session)
    upgraded = 0
    failed = 0
    for account in accounts:
        from app.services.join_enrollee_service import account_banned

        if await account_banned(session, account):
            continue
        try:
            catalog, usages, deployments = await _catalog_and_usage(account)
        except AzureApiError as exc:
            logger.info("Quota watch skipped %s: %s", account.name, _short(exc))
            continue
        live = _index_deployments(deployments)
        for name, current in live.items():
            plan = plan_named(catalog, usages, name, current)
            plan["format"] = current.get("format") or plan.get("format") or "OpenAI"
            if not deployment_needs_raise(current, plan):
                continue
            if await account_banned(session, account):
                break
            before_cap = int(current.get("capacity") or 0)
            before_tpm = int(current.get("tpm") if current.get("tpm") is not None else before_cap * 1000)
            before_rpm = int(current.get("rpm") if current.get("rpm") is not None else before_cap)
            try:
                shown = await _put_model(account, plan)
            except Exception as exc:
                message = _short(exc)
                await add_log(
                    session,
                    kind=KIND_TPM_UPGRADE,
                    status="error",
                    email=emails.get((account.subscription_id or "").lower()),
                    owner_tag=account.owner_tag,
                    account_name=account.name,
                    resource_name=account.resource_name,
                    subscription_id=account.subscription_id,
                    detail=f"{name} TPM upgrade failed",
                    error=message,
                )
                failed += 1
                if _quota_must_stop(message):
                    account.blocked = True
                    break
                continue
            state = str((shown.get("properties") or {}).get("provisioningState") or "").lower()
            if state in {"failed", "canceled"}:
                await add_log(
                    session,
                    kind=KIND_TPM_UPGRADE,
                    status="error",
                    email=emails.get((account.subscription_id or "").lower()),
                    owner_tag=account.owner_tag,
                    account_name=account.name,
                    resource_name=account.resource_name,
                    subscription_id=account.subscription_id,
                    detail=f"{name} TPM upgrade failed",
                    error=state,
                )
                failed += 1
                if _quota_must_stop(state):
                    account.blocked = True
                    break
                continue
            capacity, tpm, rpm = rates_from_deployment(shown, int(plan.get("capacity") or 0))
            if capacity <= before_cap and tpm <= before_tpm:
                continue
            await add_log(
                session,
                kind=KIND_TPM_UPGRADE,
                status="ok",
                email=emails.get((account.subscription_id or "").lower()),
                owner_tag=account.owner_tag,
                account_name=account.name,
                resource_name=account.resource_name,
                subscription_id=account.subscription_id,
                detail=f"{name} TPM {before_tpm} → {tpm} · RPM {before_rpm} → {rpm}",
            )
            upgraded += 1
        try:
            from app.services.foundry_store import list_for_accounts

            known = _remember_pings((await list_for_accounts(session, [account.id])).get(account.id, []))
            rows = await summarize_account(account, ping=False)
            _restore_pings(rows, known)
            await replace_summaries(session, account.id, rows)
        except Exception:
            logger.exception("Could not refresh Foundry summary for %s", account.name)
    if upgraded or failed:
        await session.commit()
        await prune(session)
        await session.commit()
    return {"checked": len(accounts), "upgraded": upgraded, "failed": failed}
