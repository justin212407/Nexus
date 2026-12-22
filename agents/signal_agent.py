from datetime import datetime

from config import settings
from models.signals import DeploySignal, LinearSignal, SentrySignal, SlackSignal
from pipeline.state import NexusState


def _minutes_before_ticket(ticket_created_at: datetime, raw_deploy_time: str | None) -> int | None:
    if not raw_deploy_time:
        return None
    try:
        deploy_time = datetime.fromisoformat(raw_deploy_time)
    except ValueError:
        return None

    ticket_time = ticket_created_at
    if (ticket_time.tzinfo is None) != (deploy_time.tzinfo is None):
        if ticket_time.tzinfo is None:
            ticket_time = ticket_time.replace(tzinfo=deploy_time.tzinfo)
        else:
            deploy_time = deploy_time.replace(tzinfo=ticket_time.tzinfo)

    return int((ticket_time - deploy_time).total_seconds() / 60)


def run_signal_agent(state: NexusState) -> dict:
    """Transforms raw signal rows into typed signal dataclasses."""

    rows = state["result_set"]
    ticket = state["ticket"]
    tenant_config = state.get("tenant_config")
    direct_live_mode = (
        not settings.DEMO_MODE
        and (
            tenant_config is None
            or (tenant_config.signal_adapter or "direct").strip().lower() == "direct"
        )
    )

    sentry_rows = [row for row in rows if row.get("sentry_issue_id")]
    if sentry_rows:
        row = sentry_rows[0]
        sentry = SentrySignal(
            found=True,
            issue_id=row["sentry_issue_id"],
            error_title=row["error_title"],
            culprit=row["error_culprit"],
            first_seen=row["error_first_seen"],
            occurrences=row.get("error_occurrences") or 0,
            affected_users=row.get("affected_users") or 0,
            level=row.get("error_level"),
        )
    else:
        sentry = SentrySignal(
            found=False,
            issue_id=None,
            error_title=None,
            culprit=None,
            first_seen=None,
            occurrences=0,
            affected_users=0,
            level=None,
        )

    if direct_live_mode:
        slack = SlackSignal(
            found=False,
            thread_count=0,
            earliest_mention=None,
            messages=[],
            already_known=False,
        )
    else:
        slack_rows = [row for row in rows if row.get("slack_message")]
        slack = SlackSignal(
            found=bool(slack_rows),
            thread_count=len(slack_rows),
            earliest_mention=slack_rows[0]["slack_thread_ts"] if slack_rows else None,
            messages=[
                {
                    "author": row["slack_author"],
                    "text": row["slack_message"],
                    "ts": row["slack_thread_ts"],
                }
                for row in slack_rows
            ],
            already_known=bool(slack_rows),
        )

    deploy_rows = [row for row in rows if row.get("deploy_sha")]
    if deploy_rows:
        row = deploy_rows[0]
        deploy = DeploySignal(
            found=True,
            deploy_sha=row["deploy_sha"],
            deploy_time=row.get("deploy_time"),
            minutes_before_ticket=_minutes_before_ticket(
                ticket.created_at,
                row.get("deploy_time"),
            ),
            description=row.get("deploy_description"),
        )
    else:
        deploy = DeploySignal(
            found=False,
            deploy_sha=None,
            deploy_time=None,
            minutes_before_ticket=None,
            description=None,
        )

    if direct_live_mode:
        linear = LinearSignal(
            found=False,
            issue_id=None,
            issue_title=None,
            status=None,
            assignee=None,
        )
    else:
        linear_rows = [row for row in rows if row.get("linear_issue_id")]
        if linear_rows:
            row = linear_rows[0]
            linear = LinearSignal(
                found=True,
                issue_id=row["linear_issue_id"],
                issue_title=row["linear_title"],
                status=row["linear_status"],
                assignee=row.get("linear_assignee"),
            )
        else:
            linear = LinearSignal(
                found=False,
                issue_id=None,
                issue_title=None,
                status=None,
                assignee=None,
            )

    return {
        "sentry_signal": sentry,
        "slack_signal": slack,
        "deploy_signal": deploy,
        "linear_signal": linear,
    }
