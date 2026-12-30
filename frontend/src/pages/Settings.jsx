import React, { useCallback, useEffect, useState } from "react";
import {
  CheckCircle2,
  Copy,
  Globe,
  KeyRound,
  RefreshCw,
  Trash2,
  TriangleAlert,
  Webhook,
} from "lucide-react";
import { WorkspacePageShell } from "@/components/PageShell";
import {
  deleteCustomDomain,
  deleteProviderSecret,
  fetchCustomDomain,
  fetchOnboardingStatus,
  saveCustomDomain,
  saveProviderSecret,
  updateOnboardingSettings,
  verifyCustomDomain,
} from "@/lib/auth";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";

const CORE_PROVIDERS = [
  { id: "llm", label: "LLM API key" },
  { id: "intercom", label: "Intercom access token" },
  { id: "sentry", label: "Sentry auth token" },
  { id: "github", label: "GitHub token" },
];

export default function Settings({
  tenantConfig,
  user,
  onNavigate,
  onLogout,
  onConfigRefresh,
}) {
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState(null);
  const [statusData, setStatusData] = useState(null);
  const [domainData, setDomainData] = useState(null);

  // Non-secret provider settings form
  const [formSettings, setFormSettings] = useState({
    llm_provider: "anthropic",
    llm_model: "",
    llm_base_url: "",
    sentry_org: "",
    github_repo: "",
    intercom_workspace_id: "",
  });
  const [savingSettings, setSavingSettings] = useState(false);
  const [settingsFeedback, setSettingsFeedback] = useState(null);

  // Ephemeral rotation inputs (cleared right after save)
  const [secretInputs, setSecretInputs] = useState({
    llm: "",
    intercom: "",
    sentry: "",
    github: "",
    intercom_webhook: "",
  });
  const [secretBusy, setSecretBusy] = useState(null);
  const [secretFeedback, setSecretFeedback] = useState(null);

  // Custom domain form
  const [domainInput, setDomainInput] = useState("");
  const [domainBusy, setDomainBusy] = useState(null);
  const [domainFeedback, setDomainFeedback] = useState(null);
  const [copiedKey, setCopiedKey] = useState(null);
  const [copyFailedKey, setCopyFailedKey] = useState(null);

  const loadAll = useCallback(async () => {
    setLoading(true);
    setLoadError(null);
    try {
      const [status, domain] = await Promise.all([
        fetchOnboardingStatus(),
        fetchCustomDomain(),
      ]);
      setStatusData(status);
      setDomainData(domain);
      const s = status.settings || {};
      setFormSettings({
        llm_provider: s.llm_provider || "anthropic",
        llm_model: s.llm_model || "",
        llm_base_url: s.llm_base_url || "",
        sentry_org: s.sentry_org || "",
        github_repo: s.github_repo || "",
        intercom_workspace_id: s.intercom_workspace_id || "",
      });
      setDomainInput(domain.custom_domain || "");
    } catch (err) {
      setLoadError(err.message);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    loadAll();
  }, [loadAll]);

  const providersByName = {};
  for (const item of statusData?.providers || []) {
    providersByName[item.provider] = item;
  }

  const tenantSlug =
    tenantConfig?.tenant?.slug || statusData?.tenant_slug || user?.tenant_slug || "";
  const webhookUrl = tenantConfig?.single_host_mode
    ? tenantConfig?.tenant?.webhook_url ||
      (typeof window !== "undefined"
        ? `${window.location.protocol}//${window.location.host}/webhook/intercom/${tenantSlug}`
        : `/webhook/intercom/${tenantSlug}`)
    : typeof window !== "undefined"
      ? `${window.location.protocol}//${window.location.host}/webhook/intercom`
      : "/webhook/intercom";

  const copyText = async (key, text) => {
    if (!text) return;
    setCopyFailedKey(null);
    if (!navigator.clipboard?.writeText) {
      setCopyFailedKey(key);
      return;
    }
    try {
      await navigator.clipboard.writeText(text);
      setCopiedKey(key);
      setTimeout(() => setCopiedKey(null), 1500);
    } catch {
      setCopyFailedKey(key);
    }
  };

  const handleSaveSettings = async (event) => {
    event.preventDefault();
    setSavingSettings(true);
    setSettingsFeedback(null);
    try {
      const patch = {
        llm_provider: formSettings.llm_provider || null,
        llm_model: formSettings.llm_model.trim() || null,
        llm_base_url:
          formSettings.llm_provider === "openai_compatible"
            ? formSettings.llm_base_url.trim() || null
            : null,
        sentry_org: formSettings.sentry_org.trim() || null,
        github_repo: formSettings.github_repo.trim() || null,
        intercom_workspace_id:
          formSettings.intercom_workspace_id.trim() || null,
      };
      const res = await updateOnboardingSettings(patch);
      setSettingsFeedback({
        kind: "success",
        message: "Provider configuration updated.",
      });
      setStatusData((prev) =>
        prev ? { ...prev, settings: res.settings } : prev,
      );
    } catch (err) {
      setSettingsFeedback({ kind: "error", message: err.message });
    } finally {
      setSavingSettings(false);
    }
  };

  const handleRotateSecret = async (providerId) => {
    const value = (secretInputs[providerId] || "").trim();
    if (!value) {
      setSecretFeedback({
        kind: "error",
        message: `Enter a new secret value for ${providerId}.`,
      });
      return;
    }
    setSecretBusy(`save:${providerId}`);
    setSecretFeedback(null);
    try {
      const payload = { secret: value };
      if (providerId === "llm") {
        payload.llm_provider = formSettings.llm_provider;
        payload.llm_model = formSettings.llm_model.trim();
        if (formSettings.llm_provider === "openai_compatible") {
          payload.llm_base_url = formSettings.llm_base_url.trim();
        }
      } else if (providerId === "sentry" && formSettings.sentry_org.trim()) {
        payload.sentry_org = formSettings.sentry_org.trim();
      } else if (providerId === "github" && formSettings.github_repo.trim()) {
        payload.github_repo = formSettings.github_repo.trim();
      }
      const res = await saveProviderSecret(providerId, payload);
      // Clear secret plaintext immediately after save.
      setSecretInputs((prev) => ({ ...prev, [providerId]: "" }));
      setSecretFeedback({
        kind: "success",
        message: `${providerId} secret ${res.status} (v${res.key_version}).`,
      });
      await loadAll();
    } catch (err) {
      setSecretFeedback({ kind: "error", message: err.message });
    } finally {
      setSecretBusy(null);
    }
  };

  const handleDeleteSecret = async (providerId) => {
    setSecretBusy(`delete:${providerId}`);
    setSecretFeedback(null);
    try {
      await deleteProviderSecret(providerId);
      setSecretInputs((prev) => ({ ...prev, [providerId]: "" }));
      setSecretFeedback({
        kind: "success",
        message: `${providerId} secret removed.`,
      });
      await loadAll();
    } catch (err) {
      setSecretFeedback({ kind: "error", message: err.message });
    } finally {
      setSecretBusy(null);
    }
  };

  const handleSaveCustomDomain = async (event) => {
    event.preventDefault();
    const cleaned = domainInput.trim();
    if (!cleaned) {
      setDomainFeedback({
        kind: "error",
        message: "Enter a hostname such as support.company.com.",
      });
      return;
    }
    setDomainBusy("save");
    setDomainFeedback(null);
    try {
      const res = await saveCustomDomain(cleaned);
      setDomainData(res);
      setDomainInput(res.custom_domain || cleaned);
      setDomainFeedback({
        kind: "success",
        message:
          "Custom domain saved. Add the DNS TXT record below, then click Verify DNS.",
      });
      onConfigRefresh?.();
    } catch (err) {
      setDomainFeedback({ kind: "error", message: err.message });
    } finally {
      setDomainBusy(null);
    }
  };

  const handleVerifyCustomDomain = async () => {
    setDomainBusy("verify");
    setDomainFeedback(null);
    try {
      const res = await verifyCustomDomain();
      setDomainData(res);
      setDomainFeedback({
        kind: "success",
        message: `DNS TXT ownership verified for ${res.custom_domain}.`,
      });
      onConfigRefresh?.();
    } catch (err) {
      setDomainFeedback({ kind: "error", message: err.message });
    } finally {
      setDomainBusy(null);
    }
  };

  const handleRemoveCustomDomain = async () => {
    setDomainBusy("delete");
    setDomainFeedback(null);
    try {
      const res = await deleteCustomDomain();
      setDomainData({
        ...res,
        txt_record_name: null,
        txt_record_value: null,
        instructions: null,
      });
      setDomainInput("");
      setDomainFeedback({
        kind: "success",
        message: "Custom domain removed.",
      });
      onConfigRefresh?.();
    } catch (err) {
      setDomainFeedback({ kind: "error", message: err.message });
    } finally {
      setDomainBusy(null);
    }
  };

  const webhookSecretMeta = providersByName.intercom_webhook;

  return (
    <WorkspacePageShell
      title="Workspace settings"
      description="Manage provider configuration, rotate encrypted credentials, configure Intercom webhooks, and verify custom domains."
      activePage="settings"
      tenant={tenantConfig?.tenant}
      user={user}
      onNavigate={onNavigate}
      onLogout={onLogout}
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
          <Button variant="outline" size="xs" onClick={loadAll}>
            Retry
          </Button>
        </div>
      )}

      {loading && !statusData ? (
        <div className="rounded-xl border bg-card p-6 text-sm text-muted-foreground">
          Loading settings…
        </div>
      ) : (
        <div className="space-y-8">
          {/* 1. Non-secret provider configuration */}
          <section className="rounded-xl border bg-card p-6">
            <h2 className="text-base font-semibold tracking-tight">
              Provider configuration
            </h2>
            <p className="mt-1 text-xs text-muted-foreground">
              Non-secret workspace settings stored separately from encrypted
              API keys.
            </p>

            <form
              onSubmit={handleSaveSettings}
              className="mt-5 space-y-4"
              noValidate
            >
              <div className="grid gap-4 sm:grid-cols-2">
                <div className="space-y-1.5">
                  <Label htmlFor="set-llm-provider">LLM provider</Label>
                  <select
                    id="set-llm-provider"
                    value={formSettings.llm_provider}
                    onChange={(event) =>
                      setFormSettings((prev) => ({
                        ...prev,
                        llm_provider: event.target.value,
                      }))
                    }
                    className="h-8 w-full rounded-lg border border-input bg-background px-2.5 text-sm outline-none focus-visible:border-ring focus-visible:ring-3 focus-visible:ring-ring/50"
                  >
                    <option value="anthropic">Anthropic</option>
                    <option value="openrouter">OpenRouter</option>
                    <option value="openai_compatible">OpenAI-compatible</option>
                  </select>
                </div>

                <div className="space-y-1.5">
                  <Label htmlFor="set-llm-model">LLM model</Label>
                  <Input
                    id="set-llm-model"
                    className="font-mono"
                    placeholder="claude-sonnet-4-20250514"
                    value={formSettings.llm_model}
                    onChange={(event) =>
                      setFormSettings((prev) => ({
                        ...prev,
                        llm_model: event.target.value,
                      }))
                    }
                  />
                </div>

                {formSettings.llm_provider === "openai_compatible" && (
                  <div className="space-y-1.5 sm:col-span-2">
                    <Label htmlFor="set-llm-base-url">LLM base URL</Label>
                    <Input
                      id="set-llm-base-url"
                      className="font-mono"
                      placeholder="https://api.example.com/v1"
                      value={formSettings.llm_base_url}
                      onChange={(event) =>
                        setFormSettings((prev) => ({
                          ...prev,
                          llm_base_url: event.target.value,
                        }))
                      }
                    />
                  </div>
                )}

                <div className="space-y-1.5">
                  <Label htmlFor="set-sentry-org">Sentry organization</Label>
                  <Input
                    id="set-sentry-org"
                    className="font-mono"
                    placeholder="acme-engineering"
                    value={formSettings.sentry_org}
                    onChange={(event) =>
                      setFormSettings((prev) => ({
                        ...prev,
                        sentry_org: event.target.value,
                      }))
                    }
                  />
                </div>

                <div className="space-y-1.5">
                  <Label htmlFor="set-github-repo">GitHub repository</Label>
                  <Input
                    id="set-github-repo"
                    className="font-mono"
                    placeholder="owner/repo"
                    value={formSettings.github_repo}
                    onChange={(event) =>
                      setFormSettings((prev) => ({
                        ...prev,
                        github_repo: event.target.value,
                      }))
                    }
                  />
                </div>

                <div className="space-y-1.5 sm:col-span-2">
                  <Label htmlFor="set-intercom-ws">Intercom workspace ID</Label>
                  <Input
                    id="set-intercom-ws"
                    className="font-mono"
                    placeholder="Optional Intercom app ID"
                    value={formSettings.intercom_workspace_id}
                    onChange={(event) =>
                      setFormSettings((prev) => ({
                        ...prev,
                        intercom_workspace_id: event.target.value,
                      }))
                    }
                  />
                </div>
              </div>

              {settingsFeedback && (
                <div
                  role={settingsFeedback.kind === "error" ? "alert" : "status"}
                  aria-live="polite"
                  className={`flex items-start gap-2 rounded-lg border px-3.5 py-2.5 text-xs ${
                    settingsFeedback.kind === "error"
                      ? "border-destructive/25 bg-destructive/10 text-destructive"
                      : "border-success/25 bg-success-foreground text-success"
                  }`}
                >
                  {settingsFeedback.kind === "error" ? (
                    <TriangleAlert className="mt-0.5 size-4 shrink-0" />
                  ) : (
                    <CheckCircle2 className="mt-0.5 size-4 shrink-0" />
                  )}
                  <span>{settingsFeedback.message}</span>
                </div>
              )}

              <Button type="submit" disabled={savingSettings}>
                {savingSettings ? "Saving…" : "Save settings"}
              </Button>
            </form>
          </section>

          {/* 2. Encrypted provider credentials */}
          <section className="rounded-xl border bg-card p-6">
            <div className="flex items-center gap-2">
              <KeyRound className="size-4 text-muted-foreground" />
              <h2 className="text-base font-semibold tracking-tight">
                Encrypted provider credentials
              </h2>
            </div>
            <p className="mt-1 text-xs text-muted-foreground">
              Rotate or remove encrypted secrets. Saved values are never
              displayed again.
            </p>

            {secretFeedback && (
              <div
                role={secretFeedback.kind === "error" ? "alert" : "status"}
                aria-live="polite"
                className={`mt-4 flex items-start gap-2 rounded-lg border px-3.5 py-2.5 text-xs ${
                  secretFeedback.kind === "error"
                    ? "border-destructive/25 bg-destructive/10 text-destructive"
                    : "border-success/25 bg-success-foreground text-success"
                }`}
              >
                {secretFeedback.kind === "error" ? (
                  <TriangleAlert className="mt-0.5 size-4 shrink-0" />
                ) : (
                  <CheckCircle2 className="mt-0.5 size-4 shrink-0" />
                )}
                <span>{secretFeedback.message}</span>
              </div>
            )}

            <div className="mt-4 divide-y">
              {CORE_PROVIDERS.map(({ id, label }) => {
                const meta = providersByName[id];
                const isConfigured = Boolean(meta?.configured);
                return (
                  <div
                    key={id}
                    className="flex flex-col gap-3 py-4 first:pt-1 last:pb-0 sm:flex-row sm:items-end sm:justify-between"
                  >
                    <div className="flex-1 space-y-1.5">
                      <div className="flex flex-wrap items-center gap-2">
                        <Label htmlFor={`rotate-${id}`}>{label}</Label>
                        {isConfigured ? (
                          <Badge
                            variant="outline"
                            className="border-success/30 bg-success-foreground text-[11px] text-success"
                          >
                            Configured (v{meta.key_version})
                          </Badge>
                        ) : (
                          <Badge
                            variant="outline"
                            className="text-[11px] text-muted-foreground"
                          >
                            Not configured
                          </Badge>
                        )}
                      </div>
                      <Input
                        id={`rotate-${id}`}
                        type="password"
                        autoComplete="off"
                        placeholder={
                          isConfigured
                            ? "Enter new secret to rotate"
                            : "Enter secret to configure"
                        }
                        value={secretInputs[id]}
                        onChange={(event) =>
                          setSecretInputs((prev) => ({
                            ...prev,
                            [id]: event.target.value,
                          }))
                        }
                      />
                    </div>
                    <div className="flex shrink-0 items-center gap-2">
                      <Button
                        type="button"
                        variant="outline"
                        size="sm"
                        disabled={Boolean(secretBusy)}
                        onClick={() => handleRotateSecret(id)}
                      >
                        <RefreshCw className="size-3.5" />
                        {secretBusy === `save:${id}`
                          ? "Saving…"
                          : isConfigured
                            ? "Rotate"
                            : "Save"}
                      </Button>
                      {isConfigured && (
                        <Button
                          type="button"
                          variant="destructive"
                          size="sm"
                          disabled={Boolean(secretBusy)}
                          onClick={() => handleDeleteSecret(id)}
                          aria-label={`Remove ${label}`}
                        >
                          <Trash2 className="size-3.5" />
                          Remove
                        </Button>
                      )}
                    </div>
                  </div>
                );
              })}
            </div>
          </section>

          {/* 3. Intercom webhook endpoint & signing secret */}
          <section className="rounded-xl border bg-card p-6">
            <div className="flex items-center gap-2">
              <Webhook className="size-4 text-muted-foreground" />
              <h2 className="text-base font-semibold tracking-tight">
                Intercom webhook
              </h2>
            </div>
            <p className="mt-1 text-xs text-muted-foreground">
              Point your Intercom webhook subscription to your workspace endpoint
              and configure the signing secret.
            </p>

            <div className="mt-4 space-y-4">
              <div className="space-y-1.5">
                <Label htmlFor="webhook-endpoint-url">Webhook URL</Label>
                <div className="flex items-center gap-2">
                  <Input
                    id="webhook-endpoint-url"
                    readOnly
                    value={webhookUrl}
                    className="bg-muted/40 font-mono text-xs"
                  />
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    onClick={() => copyText("webhook", webhookUrl)}
                  >
                    <Copy className="size-3.5" />
                    {copiedKey === "webhook" ? "Copied" : "Copy"}
                  </Button>
                </div>
                {copyFailedKey === "webhook" && (
                  <p role="status" className="text-xs text-muted-foreground">
                    Clipboard unavailable. Select and copy the URL above manually.
                  </p>
                )}
              </div>

              <div className="flex flex-col gap-3 sm:flex-row sm:items-end">
                <div className="flex-1 space-y-1.5">
                  <div className="flex flex-wrap items-center gap-2">
                    <Label htmlFor="rotate-intercom-webhook">
                      Webhook signing secret
                    </Label>
                    {webhookSecretMeta?.configured ? (
                      <Badge
                        variant="outline"
                        className="border-success/30 bg-success-foreground text-[11px] text-success"
                      >
                        Configured (v{webhookSecretMeta.key_version})
                      </Badge>
                    ) : (
                      <Badge
                        variant="outline"
                        className="text-[11px] text-muted-foreground"
                      >
                        Not configured
                      </Badge>
                    )}
                  </div>
                  <Input
                    id="rotate-intercom-webhook"
                    type="password"
                    autoComplete="off"
                    placeholder="At least 16 characters"
                    value={secretInputs.intercom_webhook}
                    onChange={(event) =>
                      setSecretInputs((prev) => ({
                        ...prev,
                        intercom_webhook: event.target.value,
                      }))
                    }
                  />
                </div>
                <div className="flex shrink-0 items-center gap-2">
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    disabled={Boolean(secretBusy)}
                    onClick={() => handleRotateSecret("intercom_webhook")}
                  >
                    {secretBusy === "save:intercom_webhook"
                      ? "Saving…"
                      : webhookSecretMeta?.configured
                        ? "Rotate secret"
                        : "Save secret"}
                  </Button>
                  {webhookSecretMeta?.configured && (
                    <Button
                      type="button"
                      variant="destructive"
                      size="sm"
                      disabled={Boolean(secretBusy)}
                      onClick={() => handleDeleteSecret("intercom_webhook")}
                    >
                      Remove
                    </Button>
                  )}
                </div>
              </div>
            </div>
          </section>

          {/* 4. Custom domain + TXT verification */}
          <section className="rounded-xl border bg-card p-6">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <Globe className="size-4 text-muted-foreground" />
                <h2 className="text-base font-semibold tracking-tight">
                  Custom domain
                </h2>
              </div>
              {domainData?.custom_domain &&
                (domainData.custom_domain_verified ? (
                  <Badge
                    variant="outline"
                    className="gap-1 border-success/30 bg-success-foreground text-success"
                  >
                    <CheckCircle2 className="size-3" />
                    Verified
                  </Badge>
                ) : (
                  <Badge
                    variant="outline"
                    className="border-warning/30 bg-warning-foreground text-warning"
                  >
                    Pending DNS verification
                  </Badge>
                ))}
            </div>
            <p className="mt-1 text-xs text-muted-foreground">
              Serve your workspace on your own hostname by proving domain
              ownership with a DNS TXT record and pointing a CNAME record.
            </p>

            <form
              onSubmit={handleSaveCustomDomain}
              className="mt-4 flex flex-col gap-2.5 sm:flex-row sm:items-end"
              noValidate
            >
              <div className="flex-1 space-y-1.5">
                <Label htmlFor="custom-domain-input">Custom hostname</Label>
                <Input
                  id="custom-domain-input"
                  type="text"
                  className="font-mono"
                  placeholder="support.yourcompany.com"
                  value={domainInput}
                  onChange={(event) => setDomainInput(event.target.value)}
                />
              </div>
              <Button type="submit" disabled={Boolean(domainBusy)}>
                {domainBusy === "save" ? "Saving…" : "Save domain"}
              </Button>
            </form>

            {domainFeedback && (
              <div
                role={domainFeedback.kind === "error" ? "alert" : "status"}
                aria-live="polite"
                className={`mt-4 flex items-start gap-2 rounded-lg border px-3.5 py-2.5 text-xs ${
                  domainFeedback.kind === "error"
                    ? "border-destructive/25 bg-destructive/10 text-destructive"
                    : "border-success/25 bg-success-foreground text-success"
                }`}
              >
                {domainFeedback.kind === "error" ? (
                  <TriangleAlert className="mt-0.5 size-4 shrink-0" />
                ) : (
                  <CheckCircle2 className="mt-0.5 size-4 shrink-0" />
                )}
                <span>{domainFeedback.message}</span>
              </div>
            )}

            {domainData?.custom_domain && (
              <div className="mt-5 space-y-4 rounded-lg border bg-muted/30 p-4">
                <div className="text-xs font-medium text-foreground">
                  DNS records required for{" "}
                  <code className="font-mono">{domainData.custom_domain}</code>
                </div>

                <div className="space-y-3 text-xs">
                  <div className="rounded-md border bg-card p-3">
                    <div className="flex items-center justify-between gap-2">
                      <span className="font-semibold text-foreground">
                        1. Ownership verification (TXT)
                      </span>
                      <Button
                        type="button"
                        variant="ghost"
                        size="xs"
                        onClick={() =>
                          copyText("txt-val", domainData.txt_record_value)
                        }
                      >
                        <Copy className="size-3" />
                        {copiedKey === "txt-val" ? "Copied" : "Copy value"}
                      </Button>
                    </div>
                    {copyFailedKey === "txt-val" && (
                      <p role="status" className="mt-1 text-xs text-muted-foreground">
                        Clipboard unavailable. Select and copy the TXT value below manually.
                      </p>
                    )}
                    <dl className="mt-2 grid gap-1.5 sm:grid-cols-[80px_1fr]">
                      <dt className="text-muted-foreground">Host</dt>
                      <dd className="break-all font-mono text-foreground">
                        {domainData.txt_record_name}
                      </dd>
                      <dt className="text-muted-foreground">Value</dt>
                      <dd className="break-all font-mono text-foreground">
                        {domainData.txt_record_value}
                      </dd>
                    </dl>
                  </div>

                  <div className="rounded-md border bg-card p-3">
                    <div className="font-semibold text-foreground">
                      2. Traffic routing (CNAME)
                    </div>
                    <dl className="mt-2 grid gap-1.5 sm:grid-cols-[80px_1fr]">
                      <dt className="text-muted-foreground">Host</dt>
                      <dd className="break-all font-mono text-foreground">
                        {domainData.custom_domain}
                      </dd>
                      <dt className="text-muted-foreground">Target</dt>
                      <dd className="break-all font-mono text-foreground">
                        {domainData.instructions?.cname?.target ||
                          domainData.cname_target ||
                          "your-nexus-host"}
                      </dd>
                    </dl>
                  </div>
                </div>

                <div className="flex flex-wrap items-center gap-2">
                  <Button
                    type="button"
                    disabled={Boolean(domainBusy)}
                    onClick={handleVerifyCustomDomain}
                  >
                    {domainBusy === "verify" ? "Verifying DNS…" : "Verify DNS"}
                  </Button>
                  <Button
                    type="button"
                    variant="destructive"
                    disabled={Boolean(domainBusy)}
                    onClick={handleRemoveCustomDomain}
                  >
                    <Trash2 className="size-3.5" />
                    {domainBusy === "delete" ? "Removing…" : "Remove domain"}
                  </Button>
                </div>
              </div>
            )}
          </section>
        </div>
      )}
    </WorkspacePageShell>
  );
}
