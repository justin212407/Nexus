import pytest
import datetime
from fastapi.testclient import TestClient
from models.ticket import TicketContext
from models.brief import TechnicalBrief
from models.signals import SentrySignal, SlackSignal, DeploySignal, LinearSignal
from main import app
from config import settings
from tenants.context import TenantContext, reset_current_tenant, set_current_tenant
from tenants.service import ensure_default_tenant, tenant_db_path

# Ensure tests run in DEMO_MODE by default
# This prevents tests from trying to call real Coral CLI
pytest_plugins = []


@pytest.fixture(autouse=True)
def ensure_demo_mode(monkeypatch, tmp_path):
    """Ensure DEMO_MODE, local-only bypass, and a default tenant DB for existing tests."""
    monkeypatch.setattr(settings, "DEMO_MODE", True)
    monkeypatch.setattr(settings, "LOCAL_DEV_BYPASS", True)
    monkeypatch.setattr(settings, "BASE_DOMAIN", "")
    monkeypatch.setattr(settings, "PRODUCTION_MODE", False)
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", False)
    monkeypatch.setattr(
        settings,
        "CONTROL_DATABASE_URL",
        f"sqlite:///{tmp_path}/control.db",
    )
    monkeypatch.setattr(settings, "TENANTS_DATA_DIR", str(tmp_path / "tenants"))

    default_tenant = ensure_default_tenant()
    token = set_current_tenant(
        TenantContext(
            tenant_id=default_tenant.id,
            slug=default_tenant.slug,
            status=default_tenant.status,
            db_path=tenant_db_path(default_tenant.id),
        )
    )
    try:
        yield
    finally:
        reset_current_tenant(token)


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture
def mock_ticket():
    return TicketContext(
        ticket_id="ticket_checkout",
        customer_email="sarah.chen@acmecorp.com",
        message_body="Checkout is broken",
        created_at=datetime.datetime(2025, 5, 10, 14, 38, 0),
        priority="urgent",
        tags=["payment", "urgent"],
    )


@pytest.fixture
def mock_brief():
    return TechnicalBrief(
        root_cause="known_bug",
        confidence_pct=94,
        severity="high",
        affected_service="PaymentService",
        affected_users=847,
        summary="Checkout failure caused by a production NullPointerException.",
        signals_used=["sentry", "slack", "deploy"],
        causal_chain=[
            "14:18 - deploy a3f8c12 pushed to production",
            "14:21 - NullPointerException at PaymentService.java:processCheckout",
            "14:23 - engineer flagged in #engineering",
            "14:38 - customer ticket received",
        ],
        engineer_summary="Deploy a3f8c12 introduced a NullPointerException in PaymentService. 847 users affected.",
        draft_customer_response="We've identified the issue causing your checkout to fail and our team is actively working on a fix. We expect this to be resolved within 15 minutes.",
        recommended_action="Rollback deploy a3f8c12 or apply hotfix to PaymentService.java:processCheckout",
        linear_issue_id="LIN-2847",
    )
