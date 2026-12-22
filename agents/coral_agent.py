import logging

from config import settings
from coral.client import coral_query
from coral.queries import MASTER_QUERY
from integrations.providers import (
    TenantConfigurationError,
    TenantProviderError,
    fetch_signal_rows,
    load_tenant_config,
)
from pipeline.state import NexusState, TenantConfig
from tenants.context import get_current_tenant
from tenants.secrets import redact_secret_value

logger = logging.getLogger(__name__)


def _resolve_tenant_config(state: NexusState) -> TenantConfig:
    existing = state.get("tenant_config")
    if isinstance(existing, TenantConfig):
        return existing

    current_tenant = get_current_tenant()
    if current_tenant is not None and current_tenant.tenant_id:
        return load_tenant_config(current_tenant.tenant_id)

    raise TenantConfigurationError(
        tenant_id="unknown",
        provider="signal_adapter",
        detail="Tenant configuration is required to fetch live signals",
    )


def run_coral_agent(state: NexusState) -> dict:
    """Fetch engineering signal rows for the active ticket.

    In DEMO_MODE, executes the mock fixture path via coral_query.
    In live mode, resolves the tenant's TenantConfig and fetches signals via
    integrations.providers.fetch_signal_rows without reading global env keys.
    """
    ticket = state["ticket"]

    if settings.DEMO_MODE:
        try:
            rows = coral_query(sql=MASTER_QUERY, params={"ticket_id": ticket.ticket_id})
            logger.info(
                "Coral query returned %s row(s) for ticket %s",
                len(rows),
                ticket.ticket_id,
            )
            return {"result_set": rows}
        except Exception as exc:
            error_msg = f"Coral agent failed for ticket {ticket.ticket_id}: {str(exc)}"
            logger.error(error_msg)
            raise RuntimeError(error_msg) from exc

    tenant_config = _resolve_tenant_config(state)
    try:
        rows = fetch_signal_rows(tenant_config, ticket)
        logger.info(
            "Signal fetch returned %s row(s) tenant_id=%s adapter=%s ticket_id=%s",
            len(rows),
            tenant_config.tenant_id,
            tenant_config.signal_adapter,
            ticket.ticket_id,
        )
        return {"result_set": rows}
    except TenantProviderError as exc:
        logger.error(
            "Signal adapter failed tenant_id=%s provider=%s ticket_id=%s detail=%s",
            exc.tenant_id,
            exc.provider,
            ticket.ticket_id,
            exc.detail,
        )
        raise
    except Exception as exc:
        safe_msg = redact_secret_value(str(exc), *tenant_config.secret_values())
        error_msg = (
            f"Signal adapter failed for tenant {tenant_config.tenant_id} "
            f"ticket {ticket.ticket_id}: {safe_msg}"
        )
        logger.error(error_msg)
        raise RuntimeError(error_msg) from exc
