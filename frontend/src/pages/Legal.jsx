import React, { useCallback, useEffect, useState } from "react";
import {
  Activity,
  ArrowLeft,
  ArrowRight,
  CheckCircle2,
  Clock,
  FileText,
  Lock,
  RefreshCw,
  Server,
  Shield,
  ShieldAlert,
  TriangleAlert,
} from "lucide-react";
import { Logo } from "@/components/Icon";
import { LegalFooter } from "@/components/PageShell";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Separator } from "@/components/ui/separator";
import { normalizePathname } from "@/lib/auth";

export const LEGAL_PAGES = [
  {
    path: "/terms",
    shortLabel: "Terms",
    title: "Terms of Service",
    category: "Legal",
    summary:
      "Pilot terms governing hosted NEXUS workspaces, bring-your-own credentials, human-reviewed dispatch, and data export.",
    icon: FileText,
  },
  {
    path: "/privacy",
    shortLabel: "Privacy",
    title: "Privacy Policy",
    category: "Privacy",
    summary:
      "What workspace, account, ticket, and audit data NEXUS stores, how per-tenant isolation works, and how to export or delete data.",
    icon: Lock,
  },
  {
    path: "/dpa",
    shortLabel: "DPA",
    title: "Data Processing Addendum",
    category: "Compliance",
    summary:
      "Summary of controller and processor roles, encryption at rest, subprocessor boundaries, breach notification, and deletion controls.",
    icon: Shield,
  },
  {
    path: "/subprocessors",
    shortLabel: "Subprocessors",
    title: "Subprocessor List",
    category: "Compliance",
    summary:
      "Infrastructure subprocessors operating the NEXUS pilot host alongside customer-configured BYO integrations.",
    icon: Server,
  },
  {
    path: "/security",
    shortLabel: "Security",
    title: "Security & Responsible Disclosure",
    category: "Security",
    summary:
      "How to report a security issue responsibly, what to expect during triage, and how NEXUS isolates tenant data and sessions.",
    icon: ShieldAlert,
  },
  {
    path: "/status",
    shortLabel: "Status",
    title: "Pilot Status & Health",
    category: "Operations",
    summary:
      "Live service liveness and readiness probes, nightly backup schedule, recovery targets, and pilot incident contact.",
    icon: Activity,
  },
];

export const LEGAL_PUBLIC_PATHS = new Set(LEGAL_PAGES.map((page) => page.path));

export function isLegalPublicPath(pathname) {
  return LEGAL_PUBLIC_PATHS.has(normalizePathname(pathname));
}

const INFRASTRUCTURE_SUBPROCESSORS = [
  {
    name: "Oracle Cloud Infrastructure (OCI)",
    purpose: "Single-node ARM64 application compute and persistent block storage (/data)",
    dataScope: "Encrypted SQLite databases, application runtime state, rotated structured logs",
    location: "Operator-selected OCI region",
  },
  {
    name: "Cloudflare",
    purpose: "Authoritative DNS, Cloudflare R2 encrypted backup storage, and Turnstile signup verification",
    dataScope: "DNS resolution, AES-256-CBC encrypted backup archives, bot-check tokens during signup",
    location: "Global edge and R2 storage region",
  },
  {
    name: "Brevo or Resend",
    purpose: "Transactional email delivery for workspace verification and password resets",
    dataScope: "Operator email addresses and single-use verification or reset links",
    location: "EU or US transactional mail infrastructure",
  },
];

const BYO_CUSTOMER_PROVIDERS = [
  {
    name: "Intercom",
    purpose: "Inbound escalation webhooks, conversation context, and human-approved replies or internal notes",
    credentialModel: "Customer-owned access token and webhook signing secret",
  },
  {
    name: "Sentry",
    purpose: "Correlated application error and stack trace lookup during escalation analysis",
    credentialModel: "Customer-owned API token and organization slug",
  },
  {
    name: "GitHub",
    purpose: "Recent deployment and commit lookup for root-cause correlation",
    credentialModel: "Customer-owned fine-grained personal access token",
  },
  {
    name: "Customer-Chosen LLM Provider",
    purpose: "Technical brief synthesis and response drafting (Anthropic, OpenRouter, or OpenAI-compatible endpoint)",
    credentialModel: "Customer-owned API key encrypted per tenant with AES-256-GCM",
  },
];

