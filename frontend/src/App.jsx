import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ArrowLeft,
  ArrowRight,
  BarChart3,
  Check,
  ChevronDown,
  FlaskConical,
  Inbox as InboxIcon,
  LogOut,
  PanelLeftClose,
  PanelLeftOpen,
  Search,
  Settings as SettingsIcon,
  ShieldCheck,
  SlidersHorizontal,
  TriangleAlert,
  User as UserIcon,
} from "lucide-react";
import { Logo } from "./components/Icon";
import TicketQueue from "./components/TicketQueue";
import TechnicalBrief from "./components/TechnicalBrief";
import AgentStatus from "./components/AgentStatus";
import Insights from "./components/Insights";
import DemoLab from "./components/DemoLab";
import { useIsMobile } from "./hooks/use-mobile";
import { clearTenantDrafts, useDrafts, useWorkspace } from "./hooks/useWorkspace";
import {
  clearAuthState,
  fetchAdminMe,
  fetchAuthMe,
  fetchTenantConfig,
  isAuthPublicPath,
  logoutUser,
  normalizePathname,
  setCsrfToken,
  setUnauthorizedHandler,
} from "./lib/auth";
import {
  draftKey,
  request,
  reviewState,
  sortTickets,
  ticketTitle,
} from "./lib/workspace";
import Marketing from "./pages/Marketing";
import Signup from "./pages/Signup";
import Login from "./pages/Login";
import VerifyEmail from "./pages/VerifyEmail";
import ResetPassword from "./pages/ResetPassword";
import Onboarding from "./pages/Onboarding";
import Settings from "./pages/Settings";
import Admin from "./pages/Admin";
import Legal, { isLegalPublicPath } from "./pages/Legal";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Command,
  CommandDialog,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
} from "@/components/ui/command";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuGroup,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import {
  ResizableHandle,
  ResizablePanel,
  ResizablePanelGroup,
} from "@/components/ui/resizable";
import { Separator } from "@/components/ui/separator";
import { Toaster } from "@/components/ui/sonner";
import Spotlight from "./components/motion/Spotlight";

const SCENARIOS = [
  ["checkout_bug", "Checkout Bug"],
  ["false_alarm", "False Alarm"],
  ["stripe_outage", "Stripe Outage"],
];

const SESSION_SYNC_KEY = "nexus.session_sync";

function emitSessionSync(tenantId) {
  try {
    localStorage.setItem(
      SESSION_SYNC_KEY,
      JSON.stringify({ tenant_id: tenantId || null, ts: Date.now() }),
    );
  } catch {
    /* Ignore storage errors in restricted environments. */
  }
}

const FALLBACK_TENANT_CONFIG = {
  _isFallback: true,
  host_role: "local",
  single_host_mode: false,
  multi_tenant: false,
  production_mode: false,
  demo_mode: true,
  signup_enabled: true,
  turnstile_site_key: "",
  base_domain: "",
  tenant: null,
};

function readView() {
  const value = window.location.hash.slice(1);
  return ["inbox", "insights", "demo"].includes(value) ? value : "inbox";
}

function readPathname() {
  return normalizePathname(window.location.pathname);
}

