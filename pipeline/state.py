from dataclasses import dataclass, field
from typing import Optional, TypedDict

from models.brief import TechnicalBrief
from models.signals import DeploySignal, LinearSignal, SentrySignal, SlackSignal
from models.ticket import TicketContext

# FROZEN after Day 2 - never rename a field without explicit team sync.
# TypedDict does not enforce keys at runtime; mismatches surface as KeyErrors.


@dataclass(frozen=True)
class TenantConfig:
    """Resolved per-tenant runtime configuration and decrypted provider credentials.

    Secret fields are always masked in __repr__ and __str__ so credentials cannot
    leak into logs, tracebacks, or debug snapshots.
    """

    tenant_id: str
    llm_provider: str
    llm_model: str
    llm_api_key: str = field(repr=False)
    llm_base_url: str | None = None
    intercom_token: str | None = field(default=None, repr=False)
    sentry_token: str | None = field(default=None, repr=False)
    sentry_org: str | None = None
    github_token: str | None = field(default=None, repr=False)
    github_repo: str | None = None
    signal_adapter: str = "direct"
    coral_workspace: str | None = None

    def secret_values(self) -> tuple[str | None, ...]:
        """Return all secret values for targeted redaction."""
        return (
            self.llm_api_key,
            self.intercom_token,
            self.sentry_token,
            self.github_token,
        )

    def __repr__(self) -> str:
        def _mask(value: str | None) -> str:
            return "'[REDACTED]'" if value else "None"

        return (
            "TenantConfig("
            f"tenant_id={self.tenant_id!r}, "
            f"llm_provider={self.llm_provider!r}, "
            f"llm_model={self.llm_model!r}, "
            f"llm_api_key={_mask(self.llm_api_key)}, "
            f"llm_base_url={self.llm_base_url!r}, "
            f"intercom_token={_mask(self.intercom_token)}, "
            f"sentry_token={_mask(self.sentry_token)}, "
            f"sentry_org={self.sentry_org!r}, "
            f"github_token={_mask(self.github_token)}, "
            f"github_repo={self.github_repo!r}, "
            f"signal_adapter={self.signal_adapter!r}, "
            f"coral_workspace={self.coral_workspace!r}"
            ")"
        )


class NexusState(TypedDict):
    ticket: TicketContext                  # set externally by webhook handler before invoke
    result_set: list[dict]                 # written by: coral_agent
    sentry_signal: SentrySignal | None     # written by: signal_agent
    slack_signal: SlackSignal | None       # written by: signal_agent
    deploy_signal: DeploySignal | None     # written by: signal_agent
    linear_signal: LinearSignal | None     # written by: signal_agent
    brief: TechnicalBrief | None           # written by: synthesis_agent
    dispatched: bool                       # written by: dispatch_agent
    pattern_match: dict | None             # written by: ticket_agent
    tenant_config: Optional[TenantConfig]  # set externally by webhook handler in live mode