const CHECK_LABELS = {
  database: "Control and tenant SQLite database",
  data_directory: "Persistent data directory",
  disk_space: "Available disk headroom",
  worker: "Background job runner",
};

function deriveContactDomain(tenantConfig) {
  const base = (tenantConfig?.base_domain || "").trim().toLowerCase();
  return base || "nexus-pilot.example";
}

function Section({ title, children }) {
  return (
    <section className="space-y-3 py-6 first:pt-0 last:pb-0">
      <h2 className="text-base font-semibold tracking-tight text-foreground">
        {title}
      </h2>
      <div className="space-y-3 text-sm leading-relaxed text-ink-secondary">
        {children}
      </div>
    </section>
  );
}

function TermsContent({ onNavigate }) {
  return (
    <div className="divide-y divide-border">
      <Section title="1. Pilot service and availability notice">
        <p>
          NEXUS is currently provided as a pilot escalation workspace hosted on
          single-node Oracle Cloud Always Free infrastructure. During the pilot,
          the service is offered on a best-effort basis without a commercial
          uptime SLA, guaranteed response time, or redundant failover.
        </p>
        <p>
          Planned maintenance and operational notes are published on the{" "}
          <a
            href="/status"
            onClick={(event) => {
              event.preventDefault();
              onNavigate("/status");
            }}
            className="font-medium text-primary underline-offset-4 hover:underline"
          >
            Pilot Status
          </a>{" "}
          page.
        </p>
      </Section>

      <Section title="2. Bring-your-own credentials and third-party accounts">
        <p>
          Workspaces connect their own Intercom, Sentry, GitHub, and LLM
          provider credentials. You are responsible for maintaining valid API
          keys, respecting each provider&apos;s terms of service and rate
          limits, and covering any usage charges billed directly by those
          providers.
        </p>
        <p>
          NEXUS stores tenant credentials encrypted at rest using AES-256-GCM
          and uses them solely to run escalation analysis and actions initiated
          within your workspace.
        </p>
      </Section>

      <Section title="3. Human-reviewed dispatch">
        <p>
          NEXUS prepares technical briefs and draft customer replies using
          configured engineering signals and your chosen language model. Your
          support and engineering personnel remain responsible for reviewing,
          editing, and explicitly approving every external customer reply,
          internal note, or escalation dispatched from the workspace.
        </p>
      </Section>

      <Section title="4. Acceptable use">
        <p>
          You agree not to use NEXUS to transmit unlawful content, conduct
          credential stuffing or denial-of-service traffic, probe or attempt to
          bypass tenant isolation boundaries, or submit fabricated webhooks at
          abusive rates.
        </p>
      </Section>

      <Section title="5. Suspension, termination, and data export">
        <p>
          You may stop using NEXUS at any time and request a full workspace
          export or permanent deletion. The platform operator may temporarily
          suspend a workspace if needed to protect platform security, stop
          abuse, or resolve an active incident, and will notify the workspace
          owner when practical.
        </p>
      </Section>
    </div>
  );
}

