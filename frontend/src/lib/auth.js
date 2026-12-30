/**
 * In-memory session/CSRF and API client helpers for NEXUS multi-tenant flows.
 *
 * Security invariants:
 * - Always sends credentials: "include" so host-only HttpOnly cookies are transmitted.
 * - Keeps csrfToken strictly in memory (never localStorage or sessionStorage).
 * - Attaches X-CSRF-Token automatically on POST, PUT, PATCH, and DELETE requests.
 * - Handles 401 cleanly by clearing in-memory state and invoking a registered
 *   unauthorized handler without causing redirect loops on public auth pages.
 */

const MUTATING_METHODS = new Set(["POST", "PUT", "PATCH", "DELETE"]);

export const AUTH_PUBLIC_PATHS = new Set([
  "/login",
  "/signup",
  "/verify-email",
  "/reset-password",
  "/admin/login",
]);

let inMemoryCsrfToken = null;
let unauthorizedHandler = null;

export function normalizePathname(pathname) {
  if (!pathname || pathname === "/") return "/";
  const trimmed = pathname.replace(/\/+$/, "");
  return trimmed || "/";
}

export function isAuthPublicPath(pathname) {
  return AUTH_PUBLIC_PATHS.has(normalizePathname(pathname));
}

export function getCsrfToken() {
  return inMemoryCsrfToken;
}

export function setCsrfToken(token) {
  inMemoryCsrfToken =
    typeof token === "string" && token.trim() ? token.trim() : null;
}

export function clearAuthState() {
  inMemoryCsrfToken = null;
}

export function setUnauthorizedHandler(handler) {
  unauthorizedHandler = typeof handler === "function" ? handler : null;
}

export async function apiRequest(url, options = {}) {
  const {
    skipAuthRedirect = false,
    timeoutMs = 20000,
    headers: customHeaders = {},
    ...fetchOptions
  } = options;

  const method = (fetchOptions.method || "GET").toUpperCase();
  const headers = {
    "Content-Type": "application/json",
    ...customHeaders,
  };

  if (
    MUTATING_METHODS.has(method) &&
    inMemoryCsrfToken &&
    !headers["X-CSRF-Token"] &&
    !headers["x-csrf-token"]
  ) {
    headers["X-CSRF-Token"] = inMemoryCsrfToken;
  }

  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), timeoutMs);

  try {
    const res = await fetch(url, {
      ...fetchOptions,
      method,
      credentials: "include",
      signal: controller.signal,
      headers,
    });

    const data = await res.json().catch(() => ({}));

    if (res.status === 401) {
      if (!skipAuthRedirect) {
        clearAuthState();
        if (unauthorizedHandler) {
          unauthorizedHandler({ url, status: 401, data });
        }
      }
    }

    if (!res.ok) {
      const message =
        typeof data.detail === "string"
          ? data.detail
          : `Request failed (${res.status}). Please try again.`;
      const error = new Error(message);
      error.status = res.status;
      error.data = data;
      throw error;
    }

    return data;
  } catch (error) {
    if (error.name === "AbortError") {
      throw new Error("The request timed out. Its outcome is not confirmed.");
    }
    throw error;
  } finally {
    clearTimeout(timeout);
  }
}

export async function fetchTenantConfig() {
  try {
    return await apiRequest("/tenant/config", { skipAuthRedirect: true });
  } catch (error) {
    if (error.status === 404) {
      try {
        return await apiRequest("/admin/config", { skipAuthRedirect: true });
      } catch {
        throw error;
      }
    }
    throw error;
  }
}

export async function fetchAuthMe({ commitCsrf = true } = {}) {
  const data = await apiRequest("/auth/me", { skipAuthRedirect: true });
  if (commitCsrf && data?.csrf_token) {
    setCsrfToken(data.csrf_token);
  }
  return data;
}

export async function loginUser({ email, password, tenant_slug }) {
  const payload = { email, password };
  if (tenant_slug && tenant_slug.trim()) {
    payload.tenant_slug = tenant_slug.trim().toLowerCase();
  }
  const data = await apiRequest("/auth/login", {
    method: "POST",
    body: JSON.stringify(payload),
    skipAuthRedirect: true,
  });
  if (data?.csrf_token) {
    setCsrfToken(data.csrf_token);
  }
  return data;
}

export async function verifyMfaChallenge({
  mfa_challenge_token,
  code,
  recovery_code,
}) {
  const payload = { mfa_challenge_token };
  if (code && code.trim()) {
    payload.code = code.trim();
  }
  if (recovery_code && recovery_code.trim()) {
    payload.recovery_code = recovery_code.trim();
  }
  const data = await apiRequest("/auth/mfa/verify", {
    method: "POST",
    body: JSON.stringify(payload),
    skipAuthRedirect: true,
  });
  if (data?.csrf_token) {
    setCsrfToken(data.csrf_token);
  }
  return data;
}

