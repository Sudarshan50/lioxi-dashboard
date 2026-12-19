import unittest
from unittest.mock import patch

from app.services.foundry_catalog import (
    FIREWORKS_CAPACITY_CEILING,
    KIMI_FALLBACK,
    PORTAL_GPT_MODELS,
    plan_named,
    prefer_incubation_region,
    stack_attempts,
)
from app.services.foundry_onboard import (
    _quota_must_stop,
    _restore_pings,
    _retry_should_replace,
    _stack_block,
)


def _available(catalog, _usages, name, existing=None):
    del existing
    return {"available": name in set(catalog)}


class ChooseStack(unittest.TestCase):
    def test_full_gpt_wins_over_kimi(self):
        with patch("app.services.foundry_catalog.plan_named", side_effect=_available):
            attempts = stack_attempts(
                [
                    ("eastus", ["FW-Kimi-K3"], None),
                    ("eastus2", list(PORTAL_GPT_MODELS), None),
                ]
            )
        choice = attempts[0]
        self.assertEqual(choice.kind, "gpt")
        self.assertEqual(choice.region, "eastus2")
        self.assertEqual(choice.models, PORTAL_GPT_MODELS)

    def test_kimi_k3_before_k31_in_the_same_region(self):
        with patch("app.services.foundry_catalog.plan_named", side_effect=_available):
            choice = stack_attempts([("eastus", list(KIMI_FALLBACK), None)])[0]
        self.assertEqual(choice.kind, "kimi")
        self.assertEqual(choice.region, "eastus")
        self.assertEqual(choice.models, ("FW-Kimi-K3",))

    def test_kimi_k3_in_a_later_region_beats_k31_earlier(self):
        with patch("app.services.foundry_catalog.plan_named", side_effect=_available):
            choice = stack_attempts(
                [
                    ("eastus", ["Kimi-K3.1-Pro"], None),
                    ("eastus2", ["FW-Kimi-K3"], None),
                ]
            )[0]
        self.assertEqual(choice.kind, "kimi")
        self.assertEqual(choice.region, "eastus2")
        self.assertEqual(choice.models, ("FW-Kimi-K3",))

    def test_later_region_kimi_when_the_first_region_has_neither(self):
        with patch("app.services.foundry_catalog.plan_named", side_effect=_available):
            choice = stack_attempts(
                [
                    ("eastus", ["gpt-5.5"], None),
                    ("eastus2", ["Kimi-K3.1-Pro"], None),
                ]
            )[0]
        self.assertEqual(choice.kind, "kimi")
        self.assertEqual(choice.region, "eastus2")
        self.assertEqual(choice.models, ("Kimi-K3.1-Pro",))

    def test_gpt_is_tried_before_kimi(self):
        with patch("app.services.foundry_catalog.plan_named", side_effect=_available):
            attempts = stack_attempts(
                [("eastus", list(PORTAL_GPT_MODELS) + list(KIMI_FALLBACK), None)]
            )
        self.assertEqual([item.kind for item in attempts], ["gpt", "kimi", "kimi"])
        self.assertEqual(attempts[1].models, ("FW-Kimi-K3",))
        self.assertEqual(attempts[2].models, ("Kimi-K3.1-Pro",))

    def test_incubation_region_keeps_the_same_gpt_stack(self):
        with patch("app.services.foundry_catalog.plan_named", side_effect=_available):
            attempts = stack_attempts(
                [
                    ("eastus", list(PORTAL_GPT_MODELS), None),
                    ("eastus2", list(PORTAL_GPT_MODELS), None),
                ]
            )
            preferred = prefer_incubation_region(
                [
                    ("eastus", list(PORTAL_GPT_MODELS), None),
                    ("eastus2", list(PORTAL_GPT_MODELS), None),
                ],
                attempts,
                "eastus2",
            )
        self.assertEqual(preferred[0].region, "eastus2")
        self.assertEqual(preferred[0].kind, "gpt")

    def test_incubation_kimi_does_not_beat_gpt_elsewhere(self):
        snapshots = [
            ("eastus", list(PORTAL_GPT_MODELS), None),
            ("eastus2", ["FW-Kimi-K3"], None),
        ]
        with patch("app.services.foundry_catalog.plan_named", side_effect=_available):
            preferred = prefer_incubation_region(snapshots, stack_attempts(snapshots), "eastus2")
        self.assertEqual(preferred[0].kind, "gpt")
        self.assertEqual(preferred[0].region, "eastus")

    def test_none_when_no_stack_has_quota(self):
        with patch("app.services.foundry_catalog.plan_named", side_effect=_available):
            attempts = stack_attempts([("eastus", [], None)])
        self.assertEqual(attempts, [])

    def test_fireworks_capacity_stays_under_the_ceiling(self):
        huge = {
            "available": True,
            "capacity": 216000,
            "tpm": 216_000_000,
            "rpm": 216000,
            "name": "FW-Kimi-K3",
        }
        with patch("app.services.foundry_catalog.plan_model", return_value=huge), patch(
            "app.services.foundry_catalog.select_model",
            return_value={"format": "Fireworks", "name": "FW-Kimi-K3"},
        ):
            plan = plan_named([], None, "FW-Kimi-K3")
        self.assertEqual(plan["capacity"], FIREWORKS_CAPACITY_CEILING)
        self.assertEqual(plan["tpm"], 50_000_000)
        self.assertEqual(plan["rpm"], 50_000)


class SummaryGuards(unittest.TestCase):
    def test_unpinged_refresh_keeps_a_live_ping(self):
        rows = [{"model_name": "gpt-5.5", "state": "succeeded", "ping_ok": False}]
        _restore_pings(rows, {"gpt-5.5": True})
        self.assertTrue(rows[0]["ping_ok"])

    def test_unavailable_plan_does_not_replace_a_live_deployment(self):
        self.assertFalse(_retry_should_replace("succeeded", "unavailable"))
        self.assertTrue(_retry_should_replace("failed", "unavailable"))
        self.assertTrue(_retry_should_replace("succeeded", "succeeded"))

    def test_unusual_activity_stops_the_watch(self):
        self.assertTrue(_quota_must_stop("400 unusual activity"))
        self.assertTrue(_quota_must_stop("subscription disabled"))
        self.assertFalse(_quota_must_stop("429 Too Many Requests"))

    def test_one_live_ping_does_not_finish_the_stack(self):
        rows = [
            {"model_name": "gpt-5.5", "state": "succeeded", "ping_ok": True},
            {"model_name": "gpt-5.6-sol", "state": "failed", "error": "no quota", "ping_ok": False},
        ]
        self.assertEqual(_stack_block(rows, ("gpt-5.5", "gpt-5.6-sol")), "no quota")
        self.assertIsNone(_stack_block(rows[:1], ("gpt-5.5",)))

    def test_unusual_activity_blocks_even_when_another_model_pinged(self):
        rows = [
            {"model_name": "gpt-5.5", "state": "succeeded", "ping_ok": True},
            {"model_name": "gpt-5.6-sol", "state": "failed", "error": "unusual activity", "stop": True, "ping_ok": False},
        ]
        self.assertIn("unusual activity", _stack_block(rows, ("gpt-5.5", "gpt-5.6-sol")))