function PrivacyContent({ contactDomain, onNavigate }) {
  return (
    <div className="divide-y divide-border">
      <Section title="1. Data we collect">
        <p>
          To operate an isolated support workspace, NEXUS stores the following
          categories of data:
        </p>
        <ul className="list-disc space-y-1.5 pl-5">
          <li>
            <strong className="font-medium text-foreground">
              Workspace metadata:
            </strong>{" "}
            company display name, workspace slug, status, and optional verified
            custom domain.
          </li>
          <li>
            <strong className="font-medium text-foreground">
              Account records:
            </strong>{" "}
            operator email address, Argon2id password hash, verification and
            reset token hashes, and server-side session token hashes.
          </li>
          <li>
            <strong className="font-medium text-foreground">
              Support tickets and technical briefs:
            </strong>{" "}
            inbound webhook ticket payloads, customer email addresses,
            correlated engineering evidence, AI-drafted responses, and operator
            review actions stored inside your tenant&apos;s dedicated SQLite
            database.
          </li>
          <li>
            <strong className="font-medium text-foreground">
              Encrypted provider credentials:
            </strong>{" "}
            API tokens and webhook secrets you supply for Intercom, Sentry,
            GitHub, and your LLM provider, encrypted with AES-256-GCM.
          </li>
          <li>
            <strong className="font-medium text-foreground">
              Security and operational audit logs:
            </strong>{" "}
            authentication events, credential changes, administrative actions,
            and structured request logs with secrets and emails redacted.
          </li>
        </ul>
      </Section>

      <Section title="2. How we use your data">
        <p>
          NEXUS uses workspace data exclusively to authenticate operators,
          analyze incoming support escalations, display evidence, dispatch
          operator-approved actions, and protect platform reliability. NEXUS
          does not sell customer data, send ticket bodies to third-party
          analytics tools, or use tenant ticket data to train foundation models.
        </p>
      </Section>

      <Section title="3. Tenant isolation and backups">
        <p>
          Each workspace is routed by hostname to its own SQLite database file
          and tenant-scoped event stream. Nightly online backups run at{" "}
          <code className="rounded bg-muted px-1.5 py-0.5 font-mono text-xs text-foreground">
            03:15 UTC
          </code>
          , are encrypted before leaving the host, and are stored in Cloudflare
          R2 with 7 daily and 4 weekly archives retained.
        </p>
        <p>
          See the{" "}
          <a
            href="/subprocessors"
            onClick={(event) => {
              event.preventDefault();
              onNavigate("/subprocessors");
            }}
            className="font-medium text-primary underline-offset-4 hover:underline"
          >
            Subprocessor List
          </a>{" "}
          for the complete list of infrastructure services.
        </p>
      </Section>

      <Section title="4. Retention, export, and deletion rights">
        <p>
          Active workspace records are retained while your workspace remains
          active. Workspace owners may request a complete export of tenant
          records or permanent workspace deletion at any time by contacting{" "}
          <code className="rounded bg-muted px-1.5 py-0.5 font-mono text-xs text-foreground">
            privacy@{contactDomain}
          </code>
          . Deleted tenant databases are removed from active storage immediately
          and age out of encrypted backup archives within the 4-week retention
          cycle.
        </p>
      </Section>
    </div>
  );
}

