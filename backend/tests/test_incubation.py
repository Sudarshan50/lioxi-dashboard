import unittest
from types import SimpleNamespace

from app.services.submit_service import parse_deploy_attempts, record_incubation_attempt
from app.services.incubation_service import (
    cap_incubation_plan,
    choose_basic_plan,
    no_stack_failure,
    openai_host,
    pick_talk_model,
    quota_increases,
    talk_should_stop,
    usage_limits,
    usage_may_have_model,
)


class IncubationTalkHelpers(unittest.TestCase):
    def test_openai_host_normalizes_foundry_endpoints(self):
        self.assertEqual(
            openai_host("https://abc.cognitiveservices.azure.com/"),
            "https://abc.openai.azure.com",
        )
        self.assertEqual(
            openai_host("https://abc.services.ai.azure.com"),
            "https://abc.openai.azure.com",
        )

    def test_pick_basic_chat_model_first(self):
        rows = [
            SimpleNamespace(model_name="Kimi-K2.6", state="succeeded"),
            SimpleNamespace(model_name="gpt-4.1-mini", state="succeeded"),
        ]
        self.assertEqual(pick_talk_model(rows), "gpt-4.1-mini")

    def test_stop_on_auth_or_unusual_activity(self):
        self.assertTrue(talk_should_stop(401, "unauthorized"))
        self.assertTrue(talk_should_stop(400, "unusual activity detected"))
        self.assertFalse(talk_should_stop(429, "rate limit"))

    def test_quota_increase_is_detected(self):
        before = usage_limits({"value": [{"name": {"value": "OpenAI.GlobalStandard.gpt-5.5"}, "limit": 0}]})
        after = usage_limits({"value": [{"name": {"value": "OpenAI.GlobalStandard.gpt-5.5"}, "limit": 250}]})
        self.assertEqual(quota_increases(before, after), [("OpenAI.GlobalStandard.gpt-5.5", 0, 250)])
        self.assertEqual(quota_increases(after, after), [])

    def test_no_stack_reason_is_detected(self):
        reason = "No region has the full GPT stack, FW-Kimi-K3, or Kimi-K3.1-Pro quota."
        self.assertTrue(no_stack_failure([{"reason": reason}], None))
        self.assertTrue(no_stack_failure([], reason))
        self.assertFalse(no_stack_failure([{"reason": "Role assignment failed."}], "Role assignment failed."))

    def test_incubation_capacity_stays_small(self):
        capped = cap_incubation_plan({"capacity": 250, "tpm": 250_000, "rpm": 250})
        self.assertEqual(capped["capacity"], 10)
        self.assertEqual(capped["tpm"], 10_000)
        self.assertEqual(capped["rpm"], 10)
        self.assertEqual(cap_incubation_plan({"capacity": 4, "tpm": 4000, "rpm": 4})["capacity"], 4)

    def test_basic_model_prefers_mini_with_quota(self):
        catalog = [
            {
                "model": {
                    "name": "gpt-4o-mini",
                    "format": "OpenAI",
                    "version": "2024-07-18",
                    "isDefaultVersion": True,
                    "skus": [{"name": "GlobalStandard", "usageName": "OpenAI.GlobalStandard.gpt-4o-mini", "capacity": {"maximum": 100}}],
                }
            },
            {
                "model": {
                    "name": "gpt-4.1-mini",
                    "format": "OpenAI",
                    "version": "2025-04-14",
                    "isDefaultVersion": True,
                    "skus": [{"name": "GlobalStandard", "usageName": "OpenAI.GlobalStandard.gpt-4.1-mini", "capacity": {"maximum": 100}}],
                }
            },
        ]
        usages = {
            "value": [
                {"name": {"value": "OpenAI.GlobalStandard.gpt-4o-mini"}, "limit": 50, "currentValue": 0},
                {"name": {"value": "OpenAI.GlobalStandard.gpt-4.1-mini"}, "limit": 20, "currentValue": 0},
            ]
        }
        chosen = choose_basic_plan([("eastus2", catalog, usages)])
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen["name"], "gpt-4.1-mini")
        self.assertEqual(chosen["region"], "eastus2")
        self.assertIsNone(choose_basic_plan([("eastus", catalog, {"value": []})]))
        later_mini = choose_basic_plan(
            [
                ("eastus", catalog[:1], {"value": [{"name": {"value": "OpenAI.GlobalStandard.gpt-4o-mini"}, "limit": 50, "currentValue": 0}]}),
                ("eastus2", catalog, usages),
            ]
        )
        self.assertEqual(later_mini["name"], "gpt-4.1-mini")
        self.assertEqual(later_mini["region"], "eastus2")
        dotted_catalog = [
            {
                "model": {
                    "name": "gpt-4.1-mini",
                    "format": "OpenAI",
                    "version": "2025-04-14",
                    "isDefaultVersion": True,
                    "skus": [{"name": "GlobalStandard", "usageName": "OpenAI.GlobalStandard.gpt4.1-mini", "capacity": {"maximum": 100}}],
                }
            }
        ]
        dotted_usages = {"value": [{"name": {"value": "OpenAI.GlobalStandard.gpt4.1-mini"}, "limit": 200, "currentValue": 10}]}
        dotted = choose_basic_plan([("eastus2", dotted_catalog, dotted_usages)])
        self.assertIsNotNone(dotted)
        self.assertEqual(dotted["name"], "gpt-4.1-mini")

    def test_usage_prefilter_ignores_empty_and_other_models(self):
        self.assertFalse(usage_may_have_model({"value": []}, "gpt-4.1-mini"))
        usages = {
            "value": [
                {"name": {"value": "OpenAI.GlobalStandard.gpt-4o-mini"}, "limit": 20, "currentValue": 0},
                {"name": {"value": "OpenAI.GlobalStandard.gpt-4.1-mini-finetune"}, "limit": 50, "currentValue": 0},
            ]
        }
        self.assertTrue(usage_may_have_model(usages, "gpt-4o-mini"))
        self.assertFalse(usage_may_have_model(usages, "gpt-4o"))
        self.assertFalse(usage_may_have_model(usages, "gpt-4.1-mini"))
        dotted = {"value": [{"name": {"value": "OpenAI.GlobalStandard.gpt4.1-mini"}, "limit": 200, "currentValue": 0}]}
        self.assertTrue(usage_may_have_model(dotted, "gpt-4.1-mini"))
        self.assertFalse(usage_may_have_model(dotted, "gpt-4.1"))

    def test_incubation_error_stays_on_the_try_list(self):
        row = SimpleNamespace(
            deploy_attempts='[{"at":"2026-12-19T19:25:00+00:00","reason":"No region has the full GPT stack, FW-Kimi-K3, or Kimi-K3.1-Pro quota.","by":"admin"}]',
            error_message="No region has the full GPT stack, FW-Kimi-K3, or Kimi-K3.1-Pro quota.",
        )
        record_incubation_attempt(row, "No basic chat model has unused GlobalStandard or DataZoneStandard quota.")
        attempts = parse_deploy_attempts(row.deploy_attempts)
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[0]["reason"], "No region has the full GPT stack, FW-Kimi-K3, or Kimi-K3.1-Pro quota.")
        self.assertEqual(attempts[1]["kind"], "incubation")
        self.assertIn("No basic chat model", attempts[1]["reason"])
        record_incubation_attempt(row, "No basic chat model has unused GlobalStandard or DataZoneStandard quota.")
        self.assertEqual(len(parse_deploy_attempts(row.deploy_attempts)), 2)
