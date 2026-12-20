import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.services.gpt_catalog import (
    GPT_61_CHANNEL_PREFIX,
    GPT_61_CHANNEL_TAG,
    GPT_61_SOL,
    GPT_CHANNEL_GROUP,
    GPT_GROUP_PATCHES,
    GPT_MODEL_NAMES,
    GPT_PARAM_OVERRIDE,
    GPT_PRICE_PATCHES,
    index_existing_deployments,
    merge_model_list,
    merge_price_maps,
    next_channel_name,
    next_gpt_channel_name,
    plan_model,
    resolve_requested_models,
    select_catalog_model,
)
from app.runtime import AZURE_SYNC_CONCURRENCY
from app.services.gpt_deploy_service import (
    _unique_ids,
    bulk_workers,
    desired_channel_status,
    account_sort_key,
    deployed_models_to_raise,
    deployment_needs_raise,
    eligibility_error,
    family_channels_by_host,
    gpt_channels_by_host,
    gpt_deployed_hosts,
    hosts_serving_model,
    kimi_k3_live,
    match_gpt_channel,
    match_named_channel,
    models_for_tier,
    raise_deployed_gpt,
)
from app.services.new_api_service import _portal_quota, channels_matching_account


def _model(name="gpt-5.5", version="2026-04-24", default=True):
    return {
        "format": "OpenAI",
        "name": name,
        "version": version,
        "isDefaultVersion": default,
        "skus": [
            {
                "name": "GlobalStandard",
                "usageName": f"OpenAI.GlobalStandard.{name}",
                "capacity": {"maximum": 1_000_000},
                "rateLimits": [
                    {"key": "request", "renewalPeriod": 60, "count": 1},
                    {"key": "token", "renewalPeriod": 60, "count": 1000},
                ],
            },
            {
                "name": "DataZoneStandard",
                "usageName": f"OpenAI.DataZoneStandard.{name}",
                "capacity": {"maximum": 1_000_000},
                "rateLimits": [
                    {"key": "request", "renewalPeriod": 60, "count": 1},
                    {"key": "token", "renewalPeriod": 60, "count": 1000},
                ],
            },
        ],
    }


def _usages(name="gpt-5.5", global_limit=1000, global_used=0, zone_limit=333, zone_used=0):
    return [
        {"name": {"value": f"OpenAI.GlobalStandard.{name}"}, "limit": global_limit, "currentValue": global_used},
        {"name": {"value": f"OpenAI.DataZoneStandard.{name}"}, "limit": zone_limit, "currentValue": zone_used},
    ]


