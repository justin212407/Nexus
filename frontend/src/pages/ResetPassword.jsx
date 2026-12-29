import React, { useState } from "react";
import {
  ArrowRight,
  CheckCircle2,
  KeyRound,
  Mail,
  TriangleAlert,
} from "lucide-react";
import { AuthShell } from "@/components/PageShell";
import { confirmPasswordReset, requestPasswordReset } from "@/lib/auth";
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

export default function ResetPassword({ tenantConfig, onNavigate }) {
  const tenant = tenantConfig?.tenant || null;
  const isSingleHost = Boolean(tenantConfig?.single_host_mode);
  const initialToken = readQueryToken();
  const [mode, setMode] = useState(initialToken ? "confirm" : "request");

  // Request mode state
  const [email, setEmail] = useState("");
  const [tenantSlug, setTenantSlug] = useState(() => tenant?.slug || "");
  const [requestSubmitting, setRequestSubmitting] = useState(false);
  const [requestSent, setRequestSent] = useState(null);

  // Confirm mode state
  const [token, setToken] = useState(initialToken);
  const [newPassword, setNewPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [confirmSubmitting, setConfirmSubmitting] = useState(false);
  const [confirmDone, setConfirmDone] = useState(null);

  const [error, setError] = useState(null);

  const handleRequestSubmit = async (event) => {
    event.preventDefault();
    setError(null);
    if (!email.trim()) {
      setError("Enter your account email address.");
      return;
    }
    setRequestSubmitting(true);
    try {
      const res = await requestPasswordReset(
        email.trim(),
        isSingleHost ? tenantSlug.trim() || undefined : undefined,
      );
      setRequestSent(
        res.message || "If an account exists, a reset email has been sent.",
      );
    } catch (err) {
      setError(err.message);
    } finally {
      setRequestSubmitting(false);
    }
  };

  const handleConfirmSubmit = async (event) => {
    event.preventDefault();
    setError(null);
    if (!token.trim()) {
      setError("A password reset token is required.");
      return;
    }
    if (newPassword.length < 12) {
      setError("New password must be at least 12 characters long.");
      return;
    }
    if (newPassword !== confirmPassword) {
      setError("Passwords do not match.");
      return;
    }
    setConfirmSubmitting(true);
    try {
      const res = await confirmPasswordReset({
        token: token.trim(),
        new_password: newPassword,
      });
      setNewPassword("");
      setConfirmPassword("");
      setConfirmDone(
        res.message || "Password updated. Please sign in with your new password.",
      );
    } catch (err) {
      setError(err.message || "Invalid or expired reset token");
    } finally {
      setConfirmSubmitting(false);
    }
  };

  return (
    <AuthShell
      title={mode === "confirm" ? "Set a new password" : "Reset your password"}
      subtitle={
        mode === "confirm"
          ? "Choose a new password of at least 12 characters. Existing sessions will be signed out."
          : "Enter your workspace email and we will send a single-use reset link."
      }
      tenant={tenant}
      topRight={
        <Button variant="ghost" size="sm" onClick={() => onNavigate("/login")}>
          Back to sign in
        </Button>
      }
      footer={
        mode === "confirm" ? (
          <button
            type="button"
            onClick={() => {
              setError(null);
              setMode("request");
            }}
            className="font-medium text-primary hover:underline"
          >
            Request a new reset link instead
          </button>
        ) : (
          <button
            type="button"
            onClick={() => {
              setError(null);
              setMode("confirm");
            }}
            className="font-medium text-primary hover:underline"
          >
            Already have a reset token?
          </button>
        )
      }
    >
      {error && (
        <div
          role="alert"
          className="mb-4 flex items-start gap-2 rounded-lg border border-destructive/25 bg-destructive/10 px-3.5 py-2.5 text-xs text-destructive"
        >
          <TriangleAlert className="mt-0.5 size-4 shrink-0" />
          <span>{error}</span>
        </div>
      )}

      {mode === "request" ? (
        requestSent ? (
          <div className="space-y-5">
            <div
              role="status"
              aria-live="polite"
              className="flex items-start gap-2.5 rounded-lg border border-success/25 bg-success-foreground p-4 text-sm text-success"
            >
              <CheckCircle2 className="mt-0.5 size-4 shrink-0" />
              <div>
                <p className="font-medium">Reset email requested</p>
                <p className="mt-1 text-xs leading-relaxed">{requestSent}</p>
              </div>
            </div>
            <Button
              variant="outline"
              className="w-full"
              onClick={() => onNavigate("/login")}
            >
              Return to sign in
            </Button>
          </div>
        ) : (
          <form
            onSubmit={handleRequestSubmit}
            className="space-y-4"
            noValidate
          >
            <div className="space-y-1.5">
              <Label htmlFor="reset-email">Account email</Label>
              <Input
                id="reset-email"
                name="email"
                type="email"
                autoComplete="email"
                required
                placeholder="you@company.com"
                value={email}
                onChange={(event) => setEmail(event.target.value)}
              />
            </div>
            {isSingleHost && (
              <div className="space-y-1.5">
                <Label htmlFor="reset-tenant-slug">
                  Workspace slug (optional)
                </Label>
                <Input
                  id="reset-tenant-slug"
                  name="tenant_slug"
                  type="text"
                  className="font-mono"
                  placeholder="acme"
                  value={tenantSlug}
                  onChange={(event) =>
                    setTenantSlug(event.target.value.toLowerCase())
                  }
                />
              </div>
            )}
            <Button
              type="submit"
              size="lg"
              className="w-full"
              disabled={requestSubmitting}
            >
              <Mail className="size-4" />
              {requestSubmitting ? "Sending reset link…" : "Send reset link"}
            </Button>
          </form>
        )
      ) : confirmDone ? (
        <div className="space-y-5">
          <div
            role="status"
            aria-live="polite"
            className="flex items-start gap-2.5 rounded-lg border border-success/25 bg-success-foreground p-4 text-sm text-success"
          >
            <CheckCircle2 className="mt-0.5 size-4 shrink-0" />
            <div>
              <p className="font-medium">Password updated</p>
              <p className="mt-1 text-xs leading-relaxed">{confirmDone}</p>
            </div>
          </div>
          <Button
            size="lg"
            className="w-full"
            onClick={() => onNavigate("/login")}
          >
            Sign in with new password
            <ArrowRight className="size-4" />
          </Button>
        </div>
      ) : (
        <form onSubmit={handleConfirmSubmit} className="space-y-4" noValidate>
          {!initialToken && (
            <div className="space-y-1.5">
              <Label htmlFor="reset-token">Reset token</Label>
              <Input
                id="reset-token"
                name="token"
                type="text"
                className="font-mono"
                required
                placeholder="Paste reset token"
                value={token}
                onChange={(event) => setToken(event.target.value)}
              />
            </div>
          )}

          <div className="space-y-1.5">
            <Label htmlFor="reset-new-password">New password</Label>
            <Input
              id="reset-new-password"
              name="new_password"
              type="password"
              autoComplete="new-password"
              required
              minLength={12}
              placeholder="At least 12 characters"
              value={newPassword}
              onChange={(event) => setNewPassword(event.target.value)}
            />
          </div>

          <div className="space-y-1.5">
            <Label htmlFor="reset-confirm-password">Confirm new password</Label>
            <Input
              id="reset-confirm-password"
              name="confirm_password"
              type="password"
              autoComplete="new-password"
              required
              minLength={12}
              value={confirmPassword}
              onChange={(event) => setConfirmPassword(event.target.value)}
            />
          </div>

          <Button
            type="submit"
            size="lg"
            className="w-full"
            disabled={confirmSubmitting}
          >
            <KeyRound className="size-4" />
            {confirmSubmitting ? "Updating password…" : "Update password"}
          </Button>
        </form>
      )}
    </AuthShell>
  );
}
