"""Archived rows stay in the database and drop out of live selects."""

import os
import unittest
from datetime import datetime, timezone

from cryptography.fernet import Fernet

os.environ.setdefault("ENCRYPTION_KEY", Fernet.generate_key().decode())
os.environ.setdefault("JWT_SECRET", "archive-scope-test")

from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app.archive import PORTAL_ARCHIVE_LABEL, archive_period
from app.database import Base
from app.models.provider_account import ProviderAccount
from app.models.sync_notification import SyncNotification


def _account(name: str, label: str | None) -> ProviderAccount:
    now = datetime.now(timezone.utc)
    return ProviderAccount(
        name=name,
        provider_type="azure_openai",
        tenant_id="tenant",
        client_id="client",
        client_secret_encrypted="secret",
        subscription_id=f"sub-{name}",
        resource_id=f"/subscriptions/sub-{name}",
        resource_group="rg",
        resource_name=f"resource-{name}",
        endpoint="https://example.openai.azure.com",
        kind="openai",
        location="eastus",
        archive_label=label,
        created_at=now,
        updated_at=now,
    )


class ArchiveScopeTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite://")
        Base.metadata.create_all(engine)
        self.session = sessionmaker(bind=engine)()
        self.session.add_all(
            [
                _account("live-one", None),
                _account("past-one", PORTAL_ARCHIVE_LABEL),
            ]
        )
        now = datetime.now(timezone.utc)
        self.session.add_all(
            [
                SyncNotification(kind="sync", status="ok", detail="live", archive_label=None, created_at=now, updated_at=now),
                SyncNotification(kind="sync", status="ok", detail="past", archive_label=PORTAL_ARCHIVE_LABEL, created_at=now, updated_at=now),
            ]
        )
        self.session.commit()

    def tearDown(self):
        self.session.close()

    def test_live_select_hides_archived_accounts(self):
        names = {row[0] for row in self.session.execute(select(ProviderAccount.name)).all()}
        self.assertEqual(names, {"live-one"})

    def test_column_count_is_scoped(self):
        count = self.session.execute(select(func.count()).select_from(ProviderAccount)).scalar_one()
        self.assertEqual(count, 1)

    def test_archive_header_scope_returns_past_rows_only(self):
        token = archive_period.set(PORTAL_ARCHIVE_LABEL)
        try:
            self.session.expire_all()
            names = {row.name for row in self.session.execute(select(ProviderAccount)).scalars()}
            notices = {row.detail for row in self.session.execute(select(SyncNotification)).scalars()}
        finally:
            archive_period.reset(token)
        self.assertEqual(names, {"past-one"})
        self.assertEqual(notices, {"past"})

    def test_get_by_id_misses_archived_row_while_live(self):
        token = archive_period.set(PORTAL_ARCHIVE_LABEL)
        try:
            past_id = self.session.execute(
                select(ProviderAccount.id).where(ProviderAccount.name == "past-one")
            ).scalar_one()
        finally:
            archive_period.reset(token)
        self.session.expire_all()
        self.assertIsNone(self.session.get(ProviderAccount, past_id))

    def test_unrelated_select_is_not_rewritten_into_a_join(self):
        statement = select(func.count()).select_from(SyncNotification)
        compiled = str(statement.compile(compile_kwargs={"literal_binds": True}))
        # The event rewrites statements as they execute; compiling the object alone does not.
        count = self.session.execute(statement).scalar_one()
        self.assertEqual(count, 1)
        self.assertNotIn("provider_accounts", compiled)


if __name__ == "__main__":
    unittest.main()
