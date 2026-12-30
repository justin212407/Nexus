import React, { useEffect, useRef, useState } from "react";
import {
  ArrowRight,
  CheckCircle2,
  Mail,
  TriangleAlert,
} from "lucide-react";
import { AuthShell } from "@/components/PageShell";
import { resendVerificationEmail, signupWorkspace } from "@/lib/auth";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";

function slugifyCompany(name) {
  return name
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, 48);
}

export default function Signup({ tenantConfig, onNavigate }) {
  const baseDomain = tenantConfig?.base_domain || "";
  const isSingleHost = Boolean(tenantConfig?.single_host_mode);
  const turnstileSiteKey = tenantConfig?.turnstile_site_key || "";
  const signupEnabled = tenantConfig?.signup_enabled !== false;
  const currentOrigin =
    typeof window !== "undefined" ? window.location.origin : "";

  const [displayName, setDisplayName] = useState("");
  const [slug, setSlug] = useState("");
  const [slugTouched, setSlugTouched] = useState(false);
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [turnstileToken, setTurnstileToken] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState(null);
  const [created, setCreated] = useState(null);
  const [resendStatus, setResendStatus] = useState(null);
  const [resending, setResending] = useState(false);

  const turnstileContainerRef = useRef(null);
  const turnstileWidgetIdRef = useRef(null);

  useEffect(() => {
    if (!turnstileSiteKey || !turnstileContainerRef.current) return undefined;

    const renderWidget = () => {
      if (
        !window.turnstile ||
        !turnstileContainerRef.current ||
        turnstileWidgetIdRef.current !== null
      ) {
        return;
      }
      turnstileWidgetIdRef.current = window.turnstile.render(
        turnstileContainerRef.current,
        {
          sitekey: turnstileSiteKey,
          callback: (token) => setTurnstileToken(token || ""),
          "expired-callback": () => setTurnstileToken(""),
          "error-callback": () => setTurnstileToken(""),
        },
      );
    };

    if (window.turnstile) {
      renderWidget();
    } else if (
      typeof document !== "undefined" &&
      !document.querySelector('script[data-nexus-turnstile="true"]')
    ) {
      const script = document.createElement("script");
      script.src =
        "https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit";
      script.async = true;
      script.defer = true;
      script.dataset.nexusTurnstile = "true";
      script.onload = renderWidget;
      document.head.appendChild(script);
    }

    return () => {
      if (window.turnstile && turnstileWidgetIdRef.current !== null) {
        try {
          window.turnstile.remove(turnstileWidgetIdRef.current);
        } catch {
          /* Ignore widget cleanup errors. */
        }
        turnstileWidgetIdRef.current = null;
      }
    };
  }, [turnstileSiteKey]);

  const handleDisplayNameChange = (value) => {
    setDisplayName(value);
    if (!slugTouched) {
      setSlug(slugifyCompany(value));
    }
  };

  const handleSubmit = async (event) => {
    event.preventDefault();
    setError(null);

    if (!displayName.trim()) {
      setError("Company name is required.");
      return;
    }
    if (!slug.trim()) {
      setError("Workspace slug is required.");
      return;
    }
    if (!email.trim()) {
      setError("Work email is required.");
      return;
    }
    if (password.length < 12) {
      setError("Password must be at least 12 characters long.");
      return;
    }

    setSubmitting(true);
    try {
      const result = await signupWorkspace({
        display_name: displayName.trim(),
        slug: slug.trim().toLowerCase(),
        email: email.trim(),
        password,
        turnstile_token: turnstileToken || null,
      });
      setPassword("");
      setTurnstileToken("");
      setCreated(result);
    } catch (err) {
      setError(err.message);
    } finally {
      setSubmitting(false);
    }
  };

  const handleResend = async () => {
    if (!created) return;
    setResending(true);
    setResendStatus(null);
    try {
      const res = await resendVerificationEmail({
        email: created.email,
        slug: created.slug,
      });
      setResendStatus(
        res.message || "If an unverified account exists, a verification email has been sent.",
      );
    } catch (err) {
      setResendStatus(err.message);
    } finally {
      setResending(false);
    }
  };

  const normalizedSlugPreview = slug.trim().toLowerCase() || "your-company";
  const previewHost = `${normalizedSlugPreview}.${baseDomain || "nexus.local"}`;

  if (created) {
    const workspaceHost = isSingleHost
      ? created.workspace_url || currentOrigin || "/"
      : baseDomain
        ? `https://${created.slug}.${baseDomain}`
        : `/${created.slug}`;

    return (
      <AuthShell
        title="Verify your email to activate your workspace"
        subtitle={`We created ${created.display_name} and prepared your isolated workspace.`}
        topRight={
          <Button variant="ghost" size="sm" onClick={() => onNavigate("/")}>
            Home
          </Button>
        }
      >
        <div
          role="status"
          aria-live="polite"
          className="rounded-lg border border-success/25 bg-success-foreground p-4 text-sm text-success"
        >
          <div className="flex items-start gap-2.5">
            <CheckCircle2 className="mt-0.5 size-4 shrink-0" />
            <div>
              <p className="font-medium">Workspace pending verification</p>
              <p className="mt-1 text-xs leading-relaxed">
                {created.message ||
                  "Please check your inbox for a verification link."}
              </p>
            </div>
          </div>
        </div>

        <dl className="mt-5 space-y-2.5 rounded-lg border bg-muted/40 p-4 text-xs">
          <div className="flex items-center justify-between gap-2">
            <dt className="text-muted-foreground">Workspace</dt>
            <dd className="font-medium text-foreground">
              {created.display_name}
            </dd>
          </div>
          <div className="flex items-center justify-between gap-2">
            <dt className="text-muted-foreground">Workspace URL</dt>
            <dd className="font-mono text-foreground">{workspaceHost}</dd>
          </div>
          <div className="flex items-center justify-between gap-2">
            <dt className="text-muted-foreground">Owner email</dt>
            <dd className="font-mono text-foreground">{created.email}</dd>
          </div>
        </dl>

        {created.email_sent === false && (
          <div
            role="alert"
            className="mt-4 flex items-start gap-2 rounded-lg border border-warning/30 bg-warning-foreground p-3 text-xs text-warning"
          >
            <TriangleAlert className="mt-0.5 size-4 shrink-0" />
            <p>
              The verification email could not be delivered right now. Use the
              button below to retry sending it.
            </p>
          </div>
        )}

        {resendStatus && (
          <p
            role="status"
            aria-live="polite"
            className="mt-4 rounded-lg border bg-accent/60 px-3 py-2 text-xs text-foreground"
          >
            {resendStatus}
          </p>
        )}

        <div className="mt-6 flex flex-col gap-2.5">
          <Button onClick={() => onNavigate("/verify-email")}>
            Enter verification token
            <ArrowRight className="size-4" />
          </Button>
          {isSingleHost && (
            <Button
              variant="outline"
              onClick={() => onNavigate("/login")}
            >
              Sign in after verifying
            </Button>
          )}
          <Button
            variant="outline"
            onClick={handleResend}
            disabled={resending}
          >
            <Mail className="size-4" />
            {resending ? "Sending…" : "Resend verification email"}
          </Button>
        </div>
      </AuthShell>
    );
  }

  return (
    <AuthShell
      title="Create your NEXUS workspace"
      subtitle="Provision an isolated support escalation workspace with your own provider keys."
      topRight={
        <Button variant="ghost" size="sm" onClick={() => onNavigate("/")}>
          Back
        </Button>
      }
      footer={
        <>
          Already have a verification token?{" "}
          <button
            type="button"
            onClick={() => onNavigate("/verify-email")}
            className="font-medium text-primary hover:underline"
          >
            Verify email
          </button>
        </>
      }
    >
      {!signupEnabled ? (
        <div
          role="alert"
          className="flex items-start gap-2 rounded-lg border border-warning/30 bg-warning-foreground p-3.5 text-sm text-warning"
        >
          <TriangleAlert className="mt-0.5 size-4 shrink-0" />
          <p>
            Self-serve workspace signup is currently disabled on this
            deployment. Contact your platform administrator for access.
          </p>
        </div>
      ) : (
        <form onSubmit={handleSubmit} className="space-y-4" noValidate>
          {error && (
            <div
              role="alert"
              className="flex items-start gap-2 rounded-lg border border-destructive/25 bg-destructive/10 px-3.5 py-2.5 text-xs text-destructive"
            >
              <TriangleAlert className="mt-0.5 size-4 shrink-0" />
              <span>{error}</span>
            </div>
          )}

          <div className="space-y-1.5">
            <Label htmlFor="signup-company">Company name</Label>
            <Input
              id="signup-company"
              name="display_name"
              type="text"
              autoComplete="organization"
              required
              placeholder="Acme Support"
              value={displayName}
              onChange={(event) => handleDisplayNameChange(event.target.value)}
            />
          </div>

          <div className="space-y-1.5">
            <Label htmlFor="signup-slug">Workspace slug</Label>
            <Input
              id="signup-slug"
              name="slug"
              type="text"
              required
              placeholder="acme"
              className="font-mono"
              value={slug}
              onChange={(event) => {
                setSlugTouched(true);
                setSlug(event.target.value.toLowerCase());
              }}
            />
            <p className="text-xs text-muted-foreground">
              {isSingleHost ? (
                <>
                  Webhook path:{" "}
                  <code className="rounded bg-muted px-1.5 py-0.5 font-mono text-foreground">
                    {currentOrigin}/webhook/intercom/{normalizedSlugPreview}
                  </code>
                </>
              ) : (
                <>
                  Workspace URL:{" "}
                  <code className="rounded bg-muted px-1.5 py-0.5 font-mono text-foreground">
                    https://{previewHost}
                  </code>
                </>
              )}
            </p>
          </div>

          <div className="space-y-1.5">
            <Label htmlFor="signup-email">Work email</Label>
            <Input
              id="signup-email"
              name="email"
              type="email"
              autoComplete="email"
              required
              placeholder="you@company.com"
              value={email}
              onChange={(event) => setEmail(event.target.value)}
            />
          </div>

          <div className="space-y-1.5">
            <Label htmlFor="signup-password">Password</Label>
            <Input
              id="signup-password"
              name="password"
              type="password"
              autoComplete="new-password"
              required
              minLength={12}
              placeholder="At least 12 characters"
              value={password}
              onChange={(event) => setPassword(event.target.value)}
            />
            <p className="text-xs text-muted-foreground">
              Use at least 12 characters. Passwords are hashed with Argon2id.
            </p>
          </div>

          {turnstileSiteKey && (
            <div className="space-y-1.5">
              <div
                ref={turnstileContainerRef}
                data-testid="turnstile-widget"
                data-sitekey={turnstileSiteKey}
                className="cf-turnstile min-h-[65px] rounded-lg border bg-muted/30 p-2"
              />
              <input
                type="hidden"
                name="turnstile_token"
                value={turnstileToken}
                readOnly
              />
            </div>
          )}

          <Button
            type="submit"
            className="w-full"
            size="lg"
            disabled={submitting}
          >
            {submitting ? "Creating workspace…" : "Create workspace"}
          </Button>
        </form>
      )}
    </AuthShell>
  );
}