export default function App() {
  const [pathname, setPathname] = useState(readPathname);
  const [tenantConfig, setTenantConfig] = useState(null);
  const [user, setUser] = useState(null);
  const [adminUser, setAdminUser] = useState(null);
  const [bootstrapping, setBootstrapping] = useState(true);
  const [authNotice, setAuthNotice] = useState(null);
  const configGenRef = useRef(0);
  const userRef = useRef(null);
  userRef.current = user;

  const navigatePath = useCallback((nextPath, { replace = false } = {}) => {
    const target = nextPath || "/";
    const current = window.location.pathname + window.location.search;
    if (current !== target) {
      if (replace) {
        window.history.replaceState(null, "", target);
      } else {
        window.history.pushState(null, "", target);
      }
    }
    setPathname(normalizePathname(target.split("?")[0]));
  }, []);

  useEffect(() => {
    const onPopState = () => setPathname(readPathname());
    window.addEventListener("popstate", onPopState);
    return () => window.removeEventListener("popstate", onPopState);
  }, []);

  const refreshTenantConfig = useCallback(async () => {
    const gen = ++configGenRef.current;
    try {
      const cfg = await fetchTenantConfig();
      if (gen !== configGenRef.current) return null;
      setTenantConfig(cfg);
      return cfg;
    } catch {
      return null;
    }
  }, []);

  useEffect(() => {
    let active = true;
    async function bootstrap() {
      const gen = ++configGenRef.current;
      setBootstrapping(true);
      let cfg = FALLBACK_TENANT_CONFIG;
      try {
        cfg = await fetchTenantConfig();
      } catch {
        cfg = FALLBACK_TENANT_CONFIG;
      }
      if (!active || gen !== configGenRef.current) return;
      setTenantConfig(cfg);

      const currentPath = readPathname();
      const isAdminRoute =
        cfg.host_role === "admin" ||
        ((cfg.single_host_mode || !cfg.multi_tenant) &&
          (currentPath === "/admin" || currentPath.startsWith("/admin/")));

      if (isAdminRoute) {
        try {
          const me = await fetchAdminMe();
          if (active && gen === configGenRef.current) setAdminUser(me);
        } catch {
          if (active && gen === configGenRef.current) setAdminUser(null);
        }
      } else if (
        cfg.single_host_mode ||
        cfg.host_role === "tenant" ||
        cfg.host_role === "local"
      ) {
        try {
          const me = await fetchAuthMe({ commitCsrf: false });
          if (active && gen === configGenRef.current) {
            if (me?.csrf_token) setCsrfToken(me.csrf_token);
            setUser(me);
          }
        } catch {
          if (active && gen === configGenRef.current) setUser(null);
        }
      }

      if (active && gen === configGenRef.current) setBootstrapping(false);
    }

    bootstrap();
    return () => {
      active = false;
    };
  }, []);

  const isSingleHost = Boolean(tenantConfig?.single_host_mode);

  const isLocalAdminPath =
    tenantConfig &&
    (isSingleHost || !tenantConfig.multi_tenant) &&
    (pathname === "/admin" || pathname.startsWith("/admin/"));

  const effectiveHostRole =
    tenantConfig?.host_role === "admin" || isLocalAdminPath
      ? "admin"
      : tenantConfig?.host_role || "local";

  // Refresh admin session when navigating into /admin in local or single-host mode.
  useEffect(() => {
    if (!bootstrapping && isLocalAdminPath && !adminUser) {
      fetchAdminMe()
        .then((me) => setAdminUser(me))
        .catch(() => setAdminUser(null));
    }
  }, [bootstrapping, isLocalAdminPath, adminUser]);

  // Synchronize login/logout/workspace switches across open browser tabs on the same origin.
  useEffect(() => {
    const handleStorage = async (event) => {
      if (event.key !== SESSION_SYNC_KEY) return;
      const currentPath = readPathname();
      if (currentPath === "/admin" || currentPath.startsWith("/admin/")) {
        return;
      }

      let syncedTenantId = null;
      if (event.newValue) {
        try {
          const parsed = JSON.parse(event.newValue);
          syncedTenantId = parsed?.tenant_id || null;
        } catch {
          syncedTenantId = null;
        }
      }

      const previousTenantId = userRef.current?.tenant_id || null;
      if (syncedTenantId === previousTenantId && syncedTenantId !== null) {
        return;
      }

      const gen = ++configGenRef.current;
      if (previousTenantId) {
        clearTenantDrafts(previousTenantId);
      }
      clearAuthState();
      setUser(null);

      try {
        let nextConfig = null;
        try {
          nextConfig = await fetchTenantConfig();
        } catch {
          nextConfig = null;
        }
        if (gen !== configGenRef.current) return;
        if (nextConfig) {
          setTenantConfig(nextConfig);
        } else {
          setTenantConfig((prev) =>
            prev
              ? {
                  ...prev,
                  host_role: prev.single_host_mode ? "single_host" : prev.host_role,
                  tenant: null,
                  webhook_url: null,
                }
              : prev,
          );
        }

        try {
          const me = await fetchAuthMe({ commitCsrf: false });
          if (gen !== configGenRef.current) return;
          if (me?.csrf_token) setCsrfToken(me.csrf_token);
          setUser(me);
          setAuthNotice(null);
        } catch {
          if (gen !== configGenRef.current) return;
          setUser(null);
          const current = readPathname();
          if (
            !isAuthPublicPath(current) &&
            !isLegalPublicPath(current) &&
            (current === "/onboarding" ||
              current === "/settings" ||
              (!nextConfig?.single_host_mode && nextConfig?.host_role === "tenant"))
          ) {
            setAuthNotice("Your session changed in another tab. Please sign in again.");
            navigatePath("/login", { replace: true });
          }
        }
      } finally {
        if (gen === configGenRef.current) {
          setBootstrapping(false);
        }
      }
    };

    window.addEventListener("storage", handleStorage);
    return () => window.removeEventListener("storage", handleStorage);
  }, [navigatePath]);

  // Register global 401 handler without redirect loops.
  useEffect(() => {
    setUnauthorizedHandler(() => {
      if (effectiveHostRole === "admin") {
        setAdminUser(null);
        const current = readPathname();
        if (current !== "/admin/login" && current !== "/admin") {
          navigatePath("/admin/login", { replace: true });
        }
        return;
      }

      const previousTenantId = userRef.current?.tenant_id || null;
      if (previousTenantId) {
        clearTenantDrafts(previousTenantId);
      }
      configGenRef.current += 1;
      setUser(null);
      if (isSingleHost) {
        emitSessionSync(null);
        refreshTenantConfig();
      }
      if (
        isSingleHost ||
        effectiveHostRole === "tenant" ||
        tenantConfig?.multi_tenant
      ) {
        const current = readPathname();
        if (!isAuthPublicPath(current) && !isLegalPublicPath(current)) {
          setAuthNotice("Your session expired. Please sign in again.");
          navigatePath("/login", { replace: true });
        }
      }
    });
    return () => setUnauthorizedHandler(null);
  }, [
    effectiveHostRole,
    isSingleHost,
    tenantConfig?.multi_tenant,
    navigatePath,
    refreshTenantConfig,
  ]);

  // Redirect unauthenticated users on protected tenant routes to /login once.
  useEffect(() => {
    if (bootstrapping || user) return;
    if (isSingleHost) {
      if (pathname === "/onboarding" || pathname === "/settings") {
        navigatePath("/login", { replace: true });
      }
      return;
    }
    if (
      effectiveHostRole === "tenant" &&
      !isAuthPublicPath(pathname) &&
      !isLegalPublicPath(pathname)
    ) {
      navigatePath("/login", { replace: true });
    }
  }, [bootstrapping, effectiveHostRole, isSingleHost, user, pathname, navigatePath]);

  // Redirect already authenticated tenant user away from /login.
  useEffect(() => {
    if (
      !bootstrapping &&
      (isSingleHost || effectiveHostRole === "tenant") &&
      user &&
      pathname === "/login"
    ) {
      navigatePath("/", { replace: true });
    }
  }, [bootstrapping, effectiveHostRole, isSingleHost, user, pathname, navigatePath]);

  const handleLoginSuccess = useCallback(
    async (result) => {
      if (result?.csrf_token) {
        setCsrfToken(result.csrf_token);
      }
      const nextUser = result?.user || result || null;
      const previousTenantId = userRef.current?.tenant_id || null;
      if (previousTenantId && previousTenantId !== nextUser?.tenant_id) {
        clearTenantDrafts(previousTenantId);
      }
      configGenRef.current += 1;
      setUser(nextUser);
      setAuthNotice(null);
      if (tenantConfig?.single_host_mode) {
        emitSessionSync(nextUser?.tenant_id || null);
        await refreshTenantConfig();
      }
      navigatePath("/");
    },
    [navigatePath, refreshTenantConfig, tenantConfig?.single_host_mode],
  );

  const handleLogout = useCallback(async () => {
    const previousTenantId = userRef.current?.tenant_id || null;
    try {
      await logoutUser();
    } catch {
      clearAuthState();
    }
    if (previousTenantId) {
      clearTenantDrafts(previousTenantId);
    }
    configGenRef.current += 1;
    setUser(null);
    if (tenantConfig?.single_host_mode) {
      emitSessionSync(null);
      await refreshTenantConfig();
    }
    setAuthNotice("You have signed out.");
    navigatePath("/login");
  }, [navigatePath, refreshTenantConfig, tenantConfig?.single_host_mode]);

  const handleAdminLoginSuccess = useCallback(
    (result) => {
      if (result?.csrf_token) {
        setCsrfToken(result.csrf_token);
      }
      setAdminUser(result?.admin || result || null);
      if (readPathname() === "/admin/login") {
        navigatePath(tenantConfig?.host_role === "admin" ? "/" : "/admin", {
          replace: true,
        });
      }
    },
    [navigatePath, tenantConfig?.host_role],
  );

  const handleAdminLogoutSuccess = useCallback(() => {
    clearAuthState();
    setAdminUser(null);
  }, []);

  if (bootstrapping) {
    return (
      <div className="flex min-h-dvh items-center justify-center bg-background px-4">
        <div
          role="status"
          aria-live="polite"
          className="flex items-center gap-3 text-sm text-ink-secondary"
        >
          <span className="size-4 animate-spin rounded-full border-2 border-primary border-r-transparent" />
          <span>Loading workspace…</span>
        </div>
      </div>
    );
  }

  // 1. Platform Admin Console
  if (effectiveHostRole === "admin") {
    return (
      <Admin
        adminUser={adminUser}
        onAdminLoginSuccess={handleAdminLoginSuccess}
        onAdminLogoutSuccess={handleAdminLogoutSuccess}
      />
    );
  }

  // Public legal, security, and pilot status routes (accessible on apex, tenant, single-host, and local hosts)
  if (isLegalPublicPath(pathname)) {
    return (
      <Legal
        pathname={pathname}
        tenantConfig={tenantConfig}
        user={user}
        onNavigate={navigatePath}
      />
    );
  }

  // 1b. Single-Host Multi-Tenant Mode (public marketing/auth + session-bound workspace on one origin)
  if (isSingleHost) {
    if (pathname === "/signup") {
      return <Signup tenantConfig={tenantConfig} onNavigate={navigatePath} />;
    }
    if (pathname === "/verify-email") {
      return (
        <VerifyEmail tenantConfig={tenantConfig} onNavigate={navigatePath} />
      );
    }
    if (pathname === "/reset-password") {
      return (
        <ResetPassword tenantConfig={tenantConfig} onNavigate={navigatePath} />
      );
    }
    if (pathname === "/login") {
      return (
        <Login
          tenantConfig={tenantConfig}
          onLoginSuccess={handleLoginSuccess}
          onNavigate={navigatePath}
          notice={authNotice}
        />
      );
    }
    if (pathname === "/onboarding") {
      if (!user) {
        return (
          <Login
            tenantConfig={tenantConfig}
            onLoginSuccess={handleLoginSuccess}
            onNavigate={navigatePath}
            notice={authNotice}
          />
        );
      }
      return (
        <Onboarding
          tenantConfig={tenantConfig}
          user={user}
          onNavigate={navigatePath}
          onLogout={handleLogout}
        />
      );
    }
    if (pathname === "/settings") {
      if (!user) {
        return (
          <Login
            tenantConfig={tenantConfig}
            onLoginSuccess={handleLoginSuccess}
            onNavigate={navigatePath}
            notice={authNotice}
          />
        );
      }
      return (
        <Settings
          tenantConfig={tenantConfig}
          user={user}
          onNavigate={navigatePath}
          onLogout={handleLogout}
          onConfigRefresh={refreshTenantConfig}
        />
      );
    }
    if (user) {
      return (
        <DashboardWorkspace
          key={user.tenant_id || "anon"}
          tenantConfig={tenantConfig}
          user={user}
          onNavigatePath={navigatePath}
          onLogout={handleLogout}
        />
      );
    }
    return <Marketing tenantConfig={tenantConfig} onNavigate={navigatePath} />;
  }

  // 2. Apex Host (Marketing, Signup, Verify Email, Reset Password)
  if (effectiveHostRole === "apex") {
    if (pathname === "/signup") {
      return <Signup tenantConfig={tenantConfig} onNavigate={navigatePath} />;
    }
    if (pathname === "/verify-email") {
      return (
        <VerifyEmail tenantConfig={tenantConfig} onNavigate={navigatePath} />
      );
    }
    if (pathname === "/reset-password") {
      return (
        <ResetPassword tenantConfig={tenantConfig} onNavigate={navigatePath} />
      );
    }
    if (pathname === "/login") {
      return (
        <Login
          tenantConfig={tenantConfig}
          onLoginSuccess={handleLoginSuccess}
          onNavigate={navigatePath}
          notice={authNotice}
        />
      );
    }
    return <Marketing tenantConfig={tenantConfig} onNavigate={navigatePath} />;
  }

  // 3. Tenant Host (Auth-gated workspace, Onboarding, Settings, Auth flows)
  if (effectiveHostRole === "tenant") {
    if (pathname === "/verify-email") {
      return (
        <VerifyEmail tenantConfig={tenantConfig} onNavigate={navigatePath} />
      );
    }
    if (pathname === "/reset-password") {
      return (
        <ResetPassword tenantConfig={tenantConfig} onNavigate={navigatePath} />
      );
    }
    if (pathname === "/signup") {
      return <Signup tenantConfig={tenantConfig} onNavigate={navigatePath} />;
    }
    if (!user || pathname === "/login") {
      return (
        <Login
          tenantConfig={tenantConfig}
          onLoginSuccess={handleLoginSuccess}
          onNavigate={navigatePath}
          notice={authNotice}
        />
      );
    }
    if (pathname === "/onboarding") {
      return (
        <Onboarding
          tenantConfig={tenantConfig}
          user={user}
          onNavigate={navigatePath}
          onLogout={handleLogout}
        />
      );
    }
    if (pathname === "/settings") {
      return (
        <Settings
          tenantConfig={tenantConfig}
          user={user}
          onNavigate={navigatePath}
          onLogout={handleLogout}
          onConfigRefresh={refreshTenantConfig}
        />
      );
    }
    return (
      <DashboardWorkspace
        key={user?.tenant_id || "anon"}
        tenantConfig={tenantConfig}
        user={user}
        onNavigatePath={navigatePath}
        onLogout={handleLogout}
      />
    );
  }

  // 4. Local Single-Tenant Mode (preserves full existing local/demo UX + optional subpages)
  if (pathname === "/marketing") {
    return <Marketing tenantConfig={tenantConfig} onNavigate={navigatePath} />;
  }
  if (pathname === "/signup") {
    return <Signup tenantConfig={tenantConfig} onNavigate={navigatePath} />;
  }
  if (pathname === "/login") {
    return (
      <Login
        tenantConfig={tenantConfig}
        onLoginSuccess={handleLoginSuccess}
        onNavigate={navigatePath}
        notice={authNotice}
      />
    );
  }
  if (pathname === "/verify-email") {
    return (
      <VerifyEmail tenantConfig={tenantConfig} onNavigate={navigatePath} />
    );
  }
  if (pathname === "/reset-password") {
    return (
      <ResetPassword tenantConfig={tenantConfig} onNavigate={navigatePath} />
    );
  }
  if (pathname === "/onboarding") {
    return (
      <Onboarding
        tenantConfig={tenantConfig}
        user={user}
        onNavigate={navigatePath}
        onLogout={user ? handleLogout : undefined}
      />
    );
  }
  if (pathname === "/settings") {
    return (
      <Settings
        tenantConfig={tenantConfig}
        user={user}
        onNavigate={navigatePath}
        onLogout={user ? handleLogout : undefined}
        onConfigRefresh={refreshTenantConfig}
      />
    );
  }

  return (
    <DashboardWorkspace
      key={user?.tenant_id || tenantConfig?.tenant?.id || "anon"}
      tenantConfig={tenantConfig}
      user={user}
      onNavigatePath={navigatePath}
      onLogout={user ? handleLogout : undefined}
    />
  );
}

