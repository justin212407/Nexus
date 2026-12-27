import React, { useState } from "react";
import {
  ArrowRight,
  GitBranch,
  KeyRound,
  Lock,
  ShieldCheck,
  Sparkles,
} from "lucide-react";
import { Logo } from "@/components/Icon";
import { LegalFooter } from "@/components/PageShell";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";

const PILLARS = [
  {
    icon: Sparkles,
    title: "Correlated technical briefs",
    body: "Every incoming Intercom escalation is matched against Sentry errors, GitHub deployments, Slack context, and Linear issues into one readable summary.",
  },
  {
    icon: ShieldCheck,
    title: "Human-reviewed dispatch",
    body: "NEXUS prepares the draft response and lists the exact evidence. Your support team edits, previews destination and wording, and approves every action.",
  },
  {
    icon: KeyRound,
    title: "Zero-lock-in BYO credentials",
    body: "Connect your own Anthropic, OpenRouter, or OpenAI-compatible model along with Intercom, Sentry, and GitHub keys encrypted per tenant with AES-256-GCM.",
  },
];

export default function Marketing({ tenantConfig, onNavigate }) {
  const baseDomain = tenantConfig?.base_domain || "";
  const isSingleHost = Boolean(tenantConfig?.single_host_mode);
  const signupEnabled = tenantConfig?.signup_enabled !== false;
  const [workspaceSlug, setWorkspaceSlug] = useState("");
  const [finderError, setFinderError] = useState(null);

  const handleWorkspaceJump = (event) => {
    event.preventDefault();
    const cleaned = workspaceSlug.trim().toLowerCase();
    if (!cleaned) {
      if (isSingleHost) {
        onNavigate("/login");
        return;
      }
      setFinderError("Enter your workspace slug to continue.");
      return;
    }
    if (!/^[a-z0-9](?:[a-z0-9-]{0,46}[a-z0-9])?$/.test(cleaned)) {
      setFinderError(
        "Workspace slugs use lowercase letters, numbers, and hyphens.",
      );
      return;
    }
    setFinderError(null);
    if (baseDomain) {
      window.location.assign(`https://${cleaned}.${baseDomain}/login`);
    } else if (isSingleHost) {
      onNavigate(`/login?slug=${encodeURIComponent(cleaned)}`);
    } else {
      onNavigate("/login");
    }
  };

  return (
    <div className="flex min-h-dvh flex-col bg-background text-foreground">
      <header className="sticky top-0 z-20 flex min-h-14 items-center justify-between border-b bg-card px-4 py-2 md:px-8">
        <a
          href="/"
          onClick={(event) => {
            event.preventDefault();
            onNavigate("/");
          }}
          className="flex items-center gap-2 text-[15px] font-bold tracking-wide"
        >
          <Logo />
          <span>NEXUS</span>
        </a>
        <div className="flex items-center gap-2">
          <Button
            variant="ghost"
            size="sm"
            onClick={() => {
              if (isSingleHost) {
                onNavigate("/login");
                return;
              }
              const input = document.getElementById("workspace-slug-finder");
              if (input) {
                input.focus();
              } else {
                onNavigate("/login");
              }
            }}
          >
            Workspace sign in
          </Button>
          {signupEnabled && (
            <Button size="sm" onClick={() => onNavigate("/signup")}>
              Create workspace
              <ArrowRight className="size-3.5" />
            </Button>
          )}
        </div>
      </header>

      <main className="mx-auto w-full max-w-5xl flex-1 px-4 py-12 md:px-8 md:py-16">
        <section className="border-b pb-12">
          <Badge
            variant="outline"
            className="gap-1.5 bg-card text-ink-secondary"
          >
            <Lock className="size-3" />
            Isolated multi-tenant escalation workspace
          </Badge>
          <h1 className="mt-4 max-w-3xl text-3xl font-semibold tracking-tight text-foreground sm:text-4xl">
            Escalation intelligence built for support teams that verify before
            they send.
          </h1>
          <p className="mt-4 max-w-2xl text-base leading-relaxed text-ink-secondary">
            NEXUS connects customer tickets to live engineering signals, drafts
            a grounded response, and keeps every reply, escalation, and
            credential under your team&apos;s explicit control.
          </p>
          <div className="mt-7 flex flex-wrap items-center gap-3">
            {signupEnabled ? (
              <Button size="lg" onClick={() => onNavigate("/signup")}>
                Create your workspace
                <ArrowRight className="size-4" />
              </Button>
            ) : (
              <Badge variant="outline" className="px-3 py-1 text-xs">
                Self-serve signup is currently paused
              </Badge>
            )}
            <Button
              variant="outline"
              size="lg"
              onClick={() => onNavigate("/verify-email")}
            >
              Verify an email link
            </Button>
          </div>
        </section>

        <section
          aria-label="Core capabilities"
          className="grid gap-8 border-b py-12 md:grid-cols-3"
        >
          {PILLARS.map(({ icon: PillarIcon, title, body }) => (
            <div key={title} className="space-y-2.5">
              <span className="grid size-9 place-items-center rounded-lg border bg-card text-primary">
                <PillarIcon className="size-4" />
              </span>
              <h2 className="text-base font-semibold tracking-tight text-foreground">
                {title}
              </h2>
              <p className="text-sm leading-relaxed text-ink-secondary">
                {body}
              </p>
            </div>
          ))}
        </section>

        <section className="grid gap-8 py-12 md:grid-cols-[1.15fr_1fr] md:items-center">
          <div>
            <div className="flex items-center gap-2 text-xs font-medium text-muted-foreground">
              <GitBranch className="size-3.5" />
              Dedicated tenant hostnames &amp; custom domains
            </div>
            <h2 className="mt-2 text-xl font-semibold tracking-tight">
              Already have a workspace?
            </h2>
            <p className="mt-2 text-sm leading-relaxed text-ink-secondary">
              Each company runs on its own isolated hostname
              {baseDomain ? (
                <>
                  {" "}
                  (such as{" "}
                  <code className="rounded bg-muted px-1.5 py-0.5 font-mono text-xs text-foreground">
                    acme.{baseDomain}
                  </code>
                  )
                </>
              ) : null}{" "}
              or a verified custom support domain.
            </p>
          </div>

          <form
            onSubmit={handleWorkspaceJump}
            className="rounded-xl border bg-card p-5"
            noValidate
          >
            <Label htmlFor="workspace-slug-finder">
              Sign in to an existing workspace
            </Label>
            <div className="mt-2 flex flex-col gap-2 sm:flex-row">
              <div className="flex flex-1 items-center rounded-lg border border-input bg-background px-2.5 focus-within:border-ring focus-within:ring-3 focus-within:ring-ring/50">
                <Input
                  id="workspace-slug-finder"
                  value={workspaceSlug}
                  onChange={(event) => {
                    setWorkspaceSlug(event.target.value);
                    if (finderError) setFinderError(null);
                  }}
                  placeholder="your-company"
                  aria-invalid={Boolean(finderError)}
                  className="h-8 border-0 bg-transparent px-0 font-mono text-sm shadow-none focus-visible:ring-0"
                />
                {baseDomain && (
                  <span className="shrink-0 font-mono text-xs text-muted-foreground">
                    .{baseDomain}
                  </span>
                )}
              </div>
              <Button type="submit">Continue</Button>
            </div>
            {finderError && (
              <p role="alert" className="mt-2 text-xs text-destructive">
                {finderError}
              </p>
            )}
          </form>
        </section>
      </main>

      <LegalFooter
        onNavigate={onNavigate}
        extraLinks={
          <>
            <button
              type="button"
              onClick={() => onNavigate("/signup")}
              className="rounded-sm transition-colors hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              Sign up
            </button>
            <button
              type="button"
              onClick={() => onNavigate("/reset-password")}
              className="rounded-sm transition-colors hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              Reset password
            </button>
          </>
        }
      />
    </div>
  );
}
