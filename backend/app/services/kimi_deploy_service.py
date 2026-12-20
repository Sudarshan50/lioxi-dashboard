from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType
from typing import Any, Awaitable, Callable

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AzureApiError
from app.providers.azure.arm_client import AzureArmClient
from app.providers.azure.token_provider import AzureTokenProvider
from app.providers.base import ProviderCredentials
from app.providers.registry import get_provider
from app.runtime import DEPLOY_JOBS_MAX, gather_batched
from app.schemas.kimi_deploy import (
    KimiContentFilterResult,
    KimiCreditSnapshot,
    KimiDeleteResult,
    KimiDeployResult,
    KimiDeployStatus,
    KimiSecretsRow,
    KimiTestResult,
)
from app.services.azure_inventory_cache import (
    credits_from_inventory,
    drop_azure_inventory,
    get_cached_azure_inventory,
    store_azure_inventory,
)
from app.services.join_group import STACK_SUFFIXES, normalize_group, resolve_group_for_resource
from app.services.owner_tag import apply_person_associated_tags, person_from_payload, resource_key
from app.services.service_principal_store import email_or_none

logger = logging.getLogger(__name__)

ProgressFn = Callable[[dict[str, Any]], Awaitable[None]]

_FIREWORKS_QUOTA = "AIServices.DataZoneStandard.Fireworks"
_DATAZONE_SKU = "DataZoneStandard"
_USAGE_API = "2023-05-01"
_QUOTA_TIER_APIS = ("2025-10-01-preview", "2026-01-15-preview")


@dataclass
class _SubscriptionMeta:
    name: str = ""
    quota_id: str | None = None
    quota_tier: str | None = None
    quota_tier_next: str | None = None
    quota_tier_upgrade_available: bool = False


def normalize_quota_tier_name(value: Any) -> str | None:
    """Map Azure quotaTiers names (Free-Tier, Tier-1, Tier 1) to a stable label."""
    text = str(value or "").strip()
    if not text:
        return None
    compact = re.sub(r"[\s_-]+", " ", text).strip()
    lowered = compact.lower()
    if lowered in ("free", "free tier") or lowered.startswith("free"):
        return "Free Tier"
    match = re.search(r"\btier\s*(\d+)\b", lowered)
    if match:
        return f"Tier {int(match.group(1))}"
    return compact


def _parse_iso_dt(raw: Any) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


def quota_tier_number(label: str | None) -> int | None:
    text = (label or "").strip().lower()
    if not text:
        return None
    if "free" in text:
        return 0
    match = re.search(r"\btier\s*(\d+)\b", text)
    return int(match.group(1)) if match else None


def looks_like_quota_tier(label: str | None) -> bool:
    text = (label or "").strip().lower()
    if not text:
        return False
    if text.startswith("free"):
        return True
    return bool(re.match(r"^tier\s*\d+$", text))


def quota_tier_from_arm(body: Any) -> tuple[str | None, str | None, bool]:
    item = body
    if isinstance(body, dict) and isinstance(body.get("value"), list):
        rows = body.get("value") or []
        item = rows[0] if rows else {}
    if not isinstance(item, dict):
        return None, None, False
    props = item.get("properties") if isinstance(item.get("properties"), dict) else item
    if not isinstance(props, dict):
        return None, None, False
    current = normalize_quota_tier_name(props.get("currentTierName"))
    info = props.get("tierUpgradeEligibilityInfo")
    info = info if isinstance(info, dict) else {}
    nxt = normalize_quota_tier_name(info.get("nextTierName"))
    status = str(info.get("upgradeAvailabilityStatus") or "").strip().lower()
    return current, nxt, status == "available"


def fireworks_limit_from_usages(usages: Any) -> int | None:
    items = usages.get("value") if isinstance(usages, dict) else usages
    if not isinstance(items, list):
        return None
    for item in items:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        value = name.get("value") if isinstance(name, dict) else name
        if str(value or "") != _FIREWORKS_QUOTA:
            continue
        try:
            return int(float(item.get("limit") or 0))
        except (TypeError, ValueError):
            return 0
    return None


def attach_quota_fields(
    result: KimiDeployResult,
    quota_limit: int | None,
    used_by_others: int = 0,
) -> KimiDeployResult:
    result.quota_limit = quota_limit
    capacity = int(result.capacity or 0)
    if quota_limit is None:
        result.tpm_available = None
        result.rpm_available = None
        result.tpm_upgrade_available = False
        return result
    available = max(int(quota_limit) - max(int(used_by_others), 0), 0)
    result.tpm_available = available * 1000
    result.rpm_available = available
    result.tpm_upgrade_available = available > capacity
    return result


def _arm_location(value: str | None) -> str:
    text = (value or "").replace(" ", "").lower().strip()
    return text or "eastus2"


def _quota_id_from_raw(raw: dict[str, Any]) -> str | None:
    value = raw.get("quota_id")
    if isinstance(value, str) and value.strip():
        return value.strip()
    payg = raw.get("payg")
    if isinstance(payg, dict):
        nested = payg.get("quota_id")
        if isinstance(nested, str) and nested.strip():
            return nested.strip()
    return None


def apply_quota_tier_fields(
    result: KimiDeployResult,
    current: str | None,
    nxt: str | None = None,
    upgrade_available: bool = False,
) -> KimiDeployResult:
    if current:
        result.account_tier = current
    if nxt:
        result.account_tier_available = nxt
    result.quota_tier_upgrade_available = bool(upgrade_available)
    return result


REQUIRED_FIELDS = {
    "AZURE_SUBSCRIPTION_ID": ("AZURE_SUBSCRIPTION_ID", "subscription_id", "subscriptionId", "subscription"),
}
HYDRATABLE_FIELDS = {
    "AZURE_TENANT_ID": ("AZURE_TENANT_ID", "tenant_id", "tenantId", "tenant"),
    "AZURE_CLIENT_ID": ("AZURE_CLIENT_ID", "client_id", "clientId", "appId", "app_id"),
    "AZURE_CLIENT_SECRET": ("AZURE_CLIENT_SECRET", "client_secret", "clientSecret", "password"),
}

NAME_ALIASES = ("name", "account_name", "accountName", "ACCOUNT_NAME", "account")
HOLDER_ALIASES = ("account_holder", "accountHolder", "email", "ACCOUNT_HOLDER")


def _as_openai_endpoint(url: str | None) -> str | None:
    cleaned = (url or "").strip().rstrip("/")
    if not cleaned:
        return None
    cleaned = cleaned.replace(".cognitiveservices.azure.com", ".openai.azure.com")
    cleaned = cleaned.replace(".services.ai.azure.com", ".openai.azure.com")
    return f"{cleaned}/"


class KimiDeployError(ValueError):
    pass


def _norm_key(key: str) -> str:
    return key.replace("_", "").replace("-", "").lower()


def _as_record(value: Any) -> dict[str, Any] | None:
    if isinstance(value, dict):
        return value
    return None


def _lookup(source: dict[str, Any]) -> dict[str, Any]:
    return {_norm_key(str(key)): value for key, value in source.items()}


def _pick(lookup: dict[str, Any], aliases: tuple[str, ...]) -> str:
    for alias in aliases:
        value = lookup.get(_norm_key(alias))
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _pick_int(lookup: dict[str, Any], aliases: tuple[str, ...]) -> int | None:
    for alias in aliases:
        value = lookup.get(_norm_key(alias))
        if isinstance(value, bool) or value is None or value == "":
            continue
        if isinstance(value, int):
            return value
        if isinstance(value, float) and value.is_integer():
            return int(value)
        if isinstance(value, str) and value.strip():
            try:
                return int(value.strip())
            except ValueError:
                continue
    return None


def find_deploy_script() -> Path | None:
    here = Path(__file__).resolve()
    candidates = [
        here.parents[3] / "scripts" / "kimi_k3_deploy.py",
        Path("/app/scripts/kimi_k3_deploy.py"),
        here.parents[2] / "scripts" / "kimi_k3_deploy.py",
        Path.cwd() / "scripts" / "kimi_k3_deploy.py",
        Path.cwd().parent / "scripts" / "kimi_k3_deploy.py",
    ]
    for path in candidates:
        if path.is_file():
            return path
    return None


_deploy_module: ModuleType | None = None
_deploy_mtime: float | None = None