function DashboardWorkspace({ tenantConfig, user, onNavigatePath, onLogout }) {
  const activeTenantId = user?.tenant_id || tenantConfig?.tenant?.id || null;
  const workspace = useWorkspace();
  const {
    tickets,
    config,
    loading,
    error,
    refresh,
    connected,
    events,
    updatedAt,
  } = workspace;
  const { drafts, updateDraft, persistent } = useDrafts(activeTenantId, {
    allowLegacyRecovery: Boolean(
      tenantConfig &&
        !tenantConfig._isFallback &&
        tenantConfig.single_host_mode === false,
    ),
  });
  const isMobile = useIsMobile();
  const [view, setView] = useState(readView);
  const [selectedId, setSelectedId] = useState(null);
  const [search, setSearch] = useState("");
  const [filter, setFilter] = useState("open");
  const [severity, setSeverity] = useState("all");
  const [scope, setScope] = useState("current");
  const [mobileDetail, setMobileDetail] = useState(false);
  const [demoLoading, setDemoLoading] = useState(null);
  const [demoError, setDemoError] = useState(null);
  const [commandOpen, setCommandOpen] = useState(false);
  const [queueCollapsed, setQueueCollapsed] = useState(false);
  const queuePanelRef = useRef(null);
  const mode = config?.mode;

  const tenant = tenantConfig?.tenant || null;
  const demoAllowed =
    !tenantConfig?.production_mode &&
    tenantConfig?.demo_mode !== false &&
    mode === "demo";

  useEffect(() => {
    const handler = () => setView(readView());
    window.addEventListener("hashchange", handler);
    return () => window.removeEventListener("hashchange", handler);
  }, []);

  useEffect(() => {
    if (tenant?.display_name) {
      document.title = `${tenant.display_name} - NEXUS`;
    } else {
      document.title = "NEXUS";
    }
  }, [tenant?.display_name]);

  useEffect(() => {
    const onKey = (event) => {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") {
        event.preventDefault();
        setCommandOpen((open) => !open);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  const navigate = useCallback((next) => {
    window.location.hash = next;
    setView(next);
  }, []);

  const environmentTickets = useMemo(
    () =>
      tickets.filter((t) =>
        scope === "legacy" ? !t.environment : mode && t.environment === mode,
      ),
    [tickets, mode, scope],
  );
  const sorted = useMemo(
    () => sortTickets(environmentTickets),
    [environmentTickets],
  );
  const filtered = useMemo(
    () =>
      sorted.filter((t) => {
        const state = reviewState(t);
        if (filter === "open" && state === "resolved") return false;
        if (filter === "resolved" && state !== "resolved") return false;
        if (severity !== "all" && t.brief?.severity !== severity) return false;
        return (
          !search ||
          [
            t.customer_email,
            t.ticket_id,
            t.message_body,
            t.brief?.summary,
            t.brief?.affected_service,
          ].some((v) => v?.toLowerCase().includes(search.toLowerCase()))
        );
      }),
    [sorted, filter, severity, search],
  );
  useEffect(() => {
    if (!selectedId && sorted.length) setSelectedId(sorted[0].ticket_id);
  }, [selectedId, sorted]);
  const selected = environmentTickets.find((t) => t.ticket_id === selectedId);
  const position = filtered.findIndex((t) => t.ticket_id === selectedId);
  const select = (id) => {
    setSelectedId(id);
    setMobileDetail(true);
  };
  const changeScope = (value) => {
    setScope(value);
    setSelectedId(null);
    setMobileDetail(false);
  };
  const currentTickets = tickets.filter((t) => t.environment === mode && mode);
  const pendingCount = currentTickets.filter((t) =>
    ["review", "attention"].includes(reviewState(t)),
  ).length;
  const loadDemo = async (scenario) => {
    setDemoLoading(scenario);
    setDemoError(null);
    try {
      const result = await request("/demo/samples", {
        method: "POST",
        body: JSON.stringify({ scenario }),
      });
      await refresh();
      setScope("current");
      setSearch("");
      setFilter("open");
      setSeverity("all");
      setSelectedId(result.ticket_ids[0] || null);
      setMobileDetail(true);
      navigate("inbox");
    } catch (err) {
      setDemoError(err.message);
    } finally {
      setDemoLoading(null);
    }
  };
  const draft = selected
    ? (drafts[
        draftKey(selected.environment || "legacy", selected, activeTenantId)
      ] ??
      selected.brief?.draft_customer_response ??
      "")
    : "";

  const toggleQueue = () => {
    if (queueCollapsed) {
      queuePanelRef.current?.expand();
    } else {
      queuePanelRef.current?.collapse();
    }
  };

  const filteredSelectionNotice = selected && position < 0 && (
    <div className="flex flex-wrap items-center gap-2 border-b bg-accent/60 px-6 py-2 text-xs text-ink-secondary">
      <TriangleAlert className="size-3.5 shrink-0" />
      This ticket is outside the current filters.
      <Button
        variant="link"
        size="xs"
        className="h-auto p-0 text-xs"
        onClick={() => {
          setFilter("all");
          setSeverity("all");
          setSearch("");
        }}
      >
        Show in queue
      </Button>
    </div>
  );

  const detail = selected ? (
    selected.brief && selected.status !== "failed" ? (
      <TechnicalBrief
        key={`${selected.environment}:${selected.ticket_id}`}
        ticket={selected}
        response={draft}
        onResponse={(value) =>
          updateDraft(
            draftKey(selected.environment || "legacy", selected, activeTenantId),
            value,
          )
        }
        persistent={persistent}
        config={config}
        onAction={refresh}
        onBack={() => setMobileDetail(false)}
        onPrevious={
          position > 0 ? () => select(filtered[position - 1].ticket_id) : null
        }
        onNext={
          position >= 0 && position < filtered.length - 1
            ? () => select(filtered[position + 1].ticket_id)
            : null
        }
        position={position >= 0 ? position + 1 : "-"}
        total={filtered.length}
      />
    ) : (
      <div className="flex h-full flex-col p-6">
        <button
          className="mb-4 inline-flex w-fit items-center gap-1.5 text-xs font-medium text-ink-secondary hover:text-foreground hidden max-[899px]:inline-flex"
          onClick={() => setMobileDetail(false)}
        >
          <ArrowLeft className="size-4" />
          Back to queue
        </button>
        <AgentStatus events={events} ticketId={selected.ticket_id} />
      </div>
    )
  ) : (
    <div className="relative flex h-full flex-col items-center justify-center overflow-hidden bg-card p-10 text-center">
      <Spotlight className="-z-10" />
      <div className="relative mb-6 grid size-20 place-items-center rounded-3xl border border-border bg-accent text-primary">
        <InboxIcon className="size-9" />
        <span className="absolute -bottom-1.5 -right-2 grid size-7 place-items-center rounded-full border-[3px] border-card bg-primary text-primary-foreground">
          <Check className="size-3.5" />
        </span>
      </div>
      <p className="text-xs font-semibold uppercase tracking-wider text-muted-foreground">
        A clearer way to support
      </p>
      <h2 className="mt-2 text-2xl font-semibold tracking-tight">
        {loading ? "Opening your workspace…" : "The next step starts here."}
      </h2>
      <p className="mt-2 max-w-sm text-sm leading-relaxed text-muted-foreground">
        {loading
          ? "Loading saved tickets and connecting to new activity."
          : "Select a ticket to review its response, understand the evidence, and decide what happens next."}
      </p>
      {demoAllowed && !loading && (
        <Button className="mt-5" onClick={() => navigate("demo")}>
          <FlaskConical />
          Explore the demo
          <ArrowRight />
        </Button>
      )}
      <span className="mt-6 flex items-center gap-1.5 text-xs text-muted-foreground">
        <ShieldCheck className="size-3.5" />
        Prepared by AI. Reviewed by you.
      </span>
    </div>
  );

  const queueProps = {
    tickets: filtered,
    selectedId,
    onSelect: select,
    search,
    onSearch: setSearch,
    filter,
    onFilter: setFilter,
    severity,
    onSeverity: setSeverity,
    scope,
    onScope: changeScope,
    mode: demoAllowed ? mode : mode === "demo" ? "live" : mode,
    total: environmentTickets.length,
    loading,
    onDemo: demoAllowed ? () => navigate("demo") : undefined,
    onRefresh: refresh,
  };

  return (
    <div className="flex h-dvh min-h-[420px] flex-col overflow-hidden">
      <a
        href="#main-content"
        className="skip-link"
        onClick={(event) => {
          event.preventDefault();
          document.getElementById("main-content")?.focus();
        }}
      >
        Skip to workspace
      </a>
      <header className="sticky top-0 z-20 flex min-h-14 flex-wrap items-center gap-x-4 gap-y-1 border-b bg-card px-4 py-1.5 md:px-6">
        <a
          className="flex items-center gap-2 text-[15px] font-bold tracking-wide"
          href="#inbox"
          aria-label="NEXUS home"
        >
          <Logo />
          <span>NEXUS</span>
        </a>
        <Separator orientation="vertical" className="hidden h-5 md:block" />
        {tenant?.display_name ? (
          <div className="flex items-center gap-2">
            <span
              className="text-[13px] font-medium text-foreground"
              data-testid="tenant-display-name"
            >
              {tenant.display_name}
            </span>
            {tenant.slug && (
              <span className="hidden font-mono text-[11px] text-muted-foreground lg:inline">
                {tenant.slug}
              </span>
            )}
          </div>
        ) : (
          <span className="hidden text-[13px] text-muted-foreground md:inline">
            Support workspace
          </span>
        )}
        {view === "inbox" && !isMobile && (
          <Button
            variant="ghost"
            size="icon-sm"
            onClick={toggleQueue}
            aria-label={queueCollapsed ? "Expand queue" : "Collapse queue"}
          >
            {queueCollapsed ? <PanelLeftOpen /> : <PanelLeftClose />}
          </Button>
        )}
        <nav
          className="order-last flex w-full items-center justify-center gap-1 sm:order-none sm:w-auto"
          aria-label="Main navigation"
        >
          {[
            { id: "inbox", label: "Inbox", icon: InboxIcon },
            { id: "insights", label: "Insights", icon: BarChart3 },
            ...(demoAllowed
              ? [{ id: "demo", label: "Demo lab", icon: FlaskConical }]
              : []),
          ].map(({ id, label, icon: NavIcon }) => (
            <Button
              key={id}
              variant="ghost"
              size="sm"
              onClick={() => navigate(id)}
              className={
                view === id ? "bg-accent text-accent-foreground" : undefined
              }
              aria-current={view === id ? "page" : undefined}
            >
              <NavIcon />
              {label}
              {id === "inbox" && pendingCount > 0 && (
                <span className="rounded-md bg-primary px-1.5 text-[11px] font-semibold leading-4 text-primary-foreground">
                  {pendingCount}
                </span>
              )}
            </Button>
          ))}
        </nav>
        <div className="ml-auto flex items-center gap-2 md:gap-3">
          <span
            className="hidden items-center gap-1.5 text-xs text-muted-foreground md:flex"
            title={
              connected
                ? "Event stream connected"
                : "Waiting for the event stream; saved tickets remain available"
            }
          >
            <span
              className={`size-1.5 rounded-full ${
                connected
                  ? "bg-emerald-500"
                  : "animate-pulse bg-muted-foreground/50"
              }`}
            />
            {connected ? "Connected" : "Reconnecting"}
          </span>
          {demoAllowed ? (
            <Badge
              variant="outline"
              className="gap-1.5 bg-demo-foreground text-demo"
            >
              <FlaskConical className="size-3" />
              Demo workspace
            </Badge>
          ) : (
            <Badge
              variant="outline"
              className="gap-1.5 bg-muted/50 text-muted-foreground"
            >
              <ShieldCheck className="size-3" />
              {mode === "live" || tenantConfig?.production_mode
                ? "Live workspace"
                : loading
                  ? "Checking mode…"
                  : "Mode unavailable"}
            </Badge>
          )}
          <Button
            variant="outline"
            size="sm"
            className="gap-2 text-muted-foreground"
            onClick={() => setCommandOpen(true)}
            aria-label="Search tickets and views"
          >
            <Search className="size-3.5" />
            <span className="hidden md:inline">Search</span>
            <kbd className="pointer-events-none hidden rounded bg-muted px-1.5 font-mono text-[10px] md:inline">
              ⌘K
            </kbd>
          </Button>

          <DropdownMenu>
            <DropdownMenuTrigger
              render={
                <Button
                  variant="outline"
                  size="sm"
                  aria-label="Account menu"
                  className="gap-1.5"
                />
              }
            >
              <UserIcon className="size-3.5" />
              <span className="hidden max-w-[140px] truncate lg:inline">
                {user?.email || "Workspace"}
              </span>
              <ChevronDown className="size-3 text-muted-foreground" />
            </DropdownMenuTrigger>
            <DropdownMenuContent align="end" className="min-w-48">
              <DropdownMenuGroup>
                <DropdownMenuLabel>
                  {user?.email || tenant?.display_name || "Workspace"}
                </DropdownMenuLabel>
                <DropdownMenuItem onClick={() => onNavigatePath("/onboarding")}>
                  <SlidersHorizontal className="size-4" />
                  Onboarding
                </DropdownMenuItem>
                <DropdownMenuItem onClick={() => onNavigatePath("/settings")}>
                  <SettingsIcon className="size-4" />
                  Settings
                </DropdownMenuItem>
              </DropdownMenuGroup>
              {onLogout && (
                <>
                  <DropdownMenuSeparator />
                  <DropdownMenuItem variant="destructive" onClick={onLogout}>
                    <LogOut className="size-4" />
                    Sign out
                  </DropdownMenuItem>
                </>
              )}
            </DropdownMenuContent>
          </DropdownMenu>
        </div>
      </header>
      {error && (
        <div
          role="alert"
          className="flex flex-wrap items-center gap-2 border-b bg-warning-foreground px-6 py-2 text-xs text-warning"
        >
          <TriangleAlert className="size-4 shrink-0" />
          <span>
            {error} {tickets.length ? "Showing the last loaded tickets." : ""}
          </span>
          <Button
            variant="link"
            size="xs"
            className="underline"
            onClick={refresh}
          >
            Try again
          </Button>
        </div>
      )}
      <div
        className="min-h-0 flex-1 outline-none"
        id="main-content"
        tabIndex={-1}
      >
        {view === "inbox" &&
          (isMobile ? (
            mobileDetail && selected ? (
              <div className="flex h-full min-h-0 min-w-0 flex-col bg-card">
                {filteredSelectionNotice}
                {detail}
              </div>
            ) : (
              <div className="h-full">
                <TicketQueue {...queueProps} />
              </div>
            )
          ) : (
            <ResizablePanelGroup orientation="horizontal" className="h-full">
              <ResizablePanel
                panelRef={queuePanelRef}
                defaultSize="24%"
                minSize="19%"
                maxSize="34%"
                collapsible
                collapsedSize="0%"
                onResize={(size) => setQueueCollapsed(size.asPercentage <= 1)}
                className="overflow-hidden"
              >
                <div className="flex h-full min-h-0 flex-col [&>aside]:flex-1">
                  <TicketQueue {...queueProps} />
                </div>
              </ResizablePanel>
              <ResizableHandle withHandle />
              <ResizablePanel defaultSize="76%">
                <div className="flex h-full min-h-0 min-w-0 flex-col bg-card">
                  {filteredSelectionNotice}
                  {detail}
                </div>
              </ResizablePanel>
            </ResizablePanelGroup>
          ))}
        {view === "insights" && (
          <Insights
            tickets={currentTickets}
            mode={mode}
            updatedAt={updatedAt}
          />
        )}
        {view === "demo" &&
          (demoAllowed ? (
            <DemoLab
              mode={mode}
              loading={demoLoading}
              onLoad={loadDemo}
              error={demoError}
            />
          ) : (
            <DemoUnavailable loading={loading} onBack={() => navigate("inbox")} />
          ))}
      </div>

      <Toaster position="bottom-right" richColors />

      <CommandDialog open={commandOpen} onOpenChange={setCommandOpen}>
        <Command>
          <CommandInput placeholder="Search tickets, jump to a view, or manage workspace…" />
          <CommandList>
            <CommandEmpty>No results.</CommandEmpty>
            <CommandGroup heading="Go to">
              <CommandItem onSelect={() => navigate("inbox")}>
                <InboxIcon className="size-4" />
                Inbox
              </CommandItem>
              <CommandItem onSelect={() => navigate("insights")}>
                <BarChart3 className="size-4" />
                Insights
              </CommandItem>
              {demoAllowed && (
                <CommandItem onSelect={() => navigate("demo")}>
                  <FlaskConical className="size-4" />
                  Demo lab
                </CommandItem>
              )}
              <CommandItem
                onSelect={() => {
                  setCommandOpen(false);
                  onNavigatePath("/onboarding");
                }}
              >
                <SlidersHorizontal className="size-4" />
                Onboarding
              </CommandItem>
              <CommandItem
                onSelect={() => {
                  setCommandOpen(false);
                  onNavigatePath("/settings");
                }}
              >
                <SettingsIcon className="size-4" />
                Settings
              </CommandItem>
            </CommandGroup>
            {environmentTickets.length > 0 && (
              <CommandGroup heading="Tickets">
                {environmentTickets.slice(0, 8).map((ticket) => (
                  <CommandItem
                    key={ticket.ticket_id}
                    value={`${ticket.ticket_id} ${ticket.customer_email} ${
                      ticket.brief?.summary ?? ""
                    } ${ticket.brief?.affected_service ?? ""}`}
                    onSelect={() => {
                      select(ticket.ticket_id);
                      navigate("inbox");
                    }}
                  >
                    <span className="font-mono text-xs text-muted-foreground">
                      {ticket.ticket_id}
                    </span>
                    <span className="truncate">
                      {ticketTitle(ticket) || ticket.customer_email}
                    </span>
                  </CommandItem>
                ))}
              </CommandGroup>
            )}
            {demoAllowed && (
              <CommandGroup heading="Demo scenarios">
                {SCENARIOS.map(([key, label]) => (
                  <CommandItem key={key} onSelect={() => loadDemo(key)}>
                    <FlaskConical className="size-4" />
                    {label}
                  </CommandItem>
                ))}
              </CommandGroup>
            )}
          </CommandList>
        </Command>
      </CommandDialog>
    </div>
  );
}

function DemoUnavailable({ loading, onBack }) {
  return (
    <div className="flex h-full items-center justify-center p-8">
      <div className="max-w-sm text-center">
        <span className="mx-auto mb-4 grid size-12 place-items-center rounded-xl bg-muted text-muted-foreground">
          <FlaskConical className="size-6" />
        </span>
        <h2 className="text-lg font-semibold tracking-tight">
          {loading ? "Checking workspace mode…" : "Demo lab is unavailable"}
        </h2>
        <p className="mt-1 text-sm text-muted-foreground">
          {loading
            ? "Waiting for the backend to report its workspace mode."
            : "Sample scenarios are available only when the backend confirms demo mode. Nothing here can affect live tickets."}
        </p>
        {!loading && (
          <Button variant="outline" className="mt-4" onClick={onBack}>
            Back to inbox
          </Button>
        )}
      </div>
    </div>
  );
}