export async function logoutUser() {
  try {
    return await apiRequest("/auth/logout", {
      method: "POST",
      skipAuthRedirect: true,
    });
  } finally {
    clearAuthState();
  }
}

export async function signupWorkspace({
  display_name,
  slug,
  email,
  password,
  turnstile_token,
}) {
  return apiRequest("/auth/signup", {
    method: "POST",
    body: JSON.stringify({
      display_name,
      slug,
      email,
      password,
      turnstile_token: turnstile_token || null,
    }),
    skipAuthRedirect: true,
  });
}

export async function verifyEmailToken(token) {
  return apiRequest("/auth/verify-email", {
    method: "POST",
    body: JSON.stringify({ token }),
    skipAuthRedirect: true,
  });
}

export async function resendVerificationEmail({ email, slug }) {
  return apiRequest("/auth/verify-email/resend", {
    method: "POST",
    body: JSON.stringify({
      email,
      ...(slug ? { slug } : {}),
    }),
    skipAuthRedirect: true,
  });
}

export async function requestPasswordReset(email, tenant_slug) {
  const payload = { email };
  if (tenant_slug && tenant_slug.trim()) {
    payload.tenant_slug = tenant_slug.trim().toLowerCase();
  }
  return apiRequest("/auth/password-reset/request", {
    method: "POST",
    body: JSON.stringify(payload),
    skipAuthRedirect: true,
  });
}

export async function confirmPasswordReset({ token, new_password }) {
  return apiRequest("/auth/password-reset/confirm", {
    method: "POST",
    body: JSON.stringify({ token, new_password }),
    skipAuthRedirect: true,
  });
}

export async function fetchOnboardingStatus() {
  return apiRequest("/onboarding/status");
}

export async function updateOnboardingSettings(patch) {
  return apiRequest("/onboarding/settings", {
    method: "PUT",
    body: JSON.stringify(patch),
  });
}

export async function validateProviderCredential(provider, payload) {
  return apiRequest(`/onboarding/validate/${encodeURIComponent(provider)}`, {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function saveProviderSecret(provider, payload) {
  return apiRequest(`/onboarding/secrets/${encodeURIComponent(provider)}`, {
    method: "PUT",
    body: JSON.stringify(payload),
  });
}

export async function deleteProviderSecret(provider) {
  return apiRequest(`/onboarding/secrets/${encodeURIComponent(provider)}`, {
    method: "DELETE",
  });
}

export async function fetchCustomDomain() {
  return apiRequest("/tenant/custom-domain");
}

export async function saveCustomDomain(custom_domain) {
  return apiRequest("/tenant/custom-domain", {
    method: "PUT",
    body: JSON.stringify({ custom_domain }),
  });
}

export async function verifyCustomDomain() {
  return apiRequest("/tenant/custom-domain/verify", {
    method: "POST",
  });
}

export async function deleteCustomDomain() {
  return apiRequest("/tenant/custom-domain", {
    method: "DELETE",
  });
}

export async function fetchAdminMe() {
  const data = await apiRequest("/admin/me", { skipAuthRedirect: true });
  if (data?.csrf_token) {
    setCsrfToken(data.csrf_token);
  }
  return data;
}

export async function adminLogin({ email, password }) {
  const data = await apiRequest("/admin/login", {
    method: "POST",
    body: JSON.stringify({ email, password }),
    skipAuthRedirect: true,
  });
  if (data?.csrf_token) {
    setCsrfToken(data.csrf_token);
  }
  return data;
}

export async function adminLogout() {
  try {
    return await apiRequest("/admin/logout", {
      method: "POST",
      skipAuthRedirect: true,
    });
  } finally {
    clearAuthState();
  }
}

export async function fetchAdminTenants(includeDeleted = true) {
  return apiRequest(
    `/admin/tenants?include_deleted=${includeDeleted ? "true" : "false"}`,
  );
}

export async function adminSuspendTenant(tenantId) {
  return apiRequest(`/admin/tenants/${encodeURIComponent(tenantId)}/suspend`, {
    method: "POST",
  });
}

export async function adminActivateTenant(tenantId) {
  return apiRequest(`/admin/tenants/${encodeURIComponent(tenantId)}/activate`, {
    method: "POST",
  });
}

export async function adminExportTenant(tenantId) {
  return apiRequest(`/admin/tenants/${encodeURIComponent(tenantId)}/export`);
}

export async function adminDeleteTenant(tenantId) {
  return apiRequest(`/admin/tenants/${encodeURIComponent(tenantId)}`, {
    method: "DELETE",
  });
}