function DpaContent({ contactDomain, onNavigate }) {
  return (
    <div className="divide-y divide-border">
      <Section title="1. Roles and processing instructions">
        <p>
          For personal data contained in support tickets, customer contact
          records, and escalation notes, the workspace organization acts as the
          Data Controller and the NEXUS platform operator acts as the Data
          Processor. Processing occurs solely on documented instructions
          expressed through workspace configuration, webhook delivery, and
          operator actions.
        </p>
      </Section>

      <Section title="2. Technical and organizational security measures">
        <ul className="list-disc space-y-1.5 pl-5">
          <li>
            Dedicated per-tenant SQLite database files separated from the shared
            control database.
          </li>
          <li>
            AES-256-GCM encryption at rest for tenant provider credentials, with
            the master key kept outside the database and backup bucket.
          </li>
          <li>
            TLS encryption in transit managed by Caddy with strict security
            headers (HSTS, CSP, frame denial, and nosniff).
          </li>
          <li>
            Host-only HttpOnly Secure session cookies, Argon2id password
            hashing, CSRF token validation, and Origin checks on mutating routes.
          </li>
          <li>
            Automated secret and email redaction in structured JSON server logs.
          </li>
          <li>
            Nightly encrypted online SQLite backups verified with SHA-256
            checksums and integrity checks.
          </li>
        </ul>
      </Section>

      <Section title="3. Subprocessors and BYO integrations">
        <p>
          The Controller authorizes the platform infrastructure subprocessors
          published on the{" "}
          <a
            href="/subprocessors"
            onClick={(event) => {
              event.preventDefault();
              onNavigate("/subprocessors");
            }}
            className="font-medium text-primary underline-offset-4 hover:underline"
          >
            Subprocessor List
          </a>
          . Third-party services connected with Customer-supplied API keys
          (Intercom, Sentry, GitHub, and the Customer&apos;s chosen LLM
          provider) operate under the Customer&apos;s direct contractual
          relationship with those providers.
        </p>
      </Section>

      <Section title="4. Breach notification">
        <p>
          If the operator confirms a security incident resulting in unauthorized
          access to, disclosure of, or loss of tenant personal data, the
          operator will notify affected workspace administrators without undue
          delay - targeting within 48 hours of confirmation - with known scope,
          containment actions, and recommended credential rotation steps.
        </p>
      </Section>

      <Section title="5. Data return and deletion">
        <p>
          Upon termination or written request to{" "}
          <code className="rounded bg-muted px-1.5 py-0.5 font-mono text-xs text-foreground">
            privacy@{contactDomain}
          </code>
          , the operator provides a structured export of tenant records and
          deletes the tenant database, encrypted credentials, and active
          sessions. Encrypted offline backups rotate out automatically within 28
          days.
        </p>
      </Section>
    </div>
  );
}