class GptCatalogTests(unittest.TestCase):
    def test_stack_is_the_full_model_list(self):
        self.assertEqual(resolve_requested_models(True, []), list(GPT_MODEL_NAMES))

    def test_unknown_model_is_rejected(self):
        with self.assertRaises(ValueError):
            resolve_requested_models(False, ["gpt-4o"])

    def test_picks_global_standard_for_max_tpm(self):
        plan = plan_model(_model(), _usages())
        self.assertTrue(plan["available"])
        self.assertEqual(plan["sku"], "GlobalStandard")
        self.assertEqual(plan["capacity"], 1000)
        self.assertEqual(plan["tpm"], 1_000_000)
        self.assertEqual(plan["rpm"], 1000)

    def test_ignores_finetune_quota_when_planning_inference(self):
        model = _model("gpt-4.1-mini")
        model["skus"].append(
            {
                "name": "GlobalStandard",
                "usageName": "OpenAI.GlobalStandard.gpt-4.1-mini-finetune",
                "capacity": {"maximum": 10000000},
                "rateLimits": [{"key": "request", "renewalPeriod": 60, "count": 1}, {"key": "token", "renewalPeriod": 60, "count": 1000}],
            }
        )
        usages = _usages("gpt-4.1-mini", global_limit=200, zone_limit=0)
        usages.append({"name": {"value": "OpenAI.GlobalStandard.gpt-4.1-mini-finetune"}, "limit": 500, "currentValue": 0})
        plan = plan_model(model, usages, {"sku": "GlobalStandard", "capacity": 10})
        self.assertEqual(plan["usage_name"], "OpenAI.GlobalStandard.gpt-4.1-mini")
        self.assertEqual(plan["capacity"], 200)
        self.assertEqual(plan["quota_limit"], 200)

    def test_10k_uses_the_larger_quota_pool_at_max_tpm(self):
        plan = plan_model(_model("gpt-6.1-sol"), _usages("gpt-6.1-sol", global_limit=10000, zone_limit=3333))
        self.assertEqual(plan["sku"], "GlobalStandard")
        self.assertEqual(plan["capacity"], 10000)
        self.assertEqual(plan["tpm"], 10_000_000)
        self.assertEqual(plan["rpm"], 10_000)

    def test_1k_uses_its_own_max_quota_pool(self):
        plan = plan_model(_model("gpt-6.1-sol"), _usages("gpt-6.1-sol", global_limit=250, zone_limit=100))
        self.assertEqual(plan["sku"], "GlobalStandard")
        self.assertEqual(plan["capacity"], 250)
        self.assertEqual(plan["tpm"], 250_000)
        self.assertEqual(plan["rpm"], 250)

    def test_switches_pool_when_the_other_one_has_more_tpm_left(self):
        plan = plan_model(
            _model("gpt-6.1-sol"),
            _usages("gpt-6.1-sol", global_limit=10000, global_used=9000, zone_limit=3333, zone_used=0),
        )
        self.assertEqual(plan["sku"], "DataZoneStandard")
        self.assertEqual(plan["capacity"], 3333)
        self.assertEqual(plan["tpm"], 3_333_000)

    def test_existing_deployment_capacity_is_not_double_counted(self):
        plan = plan_model(
            _model(),
            _usages(global_used=400),
            {"sku": "GlobalStandard", "capacity": 400},
        )
        self.assertEqual(plan["capacity"], 1000)
        self.assertEqual(plan["tpm"], 1_000_000)

    def test_other_usage_reduces_capacity(self):
        plan = plan_model(_model(), _usages(global_used=400))
        self.assertEqual(plan["capacity"], 600)
        self.assertEqual(plan["tpm"], 600_000)
        self.assertEqual(plan["rpm"], 600)

    def test_falls_back_to_datazone_when_global_is_full(self):
        plan = plan_model(_model(), _usages(global_limit=1000, global_used=1000, zone_limit=333, zone_used=0))
        self.assertEqual(plan["sku"], "DataZoneStandard")
        self.assertEqual(plan["capacity"], 333)
        self.assertEqual(plan["tpm"], 333_000)

    def test_missing_catalog_model(self):
        plan = plan_model(None, [])
        self.assertFalse(plan["available"])
        self.assertIn("catalog", plan["reason"])

    def test_selects_default_version(self):
        items = [
            {"model": _model(version="2026-01-01", default=False)},
            {"model": _model(version="2026-04-24", default=True)},
        ]
        chosen = select_catalog_model(items, "gpt-5.5")
        self.assertEqual(chosen["version"], "2026-04-24")

    def test_channel_name_and_model_merge(self):
        channels = [{"name": "gpt-astra-proxy0"}, {"name": "gpt-astra-proxy1"}, {"name": "kimi-k3-500k-proxy-3"}]
        self.assertEqual(next_gpt_channel_name(channels), "gpt-astra-proxy2")
        self.assertEqual(next_channel_name(channels, GPT_61_CHANNEL_PREFIX), "gpt-61-sol-proxy0")
        self.assertEqual(
            next_channel_name(channels + [{"name": "gpt-61-sol-proxy0"}], GPT_61_CHANNEL_PREFIX),
            "gpt-61-sol-proxy1",
        )
        self.assertEqual(merge_model_list("gpt-6-astra", ["gpt-5.5", "gpt-6-astra"]), "gpt-6-astra,gpt-5.5")
        self.assertEqual(merge_model_list("gpt-6-astra", [GPT_61_SOL]), "gpt-6-astra,gpt-6.1-sol")

    def test_indexes_only_gpt_deployments(self):
        rows = index_existing_deployments(
            [
                {"name": "FW-Kimi-K3", "sku": {"name": "DataZoneStandard", "capacity": 500}, "properties": {"model": {"name": "FW-Kimi-K3"}}},
                {"name": "gpt-5.5", "sku": {"name": "GlobalStandard", "capacity": 1000}, "properties": {"model": {"name": "gpt-5.5", "version": "2026-04-24"}, "provisioningState": "Succeeded"}},
            ]
        )
        self.assertEqual(set(rows), {"gpt-5.5"})
        self.assertEqual(rows["gpt-5.5"]["capacity"], 1000)


