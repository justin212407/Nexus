import React, { useCallback, useEffect, useRef, useState } from "react";
import {
  ArrowRight,
  CheckCircle2,
  Mail,
  TriangleAlert,
} from "lucide-react";
import { AuthShell } from "@/components/PageShell";
import { resendVerificationEmail, verifyEmailToken } from "@/lib/auth";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";

function readQueryToken() {
  try {
    return new URLSearchParams(window.location.search).get("token") || "";
  } catch {
    return "";
  }
}

export default function VerifyEmail({ tenantConfig, onNavigate }) {
  const tenant = tenantConfig?.tenant || null;
  const baseDomain = tenantConfig?.base_domain || "";

  const [token, setToken] = useState(readQueryToken);
  const [status, setStatus] = useState(() =>
    readQueryToken() ? "verifying" : "idle",
  );
  const [verifiedData, setVerifiedData] = useState(null);
  const [error, setError] = useState(null);

  const [resendEmail, setResendEmail] = useState("");
  const [resendSlug, setResendSlug] = useState(tenant?.slug || "");
  const [resending, setResending] = useState(false);
  const [resendMessage, setResendMessage] = useState(null);

  const autoAttemptedRef = useRef(false);

  const runVerify = useCallback(async (rawToken) => {
    const cleaned = (rawToken || "").trim();
    if (!cleaned) {
      setError("Enter the verification token from your email.");
      setStatus("error");
      return;
    }
    setStatus("verifying");
    setError(null);
    try {
      const result = await verifyEmailToken(cleaned);
      setVerifiedData(result);
      setStatus("verified");
    } catch (err) {
      setError(err.message || "Invalid or expired verification token");
      setStatus("error");
    }
  }, []);

  useEffect(() => {
    const queryToken = readQueryToken();
    if (queryToken && !autoAttemptedRef.current) {
      autoAttemptedRef.current = true;
      runVerify(queryToken);
    }
  }, [runVerify]);

  const handleManualVerify = (event) => {
    event.preventDefault();
    runVerify(token);
  };

  const handleResend = async (event) => {
    event.preventDefault();
    if (!resendEmail.trim()) {
      setResendMessage("Enter your email address to request a new link.");
      return;
    }
    setResending(true);
    setResendMessage(null);
    try {
      const res = await resendVerificationEmail({
        email: resendEmail.trim(),
        slug: resendSlug.trim() || undefined,
      });
      setResendMessage(
        res.message ||
          "If an unverified account exists, a verification email has been sent.",
      );
    } catch (err) {
      setResendMessage(err.message);
    } finally {
      setResending(false);
    }
  };

  const handleGoToLogin = () => {
    if (
      verifiedData?.slug &&
      baseDomain &&
      tenantConfig?.host_role === "apex"
    ) {
      window.location.assign(
        `https://${verifiedData.slug}.${baseDomain}/login`,
      );
      return;
    }
    onNavigate("/login");
  };

  return (
    <AuthShell
      title="Email verification"
      subtitle="Confirm your email address to activate your NEXUS workspace."
      tenant={tenant}
      topRight={
        <Button variant="ghost" size="sm" onClick={() => onNavigate("/login")}>
          Sign in
        </Button>
      }
    >
      {status === "verifying" && (
        <div
          role="status"
          aria-live="polite"
          className="flex items-center gap-3 rounded-lg border bg-muted/40 p-4 text-sm text-ink-secondary"
        >
          <span className="size-4 animate-spin rounded-full border-2 border-primary border-r-transparent" />
          <span>Verifying your email link…</span>
        </div>
      )}

      {status === "verified" && (
        <div className="space-y-5">
          <div
            role="status"
            aria-live="polite"
            className="flex items-start gap-2.5 rounded-lg border border-success/25 bg-success-foreground p-4 text-sm text-success"
          >
            <CheckCircle2 className="mt-0.5 size-4 shrink-0" />
            <div>
              <p className="font-medium">Email verified</p>
              <p className="mt-1 text-xs leading-relaxed">
                {verifiedData?.message ||
                  "Your workspace is now active. You can sign in."}
              </p>
            </div>
          </div>

          <Button size="lg" className="w-full" onClick={handleGoToLogin}>
            Sign in to workspace
            <ArrowRight className="size-4" />
          </Button>
        </div>
      )}

      {(status === "idle" || status === "error") && (
        <div className="space-y-6">
          {error && (
            <div
              role="alert"
              className="flex items-start gap-2 rounded-lg border border-destructive/25 bg-destructive/10 px-3.5 py-2.5 text-xs text-destructive"
            >
              <TriangleAlert className="mt-0.5 size-4 shrink-0" />
              <span>{error}</span>
            </div>
          )}

          <form onSubmit={handleManualVerify} className="space-y-3" noValidate>
            <div className="space-y-1.5">
              <Label htmlFor="verify-token">Verification token</Label>
              <Input
                id="verify-token"
                name="token"
                type="text"
                className="font-mono"
                placeholder="Paste token from verification email"
                value={token}
                onChange={(event) => setToken(event.target.value)}
              />
            </div>
            <Button type="submit" className="w-full">
              Verify email
            </Button>
          </form>

          <div className="border-t pt-5">
            <h2 className="text-sm font-medium text-foreground">
              Need a fresh verification link?
            </h2>
            <p className="mt-1 text-xs text-muted-foreground">
              Verification links are single-use and expire after 24 hours.
            </p>
            <form onSubmit={handleResend} className="mt-3 space-y-3" noValidate>
              <div className="space-y-1.5">
                <Label htmlFor="resend-email">Account email</Label>
                <Input
                  id="resend-email"
                  name="email"
                  type="email"
                  autoComplete="email"
                  placeholder="you@company.com"
                  value={resendEmail}
                  onChange={(event) => setResendEmail(event.target.value)}
                />
              </div>
              {!tenant?.slug && (
                <div className="space-y-1.5">
                  <Label htmlFor="resend-slug">Workspace slug</Label>
                  <Input
                    id="resend-slug"
                    name="slug"
                    type="text"
                    className="font-mono"
                    placeholder="acme"
                    value={resendSlug}
                    onChange={(event) =>
                      setResendSlug(event.target.value.toLowerCase())
                    }
                  />
                </div>
              )}
              {resendMessage && (
                <p
                  role="status"
                  aria-live="polite"
                  className="rounded-lg border bg-accent/60 px-3 py-2 text-xs text-foreground"
                >
                  {resendMessage}
                </p>
              )}
              <Button
                type="submit"
                variant="outline"
                className="w-full"
                disabled={resending}
              >
                <Mail className="size-4" />
                {resending ? "Sending…" : "Resend verification email"}
              </Button>
            </form>
          </div>
        </div>
      )}
    </AuthShell>
  );
}
