import React from "react";
import {
  act,
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
} from "@testing-library/react";
import App from "@/App";
import { useDrafts } from "@/hooks/useWorkspace";
import { clearAuthState, getCsrfToken, setCsrfToken } from "@/lib/auth";
import { draftKey } from "@/lib/workspace";
import Login from "@/pages/Login";
import Onboarding from "@/pages/Onboarding";
import ResetPassword from "@/pages/ResetPassword";
import Settings from "@/pages/Settings";
import Signup from "@/pages/Signup";

function mockJsonResponse(body, status = 200) {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => body,
  };
}

class MockEventSource {
  static instances = [];
  constructor(url, options) {
    this.url = url;
    this.options = options;
    this.closed = false;
    MockEventSource.instances.push(this);
  }
  close() {
    this.closed = true;
  }
}

class MockResizeObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
}

beforeEach(() => {
  clearAuthState();
  localStorage.clear();
  sessionStorage.clear();
  MockEventSource.instances = [];
  window.history.replaceState(null, "", "/");
  window.location.hash = "";
  vi.stubGlobal("EventSource", MockEventSource);
  vi.stubGlobal("ResizeObserver", MockResizeObserver);
  vi.stubGlobal(
    "matchMedia",
    vi.fn().mockImplementation((query) => ({
      matches: false,
      media: query,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      addListener: vi.fn(),
      removeListener: vi.fn(),
      dispatchEvent: vi.fn(),
    })),
  );
});