class GptNewApiFixTests(unittest.TestCase):
    def test_sol_price_is_added_without_replacing_astra(self):
        current = {"gpt-6-astra": 0.6, "gpt-6-sol": 9}
        merged = merge_price_maps(current, GPT_PRICE_PATCHES["ModelRatio"])
        self.assertEqual(merged["gpt-6-astra"], 0.6)
        self.assertEqual(merged["gpt-6-sol"], 9)
        fresh = merge_price_maps({}, GPT_PRICE_PATCHES["ModelRatio"])
        self.assertEqual(fresh["gpt-6-sol"], 1)
        self.assertEqual(fresh["gpt-6.1-sol"], 1)
        self.assertIn("gpt-6-sol", GPT_PRICE_PATCHES["billing_setting.billing_expr"])
        self.assertIn("cr * 0.1", GPT_PRICE_PATCHES["billing_setting.billing_expr"]["gpt-6.1-sol"])
        self.assertEqual(GPT_PRICE_PATCHES["CacheRatio"]["gpt-6.1-sol"], 0.05)

    def test_group_is_gpt_stack_and_existing_groups_stay(self):
        self.assertEqual(GPT_CHANNEL_GROUP, "gpt-stack")
        merged = merge_price_maps({"gpt-6": 1.12, "default": 1}, GPT_GROUP_PATCHES["GroupRatio"])
        self.assertEqual(merged["gpt-6"], 1.12)
        self.assertEqual(merged["gpt-stack"], 1)

    def test_token_override_moves_max_tokens(self):
        self.assertIn("max_completion_tokens", GPT_PARAM_OVERRIDE)
        self.assertIn('"from":"max_tokens"', GPT_PARAM_OVERRIDE)


class GptBulkTests(unittest.TestCase):
    def test_ids_are_deduped_in_order(self):
        self.assertEqual(_unique_ids([9, 9, 4, 9, 1]), [9, 4, 1])
        self.assertEqual(_unique_ids([]), [])

    def test_batch_size_follows_the_azure_cap(self):
        self.assertEqual(bulk_workers(1), 1)
        self.assertEqual(bulk_workers(3), 3)
        self.assertEqual(bulk_workers(100), AZURE_SYNC_CONCURRENCY)