def load_deploy_module() -> ModuleType:
    global _deploy_module, _deploy_mtime
    path = find_deploy_script()
    if path is None:
        raise KimiDeployError("Deploy script scripts/kimi_k3_deploy.py was not found on the backend host.")
    mtime = path.stat().st_mtime
    if _deploy_module is not None and _deploy_mtime == mtime:
        return _deploy_module
    spec = importlib.util.spec_from_file_location("kimi_k3_deploy", path)
    if spec is None or spec.loader is None:
        raise KimiDeployError(f"Could not load deploy script at {path}.")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    _deploy_module = module
    _deploy_mtime = mtime
    return module


def _host_account() -> dict[str, Any] | None:
    az = shutil.which("az")
    if not az:
        return None
    try:
        proc = subprocess.run(
            [az, "account", "show", "-o", "json"],
            capture_output=True,
            text=True,
            timeout=12,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    text = (proc.stdout or "").strip()
    if not text:
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def deploy_status() -> KimiDeployStatus:
    az_path = shutil.which("az")
    script = find_deploy_script()
    az_cli = bool(az_path)
    script_found = script is not None
    ready = az_cli and script_found
    if not az_cli:
        message = "Azure CLI (az) is not on the backend PATH. Install it on the host that runs the API."
    elif not script_found:
        message = "Deploy script scripts/kimi_k3_deploy.py was not found."
    else:
        message = "Ready to deploy FW-Kimi-K3 from pasted service-principal secrets."

    host = _host_account() if az_cli else None
    user = (host or {}).get("user") or {}
    user_type = user.get("type")
    az_user = user.get("name")
    can_bootstrap = bool(ready and user_type == "user")
    if not ready:
        bootstrap_message = message
    elif can_bootstrap:
        sub_name = (host or {}).get("name") or "this subscription"
        sub_id = (host or {}).get("id") or ""
        bootstrap_message = (
            f"Owner login {az_user}. Generate keys uses subscription {sub_name}"
            + (f" ({sub_id})" if sub_id else "")
            + "."
        )
    elif user_type:
        bootstrap_message = (
            f"Host az is logged in as {user_type} {az_user or ''}. Generate keys needs an Owner user login."
        )
    else:
        bootstrap_message = "Host az has no user login. Run `az login` as the subscription Owner to generate keys."

    return KimiDeployStatus(
        az_cli=az_cli,
        az_path=az_path,
        script_found=script_found,
        script_path=str(script) if script else None,
        ready=ready,
        message=message,
        can_bootstrap=can_bootstrap,
        az_user=az_user,
        az_user_type=user_type,
        subscription_id=(host or {}).get("id"),
        subscription_name=(host or {}).get("name"),
        bootstrap_message=bootstrap_message,
    )


def normalize_account(raw: dict[str, Any], index: int) -> dict[str, str]:
    sources = [raw]
    for nested_key in ("credentials", "azure", "sp", "servicePrincipal", "service_principal"):
        nested = _as_record(raw.get(nested_key))
        if nested:
            sources.append(nested)

    merged: dict[str, Any] = {}
    for source in reversed(sources):
        merged.update(_lookup(source))

    missing: list[str] = []
    out: dict[str, str] = {}
    for canonical, aliases in REQUIRED_FIELDS.items():
        value = _pick(merged, aliases)
        if not value:
            missing.append(canonical)
        else:
            out[canonical] = value
    if missing:
        raise KimiDeployError(f"Entry {index + 1} is missing {', '.join(missing)}.")
    for canonical, aliases in HYDRATABLE_FIELDS.items():
        value = _pick(merged, aliases)
        if value:
            out[canonical] = value

    name = _pick(merged, NAME_ALIASES)
    holder = _pick(merged, HOLDER_ALIASES)
    out["name"] = name or holder or f"account-{index + 1}"
    if holder:
        out["account_holder"] = holder
    rg = _pick(merged, ("resource_group", "resourceGroup", "AZURE_RESOURCE_GROUP"))
    foundry = _pick(merged, ("foundry_account", "account_name", "accountName", "azure_account_name"))
    endpoint = _pick(merged, ("azure_openai_endpoint", "endpoint", "AZURE_OPENAI_ENDPOINT"))
    deployment = _pick(merged, ("deployment_name", "deploymentName", "DEPLOYMENT_NAME"))
    if rg:
        out["resource_group"] = rg
    if foundry:
        out["account_name"] = foundry
    if endpoint:
        out["azure_openai_endpoint"] = endpoint.rstrip("/")
    if deployment:
        out["deployment_name"] = deployment
    sub_name = _pick(merged, ("subscription_name", "subscriptionName", "AZURE_SUBSCRIPTION_NAME"))
    if sub_name:
        out["subscription_name"] = sub_name
    try:
        person = person_from_payload(merged) or person_from_payload(raw)
    except ValueError as exc:
        raise KimiDeployError(str(exc)) from exc
    if person:
        out["person_associated"] = person
    # Join group. Only set when the payload said so: an absent value lets
    # NewAPI fall back to the group already recorded on the portal account,
    # which is what a re-deploy of an existing VCS resource needs.
    group = _pick(merged, ("group_tag", "groupTag", "group", "join_group"))
    if group:
        out["group_tag"] = normalize_group(group)
    new_api_name = _pick(merged, ("new_api_name", "newApiName", "channel_name", "channelName"))
    if new_api_name:
        out["new_api_name"] = new_api_name
    priority = _pick_int(merged, ("new_api_priority", "newApiPriority", "priority"))
    if priority is not None:
        if priority < 0 or priority > 10000:
            raise KimiDeployError(f"Entry {index + 1} priority must be 0–10000.")
        out["new_api_priority"] = str(priority)
    weight = _pick_int(merged, ("new_api_weight", "newApiWeight", "weight"))
    if weight is not None:
        if weight < 1 or weight > 10000:
            raise KimiDeployError(f"Entry {index + 1} weight must be 1–10000.")
        out["new_api_weight"] = str(weight)
    channel_id = _pick(merged, ("new_api_channel_id", "newApiChannelId", "channel_id"))
    if channel_id:
        out["new_api_channel_id"] = channel_id
    enable = _pick(merged, ("new_api_enable", "newApiEnable"))
    if enable:
        out["new_api_enable"] = enable
    return out


def normalize_accounts(raw_accounts: list[dict[str, Any]]) -> list[dict[str, str]]:
    if not raw_accounts:
        raise KimiDeployError("Paste at least one account object.")
    return [normalize_account(item, index) for index, item in enumerate(raw_accounts)]


async def prepare_accounts(
    raw_accounts: list[dict[str, Any]],
    session: AsyncSession | None,
    *,
    persist: bool = False,
) -> list[dict[str, str]]:
    accounts = normalize_accounts(raw_accounts)
    if session is not None:
        from app.services.service_principal_store import hydrate_service_principals, persist_service_principals

        accounts = await hydrate_service_principals(session, accounts)
        if persist:
            await persist_service_principals(session, accounts)
        try:
            await apply_person_associated_tags(session, accounts)
        except ValueError as exc:
            raise KimiDeployError(str(exc)) from exc
    incomplete: list[str] = []
    for index, account in enumerate(accounts):
        missing = [
            field
            for field in ("AZURE_TENANT_ID", "AZURE_CLIENT_ID", "AZURE_CLIENT_SECRET", "AZURE_SUBSCRIPTION_ID")
            if not (account.get(field) or "").strip()
        ]
        if missing:
            incomplete.append(f"Entry {index + 1} is missing {', '.join(missing)}.")
    if incomplete:
        raise KimiDeployError(
            " ".join(incomplete) + " Paste the secrets JSON once so the service principal can be stored."
        )
    return accounts


async def _payload_owner(session: AsyncSession, account: dict[str, str]) -> tuple[str | None, str | None]:
    person = (account.get("person_associated") or "").strip() or None
    group = account.get("group_tag")
    if person:
        return person, group
    from app.repositories.account_repository import AccountRepository

    subscription_id = (account.get("AZURE_SUBSCRIPTION_ID") or "").strip()
    if not subscription_id:
        return None, group
    rows = await AccountRepository(session).list_by_subscription(subscription_id)
    wanted = {
        key
        for value in (
            account.get("account_name"),
            account.get("azure_openai_endpoint"),
            account.get("resource_name"),
        )
        if (key := resource_key(str(value) if value else None))
    }
    client_id = (account.get("AZURE_CLIENT_ID") or "").strip()
    matches = []
    for row in rows:
        key = resource_key(row.resource_name) or resource_key(row.endpoint)
        if wanted:
            if key and key in wanted:
                matches.append(row)
        elif client_id and row.client_id == client_id:
            matches.append(row)
    if client_id:
        scoped = [row for row in matches if row.client_id == client_id]
        if scoped:
            matches = scoped
    owners = {
        ((row.owner_tag or "").strip().lower(), normalize_group(row.group_tag))
        for row in matches
        if (row.owner_tag or "").strip()
    }
    if len(owners) != 1:
        return None, group
    match = next(row for row in matches if (row.owner_tag or "").strip())
    return match.owner_tag, match.group_tag or group


async def _refuse_banned_payloads(session: AsyncSession | None, accounts: list[dict[str, str]]) -> None:
    if session is None:
        return
    from app.services.join_enrollee_service import banned_detail, owner_banned

    await hydrate_group_tags(accounts, session)
    for account in accounts:
        person, group = await _payload_owner(session, account)
        if await owner_banned(session, person, group):
            raise KimiDeployError(banned_detail(person, group))


def _resource_identity(item: dict[str, Any]) -> set[str]:
    keys: set[str] = set()
    for field in ("account_name", "resource_name", "azure_openai_endpoint", "endpoint"):
        value = item.get(field)
        if isinstance(value, str) and value.strip():
            key = resource_key(value)
            if key:
                keys.add(key)
    return keys


def _same_subscription(left: str | None, right: str | None) -> bool:
    a = (left or "").strip().lower()
    b = (right or "").strip().lower()
    return bool(a) and a == b


def _with_person(rows: list[dict[str, Any]], accounts: list[dict[str, str]]) -> list[dict[str, Any]]:
    tagged = [
        (_resource_identity(account), account["person_associated"])
        for account in accounts
        if account.get("person_associated")
    ]
    stamped: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        person = item.get("person_associated")
        row_keys = _resource_identity(item)
        if not person and row_keys:
            for acct_keys, tag in tagged:
                if acct_keys and row_keys & acct_keys:
                    person = tag
                    break
        if person:
            item["person_associated"] = person
        stamped.append(item)
    return stamped


def _model_blocked(module: ModuleType, message: str) -> bool:
    """True when Azure has confirmed this subscription cannot host FW-Kimi-K3.

    Checked on the raw error. humanize_kimi_deploy_error replaces that text, and
    a second full deploy would only wait on the same zero quota again.
    """
    unavailable = getattr(module, "model_unavailable", None)
    if not callable(unavailable):
        return False
    try:
        return bool(unavailable(message))
    except Exception:  # noqa: BLE001
        return False


def _safe_deploy(module: ModuleType, account: dict[str, str]) -> dict[str, Any]:
    name = account.get("name") or account.get("account_holder") or "account"
    last_error = "Deploy failed."
    for attempt in range(2):
        blocked = False
        try:
            result = module.deploy_one(account)
            if isinstance(result, dict):
                if result.get("ok", True):
                    result.setdefault("ok", True)
                    return result
                last_error = str(result.get("error") or "Deploy failed.")
            else:
                last_error = "Deploy returned an unexpected result."
            blocked = _model_blocked(module, last_error)
        except Exception as exc:  # noqa: BLE001 - surface Azure/CLI failures to the admin UI
            last_error = _scrub_secret(str(exc), account.get("AZURE_CLIENT_SECRET") or "")
            blocked = _model_blocked(module, last_error)
        humanize = getattr(module, "humanize_kimi_deploy_error", None)
        if callable(humanize):
            last_error = humanize(last_error)
        if attempt == 0 and not blocked:
            logger.warning("Kimi K3 deploy failed for %s; retrying: %s", name, last_error[-300:])
            time.sleep(8)
            continue
        logger.warning("Kimi K3 deploy failed for %s: %s", name, last_error[-300:])
        return {"ok": False, "name": name, "error": last_error}
    return {"ok": False, "name": name, "error": last_error}


def _safe_delete(module: ModuleType, account: dict[str, str]) -> dict[str, Any]:
    name = account.get("name") or account.get("account_holder") or "account"
    try:
        result = module.delete_one(account)
        if isinstance(result, dict):
            result.setdefault("ok", True)
            return result
        return {"ok": False, "name": name, "error": "Delete returned an unexpected result.", "deleted": []}
    except Exception as exc:  # noqa: BLE001
        error = _scrub_secret(str(exc), account.get("AZURE_CLIENT_SECRET") or "")
        logger.warning("Kimi K3 undeploy failed for %s: %s", name, error[-300:])
        return {"ok": False, "name": name, "error": error, "deleted": []}


def _safe_apply_content_filter(module: ModuleType, account: dict[str, str]) -> dict[str, Any]:
    name = account.get("name") or account.get("account_holder") or "account"
    try:
        result = module.apply_content_filter_one(account)
        if isinstance(result, dict):
            result.setdefault("ok", True)
            return result
        return {"ok": False, "name": name, "error": "Content filter returned an unexpected result."}
    except Exception as exc:  # noqa: BLE001
        error = _scrub_secret(str(exc), account.get("AZURE_CLIENT_SECRET") or "")
        logger.warning("Kimi content filter failed for %s: %s", name, error[-300:])
        lowered = error.lower()
        if "raipolicies/write" in lowered or "authorizationfailed" in lowered:
            error = (
                "This identity cannot write content filters. It needs Cognitive Services Contributor "
                "(join-pipeline SPs have that; older pasted SPs often do not)."
            )
        return {"ok": False, "name": name, "error": error}


def _to_delete_result(raw: dict[str, Any]) -> KimiDeleteResult:
    deleted = raw.get("deleted") or []
    if not isinstance(deleted, list):
        deleted = [str(deleted)]
    return KimiDeleteResult(
        ok=bool(raw.get("ok")),
        name=raw.get("name"),
        account_name=raw.get("account_name"),
        resource_group=raw.get("resource_group"),
        subscription_id=raw.get("subscription_id"),
        subscription_name=raw.get("subscription_name"),
        deleted=[str(item) for item in deleted],
        message=raw.get("message"),
        error=raw.get("error"),
    )


def _safe_regenerate(module: ModuleType, account: dict[str, str]) -> dict[str, Any]:
    name = account.get("name") or account.get("account_holder") or "account"
    try:
        result = module.regenerate_one(account)
        if isinstance(result, dict):
            result.setdefault("ok", True)
            return result
        return {"ok": False, "name": name, "error": "Regenerate returned an unexpected result."}
    except Exception as exc:  # noqa: BLE001
        logger.warning("Kimi K3 key regen failed for %s: %s", name, str(exc)[-300:])
        return {"ok": False, "name": name, "error": str(exc)[-1500:]}


def _credits_error_message(exc: BaseException | str) -> str:
    text = exc if isinstance(exc, str) else str(exc)
    lowered = text.lower()
    if "AADSTS7000215" in text or "invalid client secret" in lowered:
        return "Invalid client secret. Paste the latest secrets JSON, not an older file."
    if "AADSTS700016" in text or "application not found" in lowered:
        return "Azure AD does not recognize this application (client) ID."
    return text[-400:]


async def _fetch_account_credits(account: dict[str, str]) -> KimiCreditSnapshot:
    name = account.get("name") or account.get("account_holder") or "account"
    subscription_id = account.get("AZURE_SUBSCRIPTION_ID") or ""
    try:
        credentials = ProviderCredentials(
            tenant_id=account["AZURE_TENANT_ID"],
            client_id=account["AZURE_CLIENT_ID"],
            client_secret=account["AZURE_CLIENT_SECRET"],
            subscription_id=subscription_id,
        )
        provider = get_provider("azure_openai")
        balance = await provider.get_credit_balance(
            credentials,
            subscription_id,
            "",
            refresh=True,
        )
        if not balance.available:
            return KimiCreditSnapshot(
                ok=False,
                name=name,
                subscription_id=subscription_id,
                credits_currency=balance.currency or "USD",
                credits_label=balance.label,
                error="Azure did not return a credit grant for this subscription.",
            )
        return KimiCreditSnapshot(
            ok=True,
            name=name,
            subscription_id=subscription_id,
            credits_limit=balance.limit,
            credits_remaining=balance.remaining,
            credits_used=balance.used,
            credits_currency=balance.currency or "USD",
            credits_label=balance.label,
            credits_available=True,
        )
    except (AzureApiError, Exception) as exc:  # noqa: BLE001 - surface Azure failures to the admin UI
        logger.warning("Kimi credit lookup failed for %s: %s", name, str(exc)[-300:])
        detail = str(exc)
        response = getattr(exc, "response", None)
        if response is not None:
            try:
                detail = response.text or detail
            except Exception:  # noqa: BLE001
                pass
        return KimiCreditSnapshot(
            ok=False,
            name=name,
            subscription_id=subscription_id,
            error=_credits_error_message(detail),
        )


async def lookup_account_credits(account: dict[str, str]) -> KimiCreditSnapshot:
    name = account.get("name") or account.get("account_holder") or "account"
    subscription_id = account.get("AZURE_SUBSCRIPTION_ID") or ""
    resource_name = (account.get("account_name") or "").strip()
    if resource_name:
        cached = await get_cached_azure_inventory(subscription_id, resource_name)
        if cached is not None:
            snapshot = credits_from_inventory(cached, account)
            snapshot.name = name
            return snapshot
    return await _fetch_account_credits(account)


async def lookup_accounts_credits(
    raw_accounts: list[dict[str, Any]],
    session: AsyncSession | None = None,
) -> list[KimiCreditSnapshot]:
    accounts = await prepare_accounts(raw_accounts, session)
    return await gather_batched([lookup_account_credits(account) for account in accounts])


def _is_kimi_deployment(name: str, model_name: str) -> bool:
    return name == "FW-Kimi-K3" or model_name == "FW-Kimi-K3"


async def _find_kimi_stack(account: dict[str, str]) -> KimiDeployResult:
    name = account.get("name") or account.get("account_holder") or "account"
    holder = email_or_none(account.get("account_holder")) or ""
    subscription_id = account.get("AZURE_SUBSCRIPTION_ID") or ""
    try:
        credentials = ProviderCredentials(
            tenant_id=account["AZURE_TENANT_ID"],
            client_id=account["AZURE_CLIENT_ID"],
            client_secret=account["AZURE_CLIENT_SECRET"],
            subscription_id=subscription_id,
        )
        provider = get_provider("azure_openai")
        resources = await provider.discover_resources(credentials)

        async def deployments_for(resource: Any) -> tuple[Any, list[Any]]:
            try:
                return resource, await provider.list_deployments(credentials, resource.resource_id)
            except Exception:  # noqa: BLE001
                return resource, []

        listed = await gather_batched([deployments_for(resource) for resource in resources])
        matches: list[tuple[int, Any, Any, int]] = []
        for resource, deployments in listed:
            kimi = None
            used_by_others = 0
            for item in deployments:
                if _is_kimi_deployment(item.name, item.model_name):
                    kimi = item
                elif (item.sku or "") == _DATAZONE_SKU:
                    used_by_others += int(item.capacity or 0)
            if kimi is None:
                continue
            resource_lower = (resource.name or "").lower()
            score = 2 if any(f"-{suffix}-" in resource_lower for suffix in STACK_SUFFIXES) else 1
            matches.append((score, resource, kimi, used_by_others))
        if not matches:
            return KimiDeployResult(
                ok=False,
                name=name,
                email=holder,
                subscription_id=subscription_id,
                subscription_name=account.get("subscription_name") or None,
            )
        matches.sort(key=lambda item: -item[0])
        _score, resource, dep, used_by_others = matches[0]
        capacity = int(dep.capacity or 0)
        quota_limit = await _fireworks_quota_limit(credentials, resource.location)
        result = KimiDeployResult(
            ok=True,
            name=name,
            email=holder,
            azure_openai_endpoint=_as_openai_endpoint(resource.endpoint),
            deployment_name=dep.name,
            model=dep.model_name,
            sku=dep.sku,
            capacity=capacity or None,
            tpm=capacity * 1000 if capacity else None,
            rpm=capacity or None,
            region=resource.location or None,
            account_name=resource.name,
            resource_group=resource.resource_group,
            subscription_id=subscription_id,
            subscription_name=account.get("subscription_name") or None,
            deployed_at=_parse_iso_dt(dep.created_at or resource.created_at),
        )
        return attach_quota_fields(result, quota_limit, used_by_others)
    except (AzureApiError, Exception) as exc:  # noqa: BLE001
        logger.warning("Kimi inventory lookup failed for %s: %s", name, str(exc)[-300:])
        detail = str(exc)
        response = getattr(exc, "response", None)
        if response is not None:
            try:
                detail = response.text or detail
            except Exception:  # noqa: BLE001
                pass
        return KimiDeployResult(
            ok=False,
            name=name,
            email=holder,
            subscription_id=subscription_id,
            subscription_name=account.get("subscription_name") or None,
            error=_credits_error_message(detail),
        )


async def _fireworks_quota_limit(credentials: ProviderCredentials, location: str | None) -> int | None:
    loc = _arm_location(location)
    path = (
        f"/subscriptions/{credentials.subscription_id}"
        f"/providers/Microsoft.CognitiveServices/locations/{loc}/usages"
    )
    try:
        body = await AzureArmClient(AzureTokenProvider()).get(
            credentials, path, params={"api-version": _USAGE_API}
        )
    except Exception:  # noqa: BLE001
        logger.info("Fireworks quota lookup failed for %s", loc, exc_info=True)
        return None
    return fireworks_limit_from_usages(body)


async def _lookup_subscription_meta(account: dict[str, str]) -> _SubscriptionMeta:
    fallback = account.get("subscription_name") or ""
    subscription_id = account.get("AZURE_SUBSCRIPTION_ID") or ""
    if not subscription_id:
        return _SubscriptionMeta(name=fallback)
    try:
        credentials = ProviderCredentials(
            tenant_id=account["AZURE_TENANT_ID"],
            client_id=account["AZURE_CLIENT_ID"],
            client_secret=account["AZURE_CLIENT_SECRET"],
            subscription_id=subscription_id,
        )
        detail, quota_tier = await asyncio.gather(
            AzureArmClient(AzureTokenProvider()).get(
                credentials,
                f"/subscriptions/{subscription_id}",
                params={"api-version": "2022-12-01"},
            ),
            _fetch_quota_tier(credentials),
        )
        policies = detail.get("subscriptionPolicies") or {}
        quota_id = policies.get("quotaId") if isinstance(policies, dict) else None
        current, nxt, upgrade_available = quota_tier
        return _SubscriptionMeta(
            name=str(detail.get("displayName") or detail.get("name") or fallback).strip(),
            quota_id=str(quota_id).strip() if quota_id else None,
            quota_tier=current,
            quota_tier_next=nxt,
            quota_tier_upgrade_available=upgrade_available,
        )
    except Exception:  # noqa: BLE001
        logger.info("Subscription name lookup failed for %s", subscription_id[-12:], exc_info=True)
        return _SubscriptionMeta(name=fallback)


async def _fetch_quota_tier(credentials: ProviderCredentials) -> tuple[str | None, str | None, bool]:
    arm = AzureArmClient(AzureTokenProvider())
    paths = (
        f"/subscriptions/{credentials.subscription_id}/providers/Microsoft.CognitiveServices/quotaTiers/default",
        f"/subscriptions/{credentials.subscription_id}/providers/Microsoft.CognitiveServices/quotaTiers",
    )
    for version in _QUOTA_TIER_APIS:
        for path in paths:
            try:
                body = await arm.get(credentials, path, params={"api-version": version})
            except Exception:  # noqa: BLE001
                continue
            current, nxt, available = quota_tier_from_arm(body)
            if current or nxt or available:
                return current, nxt, available
    return None, None, False


def _with_account_meta(result: KimiDeployResult, account: dict[str, str]) -> KimiDeployResult:
    result.name = account.get("name") or result.name
    result.email = email_or_none(account.get("account_holder")) or email_or_none(result.email)
    if account.get("subscription_name") and not result.subscription_name:
        result.subscription_name = account["subscription_name"]
    if account.get("person_associated"):
        result.owner_tag = account["person_associated"]
    result.new_api_present = False
    result.new_api_created = False
    result.new_api_channel_id = None
    result.new_api_name = None
    result.new_api_status = None
    result.new_api_status_label = None
    result.new_api_priority = None
    result.new_api_weight = None
    result.new_api_error = None
    return result


async def lookup_account_inventory(account: dict[str, str]) -> KimiDeployResult:
    cached = await get_cached_azure_inventory(
        account.get("AZURE_SUBSCRIPTION_ID"),
        account.get("account_name"),
    )
    if cached is not None:
        return _with_account_meta(cached, account)
    stack, credits, subscription_meta = await asyncio.gather(
        _find_kimi_stack(account),
        _fetch_account_credits(account),
        _lookup_subscription_meta(account),
    )
    result = _merge_credits(stack, credits)
    if subscription_meta.name:
        result.subscription_name = subscription_meta.name
    elif not result.subscription_name:
        result.subscription_name = credits.subscription_name
    if subscription_meta.quota_id:
        result.quota_id = subscription_meta.quota_id
    apply_quota_tier_fields(
        result,
        subscription_meta.quota_tier,
        subscription_meta.quota_tier_next,
        subscription_meta.quota_tier_upgrade_available,
    )
    result = _with_account_meta(result, account)
    await store_azure_inventory(result)
    return result


async def lookup_accounts_inventory(
    raw_accounts: list[dict[str, Any]],
    session: AsyncSession | None = None,
    refresh: bool = False,
    jobs: int | None = None,
) -> list[KimiDeployResult]:
    accounts = await prepare_accounts(raw_accounts, session)
    if refresh:
        from app.services.azure_inventory_cache import drop_azure_inventory
        from app.services.kimi_newapi import invalidate_kimi_pool_cache

        invalidate_kimi_pool_cache()
        for account in accounts:
            await drop_azure_inventory(account.get("AZURE_SUBSCRIPTION_ID"), account.get("account_name"))
    results = await gather_batched(
        [lookup_account_inventory(account) for account in accounts],
        batch_size=jobs,
    )
    if session is not None:
        from app.repositories.account_repository import AccountRepository
        from app.services.kimi_newapi import attach_kimi_newapi_status

        await attach_kimi_newapi_status(session, results, accounts)
        repo = AccountRepository(session)
        portal_rows = await repo.list_all()
        for result, account in zip(results, accounts, strict=True):
            if not result.owner_tag and account.get("person_associated"):
                result.owner_tag = account["person_associated"]
            if result.owner_tag and result.deployed_at:
                continue
            sub = (result.subscription_id or account.get("AZURE_SUBSCRIPTION_ID") or "").strip()
            resource = (result.account_name or account.get("account_name") or "").strip()
            if not sub or not resource:
                continue
            wanted_res = resource.lower()
            for portal in portal_rows:
                if not _same_subscription(portal.subscription_id, sub):
                    continue
                if (portal.resource_name or "").strip().lower() != wanted_res:
                    continue
                if not result.owner_tag and portal.owner_tag:
                    result.owner_tag = portal.owner_tag
                if result.ok and not result.deployed_at and portal.created_at:
                    result.deployed_at = portal.created_at
                break
    return results


def _copy_deploy_outputs(accounts: list[dict[str, str]], raw_results: list[dict[str, Any]]) -> None:
    """Keep Foundry names/keys on the account dict so NewAPI attach does not depend on a DB flush."""
    for account, raw in zip(accounts, raw_results, strict=True):
        if not isinstance(raw, dict):
            continue
        for src, dest in (
            ("account_name", "account_name"),
            ("resource_group", "resource_group"),
            ("azure_openai_endpoint", "azure_openai_endpoint"),
            ("deployment_name", "deployment_name"),
            ("subscription_id", "AZURE_SUBSCRIPTION_ID"),
        ):
            value = str(raw.get(src) or "").strip()
            if value and not str(account.get(dest) or "").strip():
                account[dest] = value
        for key in ("api_key", "key1", "Key1", "key2", "Key2"):
            secret = str(raw.get(key) or "").strip()
            if secret:
                account["api_key"] = secret
                break


def _merge_credits(result: KimiDeployResult, credits: KimiCreditSnapshot) -> KimiDeployResult:
    result.credits_limit = credits.credits_limit
    result.credits_remaining = credits.credits_remaining
    result.credits_used = credits.credits_used
    result.credits_currency = credits.credits_currency
    result.credits_label = credits.credits_label
    result.credits_available = credits.credits_available
    if not result.subscription_id:
        result.subscription_id = credits.subscription_id
    return result


def _to_result(raw: dict[str, Any]) -> KimiDeployResult:
    quota_id = _quota_id_from_raw(raw)
    result = KimiDeployResult(
        ok=bool(raw.get("ok")),
        name=raw.get("name"),
        email=raw.get("email"),
        azure_openai_endpoint=_as_openai_endpoint(raw.get("azure_openai_endpoint")),
        deployment_name=raw.get("deployment_name"),
        model=raw.get("model"),
        sku=raw.get("sku"),
        tpm=raw.get("tpm"),
        rpm=raw.get("rpm"),
        capacity=raw.get("capacity"),
        quota_limit=raw.get("quota_limit"),
        tpm_available=raw.get("tpm_available"),
        rpm_available=raw.get("rpm_available"),
        tpm_upgrade_available=bool(raw.get("tpm_upgrade_available")),
        quota_id=quota_id,
        account_tier=normalize_quota_tier_name(raw.get("account_tier")),
        account_tier_available=normalize_quota_tier_name(raw.get("account_tier_available")),
        quota_tier_upgrade_available=bool(raw.get("quota_tier_upgrade_available")),
        region=raw.get("region"),
        account_name=raw.get("account_name"),
        resource_group=raw.get("resource_group"),
        subscription_id=raw.get("subscription_id"),
        subscription_name=raw.get("subscription_name"),
        credits_limit=raw.get("credits_limit"),
        credits_remaining=raw.get("credits_remaining"),
        credits_used=raw.get("credits_used"),
        credits_currency=raw.get("credits_currency"),
        credits_label=raw.get("credits_label"),
        credits_available=bool(raw.get("credits_available")),
        error=raw.get("error"),
        owner_tag=raw.get("owner_tag") or raw.get("person_associated"),
        rai_policy_name=raw.get("rai_policy_name"),
        deployed_at=_parse_iso_dt(raw.get("deployed_at") or raw.get("created_at")),
    )
    if result.ok and result.deployed_at is None:
        result.deployed_at = datetime.now(timezone.utc)
    if result.tpm_available is None and result.quota_limit is not None:
        used = raw.get("quota_used_by_others") or 0
        try:
            used_by_others = int(used)
        except (TypeError, ValueError):
            used_by_others = 0
        attach_quota_fields(result, result.quota_limit, used_by_others)
    return result


def _to_secrets_row(raw: dict[str, Any]) -> KimiSecretsRow:
    return KimiSecretsRow(
        ok=bool(raw.get("ok")),
        name=raw.get("name"),
        account_holder=raw.get("account_holder") or raw.get("email"),
        AZURE_TENANT_ID=raw.get("AZURE_TENANT_ID"),
        AZURE_CLIENT_ID=raw.get("AZURE_CLIENT_ID"),
        AZURE_CLIENT_SECRET=None,
        AZURE_SUBSCRIPTION_ID=raw.get("AZURE_SUBSCRIPTION_ID"),
        subscription_name=raw.get("subscription_name"),
        error=raw.get("error"),
    )


def _secrets_public(record: dict[str, Any]) -> dict[str, Any]:
    module = load_deploy_module()
    if hasattr(module, "secrets_row"):
        return module.secrets_row(record)
    return {
        "name": record.get("name"),
        "account_holder": record.get("account_holder") or "",
        "AZURE_TENANT_ID": record.get("AZURE_TENANT_ID"),
        "AZURE_CLIENT_ID": record.get("AZURE_CLIENT_ID"),
        "AZURE_CLIENT_SECRET": record.get("AZURE_CLIENT_SECRET"),
        "AZURE_SUBSCRIPTION_ID": record.get("AZURE_SUBSCRIPTION_ID"),
        "subscription_name": record.get("subscription_name") or "",
    }


def _job_workers(jobs: int, count: int) -> int:
    return min(max(1, jobs), max(1, count), DEPLOY_JOBS_MAX)


async def hydrate_group_tags(
    accounts: list[dict[str, str]], session: AsyncSession | None
) -> None:
    """Stamp each payload with its Join group before the deploy script runs.

    The script picks the Azure stack suffix from group_tag and has no database
    of its own, so a payload that omits the group -- every deploy started from
    the Deploy K3 page -- would otherwise build SB-named resources for a VCS
    account while NewAPI named its channel cs-proxy-N.
    """
    for account in accounts:
        account["group_tag"] = await resolve_group_for_resource(
            session,
            account.get("group_tag"),
            account.get("AZURE_SUBSCRIPTION_ID") or "",
            account.get("account_name") or "",
        )


async def deploy_accounts(
    raw_accounts: list[dict[str, Any]],
    jobs: int,
    session: AsyncSession | None = None,
    new_api_priority: int = 10,
    new_api_weight: int = 1,
    on_progress: ProgressFn | None = None,
    persist_principals: bool = True,
) -> list[KimiDeployResult]:
    status = deploy_status()
    if not status.ready:
        raise KimiDeployError(status.message)

    accounts = await prepare_accounts(raw_accounts, session, persist=persist_principals)
    await hydrate_group_tags(accounts, session)
    await _refuse_banned_payloads(session, accounts)
    module = load_deploy_module()
    workers = _job_workers(jobs, len(accounts))
    logger.info("Kimi K3 deploy started for %s account(s), jobs=%s", len(accounts), workers)
    if on_progress is not None:
        await on_progress({"type": "start", "total": len(accounts), "phase": "azure", "message": "Deploying Azure stacks in parallel"})

    sem = asyncio.Semaphore(workers)
    finished = 0
    progress_lock = asyncio.Lock()
    persist_lock = asyncio.Lock()
    portal_service = None
    persist_foundry_api_keys = None
    if session is not None:
        from app.core.crypto import get_secret_box
        from app.repositories.account_repository import AccountRepository
        from app.services.account_service import AccountService
        from app.services.openai_key_store import persist_foundry_api_keys as _persist_keys

        persist_foundry_api_keys = _persist_keys
        portal_service = AccountService(AccountRepository(session), get_secret_box())

    async def persist_one(account: dict[str, str], raw: dict[str, Any], result: KimiDeployResult) -> None:
        if session is None or not result.ok:
            return
        async with persist_lock:
            row = dict(raw)
            if account.get("person_associated"):
                row["person_associated"] = account["person_associated"]
            if persist_foundry_api_keys is not None:
                try:
                    await persist_foundry_api_keys(session, [row])
                except Exception:
                    logger.exception("Could not store Foundry API keys after deploy")
            if portal_service is None:
                return
            if not result.account_name:
                raw["ok"] = False
                raw["error"] = "K3 deploy did not return an account name. Retry deploy."
                result.ok = False
                result.error = raw["error"]
                return
            try:
                await portal_service.upsert_from_kimi_deploy(
                    payload=account,
                    resource_name=result.account_name,
                    resource_group=result.resource_group or "",
                    endpoint=result.azure_openai_endpoint or "",
                    location=result.region or "",
                    owner_tag=result.owner_tag,
                    credits_limit=result.credits_limit,
                    credits_remaining=result.credits_remaining,
                    credits_used=result.credits_used,
                    credits_currency=result.credits_currency,
                    credits_label=result.credits_label,
                    deployment_name=result.deployment_name,
                )
            except Exception as exc:
                logger.exception("Could not create portal account after Kimi deploy for %s", result.account_name)
                raw["ok"] = False
                raw["error"] = (
                    "K3 is up in Azure but the portal could not store the account. Retry deploy. " + str(exc)
                )[-400:]
                result.ok = False
                result.error = raw["error"]
                return
            from app.services.service_principal_store import persist_service_principals

            payload = dict(account)
            if result.email:
                payload["account_holder"] = result.email
                payload["email"] = result.email
            try:
                await persist_service_principals(session, [payload], elevated_access=True)
            except Exception:
                logger.exception("Could not store Deploy K3 identity for %s", result.account_name)

    async def run_one(index: int, account: dict[str, str]) -> dict[str, Any]:
        nonlocal finished
        async with sem:
            raw = await asyncio.to_thread(_safe_deploy, module, account)
        result = _to_result(raw)
        if account.get("person_associated"):
            result.owner_tag = account["person_associated"]
        result.name = result.name or account.get("name")
        result.email = result.email or account.get("account_holder")
        await persist_one(account, raw, result)
        async with progress_lock:
            finished += 1
            done = finished
        if on_progress is not None:
            await on_progress(
                {
                    "type": "account",
                    "index": index,
                    "done": done,
                    "total": len(accounts),
                    "phase": "azure",
                    "result": result.model_dump(mode="json"),
                }
            )
        return raw

    raw_results, credit_results = await asyncio.gather(
        asyncio.gather(*[run_one(index, account) for index, account in enumerate(accounts)]),
        gather_batched([_fetch_account_credits(account) for account in accounts]),
    )
    results = [_merge_credits(_to_result(item), credits) for item, credits in zip(raw_results, credit_results, strict=True)]
    _copy_deploy_outputs(accounts, raw_results)
    for result, account in zip(results, accounts, strict=True):
        if account.get("person_associated"):
            result.owner_tag = account["person_associated"]
        result.name = result.name or account.get("name")
        result.email = result.email or account.get("account_holder")
        await store_azure_inventory(result)
        if portal_service is None or not result.ok or not result.account_name or not result.credits_available:
            continue
        try:
            await portal_service.upsert_from_kimi_deploy(
                payload=account,
                resource_name=result.account_name,
                resource_group=result.resource_group or "",
                endpoint=result.azure_openai_endpoint or "",
                location=result.region or "",
                owner_tag=result.owner_tag,
                credits_limit=result.credits_limit,
                credits_remaining=result.credits_remaining,
                credits_used=result.credits_used,
                credits_currency=result.credits_currency,
                credits_label=result.credits_label,
                deployment_name=result.deployment_name,
            )
        except Exception:
            logger.exception("Could not update portal credits after Kimi deploy for %s", result.account_name)
    if session is not None:
        from app.services.kimi_newapi import ensure_kimi_newapi_channels

        if on_progress is not None:
            await on_progress({"type": "phase", "phase": "newapi", "message": "Adding O1 NewAPI channels", "total": len(accounts)})
        try:
            await ensure_kimi_newapi_channels(
                session,
                results,
                accounts,
                priority=new_api_priority,
                weight=new_api_weight,
                only_ok=True,
            )
        except Exception:
            logger.exception("Could not add NewAPI channels after Kimi deploy")
            for result in results:
                if result.ok and not result.new_api_present and not result.new_api_error:
                    result.new_api_error = "Could not add NewAPI channel."
    from app.services.google_sheet_inventory import sync_deploy_results

    await sync_deploy_results(results)
    return results


async def add_kimi_newapi_channels(
    raw_accounts: list[dict[str, Any]],
    session: AsyncSession,
    *,
    priority: int = 10,
    weight: int = 1,
) -> list[KimiDeployResult]:
    accounts = await prepare_accounts(raw_accounts, session)
    await _refuse_banned_payloads(session, accounts)
    results = await lookup_accounts_inventory(accounts, session)
    for result, account in zip(results, accounts, strict=True):
        if not result.account_name and account.get("account_name"):
            result.account_name = account["account_name"]
        if not result.azure_openai_endpoint and account.get("azure_openai_endpoint"):
            result.azure_openai_endpoint = account["azure_openai_endpoint"]
        if not result.resource_group and account.get("resource_group"):
            result.resource_group = account["resource_group"]
        if account.get("person_associated"):
            result.owner_tag = account["person_associated"]
    from app.services.kimi_newapi import ensure_kimi_newapi_channels

    await ensure_kimi_newapi_channels(
        session,
        results,
        accounts,
        priority=priority,
        weight=weight,
        only_ok=False,
    )
    from app.services.google_sheet_inventory import sync_deploy_results

    await sync_deploy_results(results)
    return results


async def regenerate_accounts(
    raw_accounts: list[dict[str, Any]],
    jobs: int,
    session: AsyncSession | None = None,
) -> list[KimiSecretsRow]:
    status = deploy_status()
    if not status.ready:
        raise KimiDeployError(status.message)

    accounts = await prepare_accounts(raw_accounts, session)
    module = load_deploy_module()
    workers = _job_workers(jobs, len(accounts))
    logger.info("Kimi K3 key regen started for %s account(s), jobs=%s", len(accounts), workers)

    sem = asyncio.Semaphore(workers)

    async def run_one(account: dict[str, str]) -> dict[str, Any]:
        async with sem:
            return await asyncio.to_thread(_safe_regenerate, module, account)

    raw_results = await asyncio.gather(*[run_one(account) for account in accounts])
    if session is not None:
        from app.services.service_principal_store import persist_service_principals

        rotated: list[dict[str, str]] = []
        for item, account in zip(raw_results, accounts, strict=True):
            secret = item.get("AZURE_CLIENT_SECRET") if isinstance(item, dict) else None
            if item.get("ok") and secret:
                row = dict(account)
                row["AZURE_CLIENT_SECRET"] = str(secret)
                rotated.append(row)
        if rotated:
            try:
                await persist_service_principals(session, rotated, elevated_access=True)
            except Exception:
                logger.exception("Could not store rotated service principal secrets")
    for account in accounts:
        await drop_azure_inventory(account.get("AZURE_SUBSCRIPTION_ID"), account.get("account_name"))
    return [_to_secrets_row(item) for item in raw_results]


async def delete_accounts(
    raw_accounts: list[dict[str, Any]],
    jobs: int,
    session: AsyncSession | None = None,
) -> list[KimiDeleteResult]:
    status = deploy_status()
    if not status.ready:
        raise KimiDeployError(status.message)

    accounts = await prepare_accounts(raw_accounts, session)
    module = load_deploy_module()
    workers = _job_workers(jobs, len(accounts))
    logger.info("Kimi K3 undeploy started for %s account(s), jobs=%s", len(accounts), workers)

    sem = asyncio.Semaphore(workers)

    async def run_one(account: dict[str, str]) -> dict[str, Any]:
        async with sem:
            return await asyncio.to_thread(_safe_delete, module, account)

    raw_results = await asyncio.gather(*[run_one(account) for account in accounts])
    results = [_to_delete_result(item) for item in raw_results]
    from app.services.service_principal_store import drop_stored_principal

    for account, result in zip(accounts, results, strict=True):
        sub = account.get("AZURE_SUBSCRIPTION_ID") or result.subscription_id
        await drop_azure_inventory(sub, account.get("account_name"))
        if result.account_name:
            await drop_azure_inventory(result.subscription_id or sub, result.account_name)
        if result.ok and session is not None:
            await drop_stored_principal(session, sub)
        if result.ok:
            from app.services.kimi_capacity import set_host_live
            from app.services.owner_tag import resource_key

            host = resource_key(account.get("account_name")) or resource_key(result.account_name)
            if host:
                await set_host_live(host, False)
        if result.ok:
            from app.services.google_sheet_inventory import mark_deleted_inventory

            await mark_deleted_inventory(
                endpoint=account.get("azure_openai_endpoint"),
                resource_name=account.get("account_name") or result.account_name,
                proxy_name=account.get("new_api_name"),
            )
    return results


async def apply_content_filters(
    raw_accounts: list[dict[str, Any]],
    jobs: int,
    session: AsyncSession | None = None,
) -> list[KimiContentFilterResult]:
    status = deploy_status()
    if not status.ready:
        raise KimiDeployError(status.message)

    accounts = await prepare_accounts(raw_accounts, session)
    module = load_deploy_module()
    if not hasattr(module, "apply_content_filter_one"):
        raise KimiDeployError("Deploy script is missing apply_content_filter_one.")
    workers = _job_workers(jobs, len(accounts))
    logger.info("Kimi content filter started for %s account(s), jobs=%s", len(accounts), workers)

    sem = asyncio.Semaphore(workers)

    async def run_one(account: dict[str, str]) -> dict[str, Any]:
        async with sem:
            return await asyncio.to_thread(_safe_apply_content_filter, module, account)

    raw_results = await asyncio.gather(*[run_one(account) for account in accounts])
    return [
        KimiContentFilterResult(
            ok=bool(item.get("ok")),
            name=item.get("name"),
            account_name=item.get("account_name"),
            resource_group=item.get("resource_group"),
            subscription_id=item.get("subscription_id"),
            subscription_name=item.get("subscription_name"),
            deployment_name=item.get("deployment_name"),
            rai_policy_name=item.get("rai_policy_name"),
            previous_rai_policy_name=item.get("previous_rai_policy_name"),
            message=item.get("message"),
            error=item.get("error"),
        )
        for item in raw_results
    ]


def _safe_scale_quota(module: ModuleType, account: dict[str, str]) -> dict[str, Any]:
    name = account.get("name") or account.get("account_holder") or "account"
    try:
        result = module.scale_kimi_one(account)
        if isinstance(result, dict):
            result.setdefault("ok", True)
            return result
        return {"ok": False, "name": name, "error": "TPM upgrade returned an unexpected result."}
    except Exception as exc:  # noqa: BLE001
        error = _scrub_secret(str(exc), account.get("AZURE_CLIENT_SECRET") or "")
        logger.warning("Kimi TPM/RPM scale failed for %s: %s", name, error[-300:])
        return {"ok": False, "name": name, "error": error}


async def scale_accounts(
    raw_accounts: list[dict[str, Any]],
    jobs: int,
    session: AsyncSession | None = None,
) -> list[KimiDeployResult]:
    status = deploy_status()
    if not status.ready:
        raise KimiDeployError(status.message)

    accounts = await prepare_accounts(raw_accounts, session)
    await _refuse_banned_payloads(session, accounts)
    module = load_deploy_module()
    if not hasattr(module, "scale_kimi_one"):
        raise KimiDeployError("Deploy script is missing scale_kimi_one.")
    workers = _job_workers(jobs, len(accounts))
    logger.info("Kimi TPM/RPM scale started for %s account(s), jobs=%s", len(accounts), workers)

    async def run_one(account: dict[str, str]) -> dict[str, Any]:
        return await asyncio.to_thread(_safe_scale_quota, module, account)

    raw_results = await gather_batched(
        [run_one(account) for account in accounts],
        batch_size=workers,
    )
    scaled: list[KimiDeployResult] = []
    for account, raw in zip(accounts, raw_results, strict=True):
        await drop_azure_inventory(account.get("AZURE_SUBSCRIPTION_ID"), account.get("account_name"))
        if not raw.get("ok"):
            result = _to_result(raw)
            result.name = result.name or account.get("name")
            result.email = email_or_none(account.get("account_holder")) or result.email
            scaled.append(result)
            continue
        inventory = await lookup_account_inventory(account)
        target = raw.get("rpm") if raw.get("rpm") is not None else inventory.rpm_available
        if raw.get("tpm") is not None:
            inventory.tpm = raw.get("tpm")
        if raw.get("rpm") is not None:
            inventory.rpm = raw.get("rpm")
        if raw.get("capacity") is not None:
            inventory.capacity = raw.get("capacity")
        if inventory.quota_limit is not None and target is not None:
            try:
                used = max(int(inventory.quota_limit) - int(target), 0)
            except (TypeError, ValueError):
                used = 0
            attach_quota_fields(inventory, inventory.quota_limit, used)
        inventory.error = None
        scaled.append(inventory)
        await store_azure_inventory(inventory)
    if session is not None:
        from app.services.kimi_newapi import attach_kimi_newapi_status

        await attach_kimi_newapi_status(session, scaled, accounts)
    from app.services.google_sheet_inventory import sync_deploy_results

    await sync_deploy_results([item for item in scaled if item.ok])
    return scaled


def _run_bootstrap(name: str, email: str) -> dict[str, Any]:
    module = load_deploy_module()
    with tempfile.NamedTemporaryFile(prefix=f"kimi-{name}-", suffix=".json", delete=False) as handle:
        path = Path(handle.name)
    try:
        record = module.bootstrap(name, email, path)
        return _secrets_public(record)
    finally:
        path.unlink(missing_ok=True)


async def bootstrap_account(name: str, email: str, session: AsyncSession | None = None) -> KimiSecretsRow:
    status = deploy_status()
    if not status.can_bootstrap:
        raise KimiDeployError(status.bootstrap_message or "Owner user `az login` is required to generate keys.")
    slug = "".join(ch if ch.isalnum() or ch in "-_" else "" for ch in name.strip())[:40]
    if not slug:
        raise KimiDeployError("Name must include letters or numbers.")
    logger.info("Kimi K3 bootstrap started for %s", slug)
    record = await asyncio.to_thread(_run_bootstrap, slug, email.strip())
    if session is not None:
        from app.services.service_principal_store import persist_service_principals

        await persist_service_principals(session, [record], elevated_access=True)
    record["ok"] = True
    return _to_secrets_row(record)


_KEYS_API = "2023-05-01"
_TEST_PROMPT = "Reply with exactly the single word pong."
_TEST_MESSAGES = [{"role": "user", "content": _TEST_PROMPT}]
_COGNITIVE_SCOPE = "https://cognitiveservices.azure.com/.default"


def _scrub_secret(text: str, *secrets: str) -> str:
    out = text
    for secret in secrets:
        if secret and len(secret) > 6 and secret in out:
            out = out.replace(secret, "***")
    return out[-500:]


def _extract_reply(body: dict[str, Any]) -> str:
    if not isinstance(body, dict):
        return ""
    choices = body.get("choices") or []
    if choices:
        message = choices[0].get("message") or {}
        content = message.get("content")
        if isinstance(content, str) and content.strip():
            return content.strip()[:280]
        if isinstance(content, list):
            parts: list[str] = []
            for part in content:
                if isinstance(part, str):
                    parts.append(part)
                elif isinstance(part, dict) and part.get("text"):
                    parts.append(str(part["text"]))
            joined = "".join(parts).strip()
            if joined:
                return joined[:280]
        for key in ("reasoning_content", "refusal"):
            value = message.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()[:280]
        text = choices[0].get("text")
        if isinstance(text, str) and text.strip():
            return text.strip()[:280]
    output = body.get("output_text")
    if isinstance(output, str) and output.strip():
        return output.strip()[:280]
    return ""


def _unique_urls(urls: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for url in urls:
        cleaned = (url or "").rstrip("/")
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    return out


async def _data_plane_token(credentials: ProviderCredentials) -> str:
    try:
        return await AzureTokenProvider().get_token(credentials, scope=_COGNITIVE_SCOPE)
    except Exception:  # noqa: BLE001
        logger.info("Cognitive Services data-plane token failed", exc_info=True)
        return ""


def _auth_headers(api_key: str, aad_token: str) -> list[dict[str, str]]:
    headers: list[dict[str, str]] = []
    if api_key:
        headers.append({"api-key": api_key, "Content-Type": "application/json"})
    if aad_token:
        headers.append({"Authorization": f"Bearer {aad_token}", "Content-Type": "application/json"})
    return headers


def _chat_urls(base: str, deployment: str) -> list[str]:
    return [
        f"{base}/openai/deployments/{deployment}/chat/completions?api-version=2024-10-21",
        f"{base}/models/chat/completions?api-version=2024-05-01-preview",
    ]


def _chat_bodies(deployment: str) -> list[dict[str, Any]]:
    return [
        {"messages": _TEST_MESSAGES, "max_tokens": 32, "temperature": 0},
        {"model": deployment, "messages": _TEST_MESSAGES, "max_tokens": 32, "temperature": 0},
        {"messages": _TEST_MESSAGES, "max_completion_tokens": 32, "temperature": 0},
    ]


async def _post_chat(url: str, headers: dict[str, str], body: dict[str, Any]) -> tuple[int, dict[str, Any], str, int]:
    started = time.perf_counter()
    async with httpx.AsyncClient(timeout=httpx.Timeout(90.0, connect=15.0)) as client:
        response = await client.post(url, headers=headers, json=body)
    latency_ms = int((time.perf_counter() - started) * 1000)
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    text = response.text or ""
    return response.status_code, payload, text, latency_ms


async def test_account_model(
    account: dict[str, str],
    collected_keys: list[dict[str, Any]] | None = None,
) -> KimiTestResult:
    name = account.get("name") or account.get("account_holder") or "account"
    client_secret = account.get("AZURE_CLIENT_SECRET") or ""
    account_name = account.get("account_name") or ""
    resource_group = account.get("resource_group") or ""
    endpoint = (account.get("azure_openai_endpoint") or "").rstrip("/")
    deployment = account.get("deployment_name") or "FW-Kimi-K3"
    subscription_id = account.get("AZURE_SUBSCRIPTION_ID") or ""

    if not account_name or not resource_group or not endpoint:
        stack = await _find_kimi_stack(account)
        if not stack.ok:
            return KimiTestResult(
                ok=False,
                name=name,
                error=stack.error or "No FW-Kimi-K3 deployed on this subscription.",
            )
        account_name = stack.account_name or account_name
        resource_group = stack.resource_group or resource_group
        endpoint = (stack.azure_openai_endpoint or endpoint or "").rstrip("/")
        deployment = stack.deployment_name or deployment
        subscription_id = stack.subscription_id or subscription_id

    if not account_name or not resource_group or not subscription_id:
        return KimiTestResult(ok=False, name=name, error="Missing Foundry account or resource group to test.")

    credentials = ProviderCredentials(
        tenant_id=account["AZURE_TENANT_ID"],
        client_id=account["AZURE_CLIENT_ID"],
        client_secret=account["AZURE_CLIENT_SECRET"],
        subscription_id=subscription_id,
    )
    arm = AzureArmClient(AzureTokenProvider())
    resource_id = (
        f"/subscriptions/{subscription_id}/resourceGroups/{resource_group}"
        f"/providers/Microsoft.CognitiveServices/accounts/{account_name}"
    )

    api_key = ""
    extra_endpoints: list[str] = []
    try:
        keys = await arm.post(credentials, f"{resource_id}/listKeys", json={}, params={"api-version": _KEYS_API})
        api_key = str(keys.get("key1") or keys.get("Key1") or keys.get("key2") or keys.get("Key2") or "")
    except AzureApiError as exc:
        logger.info("listKeys failed for %s: %s", account_name, str(exc)[-200:])
    try:
        detail = await arm.get(credentials, resource_id, params={"api-version": _KEYS_API})
        props = detail.get("properties") or {}
        if not endpoint:
            endpoint = str(props.get("endpoint") or "").rstrip("/")
        endpoints = props.get("endpoints") or {}
        if isinstance(endpoints, dict):
            for key in ("OpenAI Language Model Instance API", "Azure AI Model Inference API", "AI Foundry API"):
                value = endpoints.get(key)
                if isinstance(value, str) and value.strip():
                    extra_endpoints.append(value.rstrip("/"))
    except AzureApiError:
        pass

    bases = _unique_urls(
        [
            _as_openai_endpoint(endpoint) or "",
            *[ _as_openai_endpoint(item) or item for item in extra_endpoints ],
            endpoint,
            *extra_endpoints,
        ]
    )
    if collected_keys is not None and api_key and subscription_id and account_name:
        collected_keys.append(
            {
                "api_key": api_key,
                "subscription_id": subscription_id,
                "resource_name": account_name,
                "resource_group": resource_group,
                "endpoint": _as_openai_endpoint(endpoint) or (bases[0] if bases else endpoint),
                "deployment_name": deployment,
            }
        )
    if not bases:
        return KimiTestResult(
            ok=False,
            name=name,
            account_name=account_name,
            deployment_name=deployment,
            error="Could not resolve the model endpoint.",
        )

    aad_token = await _data_plane_token(credentials)
    headers_list = _auth_headers(api_key, aad_token)
    if not headers_list:
        return KimiTestResult(
            ok=False,
            name=name,
            account_name=account_name,
            deployment_name=deployment,
            endpoint=bases[0],
            error="Could not get an API key or data-plane token to call the model.",
        )

    last_error = "Model did not respond."
    for base in bases:
        unreachable = False
        for url in _chat_urls(base, deployment):
            not_found = False
            for headers in headers_list:
                for body in _chat_bodies(deployment):
                    try:
                        status, payload, text, latency_ms = await _post_chat(url, headers, body)
                    except httpx.RequestError as exc:
                        last_error = f"Could not reach the model endpoint ({exc.__class__.__name__})."
                        unreachable = True
                        break
                    if status == 200:
                        reply = _extract_reply(payload) or "(empty reply)"
                        return KimiTestResult(
                            ok=True,
                            name=name,
                            account_name=account_name,
                            deployment_name=deployment,
                            endpoint=base,
                            latency_ms=latency_ms,
                            reply=reply,
                        )
                    message = ""
                    if isinstance(payload.get("error"), dict):
                        message = str(payload["error"].get("message") or "")
                    message = message or text[:400] or f"HTTP {status}"
                    last_error = _scrub_secret(f"HTTP {status}: {message}", api_key, client_secret, aad_token)
                    if status in {401, 403}:
                        break
                    if status == 404:
                        not_found = True
                        break
                    if status == 429:
                        return KimiTestResult(
                            ok=False,
                            name=name,
                            account_name=account_name,
                            deployment_name=deployment,
                            endpoint=base,
                            error=last_error,
                        )
                if unreachable or not_found:
                    break
            if unreachable or not_found:
                break
        if unreachable:
            continue
    return KimiTestResult(
        ok=False,
        name=name,
        account_name=account_name,
        deployment_name=deployment,
        endpoint=bases[0],
        error=last_error,
    )


async def test_accounts(
    raw_accounts: list[dict[str, Any]],
    session: AsyncSession | None = None,
) -> list[KimiTestResult]:
    accounts = await prepare_accounts(raw_accounts, session)
    collected_keys: list[dict[str, Any]] = []
    results = await gather_batched([test_account_model(account, collected_keys) for account in accounts])
    if session is not None and collected_keys:
        from app.services.openai_key_store import persist_foundry_api_keys

        try:
            await persist_foundry_api_keys(session, _with_person(collected_keys, accounts))
        except Exception:
            logger.exception("Could not store Foundry API keys after model test")
    return results
