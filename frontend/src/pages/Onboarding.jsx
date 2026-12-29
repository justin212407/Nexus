import React, { useCallback, useEffect, useState } from "react";
import {
  ArrowLeft,
  ArrowRight,
  CheckCircle2,
  Copy,
  Cpu,
  GitBranch,
  MessageSquare,
  ShieldAlert,
  ShieldCheck,
  TriangleAlert,
} from "lucide-react";
import { WorkspacePageShell } from "@/components/PageShell";
import {
  fetchOnboardingStatus,
  saveProviderSecret,
  validateProviderCredential,
} from "@/lib/auth";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Progress } from "@/components/ui/progress";

const STEPS = [
  {
    id: "llm",
    number: 1,
    title: "LLM provider",
    shortLabel: "LLM",
    icon: Cpu,
    description:
      "Choose your model provider and verify your API key. Keys are encrypted at rest and never returned to the browser.",
  },
  {
    id: "intercom",
    number: 2,
    title: "Intercom",
    shortLabel: "Intercom",
    icon: MessageSquare,
    description:
      "Connect your Intercom access token so NEXUS can read conversation context and dispatch approved replies.",
  },
  {
    id: "sentry",
    number: 3,
    title: "Sentry",
    shortLabel: "Sentry",
    icon: ShieldAlert,
    description:
      "Provide your Sentry organization slug and auth token to correlate live stack traces and error spikes.",
  },
  {
    id: "github",
    number: 4,
    title: "GitHub",
    shortLabel: "GitHub",
    icon: GitBranch,
    description:
      "Connect your repository in owner/repo format and token so NEXUS can correlate recent deployments and commits.",
  },
];

const LLM_PROVIDERS = [
  { value: "anthropic", label: "Anthropic" },
  { value: "openrouter", label: "OpenRouter" },
  { value: "openai_compatible", label: "OpenAI-compatible" },
];

