"""Hide archived portal rows from the live portal, and show one period when asked.

Rows are never deleted. A request with X-Portal-Archive: FM-Sept-Dec sees only
that period. Every other request, including background sync, sees rows whose
archive_label is null. Join enrollee names are not archived.
"""

from __future__ import annotations

from contextvars import ContextVar

from sqlalchemy import event
from sqlalchemy.orm import Session
from sqlalchemy.sql import Select
from sqlalchemy.sql.selectable import Join, Subquery

PORTAL_ARCHIVE_LABEL = "FM-Sept-Dec"
ARCHIVE_SETTING_KEY = "portal_archive_fm_sept_dec_v1"
ARCHIVE_HEADER = "x-portal-archive"

# Sentinel so a catalog query can see every period. Never taken from a request.
ALL_PERIODS = object()

archive_period: ContextVar[str | object | None] = ContextVar("portal_archive_period", default=None)

_MODELS: tuple[type, ...] | None = None
_INSTALLED = False


def current_archive() -> str | None:
    value = archive_period.get()
    if value is None or value is ALL_PERIODS:
        return None
    return str(value)


def _archived_models() -> tuple[type, ...]:
    global _MODELS
    if _MODELS is None:
        from app.models.account_group import AccountGroup
        from app.models.azure_openai_key import AzureOpenaiKey
        from app.models.azure_service_principal import AzureServicePrincipal
        from app.models.foundry_deployment import FoundryDeployment
        from app.models.gpt_deploy_log import GptDeployLog
        from app.models.provider_account import ProviderAccount
        from app.models.sp_submit_request import SpSubmitRequest
        from app.models.sync_notification import SyncNotification

        _MODELS = (
            ProviderAccount,
            SpSubmitRequest,
            AzureServicePrincipal,
            SyncNotification,
            GptDeployLog,
            FoundryDeployment,
            AzureOpenaiKey,
            AccountGroup,
        )
    return _MODELS


def _direct_tables(clause) -> set[str]:
    """Table names already in this SELECT's FROM, not tables buried in subqueries."""
    names: set[str] = set()
    if clause is None or isinstance(clause, Subquery):
        return names
    if isinstance(clause, Join):
        names |= _direct_tables(clause.left)
        names |= _direct_tables(clause.right)
        return names
    element = getattr(clause, "element", None)
    target = element if element is not None and getattr(element, "name", None) else clause
    name = getattr(target, "name", None)
    if isinstance(name, str):
        names.add(name)
    return names


def apply_archive_scope(statement):
    if not isinstance(statement, Select):
        return statement
    period = archive_period.get()
    if period is ALL_PERIODS:
        return statement
    names: set[str] = set()
    for from_clause in statement.get_final_froms():
        names |= _direct_tables(from_clause)
    if not names:
        return statement
    for model in _archived_models():
        if model.__tablename__ not in names:
            continue
        column = model.archive_label
        statement = statement.where(column == period if period else column.is_(None))
    return statement


def _on_execute(execute_state) -> None:
    if not execute_state.is_select:
        return
    execute_state.statement = apply_archive_scope(execute_state.statement)


def install_archive_filter() -> None:
    global _INSTALLED
    if _INSTALLED:
        return
    event.listen(Session, "do_orm_execute", _on_execute)
    _INSTALLED = True


install_archive_filter()
