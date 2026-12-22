import React from "react";
import { ArrowLeft, LogOut, Settings, SlidersHorizontal } from "lucide-react";
import { Logo } from "./Icon";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Separator } from "@/components/ui/separator";

export const LEGAL_NAV_LINKS = [
  { path: "/terms", label: "Terms" },
  { path: "/privacy", label: "Privacy" },
  { path: "/dpa", label: "DPA" },
  { path: "/subprocessors", label: "Subprocessors" },
  { path: "/security", label: "Security" },
  { path: "/status", label: "Status" },
];

function navigateLink(event, path, onNavigate) {
  if (
    event.defaultPrevented ||
    event.button !== 0 ||
    event.metaKey ||
    event.ctrlKey ||
    event.shiftKey ||
    event.altKey
  ) {
    return;
  }
  event.preventDefault();
  if (typeof onNavigate === "function") {
    onNavigate(path);
    return;
  }
  if (window.location.pathname !== path) {
    window.history.pushState(null, "", path);
    window.dispatchEvent(new PopStateEvent("popstate"));
  }
}

export function LegalFooter({ onNavigate, extraLinks = null, compact = false }) {
  return (
    <footer
      className={
        compact
          ? "border-t bg-card px-4 py-4 text-xs text-muted-foreground md:px-6"
          : "border-t bg-card px-4 py-5 text-xs text-muted-foreground md:px-8"
      }
    >
      <div className="mx-auto flex max-w-5xl flex-wrap items-center justify-between gap-x-6 gap-y-2">
        <span>NEXUS - Prepared by AI. Reviewed by you.</span>
        <nav
          aria-label="Legal and operational links"
          className="flex flex-wrap items-center gap-x-4 gap-y-1.5"
        >
          {LEGAL_NAV_LINKS.map(({ path, label }) => (
            <a
              key={path}
              href={path}
              onClick={(event) => navigateLink(event, path, onNavigate)}
              className="rounded-sm transition-colors hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              {label}
            </a>
          ))}
          {extraLinks}
        </nav>
      </div>
    </footer>
  );
}

export function AuthShell({
  title,
  subtitle,
  tenant,
  topRight = null,
  footer = null,
  children,
}) {
  return (
    <div className="flex min-h-dvh flex-col bg-background text-foreground">
      <header className="flex min-h-14 items-center justify-between border-b bg-card px-4 py-2 md:px-6">
        <div className="flex items-center gap-2.5">
          <span className="flex items-center gap-2 text-[15px] font-bold tracking-wide">
            <Logo />
            <span>NEXUS</span>
          </span>
          {tenant?.display_name && (
            <>
              <Separator orientation="vertical" className="h-5" />
              <span className="text-sm font-medium text-foreground">
                {tenant.display_name}
              </span>
              {tenant.slug && (
                <Badge
                  variant="outline"
                  className="hidden font-mono text-[11px] text-muted-foreground sm:inline-flex"
                >
                  {tenant.slug}
                </Badge>
              )}
            </>
          )}
        </div>
        {topRight}
      </header>

      <main className="flex flex-1 items-center justify-center px-4 py-10">
        <div className="w-full max-w-md">
          <div className="rounded-xl border bg-card p-6 sm:p-8">
            <div className="mb-6">
              <h1 className="text-xl font-semibold tracking-tight text-foreground">
                {title}
              </h1>
              {subtitle && (
                <p className="mt-1.5 text-sm leading-relaxed text-ink-secondary">
                  {subtitle}
                </p>
              )}
            </div>
            {children}
          </div>
          {footer && (
            <div className="mt-5 text-center text-xs text-muted-foreground">
              {footer}
            </div>
          )}
        </div>
      </main>

      <LegalFooter compact />
    </div>
  );
}

export function WorkspacePageShell({
  title,
  description,
  activePage,
  tenant,
  user,
  onNavigate,
  onLogout,
  headerActions = null,
  children,
}) {
  return (
    <div className="flex min-h-dvh flex-col bg-background text-foreground">
      <header className="sticky top-0 z-20 flex min-h-14 flex-wrap items-center gap-x-4 gap-y-2 border-b bg-card px-4 py-2 md:px-6">
        <div className="flex items-center gap-2.5">
          <button
            type="button"
            onClick={() => onNavigate("/")}
            className="flex items-center gap-2 text-[15px] font-bold tracking-wide text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            <Logo />
            <span>NEXUS</span>
          </button>
          {tenant?.display_name && (
            <>
              <Separator orientation="vertical" className="hidden h-5 sm:block" />
              <span className="hidden text-sm font-medium text-foreground sm:inline">
                {tenant.display_name}
              </span>
              {tenant.slug && (
                <Badge
                  variant="outline"
                  className="hidden font-mono text-[11px] text-muted-foreground md:inline-flex"
                >
                  {tenant.slug}
                </Badge>
              )}
            </>
          )}
        </div>

        <nav
          aria-label="Workspace navigation"
          className="flex items-center gap-1"
        >
          <Button
            variant="ghost"
            size="sm"
            onClick={() => onNavigate("/")}
          >
            <ArrowLeft className="size-3.5" />
            Inbox
          </Button>
          <Button
            variant="ghost"
            size="sm"
            onClick={() => onNavigate("/onboarding")}
            className={
              activePage === "onboarding"
                ? "bg-accent text-accent-foreground"
                : undefined
            }
            aria-current={activePage === "onboarding" ? "page" : undefined}
          >
            <SlidersHorizontal className="size-3.5" />
            Onboarding
          </Button>
          <Button
            variant="ghost"
            size="sm"
            onClick={() => onNavigate("/settings")}
            className={
              activePage === "settings"
                ? "bg-accent text-accent-foreground"
                : undefined
            }
            aria-current={activePage === "settings" ? "page" : undefined}
          >
            <Settings className="size-3.5" />
            Settings
          </Button>
        </nav>

        <div className="ml-auto flex items-center gap-2">
          {user?.email && (
            <span className="hidden text-xs text-muted-foreground lg:inline">
              {user.email}
            </span>
          )}
          {onLogout && (
            <Button variant="outline" size="sm" onClick={onLogout}>
              <LogOut className="size-3.5" />
              Sign out
            </Button>
          )}
        </div>
      </header>

      <main className="mx-auto w-full max-w-4xl flex-1 px-4 py-8 md:px-6">
        <div className="mb-6 flex flex-wrap items-end justify-between gap-4 border-b pb-5">
          <div>
            <h1 className="text-xl font-semibold tracking-tight text-foreground">
              {title}
            </h1>
            {description && (
              <p className="mt-1 text-sm text-ink-secondary">{description}</p>
            )}
          </div>
          {headerActions}
        </div>
        {children}
      </main>

      <LegalFooter onNavigate={onNavigate} compact />
    </div>
  );
}