export default function Onboarding({
  tenantConfig,
  user,
  onNavigate,
  onLogout,
}) {
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState(null);
  const [statusData, setStatusData] = useState(null);
  const [activeStepIndex, setActiveStepIndex] = useState(0);

  // Non-secret config values
  const [llmProvider, setLlmProvider] = useState("anthropic");
  const [llmModel, setLlmModel] = useState("claude-sonnet-4-20250514");
  const [llmBaseUrl, setLlmBaseUrl] = useState("");
  const [intercomWorkspaceId, setIntercomWorkspaceId] = useState("");
  const [sentryOrg, setSentryOrg] = useState("");
  const [githubRepo, setGithubRepo] = useState("");

  // Ephemeral secret values (in component memory ONLY, cleared immediately after save)
  const [secrets, setSecrets] = useState({
    llm: "",
    intercom: "",
    sentry: "",
    github: "",
  });

  const [busyAction, setBusyAction] = useState(null);
  const [stepFeedback, setStepFeedback] = useState({});
  const [webhookCopyState, setWebhookCopyState] = useState(null);

  const isSingleHost = Boolean(tenantConfig?.single_host_mode);
  const tenantSlug =
    tenantConfig?.tenant?.slug || statusData?.tenant_slug || user?.tenant_slug || "";
  const singleHostWebhookUrl = isSingleHost
    ? tenantConfig?.tenant?.webhook_url ||
      (tenantSlug
        ? `${typeof window !== "undefined" ? window.location.origin : ""}/webhook/intercom/${tenantSlug}`
        : "")
    : "";

  const handleCopyWebhookUrl = async () => {
    if (!singleHostWebhookUrl) return;
    if (!navigator.clipboard?.writeText) {
      setWebhookCopyState("manual");
      return;
    }
    try {
      await navigator.clipboard.writeText(singleHostWebhookUrl);
      setWebhookCopyState("copied");
      setTimeout(() => setWebhookCopyState(null), 1500);
    } catch {
      setWebhookCopyState("manual");
    }
  };

  const loadStatus = useCallback(async () => {
    setLoading(true);
    setLoadError(null);
    try {
      const data = await fetchOnboardingStatus();
      setStatusData(data);
      const s = data.settings || {};
      if (s.llm_provider) setLlmProvider(s.llm_provider);
      if (s.llm_model) setLlmModel(s.llm_model);
      if (s.llm_base_url) setLlmBaseUrl(s.llm_base_url);
      if (s.intercom_workspace_id)
        setIntercomWorkspaceId(s.intercom_workspace_id);
      if (s.sentry_org) setSentryOrg(s.sentry_org);
      if (s.github_repo) setGithubRepo(s.github_repo);
    } catch (err) {
      setLoadError(err.message);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    loadStatus();
  }, [loadStatus]);

  const providersByName = {};
  for (const item of statusData?.providers || []) {
    providersByName[item.provider] = item;
  }

  const configuredCount = STEPS.filter(
    (step) => providersByName[step.id]?.configured,
  ).length;
  const progressPct = Math.round((configuredCount / STEPS.length) * 100);
  const activeStep = STEPS[activeStepIndex];

  const buildPayload = (providerId) => {
    const secret = (secrets[providerId] || "").trim();
    if (providerId === "llm") {
      const payload = {
        secret,
        llm_provider: llmProvider,
        llm_model: llmModel.trim(),
      };
      if (llmProvider === "openai_compatible") {
        payload.llm_base_url = llmBaseUrl.trim();
      }
      return payload;
    }
    if (providerId === "intercom") {
      const payload = { secret };
      if (intercomWorkspaceId.trim()) {
        payload.intercom_workspace_id = intercomWorkspaceId.trim();
      }
      return payload;
    }
    if (providerId === "sentry") {
      return {
        secret,
        sentry_org: sentryOrg.trim(),
      };
    }
    if (providerId === "github") {
      return {
        secret,
        github_repo: githubRepo.trim(),
      };
    }
    return { secret };
  };

  const setFeedbackFor = (providerId, value) => {
    setStepFeedback((prev) => ({ ...prev, [providerId]: value }));
  };

  const handleValidate = async (providerId) => {
    const payload = buildPayload(providerId);
    if (!payload.secret) {
      setFeedbackFor(providerId, {
        kind: "error",
        message: "Enter a credential value before testing the connection.",
      });
      return;
    }
    setBusyAction(`validate:${providerId}`);
    setFeedbackFor(providerId, null);
    try {
      const result = await validateProviderCredential(providerId, payload);
      setFeedbackFor(providerId, {
        kind: "success",
        message: result.detail || "Connection verified.",
      });
    } catch (err) {
      setFeedbackFor(providerId, {
        kind: "error",
        message: err.message,
      });
    } finally {
      setBusyAction(null);
    }
  };

  const handleSave = async (providerId) => {
    const payload = buildPayload(providerId);
    if (!payload.secret) {
      setFeedbackFor(providerId, {
        kind: "error",
        message: "Enter a credential value before saving.",
      });
      return;
    }
    setBusyAction(`save:${providerId}`);
    setFeedbackFor(providerId, null);
    try {
      const result = await saveProviderSecret(providerId, payload);
      // Immediately wipe secret plaintext from React state after saving.
      setSecrets((prev) => ({ ...prev, [providerId]: "" }));
      setFeedbackFor(providerId, {
        kind: "success",
        message: `${result.status === "rotated" ? "Credential rotated" : "Credential saved and verified"} (v${result.key_version}).`,
      });
      await loadStatus();
    } catch (err) {
      setFeedbackFor(providerId, {
        kind: "error",
        message: err.message,
      });
    } finally {
      setBusyAction(null);
    }
  };

  const currentProviderMeta = providersByName[activeStep.id];
  const currentFeedback = stepFeedback[activeStep.id];
  const isValidating = busyAction === `validate:${activeStep.id}`;
  const isSaving = busyAction === `save:${activeStep.id}`;

  return (
    <WorkspacePageShell
      title="Workspace onboarding"
      description="Connect your LLM, Intercom, Sentry, and GitHub credentials to activate live escalation triage."
      activePage="onboarding"
      tenant={tenantConfig?.tenant}
      user={user}
      onNavigate={onNavigate}
      onLogout={onLogout}
      headerActions={
        statusData?.ready_for_pipeline ? (
          <Badge
            variant="outline"
            className="gap-1.5 border-success/30 bg-success-foreground text-success"
          >
            <ShieldCheck className="size-3.5" />
            Ready for live escalations
          </Badge>
        ) : (
          <Badge variant="outline" className="tabular-nums text-ink-secondary">
            {configuredCount} of {STEPS.length} providers configured
          </Badge>
        )
      }
    >
      {loadError && (
        <div
          role="alert"
          className="mb-6 flex items-start justify-between gap-3 rounded-lg border border-destructive/25 bg-destructive/10 px-4 py-3 text-xs text-destructive"
        >
          <div className="flex items-start gap-2">
            <TriangleAlert className="mt-0.5 size-4 shrink-0" />
            <span>{loadError}</span>
          </div>
          <Button variant="outline" size="xs" onClick={loadStatus}>
            Retry
          </Button>
        </div>
      )}

      <div className="mb-6 rounded-xl border bg-card p-5">
        <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
          <span className="font-medium text-foreground">Setup progress</span>
          <span className="tabular-nums text-muted-foreground">
            {configuredCount}/{STEPS.length} configured ({progressPct}%)
          </span>
        </div>
        <Progress value={progressPct} className="mt-2.5" />

        <div
          role="tablist"
          aria-label="Onboarding steps"
          className="mt-4 grid grid-cols-2 gap-2 sm:grid-cols-4"
        >
          {STEPS.map((step, index) => {
            const StepIcon = step.icon;
            const configured = Boolean(providersByName[step.id]?.configured);
            const selected = index === activeStepIndex;
            return (
              <button
                key={step.id}
                type="button"
                role="tab"
                aria-selected={selected}
                onClick={() => setActiveStepIndex(index)}
                className={`flex items-center justify-between gap-2 rounded-lg border px-3 py-2.5 text-left text-xs transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring ${
                  selected
                    ? "border-primary bg-accent text-foreground"
                    : "border-border bg-background text-ink-secondary hover:bg-muted/60"
                }`}
              >
                <span className="flex items-center gap-2 font-medium">
                  <StepIcon className="size-3.5 shrink-0" />
                  <span>
                    {step.number}. {step.shortLabel}
                  </span>
                </span>
                {configured && (
                  <CheckCircle2
                    className="size-3.5 shrink-0 text-success"
                    aria-label="Configured"
                  />
                )}
              </button>
            );
          })}
        </div>

        {isSingleHost && singleHostWebhookUrl && (
          <div className="mt-4 border-t pt-4">
            <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between">
              <div className="min-w-0 flex-1 space-y-1">
                <Label htmlFor="onb-webhook-url" className="text-xs">
                  Intercom webhook URL
                </Label>
                <div className="flex items-center gap-2">
                  <Input
                    id="onb-webhook-url"
                    readOnly
                    value={singleHostWebhookUrl}
                    className="bg-muted/40 font-mono text-xs"
                  />
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    onClick={handleCopyWebhookUrl}
                  >
                    <Copy className="size-3.5" />
                    {webhookCopyState === "copied" ? "Copied" : "Copy"}
                  </Button>
                </div>
                {webhookCopyState === "manual" && (
                  <p role="status" className="text-xs text-muted-foreground">
                    Clipboard unavailable. Select and copy the URL above manually.
                  </p>
                )}
              </div>
            </div>
          </div>
        )}
      </div>

      <section
        aria-label={activeStep.title}
        className="rounded-xl border bg-card p-6"
      >
        <div className="flex flex-wrap items-start justify-between gap-3 border-b pb-4">
          <div>
            <p className="text-xs font-medium text-muted-foreground">
              Step {activeStep.number} of {STEPS.length}
            </p>
            <h2 className="mt-0.5 text-lg font-semibold tracking-tight">
              {activeStep.title}
            </h2>
            <p className="mt-1 text-sm text-ink-secondary">
              {activeStep.description}
            </p>
          </div>
          {currentProviderMeta?.configured ? (
            <Badge
              variant="outline"
              className="gap-1 border-success/30 bg-success-foreground text-success"
            >
              <CheckCircle2 className="size-3" />
              Configured (v{currentProviderMeta.key_version})
            </Badge>
          ) : (
            <Badge variant="outline" className="text-muted-foreground">
              Not configured
            </Badge>
          )}
        </div>

        {loading && !statusData ? (
          <p className="py-6 text-sm text-muted-foreground">
            Loading workspace configuration…
          </p>
        ) : (
          <div className="mt-5 space-y-4">
            {activeStep.id === "llm" && (
              <>
                <div className="grid gap-4 sm:grid-cols-2">
                  <div className="space-y-1.5">
                    <Label htmlFor="onb-llm-provider">LLM provider</Label>
                    <select
                      id="onb-llm-provider"
                      value={llmProvider}
                      onChange={(event) => setLlmProvider(event.target.value)}
                      className="h-8 w-full rounded-lg border border-input bg-background px-2.5 text-sm outline-none focus-visible:border-ring focus-visible:ring-3 focus-visible:ring-ring/50"
                    >
                      {LLM_PROVIDERS.map((opt) => (
                        <option key={opt.value} value={opt.value}>
                          {opt.label}
                        </option>
                      ))}
                    </select>
                  </div>
                  <div className="space-y-1.5">
                    <Label htmlFor="onb-llm-model">Model name</Label>
                    <Input
                      id="onb-llm-model"
                      type="text"
                      className="font-mono"
                      placeholder="claude-sonnet-4-20250514"
                      value={llmModel}
                      onChange={(event) => setLlmModel(event.target.value)}
                    />
                  </div>
                </div>

                {llmProvider === "openai_compatible" && (
                  <div className="space-y-1.5">
                    <Label htmlFor="onb-llm-base-url">Base URL</Label>
                    <Input
                      id="onb-llm-base-url"
                      type="url"
                      className="font-mono"
                      placeholder="https://api.example.com/v1"
                      value={llmBaseUrl}
                      onChange={(event) => setLlmBaseUrl(event.target.value)}
                    />
                  </div>
                )}

                <div className="space-y-1.5">
                  <Label htmlFor="onb-llm-secret">LLM API key</Label>
                  <Input
                    id="onb-llm-secret"
                    type="password"
                    autoComplete="off"
                    placeholder={
                      currentProviderMeta?.configured
                        ? "Enter a new key to rotate"
                        : "sk-..."
                    }
                    value={secrets.llm}
                    onChange={(event) =>
                      setSecrets((prev) => ({
                        ...prev,
                        llm: event.target.value,
                      }))
                    }
                  />
                </div>
              </>
            )}

            {activeStep.id === "intercom" && (
              <>
                <div className="space-y-1.5">
                  <Label htmlFor="onb-intercom-secret">
                    Intercom access token
                  </Label>
                  <Input
                    id="onb-intercom-secret"
                    type="password"
                    autoComplete="off"
                    placeholder={
                      currentProviderMeta?.configured
                        ? "Enter a new token to rotate"
                        : "dG9r..."
                    }
                    value={secrets.intercom}
                    onChange={(event) =>
                      setSecrets((prev) => ({
                        ...prev,
                        intercom: event.target.value,
                      }))
                    }
                  />
                </div>
                <div className="space-y-1.5">
                  <Label htmlFor="onb-intercom-workspace">
                    Intercom workspace ID (optional)
                  </Label>
                  <Input
                    id="onb-intercom-workspace"
                    type="text"
                    className="font-mono"
                    placeholder="Detected automatically on verification"
                    value={intercomWorkspaceId}
                    onChange={(event) =>
                      setIntercomWorkspaceId(event.target.value)
                    }
                  />
                </div>
              </>
            )}

            {activeStep.id === "sentry" && (
              <>
                <div className="space-y-1.5">
                  <Label htmlFor="onb-sentry-org">
                    Sentry organization slug
                  </Label>
                  <Input
                    id="onb-sentry-org"
                    type="text"
                    className="font-mono"
                    placeholder="acme-engineering"
                    value={sentryOrg}
                    onChange={(event) => setSentryOrg(event.target.value)}
                  />
                </div>
                <div className="space-y-1.5">
                  <Label htmlFor="onb-sentry-secret">Sentry auth token</Label>
                  <Input
                    id="onb-sentry-secret"
                    type="password"
                    autoComplete="off"
                    placeholder={
                      currentProviderMeta?.configured
                        ? "Enter a new token to rotate"
                        : "sntrys_..."
                    }
                    value={secrets.sentry}
                    onChange={(event) =>
                      setSecrets((prev) => ({
                        ...prev,
                        sentry: event.target.value,
                      }))
                    }
                  />
                </div>
              </>
            )}

            {activeStep.id === "github" && (
              <>
                <div className="space-y-1.5">
                  <Label htmlFor="onb-github-repo">
                    GitHub repository (owner/repo)
                  </Label>
                  <Input
                    id="onb-github-repo"
                    type="text"
                    className="font-mono"
                    placeholder="acme/web-app"
                    value={githubRepo}
                    onChange={(event) => setGithubRepo(event.target.value)}
                  />
                </div>
                <div className="space-y-1.5">
                  <Label htmlFor="onb-github-secret">GitHub token</Label>
                  <Input
                    id="onb-github-secret"
                    type="password"
                    autoComplete="off"
                    placeholder={
                      currentProviderMeta?.configured
                        ? "Enter a new token to rotate"
                        : "github_pat_..."
                    }
                    value={secrets.github}
                    onChange={(event) =>
                      setSecrets((prev) => ({
                        ...prev,
                        github: event.target.value,
                      }))
                    }
                  />
                </div>
              </>
            )}

            {currentFeedback && (
              <div
                role={currentFeedback.kind === "error" ? "alert" : "status"}
                aria-live="polite"
                className={`flex items-start gap-2 rounded-lg border px-3.5 py-2.5 text-xs ${
                  currentFeedback.kind === "error"
                    ? "border-destructive/25 bg-destructive/10 text-destructive"
                    : "border-success/25 bg-success-foreground text-success"
                }`}
              >
                {currentFeedback.kind === "error" ? (
                  <TriangleAlert className="mt-0.5 size-4 shrink-0" />
                ) : (
                  <CheckCircle2 className="mt-0.5 size-4 shrink-0" />
                )}
                <span>{currentFeedback.message}</span>
              </div>
            )}

            <div className="flex flex-wrap items-center justify-between gap-3 border-t pt-4">
              <div className="flex flex-wrap items-center gap-2">
                <Button
                  type="button"
                  variant="outline"
                  disabled={Boolean(busyAction)}
                  onClick={() => handleValidate(activeStep.id)}
                >
                  {isValidating ? "Testing…" : "Test connection"}
                </Button>
                <Button
                  type="button"
                  disabled={Boolean(busyAction)}
                  onClick={() => handleSave(activeStep.id)}
                >
                  {isSaving ? "Saving…" : "Save & verify"}
                </Button>
              </div>

              <div className="flex items-center gap-2">
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  disabled={activeStepIndex === 0}
                  onClick={() => setActiveStepIndex((i) => Math.max(0, i - 1))}
                >
                  <ArrowLeft className="size-3.5" />
                  Previous
                </Button>
                {activeStepIndex < STEPS.length - 1 ? (
                  <Button
                    type="button"
                    variant="ghost"
                    size="sm"
                    onClick={() =>
                      setActiveStepIndex((i) =>
                        Math.min(STEPS.length - 1, i + 1),
                      )
                    }
                  >
                    Next
                    <ArrowRight className="size-3.5" />
                  </Button>
                ) : (
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    onClick={() => onNavigate("/")}
                  >
                    Open workspace
                    <ArrowRight className="size-3.5" />
                  </Button>
                )}
              </div>
            </div>
          </div>
        )}
      </section>
    </WorkspacePageShell>
  );
}
