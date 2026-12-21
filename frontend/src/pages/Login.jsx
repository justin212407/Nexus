import React, { useState } from "react";
import { Lock, TriangleAlert } from "lucide-react";
import { AuthShell } from "@/components/PageShell";
import { loginUser } from "@/lib/auth";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";

export default function Login({
  tenantConfig,
  onLoginSuccess,
  onNavigate,
  notice = null,
}) {
  const tenant = tenantConfig?.tenant || null;
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState(null);

  const handleSubmit = async (event) => {
    event.preventDefault();
    setError(null);

    if (!email.trim() || !password) {
      setError("Enter both your email and password.");
      return;
    }

    setSubmitting(true);
    try {
      const result = await loginUser({
        email: email.trim(),
        password,
      });
      setPassword("");
      onLoginSuccess?.(result);
    } catch (err) {
      setError(err.message || "Invalid email or password");
    } finally {
      setSubmitting(false);
    }
  };

  const title = tenant?.display_name
    ? `Sign in to ${tenant.display_name}`
    : "Sign in to NEXUS";

  return (
    <AuthShell
      title={title}
      subtitle="Enter your workspace credentials to access the escalation queue."
      tenant={tenant}
      footer={
        <div className="flex flex-wrap items-center justify-center gap-x-4 gap-y-1">
          <button
            type="button"
            onClick={() => onNavigate("/reset-password")}
            className="font-medium text-primary hover:underline"
          >
            Forgot password?
          </button>
          <button
            type="button"
            onClick={() => onNavigate("/verify-email")}
            className="hover:text-foreground"
          >
            Verify email
          </button>
        </div>
      }
    >
      <form onSubmit={handleSubmit} className="space-y-4" noValidate>
        {notice && (
          <div
            role="status"
            aria-live="polite"
            className="rounded-lg border bg-accent/60 px-3.5 py-2.5 text-xs text-foreground"
          >
            {notice}
          </div>
        )}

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
          <Label htmlFor="login-email">Email</Label>
          <Input
            id="login-email"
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
          <div className="flex items-center justify-between">
            <Label htmlFor="login-password">Password</Label>
            <button
              type="button"
              onClick={() => onNavigate("/reset-password")}
              className="text-xs font-medium text-primary hover:underline"
            >
              Forgot password?
            </button>
          </div>
          <Input
            id="login-password"
            name="password"
            type="password"
            autoComplete="current-password"
            required
            value={password}
            onChange={(event) => setPassword(event.target.value)}
          />
        </div>

        <Button
          type="submit"
          size="lg"
          className="w-full"
          disabled={submitting}
        >
          <Lock className="size-4" />
          {submitting ? "Signing in…" : "Sign in"}
        </Button>
      </form>
    </AuthShell>
  );
}
