"""Decide which Foundry stack a subscription can take.

The GPT stack is the eleven models used on the portal. When every one of them
has quota in a region, that stack is chosen. Otherwise FW-Kimi-K3 is chosen
in the first region that has it, and only then Kimi-K3.1-Pro.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.services.gpt_catalog import plan_model

PORTAL_GPT_MODELS: tuple[str, ...] = (
    "gpt-5.5",
    "gpt-5.6-sol",
    "gpt-5.6-terra",
    "gpt-5.6-luna",
    "gpt-6-astra",
    "gpt-6-sol",
    "gpt-6-luna",
    "gpt-6.1-sol",
    "gpt-6.2-astra",
    "gpt-6.2-sol",
    "gpt-6.3-astra",
)
KIMI_FALLBACK: tuple[str, ...] = ("FW-Kimi-K3", "Kimi-K3.1-Pro")
OFFERED_MODELS: tuple[str, ...] = PORTAL_GPT_MODELS + KIMI_FALLBACK
REGION_ORDER: tuple[str, ...] = ("eastus", "eastus2", "northcentralus")
# Fireworks rejects a 216000-unit put, and 100000 was flagged as unusual activity.
FIREWORKS_CAPACITY_CEILING = 50_000


@dataclass(frozen=True)
class StackChoice:
    kind: str
    region: str
    models: tuple[str, ...]
    reason: str


def select_model(items: list[dict], name: str) -> dict | None:
    """Latest default catalog row for `name`, with SKUs merged across duplicates."""
    matches: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        model = item.get("model")
        if isinstance(model, dict) and str(model.get("name") or "") == name:
            matches.append(model)
    if not matches:
        return None
    base = dict(
        max(matches, key=lambda model: (bool(model.get("isDefaultVersion")), str(model.get("version") or "")))
    )
    skus: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for model in matches:
        for sku in model.get("skus") or []:
            if not isinstance(sku, dict):
                continue
            key = (str(sku.get("name") or ""), str(sku.get("usageName") or ""))
            if key in seen:
                continue
            seen.add(key)
            skus.append(sku)
    base["skus"] = skus
    return base


def plan_named(catalog: list[dict], usages: Any, name: str, existing: dict | None = None) -> dict[str, Any]:
    model = select_model(catalog, name)
    plan = plan_model(model, usages, existing)
    if model:
        plan["format"] = str(model.get("format") or "OpenAI")
    if str(plan.get("format") or "").lower() == "fireworks" or name.startswith("FW-"):
        capacity = int(plan.get("capacity") or 0)
        if capacity > FIREWORKS_CAPACITY_CEILING:
            plan["tpm"] = int(plan.get("tpm") or 0) * FIREWORKS_CAPACITY_CEILING // capacity
            plan["rpm"] = int(plan.get("rpm") or 0) * FIREWORKS_CAPACITY_CEILING // capacity
            plan["capacity"] = FIREWORKS_CAPACITY_CEILING
    return plan


def stack_attempts(snapshots: list[tuple[str, list[dict], Any]]) -> list[StackChoice]:
    """GPT first, then FW-Kimi-K3, then Kimi-K3.1-Pro. Each Kimi model uses the first region that has it."""
    by_region = {region: (catalog, usages) for region, catalog, usages in snapshots}
    attempts: list[StackChoice] = []
    for region in REGION_ORDER:
        pair = by_region.get(region)
        if pair is None:
            continue
        catalog, usages = pair
        plans = [plan_named(catalog, usages, name) for name in PORTAL_GPT_MODELS]
        if plans and all(plan.get("available") for plan in plans):
            attempts.append(StackChoice("gpt", region, PORTAL_GPT_MODELS, f"Full GPT quota in {region}."))
            break
    for name in KIMI_FALLBACK:
        for region in REGION_ORDER:
            pair = by_region.get(region)
            if pair is None:
                continue
            catalog, usages = pair
            plan = plan_named(catalog, usages, name)
            if plan.get("available"):
                attempts.append(StackChoice("kimi", region, (name,), f"{name} quota in {region}."))
                break
    return attempts


def prefer_incubation_region(
    snapshots: list[tuple[str, list[dict], Any]],
    attempts: list[StackChoice],
    region: str | None,
) -> list[StackChoice]:
    """Keep an incubating resource when that region can take the same stack."""
    wanted = (region or "").replace(" ", "").lower()
    if not wanted or not attempts:
        return attempts
    by_region = {name: (catalog, usages) for name, catalog, usages in snapshots}
    pair = by_region.get(wanted)
    if pair is None:
        return attempts
    catalog, usages = pair
    preferred: list[StackChoice] = []
    first = attempts[0]
    if first.kind == "gpt":
        plans = [plan_named(catalog, usages, name) for name in PORTAL_GPT_MODELS]
        if plans and all(plan.get("available") for plan in plans):
            preferred.append(StackChoice("gpt", wanted, PORTAL_GPT_MODELS, f"Full GPT quota in {wanted}."))
    elif first.kind == "kimi" and first.models:
        plan = plan_named(catalog, usages, first.models[0])
        if plan.get("available"):
            preferred.append(StackChoice("kimi", wanted, first.models, f"{first.models[0]} quota in {wanted}."))
    seen = {(item.kind, item.region, item.models) for item in preferred}
    for choice in attempts:
        key = (choice.kind, choice.region, choice.models)
        if key not in seen:
            preferred.append(choice)
            seen.add(key)
    return preferred