function SubprocessorsContent() {
  return (
    <div className="divide-y divide-border">
      <Section title="Platform infrastructure subprocessors">
        <p>
          NEXUS runs on a strict zero-recurring-cost infrastructure stack. These
          providers host or deliver core platform services for hosted pilot
          workspaces:
        </p>
        <div className="overflow-x-auto rounded-lg border border-border">
          <table className="w-full min-w-[540px] border-collapse text-left text-xs">
            <thead>
              <tr className="border-b bg-secondary/70 text-foreground">
                <th className="px-3.5 py-2.5 font-semibold">Subprocessor</th>
                <th className="px-3.5 py-2.5 font-semibold">Role</th>
                <th className="px-3.5 py-2.5 font-semibold">Data scope</th>
                <th className="px-3.5 py-2.5 font-semibold">Region</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-border bg-card">
              {INFRASTRUCTURE_SUBPROCESSORS.map((item) => (
                <tr key={item.name} className="align-top">
                  <td className="px-3.5 py-3 font-medium text-foreground">
                    {item.name}
                  </td>
                  <td className="px-3.5 py-3 text-ink-secondary">
                    {item.purpose}
                  </td>
                  <td className="px-3.5 py-3 text-ink-secondary">
                    {item.dataScope}
                  </td>
                  <td className="px-3.5 py-3 text-muted-foreground">
                    {item.location}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </Section>

      <Section title="Customer-configured BYO providers">
        <p>
          Each workspace connects its own external tools using credentials
          managed inside Settings. NEXUS only transmits data to providers that
          a workspace explicitly configures:
        </p>
        <div className="overflow-x-auto rounded-lg border border-border">
          <table className="w-full min-w-[520px] border-collapse text-left text-xs">
            <thead>
              <tr className="border-b bg-secondary/70 text-foreground">
                <th className="px-3.5 py-2.5 font-semibold">Provider</th>
                <th className="px-3.5 py-2.5 font-semibold">Purpose</th>
                <th className="px-3.5 py-2.5 font-semibold">Credential model</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-border bg-card">
              {BYO_CUSTOMER_PROVIDERS.map((item) => (
                <tr key={item.name} className="align-top">
                  <td className="px-3.5 py-3 font-medium text-foreground">
                    {item.name}
                  </td>
                  <td className="px-3.5 py-3 text-ink-secondary">
                    {item.purpose}
                  </td>
                  <td className="px-3.5 py-3 text-muted-foreground">
                    {item.credentialModel}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </Section>

      <Section title="Telemetry and third-party analytics">
        <p>
          NEXUS does not send customer ticket content to third-party APM,
          error-tracking, or analytics vendors by default. External monitoring
          only checks public health endpoints (
          <code className="rounded bg-muted px-1.5 py-0.5 font-mono text-xs text-foreground">
            /health
          </code>{" "}
          and{" "}
          <code className="rounded bg-muted px-1.5 py-0.5 font-mono text-xs text-foreground">
            /ready
          </code>
          ) and receives backup heartbeats with no tenant data.
        </p>
      </Section>
    </div>
  );
}

function SecurityContent({ contactDomain }) {
  return (
    <div className="divide-y divide-border">
      <Section title="1. Reporting a vulnerability">
        <p>
          If you discover a security vulnerability, tenant isolation defect, or
          credential exposure in NEXUS, report it privately to{" "}
          <code className="rounded bg-muted px-1.5 py-0.5 font-mono text-xs text-foreground">
            security@{contactDomain}
          </code>{" "}
          or via a private GitHub Security Advisory on the NEXUS repository.
        </p>
        <p>
          Include reproduction steps, the affected hostname or endpoint, request
          IDs if available, and proof of impact without accessing or modifying
          another tenant&apos;s customer records.
        </p>
      </Section>

      <Section title="2. Response expectations">
        <ul className="list-disc space-y-1.5 pl-5">
          <li>
            Initial acknowledgement target: within 72 hours of receiving a
            report.
          </li>
          <li>
            Triage and fix updates: shared as remediation progresses, with
            coordinated disclosure after a fix is deployed and verified.
          </li>
          <li>
            Good-faith research: we ask that researchers avoid automated
            high-volume scanning that degrades single-node pilot availability
            and avoid exfiltrating tenant data.
          </li>
        </ul>
      </Section>

      <Section title="3. Architecture and security controls">
        <ul className="list-disc space-y-1.5 pl-5">
          <li>
            <strong className="font-medium text-foreground">
              Tenant isolation:
            </strong>{" "}
            host-based tenant resolution binds every request and SSE stream to a
            single tenant context and per-tenant SQLite database file.
          </li>
          <li>
            <strong className="font-medium text-foreground">
              Secret encryption:
            </strong>{" "}
            provider API tokens and webhook secrets are encrypted with
            AES-256-GCM using a host master key stored outside the repository,
            databases, and backup bucket.
          </li>
          <li>
            <strong className="font-medium text-foreground">
              Session and CSRF defense:
            </strong>{" "}
            Argon2id password hashing, hashed server-side session tokens in
            host-only HttpOnly Secure cookies, per-session CSRF tokens, Origin
            validation, and login lockout protection.
          </li>
          <li>
            <strong className="font-medium text-foreground">
              Transport and headers:
            </strong>{" "}
            automatic HTTPS via Caddy on-demand TLS with an internal host allow
            check, HSTS, Content-Security-Policy, X-Frame-Options deny, and
            disabled API docs in production.
          </li>
          <li>
            <strong className="font-medium text-foreground">
              Continuous verification:
            </strong>{" "}
            automated CI workflows run dependency audits (pip-audit and npm
            audit), Bandit static analysis, Trivy scanning, and cross-tenant
            isolation tests.
          </li>
        </ul>
      </Section>
    </div>
  );
}

function StatusContent({ contactDomain }) {
  const [probe, setProbe] = useState({
    loading: true,
    health: null,
    ready: null,
    readyStatusCode: null,
    error: null,
    checkedAt: null,
  });

  const runProbe = useCallback(async (signal) => {
    setProbe((prev) => ({ ...prev, loading: true, error: null }));
    try {
      const [healthRes, readyRes] = await Promise.all([
        fetch("/health", { signal, cache: "no-store" }),
        fetch("/ready", { signal, cache: "no-store" }),
      ]);

      const healthData = await healthRes.json().catch(() => null);
      const readyData = await readyRes.json().catch(() => null);

      if (signal?.aborted) return;

      setProbe({
        loading: false,
        health: healthRes.ok ? healthData : null,
        ready: readyData,
        readyStatusCode: readyRes.status,
        error:
          !healthRes.ok && !readyData
            ? `Health endpoint returned HTTP ${healthRes.status}.`
            : null,
        checkedAt: new Date().toLocaleTimeString([], {
          hour: "2-digit",
          minute: "2-digit",
          second: "2-digit",
        }),
      });
    } catch (err) {
      if (signal?.aborted || err?.name === "AbortError") return;
      setProbe({
        loading: false,
        health: null,
        ready: null,
        readyStatusCode: null,
        error:
          "Unable to reach live health endpoints from this browser session.",
        checkedAt: new Date().toLocaleTimeString([], {
          hour: "2-digit",
          minute: "2-digit",
          second: "2-digit",
        }),
      });
    }
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    runProbe(controller.signal);
    return () => controller.abort();
  }, [runProbe]);

  const isHealthy =
    Boolean(probe.health?.status === "ok") &&
    probe.ready?.status === "ready" &&
    probe.readyStatusCode === 200;
  const isDegraded =
    !probe.loading &&
    !probe.error &&
    (probe.ready?.status === "not_ready" ||
      (probe.readyStatusCode && probe.readyStatusCode >= 500));

  const checks = probe.ready?.checks ? Object.entries(probe.ready.checks) : [];

  return (
    <div className="divide-y divide-border">
      <Section title="Live service health">
        <div
          role="status"
          aria-live="polite"
          data-testid="status-summary-banner"
          className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-border bg-background px-4 py-3"
        >
          <div className="flex items-center gap-2.5">
            {probe.loading ? (
              <>
                <span className="size-4 animate-spin rounded-full border-2 border-primary border-r-transparent" />
                <span className="text-sm font-medium text-foreground">
                  Checking live /health and /ready probes...
                </span>
              </>
            ) : isHealthy ? (
              <>
                <CheckCircle2 className="size-4 shrink-0 text-success" />
                <span className="text-sm font-medium text-foreground">
                  All pilot systems operational
                </span>
                <Badge className="bg-success-foreground text-success hover:bg-success-foreground">
                  Operational
                </Badge>
              </>
            ) : isDegraded ? (
              <>
                <TriangleAlert className="size-4 shrink-0 text-warning" />
                <span className="text-sm font-medium text-foreground">
                  Service degraded - one or more readiness checks failed
                </span>
                <Badge className="bg-warning-foreground text-warning hover:bg-warning-foreground">
                  Degraded
                </Badge>
              </>
            ) : (
              <>
                <TriangleAlert className="size-4 shrink-0 text-destructive" />
                <span className="text-sm font-medium text-foreground">
                  Live health probe unavailable
                </span>
                <Badge variant="destructive">Unavailable</Badge>
              </>
            )}
          </div>

          <div className="flex items-center gap-3">
            {probe.checkedAt && (
              <span className="text-xs text-muted-foreground tabular-nums">
                Checked {probe.checkedAt}
              </span>
            )}
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={() => runProbe()}
              disabled={probe.loading}
            >
              <RefreshCw
                className={probe.loading ? "size-3.5 animate-spin" : "size-3.5"}
              />
              Refresh
            </Button>
          </div>
        </div>

        {probe.error && (
          <p className="text-xs text-destructive">{probe.error}</p>
        )}

        <div className="divide-y divide-border rounded-lg border border-border bg-card">
          <div className="flex flex-wrap items-center justify-between gap-2 px-4 py-3 text-xs">
            <div>
              <span className="font-medium text-foreground">
                API liveness (/health)
              </span>
              {probe.health?.version && (
                <span className="ml-2 font-mono text-muted-foreground">
                  v{probe.health.version}
                </span>
              )}
              {probe.health?.mode && (
                <span className="ml-2 font-mono text-muted-foreground">
                  mode={probe.health.mode}
                </span>
              )}
            </div>
            <span
              className={
                probe.health?.status === "ok"
                  ? "font-medium text-success"
                  : "font-medium text-muted-foreground"
              }
            >
              {probe.loading
                ? "Checking..."
                : probe.health?.status === "ok"
                  ? "Healthy"
                  : "Unreachable"}
            </span>
          </div>

          {checks.map(([key, check]) => (
            <div
              key={key}
              className="flex flex-wrap items-center justify-between gap-2 px-4 py-3 text-xs"
            >
              <div>
                <span className="font-medium text-foreground">
                  {CHECK_LABELS[key] || key}
                </span>
                {check?.detail && (
                  <span className="ml-2 font-mono text-muted-foreground">
                    {check.detail}
                  </span>
                )}
              </div>
              <span
                className={
                  check?.ok
                    ? "font-medium text-success"
                    : "font-medium text-destructive"
                }
              >
                {check?.ok ? "Ready" : "Failed"}
              </span>
            </div>
          ))}
        </div>
      </Section>

      <Section title="Backup schedule and maintenance windows">
        <div className="grid gap-4 sm:grid-cols-2">
          <div className="rounded-lg border border-border bg-background p-4">
            <div className="flex items-center gap-2 text-xs font-semibold text-foreground">
              <Clock className="size-3.5 text-primary" />
              Nightly encrypted backup window
            </div>
            <p className="mt-1.5 text-xs leading-relaxed text-ink-secondary">
              Runs daily at{" "}
              <code className="rounded bg-muted px-1 py-0.5 font-mono text-foreground">
                03:15 UTC
              </code>{" "}
              using SQLite online backup snapshots uploaded to Cloudflare R2
              (weekly archive on Sundays). Workspaces stay online during
              backups.
            </p>
          </div>
          <div className="rounded-lg border border-border bg-background p-4">
            <div className="flex items-center gap-2 text-xs font-semibold text-foreground">
              <Server className="size-3.5 text-primary" />
              Pilot recovery objectives
            </div>
            <p className="mt-1.5 text-xs leading-relaxed text-ink-secondary">
              Target RPO is up to 24 hours (nightly R2 snapshot) and target RTO
              is up to 60 minutes for a fresh Oracle VM rebuild and verified
              restore. Single-node free-tier hosting has no automatic failover.
            </p>
          </div>
        </div>
      </Section>

      <Section title="Support and incident contact">
        <p>
          During the pilot period, report service interruptions, webhook
          delivery issues, or certificate errors to{" "}
          <code className="rounded bg-muted px-1.5 py-0.5 font-mono text-xs text-foreground">
            ops@{contactDomain}
          </code>
          . Include your workspace slug, approximate UTC timestamp, and any
          shown request ID.
        </p>
      </Section>
    </div>
  );
}

export default function Legal({
  pathname,
  tenantConfig,
  user,
  onNavigate,
}) {
  const normalized = normalizePathname(pathname);
  const activePage =
    LEGAL_PAGES.find((page) => page.path === normalized) || LEGAL_PAGES[0];
  const contactDomain = deriveContactDomain(tenantConfig);
  const tenant = tenantConfig?.tenant || null;
  const hostRole = tenantConfig?.host_role || "local";
  const signupEnabled = tenantConfig?.signup_enabled !== false;

  useEffect(() => {
    document.title = `${activePage.title} - NEXUS`;
  }, [activePage.title]);

  const ActiveIcon = activePage.icon;

  return (
    <div className="flex min-h-dvh flex-col bg-background text-foreground">
      <header className="sticky top-0 z-20 flex min-h-14 flex-wrap items-center justify-between gap-3 border-b bg-card px-4 py-2 md:px-8">
        <div className="flex items-center gap-2.5">
          <a
            href="/"
            onClick={(event) => {
              event.preventDefault();
              onNavigate("/");
            }}
            className="flex items-center gap-2 text-[15px] font-bold tracking-wide text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            <Logo />
            <span>NEXUS</span>
          </a>
          {tenant?.display_name && (
            <>
              <Separator orientation="vertical" className="hidden h-5 sm:block" />
              <span className="hidden text-sm font-medium text-foreground sm:inline">
                {tenant.display_name}
              </span>
            </>
          )}
        </div>

        <div className="flex items-center gap-2">
          {user || hostRole === "local" ? (
            <Button
              variant="ghost"
              size="sm"
              onClick={() => onNavigate("/")}
            >
              <ArrowLeft className="size-3.5" />
              Back to workspace
            </Button>
          ) : hostRole === "tenant" ? (
            <Button size="sm" onClick={() => onNavigate("/login")}>
              Workspace sign in
            </Button>
          ) : (
            <>
              <Button
                variant="ghost"
                size="sm"
                onClick={() => onNavigate("/")}
              >
                Home
              </Button>
              {signupEnabled && (
                <Button size="sm" onClick={() => onNavigate("/signup")}>
                  Create workspace
                  <ArrowRight className="size-3.5" />
                </Button>
              )}
            </>
          )}
        </div>
      </header>

      <main className="mx-auto w-full max-w-4xl flex-1 px-4 py-8 md:px-8 md:py-10">
        <nav
          aria-label="Legal and operational documents"
          className="mb-6 flex flex-wrap items-center gap-1.5"
        >
          {LEGAL_PAGES.map(({ path, shortLabel, icon: NavIcon }) => {
            const isActive = path === activePage.path;
            return (
              <a
                key={path}
                href={path}
                onClick={(event) => {
                  if (
                    event.metaKey ||
                    event.ctrlKey ||
                    event.shiftKey ||
                    event.altKey
                  ) {
                    return;
                  }
                  event.preventDefault();
                  onNavigate(path);
                }}
                aria-current={isActive ? "page" : undefined}
                className={
                  isActive
                    ? "inline-flex min-h-9 items-center gap-1.5 rounded-md border border-primary/25 bg-accent px-3 py-1.5 text-xs font-medium text-primary transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                    : "inline-flex min-h-9 items-center gap-1.5 rounded-md border border-transparent bg-card px-3 py-1.5 text-xs font-medium text-ink-secondary transition-colors hover:border-border hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                }
              >
                <NavIcon className="size-3.5 shrink-0" />
                <span>{shortLabel}</span>
              </a>
            );
          })}
        </nav>

        <article className="rounded-xl border border-border bg-card p-6 sm:p-8">
          <header className="border-b border-border pb-6">
            <div className="flex flex-wrap items-center gap-2">
              <Badge
                variant="outline"
                className="gap-1.5 bg-background text-ink-secondary"
              >
                <ActiveIcon className="size-3" />
                {activePage.category}
              </Badge>
              <span className="text-xs text-muted-foreground">
                Last updated: December 2026 - Pilot release
              </span>
            </div>
            <h1 className="mt-3 text-2xl font-semibold tracking-tight text-foreground">
              {activePage.title}
            </h1>
            <p className="mt-2 max-w-2xl text-sm leading-relaxed text-ink-secondary">
              {activePage.summary}
            </p>
          </header>

          <div className="pt-6">
            {activePage.path === "/terms" && (
              <TermsContent onNavigate={onNavigate} />
            )}
            {activePage.path === "/privacy" && (
              <PrivacyContent
                contactDomain={contactDomain}
                onNavigate={onNavigate}
              />
            )}
            {activePage.path === "/dpa" && (
              <DpaContent
                contactDomain={contactDomain}
                onNavigate={onNavigate}
              />
            )}
            {activePage.path === "/subprocessors" && <SubprocessorsContent />}
            {activePage.path === "/security" && (
              <SecurityContent contactDomain={contactDomain} />
            )}
            {activePage.path === "/status" && (
              <StatusContent contactDomain={contactDomain} />
            )}
          </div>
        </article>
      </main>

      <LegalFooter onNavigate={onNavigate} />
    </div>
  );
}