class GptAccountGateTests(unittest.TestCase):
    def test_live_kimi_accounts_come_first(self):
        live = SimpleNamespace(name="live-kimi", credits_limit=1000, credits_currency="USD", blocked=False, new_api_status=1, new_api_name="kimi-k3-500k-proxy-4")
        stopped = SimpleNamespace(name="stopped-kimi", credits_limit=10000, credits_currency="USD", blocked=False, new_api_status=2, new_api_name="kimi-k3-500k-proxy-9")
        other = SimpleNamespace(name="plain", credits_limit=10000, credits_currency="USD", blocked=False, new_api_status=1, new_api_name="gpt-astra-proxy2")
        self.assertTrue(kimi_k3_live(live))
        self.assertFalse(kimi_k3_live(stopped))
        self.assertFalse(kimi_k3_live(other))
        rows = [
            {"name": "zeta", "grant_tier": "10k", "kimi_live": False},
            {"name": "alpha", "grant_tier": "1k", "kimi_live": True},
            {"name": "mid", "grant_tier": "10k", "kimi_live": True},
        ]
        self.assertEqual([row["name"] for row in sorted(rows, key=account_sort_key)], ["mid", "alpha", "zeta"])

    def test_10k_and_1k_accounts(self):
        ten = SimpleNamespace(name="Lioxi-Yuvraj12", credits_limit=10000, credits_currency="USD", blocked=False)
        one = SimpleNamespace(name="small", credits_limit=1000, credits_currency="USD", blocked=False)
        other = SimpleNamespace(name="mid", credits_limit=5000, credits_currency="USD", blocked=False)
        self.assertIsNone(eligibility_error(ten))
        self.assertIsNone(eligibility_error(one))
        self.assertIn("10k", eligibility_error(other) or "")

    def test_blocked_account_is_rejected(self):
        account = SimpleNamespace(name="Lioxi-Yuvraj12", credits_limit=10000, credits_currency="USD", blocked=True)
        self.assertIn("blocked", eligibility_error(account) or "")

    def test_banned_account_is_rejected(self):
        account = SimpleNamespace(
            name="SB-AI-Shaurya", credits_limit=10000, credits_currency="USD", blocked=False, banned=True
        )
        self.assertIn("banned", eligibility_error(account) or "")

    def test_stopped_account_creates_a_disabled_channel(self):
        live = SimpleNamespace(blocked=False, new_api_status=1)
        stopped = SimpleNamespace(blocked=False, new_api_status=2)
        self.assertEqual(desired_channel_status(live, False), 1)
        self.assertEqual(desired_channel_status(live, True), 2)
        self.assertEqual(desired_channel_status(stopped, False), 2)

    def test_matches_gpt_channel_on_the_same_host(self):
        channels = [
            {"name": "kimi-k3-500k-proxy-298", "base_url": "https://res.openai.azure.com", "tag": " kimi-k3-pool"},
            {"name": "gpt-astra-proxy2", "base_url": "https://res.openai.azure.com", "tag": "gpt-astra"},
        ]
        match = match_gpt_channel(channels, "res")
        self.assertEqual(match["name"], "gpt-astra-proxy2")
        self.assertIsNone(match_gpt_channel(channels, "other"))

    def test_sol_channel_stays_off_the_astra_channel(self):
        channels = [
            {"name": "gpt-astra-proxy2", "base_url": "https://res.openai.azure.com", "tag": "gpt-astra", "models": "gpt-6-sol"},
            {"name": "gpt-61-sol-proxy0", "base_url": "https://res.openai.azure.com", "tag": GPT_61_CHANNEL_TAG, "models": GPT_61_SOL},
        ]
        self.assertEqual(match_gpt_channel(channels, "res")["name"], "gpt-astra-proxy2")
        sol = match_named_channel(channels, "res", GPT_61_CHANNEL_PREFIX, GPT_61_CHANNEL_TAG)
        self.assertEqual(sol["name"], "gpt-61-sol-proxy0")
        self.assertEqual(family_channels_by_host(channels, GPT_61_CHANNEL_PREFIX, GPT_61_CHANNEL_TAG), {"res": "gpt-61-sol-proxy0"})

    def test_sol_host_requires_the_model_on_the_channel(self):
        channels = [
            {"name": "gpt-61-sol-proxy0", "base_url": "https://res-a.openai.azure.com", "tag": "gpt-61-sol", "models": "gpt-6-sol"},
            {"name": "gpt-61-sol-proxy1", "base_url": "https://res-b.openai.azure.com", "tag": "gpt-61-sol", "models": "gpt-6.1-sol"},
        ]
        self.assertEqual(
            hosts_serving_model(channels, GPT_61_CHANNEL_PREFIX, GPT_61_CHANNEL_TAG, GPT_61_SOL),
            {"res-b"},
        )

    def test_match_prefers_the_channel_that_already_lists_the_model(self):
        channels = [
            {"name": "gpt-61-sol-proxy0", "base_url": "https://res.openai.azure.com", "tag": "gpt-61-sol", "models": ""},
            {"name": "gpt-61-sol-proxy1", "base_url": "https://res.openai.azure.com", "tag": "gpt-61-sol", "models": "gpt-6.1-sol"},
        ]
        match = match_named_channel(channels, "res", GPT_61_CHANNEL_PREFIX, GPT_61_CHANNEL_TAG, [GPT_61_SOL])
        self.assertEqual(match["name"], "gpt-61-sol-proxy1")

    def test_1k_and_10k_keep_the_requested_stack(self):
        one = SimpleNamespace(name="small", credits_limit=1000, credits_currency="USD", blocked=False)
        ten = SimpleNamespace(name="big", credits_limit=10000, credits_currency="USD", blocked=False)
        requested = ["gpt-6-sol", GPT_61_SOL, "gpt-5.5"]
        kept, skipped = models_for_tier(one, requested)
        self.assertEqual(kept, requested)
        self.assertEqual(skipped, [])
        kept, skipped = models_for_tier(ten, list(GPT_MODEL_NAMES))
        self.assertEqual(kept, list(GPT_MODEL_NAMES))
        self.assertEqual(skipped, [])

    def test_raise_only_when_deployed_capacity_can_grow(self):
        current = {"sku": "GlobalStandard", "capacity": 250, "state": "Succeeded"}
        higher = {"name": "gpt-6-sol", "available": True, "sku": "GlobalStandard", "capacity": 10000, "tpm": 10_000_000}
        same = {"name": "gpt-6-sol", "available": True, "sku": "GlobalStandard", "capacity": 250, "tpm": 250_000}
        lower = {"name": "gpt-6-sol", "available": True, "sku": "GlobalStandard", "capacity": 250, "tpm": 250_000}
        over = {"sku": "GlobalStandard", "capacity": 1000, "state": "Succeeded"}
        self.assertTrue(deployment_needs_raise(current, higher))
        self.assertFalse(deployment_needs_raise(current, same))
        self.assertFalse(deployment_needs_raise(over, lower))
        self.assertFalse(deployment_needs_raise(None, higher))
        self.assertFalse(deployment_needs_raise(current, {"available": False, "capacity": 10000, "tpm": 1}))
        self.assertFalse(deployment_needs_raise({**current, "state": "Failed"}, higher))

    def test_a_bigger_pool_raises_and_a_smaller_one_does_not(self):
        current = {"sku": "GlobalStandard", "capacity": 250, "state": "Succeeded"}
        bigger = {"name": "gpt-6-astra", "available": True, "sku": "DataZoneStandard", "capacity": 3333, "tpm": 3_333_000}
        smaller = {"name": "gpt-6-astra", "available": True, "sku": "DataZoneStandard", "capacity": 100, "tpm": 100_000}
        self.assertTrue(deployment_needs_raise(current, bigger))
        self.assertFalse(deployment_needs_raise(current, smaller))

    def test_missing_models_are_not_created_during_a_raise(self):
        existing = {"gpt-6-sol": {"sku": "GlobalStandard", "capacity": 250, "state": "Succeeded"}}
        plans = [
            {"name": "gpt-6-sol", "available": True, "sku": "GlobalStandard", "capacity": 10000, "tpm": 10_000_000},
            {"name": "gpt-6.1-sol", "available": True, "sku": "GlobalStandard", "capacity": 250, "tpm": 250_000},
        ]
        raised = deployed_models_to_raise(existing, plans)
        self.assertEqual([plan["name"] for plan in raised], ["gpt-6-sol"])


