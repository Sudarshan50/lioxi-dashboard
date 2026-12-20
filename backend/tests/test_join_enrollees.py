import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.services.join_enrollee_service import (
    EnrolleeError,
    banned_detail,
    ensure_enrollee_for_submit,
    is_banned_owner,
    normalize_auto_approve,
    normalize_enrollee_name,
)
from app.services.join_group import GROUP_SB, GROUP_VCS
from app.services.submit_service import _ensure_approve_newapi, _row_can_auto_retry
from app.services.telegram_service import format_k3_deployed_notice


class JoinEnrolleeNames(unittest.TestCase):
    def test_canonicalizes_name(self):
        self.assertEqual(normalize_enrollee_name("  snig "), "Snig")
        self.assertEqual(normalize_enrollee_name("ritesH"), "Ritesh")

    def test_rejects_blank(self):
        with self.assertRaises(EnrolleeError):
            normalize_enrollee_name("")
        with self.assertRaises(EnrolleeError):
            normalize_enrollee_name("   ")

    def test_banned_tag_matches_name_and_group(self):
        keys = {("shaurya", "sb")}
        self.assertTrue(is_banned_owner(keys, "Shaurya", "sb"))
        self.assertFalse(is_banned_owner(keys, "Shaurya", "vcs"))
        self.assertFalse(is_banned_owner(keys, "Arif", "sb"))
        self.assertFalse(is_banned_owner(keys, "", "sb"))
        self.assertEqual(banned_detail("Shaurya", "sb"), "Shaurya is banned from SB.")


class SubmitEnrolleeEmptyName(unittest.IsolatedAsyncioTestCase):
    async def test_sb_requires_dropdown(self):
        with self.assertRaises(EnrolleeError) as ctx:
            await ensure_enrollee_for_submit(None, "  ", GROUP_SB)
        self.assertIn("SB dropdown", str(ctx.exception))

    async def test_vcs_allows_typed_name_prompt(self):
        with self.assertRaises(EnrolleeError) as ctx:
            await ensure_enrollee_for_submit(None, "", GROUP_VCS)
        self.assertIn("Enter a name", str(ctx.exception))


class JoinAutoApproveSetting(unittest.TestCase):
    def test_default_off(self):
        self.assertFalse(normalize_auto_approve(None))
        self.assertFalse(normalize_auto_approve({}))
        self.assertFalse(normalize_auto_approve({"enabled": False}))

    def test_enabled_values(self):
        self.assertTrue(normalize_auto_approve({"enabled": True}))
        self.assertTrue(normalize_auto_approve({"enabled": "true"}))
        self.assertTrue(normalize_auto_approve({"enabled": 1}))

    def test_rejects_other_truthy(self):
        self.assertFalse(normalize_auto_approve({"enabled": "maybe"}))
        self.assertFalse(normalize_auto_approve({"enabled": 2}))


class AutoRetryGate(unittest.TestCase):
    def test_only_failed_deploy_with_identity(self):
        self.assertFalse(_row_can_auto_retry(None))
        self.assertFalse(
            _row_can_auto_retry(
                SimpleNamespace(
                    status="failed",
                    error_kind="deploy",
                    client_secret_encrypted=None,
                    client_id="id",
                    subscription_id="sub",
                    tenant_id="tid",
                )
            )
        )
        self.assertFalse(
            _row_can_auto_retry(
                SimpleNamespace(
                    status="failed",
                    error_kind="roles",
                    client_secret_encrypted="x",
                    client_id="id",
                    subscription_id="sub",
                    tenant_id="tid",
                )
            )
        )
        self.assertTrue(
            _row_can_auto_retry(
                SimpleNamespace(
                    status="failed",
                    error_kind="deploy",
                    client_secret_encrypted="x",
                    client_id="id",
                    subscription_id="sub",
                    tenant_id="tid",
                    auto_retry_count=5,
                )
            )
        )
        self.assertTrue(
            _row_can_auto_retry(
                SimpleNamespace(
                    status="pending_approval",
                    error_kind="deploy",
                    client_secret_encrypted="x",
                    client_id="id",
                    subscription_id="sub",
                    tenant_id="tid",
                    auto_retry_count=1,
                )
            )
        )
        self.assertFalse(
            _row_can_auto_retry(
                SimpleNamespace(
                    status="pending_approval",
                    error_kind=None,
                    client_secret_encrypted="x",
                    client_id="id",
                    subscription_id="sub",
                    tenant_id="tid",
                )
            )
        )
        self.assertFalse(
            _row_can_auto_retry(
                SimpleNamespace(
                    status="failed",
                    error_kind="deploy",
                    client_secret_encrypted="x",
                    client_id="id",
                    subscription_id="sub",
                    tenant_id="tid",
                    auto_retry_count=6,
                )
            )
        )
        self.assertFalse(
            _row_can_auto_retry(
                SimpleNamespace(
                    status="failed",
                    error_kind="deploy",
                    error_message=(
                        "This Azure subscription cannot deploy FW-Kimi-K3. "
                        "Microsoft has not enabled Fireworks Kimi on it."
                    ),
                    client_secret_encrypted="x",
                    client_id="id",
                    subscription_id="sub",
                    tenant_id="tid",
                    auto_retry_count=0,
                )
            )
        )


class ApproveNewApiRequired(unittest.IsolatedAsyncioTestCase):
    async def test_leaves_attached_channel_alone(self):
        result = SimpleNamespace(ok=True, new_api_present=True, new_api_error=None, error=None)
        out = await _ensure_approve_newapi(None, {}, [result], 10, 1)
        self.assertTrue(out[0].ok)
        self.assertTrue(out[0].new_api_present)

    async def test_missing_channel_fails_when_newapi_is_configured(self):
        result = SimpleNamespace(
            ok=True,
            new_api_present=False,
            new_api_error="No stored Foundry API key. Deploy or test the model first.",
            error=None,
            account_name="example-resource",
            azure_openai_endpoint=None,
            resource_group=None,
            deployment_name="FW-Kimi-K3",
        )
        with (
            patch("app.services.submit_service._newapi_configured", return_value=True),
            patch(
                "app.services.kimi_deploy_service.add_kimi_newapi_channels",
                new=AsyncMock(return_value=[result]),
            ),
        ):
            out = await _ensure_approve_newapi(None, {"AZURE_SUBSCRIPTION_ID": "sub"}, [result], 10, 1)
        self.assertFalse(out[0].ok)
        self.assertIn("Foundry API key", out[0].error)

    async def test_skips_when_newapi_is_not_configured(self):
        result = SimpleNamespace(ok=True, new_api_present=False, new_api_error=None, error=None)
        with patch("app.services.submit_service._newapi_configured", return_value=False):
            out = await _ensure_approve_newapi(None, {}, [result], 10, 1)
        self.assertTrue(out[0].ok)


class K3DeployNotice(unittest.TestCase):
    def test_auto_approve_copy(self):
        self.assertEqual(
            format_k3_deployed_notice("Alex", "example-resource", "auto-approve"),
            "<b>K3 deployed</b>\nAlex · <code>example-resource</code>\nAuthorized: auto-approve",
        )

    def test_admin_copy(self):
        self.assertEqual(
            format_k3_deployed_notice("Sam", "example-account", "admin"),
            "<b>K3 deployed</b>\nSam · <code>example-account</code>\nAuthorized: admin",
        )

    def test_escapes_html(self):
        text = format_k3_deployed_notice("<script>", "a&b", "admin")
        self.assertIn("&lt;script&gt;", text)
        self.assertIn("a&amp;b", text)
        self.assertNotIn("<script>", text)


if __name__ == "__main__":
    unittest.main()