afterEach(() => {
  clearAuthState();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("Single-host workspace mode UI flows", () => {
  it("routes unauthenticated '/' to Marketing, logs in with optional slug on 409, and opens tenant Inbox", async () => {
    let authed = false;
    let loginAttempts = 0;

    const fetchMock = vi.fn(async (url, opts = {}) => {
      if (url === "/tenant/config") {
        if (!authed) {
          return mockJsonResponse({
            host_role: "single_host",
            host_kind: "single_host",
            single_host_mode: true,
            multi_tenant: true,
            production_mode: true,
            demo_mode: false,
            signup_enabled: true,
            turnstile_enabled: false,
            turnstile_site_key: "",
            base_domain: "",
            tenant: null,
          });
        }
        return mockJsonResponse({
          host_role: "tenant",
          host_kind: "tenant",
          single_host_mode: true,
          multi_tenant: true,
          production_mode: true,
          demo_mode: false,
          signup_enabled: true,
          turnstile_enabled: false,
          turnstile_site_key: "",
          base_domain: "",
          tenant: {
            id: "ten_acme",
            slug: "acme",
            display_name: "Acme Single-Host",
            status: "active",
            custom_domain: null,
            custom_domain_verified: false,
            webhook_url: "https://nexus.vercel.app/webhook/intercom/acme",
          },
        });
      }
      if (url === "/auth/me") {
        if (!authed) {
          return mockJsonResponse({ detail: "Authentication required" }, 401);
        }
        return mockJsonResponse({
          id: "usr_1",
          email: "founder@shared.test",
          role: "owner",
          tenant_id: "ten_acme",
          tenant_slug: "acme",
          csrf_token: "csrf-single-host-1",
        });
      }
      if (url === "/auth/login" && opts.method === "POST") {
        loginAttempts += 1;
        const body = JSON.parse(opts.body);
        if (!body.tenant_slug) {
          return mockJsonResponse(
            {
              detail:
                "Multiple workspaces found for this email; please provide your workspace slug",
            },
            409,
          );
        }
        authed = true;
        return mockJsonResponse({
          status: "authenticated",
          user: {
            id: "usr_1",
            email: "founder@shared.test",
            role: "owner",
            tenant_id: "ten_acme",
            tenant_slug: body.tenant_slug,
          },
          csrf_token: "csrf-single-host-1",
        });
      }
      if (url === "/history?limit=100") return mockJsonResponse([]);
      if (url === "/tickets/config") {
        return mockJsonResponse({
          mode: "live",
          simulated_actions: false,
          slack_channel: "#alerts",
        });
      }
      return mockJsonResponse({}, 404);
    });
    vi.stubGlobal("fetch", fetchMock);

    render(<App />);

    // Unauthenticated '/' shows Marketing on single host.
    await screen.findByText(/Escalation intelligence built for support teams/i);
    expect(window.location.pathname).toBe("/");

    // Clicking "Workspace sign in" routes cleanly to /login on same origin.
    fireEvent.click(screen.getByRole("button", { name: "Workspace sign in" }));
    await screen.findByRole("heading", { name: "Sign in to NEXUS" });
    expect(window.location.pathname).toBe("/login");

    // Workspace slug input is present in single-host mode.
    const slugInput = screen.getByLabelText("Workspace slug (optional)");
    expect(slugInput).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText("Email"), {
      target: { value: "founder@shared.test" },
    });
    fireEvent.change(screen.getByLabelText("Password"), {
      target: { value: "SharedSecretPass!2026" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));

    // 409 highlights and focuses the slug input and shows helpful message.
    await screen.findByRole("alert");
    expect(screen.getByRole("alert")).toHaveTextContent(
      /Multiple workspaces found/i,
    );
    const highlightedSlugInput = screen.getByLabelText("Workspace slug");
    expect(highlightedSlugInput).toHaveAttribute("aria-invalid", "true");
    await waitFor(() => {
      expect(document.activeElement).toBe(highlightedSlugInput);
    });

    // Providing slug succeeds, refreshes /tenant/config, and opens Inbox.
    fireEvent.change(screen.getByLabelText("Workspace slug"), {
      target: { value: "acme" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));

    await screen.findByTestId("tenant-display-name");
    expect(screen.getByTestId("tenant-display-name")).toHaveTextContent(
      "Acme Single-Host",
    );
    expect(window.location.pathname).toBe("/");
    expect(loginAttempts).toBe(2);
  });

  it("redirects unauthenticated single-host /onboarding to /login without loop", async () => {
    window.history.replaceState(null, "", "/onboarding");
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url) => {
        if (url === "/tenant/config") {
          return mockJsonResponse({
            host_role: "single_host",
            host_kind: "single_host",
            single_host_mode: true,
            multi_tenant: true,
            production_mode: true,
            demo_mode: false,
            signup_enabled: true,
            base_domain: "",
            tenant: null,
          });
        }
        if (url === "/auth/me") {
          return mockJsonResponse({ detail: "Authentication required" }, 401);
        }
        return mockJsonResponse({}, 404);
      }),
    );

    render(<App />);
    await screen.findByRole("heading", { name: "Sign in to NEXUS" });
    expect(window.location.pathname).toBe("/login");
  });

  it("keeps Signup on the same origin without fake subdomain links in single-host mode", async () => {
    const fetchMock = vi.fn().mockResolvedValueOnce(
      mockJsonResponse(
        {
          status: "pending_verification",
          tenant_id: "ten_1",
          slug: "acme",
          display_name: "Acme",
          email: "owner@acme.test",
          email_sent: true,
          workspace_url: "https://nexus.vercel.app",
          message: "Workspace created. Please check your email.",
        },
        201,
      ),
    );
    vi.stubGlobal("fetch", fetchMock);
    const onNavigate = vi.fn();

    render(
      <Signup
        tenantConfig={{
          host_role: "single_host",
          single_host_mode: true,
          multi_tenant: true,
          signup_enabled: true,
          turnstile_site_key: "",
          base_domain: "",
          tenant: null,
        }}
        onNavigate={onNavigate}
      />,
    );

    fireEvent.change(screen.getByLabelText("Company name"), {
      target: { value: "Acme" },
    });
    expect(screen.queryByText(/\.nexus\.local/i)).not.toBeInTheDocument();
    expect(screen.getByText(/\/webhook\/intercom\/acme/i)).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText("Work email"), {
      target: { value: "owner@acme.test" },
    });
    fireEvent.change(screen.getByLabelText("Password"), {
      target: { value: "StrongPassword!2026" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Create workspace" }));

    await screen.findByText("https://nexus.vercel.app");
    fireEvent.click(screen.getByRole("button", { name: /Sign in after verifying/i }));
    expect(onNavigate).toHaveBeenCalledWith("/login");
  });

  it("displays the tenant path-scoped webhook URL in Onboarding and Settings", async () => {
    setCsrfToken("csrf-onb-single");
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url) => {
        if (url === "/onboarding/status") {
          return mockJsonResponse({
            tenant_id: "ten_acme",
            tenant_slug: "acme",
            settings: {
              llm_provider: "anthropic",
              llm_model: "claude-sonnet-4-20250514",
            },
            providers: [
              { provider: "llm", configured: false, key_version: null, updated_at: null },
              { provider: "intercom", configured: false, key_version: null, updated_at: null },
              { provider: "sentry", configured: false, key_version: null, updated_at: null },
              { provider: "github", configured: false, key_version: null, updated_at: null },
              { provider: "intercom_webhook", configured: false, key_version: null, updated_at: null },
            ],
            ready_for_pipeline: false,
          });
        }
        if (url === "/tenant/custom-domain") {
          return mockJsonResponse({
            custom_domain: null,
            custom_domain_verified: false,
            txt_record_name: null,
            txt_record_value: null,
            cname_target: null,
            instructions: null,
          });
        }
        return mockJsonResponse({}, 404);
      }),
    );

    const singleHostConfig = {
      host_role: "tenant",
      single_host_mode: true,
      multi_tenant: true,
      base_domain: "",
      tenant: {
        id: "ten_acme",
        slug: "acme",
        display_name: "Acme Single-Host",
        webhook_url: "https://nexus.vercel.app/webhook/intercom/acme",
      },
    };

    const { unmount } = render(
      <Onboarding
        tenantConfig={singleHostConfig}
        user={{ email: "owner@acme.test", tenant_slug: "acme" }}
        onNavigate={vi.fn()}
        onLogout={vi.fn()}
      />,
    );

    const onbWebhook = await screen.findByLabelText("Intercom webhook URL");
    expect(onbWebhook).toHaveValue(
      "https://nexus.vercel.app/webhook/intercom/acme",
    );
    unmount();

    render(
      <Settings
        tenantConfig={singleHostConfig}
        user={{ email: "owner@acme.test", tenant_slug: "acme" }}
        onNavigate={vi.fn()}
        onLogout={vi.fn()}
      />,
    );

    const settingsWebhook = await screen.findByLabelText("Webhook URL");
    expect(settingsWebhook).toHaveValue(
      "https://nexus.vercel.app/webhook/intercom/acme",
    );
  });

  it("omits workspace slug input on Login when single_host_mode is false", () => {
    render(
      <Login
        tenantConfig={{
          host_role: "tenant",
          single_host_mode: false,
          base_domain: "nexus.example",
          tenant: { id: "ten_1", slug: "acme", display_name: "Acme Corp" },
        }}
        onLoginSuccess={vi.fn()}
        onNavigate={vi.fn()}
      />,
    );

    expect(
      screen.queryByLabelText(/Workspace slug/i),
    ).not.toBeInTheDocument();
  });

  it("isolates sessionStorage drafts by tenantId on the same origin", () => {
    const ticket42 = { ticket_id: "42", environment: "live" };

    const { result, rerender } = renderHook(
      ({ tenantId }) => useDrafts(tenantId),
      { initialProps: { tenantId: "ten_acme" } },
    );

    const acmeKey = draftKey(ticket42, "ten_acme");
    const globexKey = draftKey(ticket42, "ten_globex");
    expect(acmeKey).not.toBe(globexKey);

    act(() => {
      result.current.updateDraft(acmeKey, "Confidential Acme draft for #42");
    });
    expect(result.current.drafts[acmeKey]).toBe(
      "Confidential Acme draft for #42",
    );
    expect(sessionStorage.getItem("nexus.drafts.v1:ten_acme")).toContain(
      "Confidential Acme draft for #42",
    );

    // Switching to Tenant B must NOT expose Tenant A's draft for ticket 42.
    rerender({ tenantId: "ten_globex" });
    expect(result.current.drafts[acmeKey]).toBeUndefined();
    expect(result.current.drafts[globexKey]).toBeUndefined();
    expect(sessionStorage.getItem("nexus.drafts.v1:ten_globex") || "{}").not.toContain(
      "Confidential Acme draft",
    );

    act(() => {
      result.current.updateDraft(globexKey, "Globex draft for #42");
    });

    // Switching back to Tenant A restores Tenant A's draft only.
    rerender({ tenantId: "ten_acme" });
    expect(result.current.drafts[acmeKey]).toBe(
      "Confidential Acme draft for #42",
    );
    expect(result.current.drafts[globexKey]).toBeUndefined();
  });

  it("resets open tab dashboard and closes old SSE stream on cross-tab storage sync", async () => {
    let activeTenant = "acme";

    const fetchMock = vi.fn(async (url) => {
      if (url === "/tenant/config") {
        if (activeTenant === "acme") {
          return mockJsonResponse({
            host_role: "tenant",
            host_kind: "tenant",
            single_host_mode: true,
            multi_tenant: true,
            production_mode: true,
            demo_mode: false,
            base_domain: "",
            tenant: {
              id: "ten_acme",
              slug: "acme",
              display_name: "Acme Single-Host",
              webhook_url: "https://nexus.vercel.app/webhook/intercom/acme",
            },
          });
        }
        return mockJsonResponse({
          host_role: "tenant",
          host_kind: "tenant",
          single_host_mode: true,
          multi_tenant: true,
          production_mode: true,
          demo_mode: false,
          base_domain: "",
          tenant: {
            id: "ten_globex",
            slug: "globex",
            display_name: "Globex Single-Host",
            webhook_url: "https://nexus.vercel.app/webhook/intercom/globex",
          },
        });
      }
      if (url === "/auth/me") {
        if (activeTenant === "acme") {
          return mockJsonResponse({
            id: "usr_a",
            email: "alice@acme.test",
            role: "owner",
            tenant_id: "ten_acme",
            tenant_slug: "acme",
            csrf_token: "csrf-acme",
          });
        }
        return mockJsonResponse({
          id: "usr_b",
          email: "bob@globex.test",
          role: "owner",
          tenant_id: "ten_globex",
          tenant_slug: "globex",
          csrf_token: "csrf-globex",
        });
      }
      if (url === "/history?limit=100") return mockJsonResponse([]);
      if (url === "/tickets/config") {
        return mockJsonResponse({
          mode: "live",
          simulated_actions: false,
          slack_channel: "#alerts",
        });
      }
      return mockJsonResponse({}, 404);
    });
    vi.stubGlobal("fetch", fetchMock);

    render(<App />);
    await screen.findByTestId("tenant-display-name");
    expect(screen.getByTestId("tenant-display-name")).toHaveTextContent(
      "Acme Single-Host",
    );
    expect(MockEventSource.instances).toHaveLength(1);
    const firstStream = MockEventSource.instances[0];
    expect(firstStream.closed).toBe(false);

    // Simulate another tab switching session to Globex.
    activeTenant = "globex";
    await act(async () => {
      window.dispatchEvent(
        new StorageEvent("storage", {
          key: "nexus.session_sync",
          newValue: JSON.stringify({ tenant_id: "ten_globex", ts: Date.now() }),
        }),
      );
    });

    await waitFor(() => {
      expect(firstStream.closed).toBe(true);
      expect(screen.getByTestId("tenant-display-name")).toHaveTextContent(
        "Globex Single-Host",
      );
    });
    expect(MockEventSource.instances.length).toBeGreaterThanOrEqual(2);
    expect(MockEventSource.instances[MockEventSource.instances.length - 1].closed).toBe(
      false,
    );
  });

  it("handles mfa_required step-up in Login.jsx without entering dashboard prematurely", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(
        mockJsonResponse({
          status: "mfa_required",
          mfa_required: true,
          mfa_challenge_token: "mfa_tok_abc123",
          expires_in_seconds: 300,
        }),
      )
      .mockResolvedValueOnce(
        mockJsonResponse({
          status: "authenticated",
          mfa_method: "totp",
          user: {
            id: "usr_mfa",
            email: "mfa@acme.test",
            role: "owner",
            tenant_id: "ten_acme",
            tenant_slug: "acme",
          },
          csrf_token: "csrf-after-mfa-999",
        }),
      );
    vi.stubGlobal("fetch", fetchMock);
    const onLoginSuccess = vi.fn();

    render(
      <Login
        tenantConfig={{
          host_role: "single_host",
          single_host_mode: true,
          signup_enabled: true,
          base_domain: "",
          tenant: null,
        }}
        onLoginSuccess={onLoginSuccess}
        onNavigate={vi.fn()}
      />,
    );

    fireEvent.change(screen.getByLabelText("Email"), {
      target: { value: "mfa@acme.test" },
    });
    fireEvent.change(screen.getByLabelText("Password"), {
      target: { value: "StrongMfaPass!2026" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));

    // MFA step renders and onLoginSuccess MUST NOT have been called yet.
    await screen.findByRole("heading", { name: "Two-factor verification" });
    expect(onLoginSuccess).not.toHaveBeenCalled();

    fireEvent.change(screen.getByLabelText("Authentication code"), {
      target: { value: "123456" },
    });
    fireEvent.click(screen.getByRole("button", { name: /Verify & sign in/i }));

    await waitFor(() => {
      expect(onLoginSuccess).toHaveBeenCalledTimes(1);
    });
    expect(fetchMock.mock.calls[1][0]).toBe("/auth/mfa/verify");
    expect(JSON.parse(fetchMock.mock.calls[1][1].body)).toEqual({
      mfa_challenge_token: "mfa_tok_abc123",
      code: "123456",
    });
    expect(getCsrfToken()).toBe("csrf-after-mfa-999");
  });

  it("discards stale out-of-order refreshTenantConfig response from an earlier session", async () => {
    window.history.replaceState(null, "", "/settings");
    let resolveStaleConfig;
    let configCall = 0;

    const acmeConfig = {
      host_role: "tenant",
      host_kind: "tenant",
      single_host_mode: true,
      multi_tenant: true,
      production_mode: true,
      demo_mode: false,
      base_domain: "",
      tenant: {
        id: "ten_acme",
        slug: "acme",
        display_name: "Acme Stale Tenant",
        webhook_url: "https://nexus.vercel.app/webhook/intercom/acme",
      },
    };
    const anonConfig = {
      host_role: "single_host",
      host_kind: "single_host",
      single_host_mode: true,
      multi_tenant: true,
      production_mode: true,
      demo_mode: false,
      base_domain: "",
      tenant: null,
    };

    const fetchMock = vi.fn((url, opts = {}) => {
      if (url === "/tenant/config") {
        configCall += 1;
        if (configCall === 1) {
          return Promise.resolve(mockJsonResponse(acmeConfig));
        }
        if (configCall === 2) {
          // Delayed refresh triggered from Settings before logout.
          return new Promise((resolve) => {
            resolveStaleConfig = () => resolve(mockJsonResponse(acmeConfig));
          });
        }
        // Newer refresh triggered by logout resolves immediately.
        return Promise.resolve(mockJsonResponse(anonConfig));
      }
      if (url === "/auth/me") {
        return Promise.resolve(
          mockJsonResponse({
            id: "usr_a",
            email: "alice@acme.test",
            role: "owner",
            tenant_id: "ten_acme",
            tenant_slug: "acme",
            csrf_token: "csrf-stale-test",
          }),
        );
      }
      if (url === "/onboarding/status") {
        return Promise.resolve(
          mockJsonResponse({
            tenant_id: "ten_acme",
            tenant_slug: "acme",
            settings: {},
            providers: [],
            ready_for_pipeline: false,
          }),
        );
      }
      if (url === "/tenant/custom-domain" && (!opts.method || opts.method === "GET")) {
        return Promise.resolve(
          mockJsonResponse({
            custom_domain: null,
            custom_domain_verified: false,
            txt_record_name: null,
            txt_record_value: null,
            cname_target: null,
            instructions: null,
          }),
        );
      }
      if (url === "/tenant/custom-domain" && opts.method === "PUT") {
        return Promise.resolve(
          mockJsonResponse({
            status: "pending_verification",
            custom_domain: "support.acme.test",
            custom_domain_verified: false,
            txt_record_name: "_nexus-verify.support.acme.test",
            txt_record_value: "nexus-verify=123",
            cname_target: null,
            instructions: null,
          }),
        );
      }
      if (url === "/auth/logout" && opts.method === "POST") {
        return Promise.resolve(mockJsonResponse({ status: "logged_out" }));
      }
      return Promise.resolve(mockJsonResponse({}, 404));
    });
    vi.stubGlobal("fetch", fetchMock);

    render(<App />);
    const domainInput = await screen.findByLabelText("Custom hostname");

    // Trigger a Settings save which calls refreshTenantConfig() (configCall === 2, held pending).
    fireEvent.change(domainInput, { target: { value: "support.acme.test" } });
    fireEvent.click(screen.getByRole("button", { name: "Save domain" }));
    await waitFor(() => {
      expect(typeof resolveStaleConfig).toBe("function");
    });

    // Sign out before the delayed config refresh resolves (configCall === 3 resolves anonConfig).
    fireEvent.click(screen.getByRole("button", { name: /Sign out/i }));
    await screen.findByRole("heading", { name: "Sign in to NEXUS" });

    // Now resolve the stale Tenant A /tenant/config response out of order.
    await act(async () => {
      resolveStaleConfig();
      await Promise.resolve();
    });

    // Stale Tenant A branding must NOT overwrite post-logout state.
    expect(
      screen.getByRole("heading", { name: "Sign in to NEXUS" }),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Acme Stale Tenant/i)).not.toBeInTheDocument();
  });

  it("shows manual-copy hint when clipboard API is unavailable and keeps ResetPassword slug editable when signed in", async () => {
    const originalClipboard = navigator.clipboard;
    Object.defineProperty(navigator, "clipboard", {
      value: undefined,
      configurable: true,
    });

    vi.stubGlobal(
      "fetch",
      vi.fn(async (url) => {
        if (url === "/onboarding/status") {
          return mockJsonResponse({
            tenant_id: "ten_acme",
            tenant_slug: "acme",
            settings: {},
            providers: [],
            ready_for_pipeline: false,
          });
        }
        return mockJsonResponse({}, 404);
      }),
    );

    const { unmount } = render(
      <Onboarding
        tenantConfig={{
          host_role: "tenant",
          single_host_mode: true,
          tenant: {
            id: "ten_acme",
            slug: "acme",
            display_name: "Acme",
            webhook_url: "https://nexus.vercel.app/webhook/intercom/acme",
          },
        }}
        user={{ email: "owner@acme.test", tenant_slug: "acme" }}
        onNavigate={vi.fn()}
        onLogout={vi.fn()}
      />,
    );

    await screen.findByLabelText("Intercom webhook URL");
    fireEvent.click(screen.getByRole("button", { name: "Copy" }));
    expect(screen.queryByRole("button", { name: "Copied" })).not.toBeInTheDocument();
    expect(
      screen.getByText(/Clipboard unavailable/i),
    ).toBeInTheDocument();
    unmount();

    Object.defineProperty(navigator, "clipboard", {
      value: originalClipboard,
      configurable: true,
    });

    // ResetPassword keeps workspace slug input visible and pre-filled even when signed in.
    render(
      <ResetPassword
        tenantConfig={{
          host_role: "tenant",
          single_host_mode: true,
          tenant: { id: "ten_acme", slug: "acme", display_name: "Acme" },
        }}
        onNavigate={vi.fn()}
      />,
    );

    const slugInput = screen.getByLabelText("Workspace slug (optional)");
    expect(slugInput).toBeInTheDocument();
    expect(slugInput).toHaveValue("acme");
  });
});