class RaiseDeployedGpt(unittest.IsolatedAsyncioTestCase):
    async def test_puts_only_the_deployed_model_with_room(self):
        account = SimpleNamespace(name="Ambarish", id=1)
        deployments = [
            {
                "name": "gpt-6-sol",
                "sku": {"name": "GlobalStandard", "capacity": 250},
                "properties": {"model": {"name": "gpt-6-sol", "version": "2026-09-22"}, "provisioningState": "Succeeded"},
            },
            {
                "name": "gpt-5.5",
                "sku": {"name": "GlobalStandard", "capacity": 1000},
                "properties": {"model": {"name": "gpt-5.5", "version": "2026-04-24"}, "provisioningState": "Succeeded"},
            },
        ]
        catalog = [{"model": _model("gpt-6-sol", "2026-09-22")}, {"model": _model("gpt-5.5")}]
        usages = _usages("gpt-6-sol", global_limit=10000, global_used=250) + _usages("gpt-5.5", global_limit=1000, global_used=1000)
        shown = {
            "sku": {"capacity": 10000},
            "properties": {
                "provisioningState": "Succeeded",
                "rateLimits": [{"key": "token", "count": 10_000_000}, {"key": "request", "count": 10000}],
            },
        }
        with (
            patch("app.services.gpt_deploy_service._catalog_and_usage", new=AsyncMock(return_value=(catalog, usages, deployments))),
            patch("app.services.gpt_deploy_service._put_model", new=AsyncMock(return_value=shown)) as put,
            patch("app.services.gpt_deploy_service._credentials", side_effect=RuntimeError("no secret")),
        ):
            result = await raise_deployed_gpt(account)
        put.assert_awaited_once()
        self.assertEqual(put.await_args.args[1]["name"], "gpt-6-sol")
        self.assertEqual(put.await_args.args[1]["capacity"], 10000)
        self.assertEqual([row["name"] for row in result["raised"]], ["gpt-6-sol"])
        self.assertEqual(result["raised"][0]["before_capacity"], 250)
        self.assertEqual(result["failed"], [])

    def test_deployed_hosts_come_from_gpt_channels(self):
        channels = [
            {"name": "kimi-k3-500k-proxy-1", "base_url": "https://res-a.openai.azure.com", "tag": " kimi-k3-pool"},
            {"name": "gpt-astra-proxy2", "base_url": "https://res-a.openai.azure.com", "tag": "gpt-astra"},
            {"name": "cs-proxy-4", "base_url": "https://res-b.openai.azure.com", "tag": ""},
        ]
        self.assertEqual(gpt_deployed_hosts(channels), {"res-a"})
        self.assertEqual(gpt_channels_by_host(channels), {"res-a": "gpt-astra-proxy2"})


class CombinedSpendTests(unittest.TestCase):
    def test_gpt_channel_spend_is_added_under_the_same_account(self):
        account = SimpleNamespace(
            resource_name="lioxiyuvraj12-kimi-etzna4",
            endpoint="https://lioxiyuvraj12-kimi-etzna4.openai.azure.com",
            new_api_channel_id=10,
            new_api_name="kimi-k3-500k-proxy-298",
        )
        channels = [
            {"id": 10, "name": "kimi-k3-500k-proxy-298", "base_url": "https://lioxiyuvraj12-kimi-etzna4.openai.azure.com", "used_quota": 500_000},
            {"id": 20, "name": "gpt-astra-proxy2", "tag": "gpt-astra", "base_url": "https://lioxiyuvraj12-kimi-etzna4.openai.azure.com", "used_quota": 125_000},
        ]
        matched = channels_matching_account(account, channels)
        self.assertEqual(len(matched), 2)
        self.assertEqual(_portal_quota(matched), 625_000)


if __name__ == "__main__":
    unittest.main()
