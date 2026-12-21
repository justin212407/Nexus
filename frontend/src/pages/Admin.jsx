import React, { useCallback, useEffect, useMemo, useState } from "react";
import {
  CheckCircle2,
  Download,
  Lock,
  LogOut,
  PauseCircle,
  PlayCircle,
  RefreshCw,
  ShieldCheck,
  Trash2,
  TriangleAlert,
} from "lucide-react";
import { Logo } from "@/components/Icon";
import { AuthShell } from "@/components/PageShell";
import {
  adminActivateTenant,
  adminDeleteTenant,
  adminExportTenant,
  adminLogin,
  adminLogout,
  adminSuspendTenant,
  fetchAdminTenants,
} from "@/lib/auth";
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";

const STATUS_BADGE = {
  active: "border-success/30 bg-success-foreground text-success",
  pending: "border-warning/30 bg-warning-foreground text-warning",
  suspended: "border-destructive/25 bg-destructive/10 text-destructive",
  deleted: "border-border bg-muted text-muted-foreground",
};

function triggerJsonDownload(filename, payload) {
  const blob = new Blob([JSON.stringify(payload, null, 2)], {
    type: "application/json",
  });
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  document.body.removeChild(link);
  URL.revokeObjectURL(url);
}

export default function Admin({
  adminUser,
  onAdminLoginSuccess,
  onAdminLogoutSuccess,
}) {
  // Login state
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [loginBusy, setLoginBusy] = useState(false);
  const [loginError, setLoginError] = useState(null);

  // Console state
  const [tenants, setTenants] = useState([]);
  const [loading, setLoading] = useState(false);
  const [search, setSearch] = useState("");
  const [includeDeleted, setIncludeDeleted] = useState(true);
  const [actionBusy, setActionBusy] = useState(null);
  const [feedback, setFeedback] = useState(null);
  const [deleteTarget, setDeleteTarget] = useState(null);

  const loadTenants = useCallback(async () => {
    setLoading(true);
    try {
      const res = await fetchAdminTenants(includeDeleted);
      setTenants(Array.isArray(res.tenants) ? res.tenants : []);
    } catch (err) {
      setFeedback({ kind: "error", message: err.message });
    } finally {
      setLoading(false);
    }
  }, [includeDeleted]);

  useEffect(() => {
    if (adminUser) {
      loadTenants();
    }
  }, [adminUser, loadTenants]);

  const handleLogin = async (event) => {
    event.preventDefault();
    setLoginError(null);
    if (!email.trim() || !password) {
      setLoginError("Enter both admin email and password.");
      return;
    }
    setLoginBusy(true);
    try {
      const result = await adminLogin({
        email: email.trim(),
        password,
      });
      setPassword("");
      onAdminLoginSuccess?.(result);
    } catch (err) {
      setLoginError(err.message || "Invalid email or password");
    } finally {
      setLoginBusy(false);
    }
  };

  const handleLogout = async () => {
    setActionBusy("logout");
    try {
      await adminLogout();
    } finally {
      setActionBusy(null);
      setTenants([]);
      onAdminLogoutSuccess?.();
    }
  };

  const handleSuspend = async (tenant) => {
    setActionBusy(`suspend:${tenant.id}`);
    setFeedback(null);
    try {
      const res = await adminSuspendTenant(tenant.id);
      setFeedback({
        kind: "success",
        message: `Suspended ${tenant.display_name} (${res.revoked_sessions ?? 0} sessions revoked).`,
      });
      await loadTenants();
    } catch (err) {
      setFeedback({ kind: "error", message: err.message });
    } finally {
      setActionBusy(null);
    }
  };

  const handleActivate = async (tenant) => {
    setActionBusy(`activate:${tenant.id}`);
    setFeedback(null);
    try {
      await adminActivateTenant(tenant.id);
      setFeedback({
        kind: "success",
        message: `Activated ${tenant.display_name}.`,
      });
      await loadTenants();
    } catch (err) {
      setFeedback({ kind: "error", message: err.message });
    } finally {
      setActionBusy(null);
    }
  };

  const handleExport = async (tenant) => {
    setActionBusy(`export:${tenant.id}`);
    setFeedback(null);
    try {
      const payload = await adminExportTenant(tenant.id);
      triggerJsonDownload(`nexus-tenant-${tenant.slug}-export.json`, payload);
      setFeedback({
        kind: "success",
        message: `Exported JSON archive for ${tenant.display_name}.`,
      });
    } catch (err) {
      setFeedback({ kind: "error", message: err.message });
    } finally {
      setActionBusy(null);
    }
  };

  const handleConfirmDelete = async () => {
    if (!deleteTarget) return;
    const target = deleteTarget;
    setActionBusy(`delete:${target.id}`);
    setFeedback(null);
    try {
      await adminDeleteTenant(target.id);
      setDeleteTarget(null);
      setFeedback({
        kind: "success",
        message: `Deleted and archived ${target.display_name}.`,
      });
      await loadTenants();
    } catch (err) {
      setFeedback({ kind: "error", message: err.message });
    } finally {
      setActionBusy(null);
    }
  };

  const filteredTenants = useMemo(() => {
    const q = search.trim().toLowerCase();
    if (!q) return tenants;
    return tenants.filter((t) =>
      [t.display_name, t.slug, t.id, t.custom_domain, t.status].some((v) =>
        v?.toLowerCase().includes(q),
      ),
    );
  }, [tenants, search]);

  const counts = useMemo(() => {
    const summary = { total: tenants.length, active: 0, pending: 0, suspended: 0, deleted: 0 };
    for (const t of tenants) {
      if (summary[t.status] !== undefined) summary[t.status] += 1;
    }
    return summary;
  }, [tenants]);

  if (!adminUser) {
    return (
      <AuthShell
        title="Platform admin sign in"
        subtitle="Authenticate with a platform administrator account to manage tenants."
      >
        <form onSubmit={handleLogin} className="space-y-4" noValidate>
          {loginError && (
            <div
              role="alert"
              className="flex items-start gap-2 rounded-lg border border-destructive/25 bg-destructive/10 px-3.5 py-2.5 text-xs text-destructive"
            >
              <TriangleAlert className="mt-0.5 size-4 shrink-0" />
              <span>{loginError}</span>
            </div>
          )}

          <div className="space-y-1.5">
            <Label htmlFor="admin-email">Admin email</Label>
            <Input
              id="admin-email"
              name="email"
              type="email"
              autoComplete="email"
              required
              placeholder="ops@nexus.example"
              value={email}
              onChange={(event) => setEmail(event.target.value)}
            />
          </div>

          <div className="space-y-1.5">
            <Label htmlFor="admin-password">Password</Label>
            <Input
              id="admin-password"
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
            disabled={loginBusy}
          >
            <Lock className="size-4" />
            {loginBusy ? "Signing in…" : "Sign in to admin console"}
          </Button>
        </form>
      </AuthShell>
    );
  }

  return (
    <div className="flex min-h-dvh flex-col bg-background text-foreground">
      <header className="sticky top-0 z-20 flex min-h-14 flex-wrap items-center justify-between gap-3 border-b bg-card px-4 py-2 md:px-6">
        <div className="flex items-center gap-2.5">
          <span className="flex items-center gap-2 text-[15px] font-bold tracking-wide">
            <Logo />
            <span>NEXUS</span>
          </span>
          <Badge variant="outline" className="gap-1 text-xs text-ink-secondary">
            <ShieldCheck className="size-3" />
            Platform Admin
          </Badge>
        </div>

        <div className="flex items-center gap-2">
          <span className="hidden text-xs text-muted-foreground sm:inline">
            {adminUser.email}
          </span>
          <Button
            variant="outline"
            size="sm"
            onClick={loadTenants}
            disabled={loading}
          >
            <RefreshCw className="size-3.5" />
            Refresh
          </Button>
          <Button
            variant="outline"
            size="sm"
            onClick={handleLogout}
            disabled={actionBusy === "logout"}
          >
            <LogOut className="size-3.5" />
            Sign out
          </Button>
        </div>
      </header>

      <main className="mx-auto w-full max-w-6xl flex-1 px-4 py-8 md:px-6">
        <div className="mb-6 flex flex-wrap items-end justify-between gap-4 border-b pb-5">
          <div>
            <h1 className="text-xl font-semibold tracking-tight">
              Tenant workspaces
            </h1>
            <p className="mt-1 text-sm text-ink-secondary">
              Suspend, activate, export non-secret tenant data, or archive-delete
              workspaces.
            </p>
          </div>
          <div className="flex flex-wrap gap-3 text-xs tabular-nums">
            <span className="rounded-md border bg-card px-2.5 py-1">
              Total: <strong>{counts.total}</strong>
            </span>
            <span className="rounded-md border bg-card px-2.5 py-1 text-success">
              Active: <strong>{counts.active}</strong>
            </span>
            <span className="rounded-md border bg-card px-2.5 py-1 text-warning">
              Pending: <strong>{counts.pending}</strong>
            </span>
            <span className="rounded-md border bg-card px-2.5 py-1 text-destructive">
              Suspended: <strong>{counts.suspended}</strong>
            </span>
          </div>
        </div>

        {feedback && (
          <div
            role={feedback.kind === "error" ? "alert" : "status"}
            aria-live="polite"
            className={`mb-5 flex items-start gap-2 rounded-lg border px-4 py-2.5 text-xs ${
              feedback.kind === "error"
                ? "border-destructive/25 bg-destructive/10 text-destructive"
                : "border-success/25 bg-success-foreground text-success"
            }`}
          >
            {feedback.kind === "error" ? (
              <TriangleAlert className="mt-0.5 size-4 shrink-0" />
            ) : (
              <CheckCircle2 className="mt-0.5 size-4 shrink-0" />
            )}
            <span>{feedback.message}</span>
          </div>
        )}

        <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
          <div className="w-full max-w-xs">
            <Label htmlFor="admin-tenant-search" className="sr-only">
              Filter tenants
            </Label>
            <Input
              id="admin-tenant-search"
              type="search"
              placeholder="Search by name, slug, ID, or domain…"
              value={search}
              onChange={(event) => setSearch(event.target.value)}
            />
          </div>
          <label className="flex items-center gap-2 text-xs text-ink-secondary">
            <input
              type="checkbox"
              checked={includeDeleted}
              onChange={(event) => setIncludeDeleted(event.target.checked)}
              className="rounded border-input"
            />
            Show deleted tenants
          </label>
        </div>

        <div className="rounded-xl border bg-card">
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>Workspace</TableHead>
                <TableHead>Status</TableHead>
                <TableHead>Custom domain</TableHead>
                <TableHead>Created</TableHead>
                <TableHead className="text-right">Actions</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {loading && tenants.length === 0 ? (
                <TableRow>
                  <TableCell
                    colSpan={5}
                    className="py-8 text-center text-sm text-muted-foreground"
                  >
                    Loading tenants…
                  </TableCell>
                </TableRow>
              ) : filteredTenants.length === 0 ? (
                <TableRow>
                  <TableCell
                    colSpan={5}
                    className="py-8 text-center text-sm text-muted-foreground"
                  >
                    No tenants match your current filter.
                  </TableCell>
                </TableRow>
              ) : (
                filteredTenants.map((tenant) => {
                  const isDeleted = tenant.status === "deleted";
                  const canSuspend =
                    tenant.status === "active" || tenant.status === "pending";
                  const canActivate =
                    tenant.status === "suspended" ||
                    tenant.status === "pending";
                  return (
                    <TableRow key={tenant.id}>
                      <TableCell>
                        <div className="font-medium text-foreground">
                          {tenant.display_name}
                        </div>
                        <div className="font-mono text-xs text-muted-foreground">
                          {tenant.slug} - {tenant.id}
                        </div>
                      </TableCell>
                      <TableCell>
                        <Badge
                          variant="outline"
                          className={`capitalize ${STATUS_BADGE[tenant.status] || ""}`}
                        >
                          {tenant.status}
                        </Badge>
                      </TableCell>
                      <TableCell>
                        {tenant.custom_domain ? (
                          <div className="flex items-center gap-1.5">
                            <span className="font-mono text-xs">
                              {tenant.custom_domain}
                            </span>
                            {tenant.custom_domain_verified ? (
                              <CheckCircle2
                                className="size-3.5 text-success"
                                aria-label="Verified domain"
                              />
                            ) : (
                              <span className="text-[11px] text-warning">
                                unverified
                              </span>
                            )}
                          </div>
                        ) : (
                          <span className="text-xs text-muted-foreground">
                            None
                          </span>
                        )}
                      </TableCell>
                      <TableCell className="font-mono text-xs text-muted-foreground">
                        {tenant.created_at
                          ? tenant.created_at.slice(0, 10)
                          : "-"}
                      </TableCell>
                      <TableCell className="text-right">
                        <div className="flex justify-end gap-1.5">
                          {canSuspend && (
                            <Button
                              type="button"
                              variant="outline"
                              size="xs"
                              disabled={Boolean(actionBusy)}
                              onClick={() => handleSuspend(tenant)}
                            >
                              <PauseCircle className="size-3" />
                              Suspend
                            </Button>
                          )}
                          {canActivate && (
                            <Button
                              type="button"
                              variant="outline"
                              size="xs"
                              disabled={Boolean(actionBusy)}
                              onClick={() => handleActivate(tenant)}
                            >
                              <PlayCircle className="size-3" />
                              Activate
                            </Button>
                          )}
                          <Button
                            type="button"
                            variant="outline"
                            size="xs"
                            disabled={Boolean(actionBusy)}
                            onClick={() => handleExport(tenant)}
                          >
                            <Download className="size-3" />
                            Export JSON
                          </Button>
                          {!isDeleted && (
                            <Button
                              type="button"
                              variant="destructive"
                              size="xs"
                              disabled={Boolean(actionBusy)}
                              onClick={() => setDeleteTarget(tenant)}
                            >
                              <Trash2 className="size-3" />
                              Delete
                            </Button>
                          )}
                        </div>
                      </TableCell>
                    </TableRow>
                  );
                })
              )}
            </TableBody>
          </Table>
        </div>
      </main>

      <AlertDialog
        open={Boolean(deleteTarget)}
        onOpenChange={(open) => {
          if (!open) setDeleteTarget(null);
        }}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Delete workspace?</AlertDialogTitle>
            <AlertDialogDescription>
              This will immediately revoke all active user sessions for{" "}
              <strong>{deleteTarget?.display_name}</strong> (
              <code>{deleteTarget?.slug}</code>) and archive its isolated
              database directory. Deleted tenants cannot be reactivated.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Cancel</AlertDialogCancel>
            <AlertDialogAction
              variant="destructive"
              onClick={handleConfirmDelete}
              disabled={Boolean(actionBusy)}
            >
              {actionBusy?.startsWith("delete:")
                ? "Deleting…"
                : "Delete tenant"}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  );
}
