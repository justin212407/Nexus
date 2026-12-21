import React from "react";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import App from "@/App";
import {
  apiRequest,
  clearAuthState,
  getCsrfToken,
  setCsrfToken,
} from "@/lib/auth";
import Signup from "@/pages/Signup";
import VerifyEmail from "@/pages/VerifyEmail";
import ResetPassword from "@/pages/ResetPassword";
import Onboarding from "@/pages/Onboarding";
import Settings from "@/pages/Settings";

function mockJsonResponse(body, status = 200) {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => body,
  };
}

class MockEventSource {
  constructor(url, options) {
    this.url = url;
    this.options = options;
    this.closed = false;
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
  if (!URL.createObjectURL) {
    URL.createObjectURL = vi.fn(() => "blob:mock-export");
  } else {
    vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:mock-export");
  }
  if (!URL.revokeObjectURL) {
    URL.revokeObjectURL = vi.fn();
  } else {
    vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});
  }
});

afterEach(() => {
  clearAuthState();
  delete window.turnstile;
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("Apex host marketing and signup flow", () => {
  it("renders marketing page on apex host and navigates to signup", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url) => {
        if (url === "/tenant/config") {
          return mockJsonResponse({
            host_role: "apex",
            multi_tenant: true,
            production_mode: true,
            demo_mode: false,
            signup_enabled: true,
            turnstile_site_key: "",
            base_domain: "nexus.example",
            tenant: null,
          });
        }
        return mockJsonResponse({}, 404);
      }),
    );

    render(<App />);
    await screen.findByText(/Escalation intelligence built for support teams/i);

    fireEvent.click(
      screen.getByRole("button", { name: /Create your workspace/i }),
    );
    await screen.findByRole("heading", {
      name: /Create your NEXUS workspace/i,
    });
    expect(window.location.pathname).toBe("/signup");
  });

  it("submits signup with Turnstile token, surfaces API errors, and keeps password out of browser storage", async () => {
    window.turnstile = {
      render: vi.fn((container, opts) => {
        opts.callback("ts-token-verified-123");
        return "widget-1";
      }),
      remove: vi.fn(),
    };

    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(
        mockJsonResponse({ detail: "Workspace slug is already taken" }, 409),
      )
      .mockResolvedValueOnce(
        mockJsonResponse(
          {
            status: "pending_verification",
            tenant_id: "ten_123",
            slug: "acme-support",
            display_name: "Acme Support",
            email: "owner@acme.io",
            email_sent: true,
            message: "Workspace created. Please check your email.",
          },
          201,
        ),
      );
    vi.stubGlobal("fetch", fetchMock);

    render(
      <Signup
        tenantConfig={{
          host_role: "apex",
          multi_tenant: true,
          signup_enabled: true,
          turnstile_site_key: "site_key_abc",
          base_domain: "nexus.example",
          tenant: null,
        }}
        onNavigate={vi.fn()}
      />,
    );

    expect(screen.getByTestId("turnstile-widget")).toHaveAttribute(
      "data-sitekey",
      "site_key_abc",
    );

    fireEvent.change(screen.getByLabelText("Company name"), {
      target: { value: "Acme Support" },
    });
    expect(screen.getByLabelText("Workspace slug")).toHaveValue("acme-support");
    expect(
      screen.getByText("https://acme-support.nexus.example"),
    ).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText("Work email"), {
      target: { value: "owner@acme.io" },
    });
    fireEvent.change(screen.getByLabelText("Password"), {
      target: { value: "CorrectHorseBattery99!" },
    });

    // First attempt returns 409 error
    fireEvent.click(screen.getByRole("button", { name: "Create workspace" }));
    await screen.findByRole("alert");
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Workspace slug is already taken",
    );

    // Second attempt succeeds
    fireEvent.click(screen.getByRole("button", { name: "Create workspace" }));
    await screen.findByText(/Verify your email to activate your workspace/i);

    const [, secondOpts] = fetchMock.mock.calls[1];
    expect(secondOpts.credentials).toBe("include");
    expect(JSON.parse(secondOpts.body)).toEqual({
      display_name: "Acme Support",
      slug: "acme-support",
      email: "owner@acme.io",
      password: "CorrectHorseBattery99!",
      turnstile_token: "ts-token-verified-123",
    });
    expect(localStorage.length).toBe(0);
    expect(sessionStorage.length).toBe(0);
  });
});

describe("Email verification and password reset flows", () => {
  it("auto-verifies ?token= from URL and shows sign-in CTA", async () => {
    window.history.replaceState(null, "", "/verify-email?token=tok_verify_999");
    const fetchMock = vi.fn().mockResolvedValueOnce(
      mockJsonResponse({
        status: "verified",
        tenant_id: "ten_1",
        slug: "acme",
        message: "Email verified. You can now sign in.",
      }),
    );
    vi.stubGlobal("fetch", fetchMock);
    const onNavigate = vi.fn();

    render(
      <VerifyEmail
        tenantConfig={{
          host_role: "tenant",
          base_domain: "nexus.example",
          tenant: { id: "ten_1", slug: "acme", display_name: "Acme Corp" },
        }}
        onNavigate={onNavigate}
      />,
    );

    await screen.findByText("Email verified");
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(fetchMock.mock.calls[0][0]).toBe("/auth/verify-email");
    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({
      token: "tok_verify_999",
    });

    fireEvent.click(screen.getByRole("button", { name: /Sign in to workspace/i }));
    expect(onNavigate).toHaveBeenCalledWith("/login");
  });

  it("shows error and allows resending verification email when token is invalid", async () => {
    window.history.replaceState(null, "", "/verify-email?token=bad_tok");
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(
        mockJsonResponse(
          { detail: "Invalid or expired verification token" },
          400,
        ),
      )
      .mockResolvedValueOnce(
        mockJsonResponse({
          status: "ok",
          message:
            "If an unverified account exists, a verification email has been sent.",
        }),
      );
    vi.stubGlobal("fetch", fetchMock);

    render(
      <VerifyEmail
        tenantConfig={{
          host_role: "tenant",
          tenant: { id: "ten_1", slug: "acme", display_name: "Acme Corp" },
        }}
        onNavigate={vi.fn()}
      />,
    );

    await screen.findByRole("alert");
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Invalid or expired verification token",
    );

    fireEvent.change(screen.getByLabelText("Account email"), {
      target: { value: "owner@acme.io" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: /Resend verification email/i }),
    );
    await screen.findByText(/verification email has been sent/i);
    expect(fetchMock.mock.calls[1][0]).toBe("/auth/verify-email/resend");
  });

  it("supports requesting a password reset and confirming a new password with ?token=", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(
        mockJsonResponse({
          status: "ok",
          message: "If an account exists, a reset email has been sent.",
        }),
      )
      .mockResolvedValueOnce(
        mockJsonResponse({
          status: "password_reset",
          message: "Password updated. Please sign in with your new password.",
        }),
      );
    vi.stubGlobal("fetch", fetchMock);

    // Mode 1: Request reset
    const { unmount } = render(
      <ResetPassword
        tenantConfig={{
          host_role: "tenant",
          tenant: { id: "ten_1", slug: "acme", display_name: "Acme Corp" },
        }}
        onNavigate={vi.fn()}
      />,
    );
    fireEvent.change(screen.getByLabelText("Account email"), {
      target: { value: "owner@acme.io" },
    });
    fireEvent.click(screen.getByRole("button", { name: /Send reset link/i }));
    await screen.findByText(/Reset email requested/i);
    expect(fetchMock.mock.calls[0][0]).toBe("/auth/password-reset/request");
    unmount();

    // Mode 2: Confirm reset with ?token=
    window.history.replaceState(
      null,
      "",
      "/reset-password?token=reset_tok_555",
    );
    render(
      <ResetPassword
        tenantConfig={{
          host_role: "tenant",
          tenant: { id: "ten_1", slug: "acme", display_name: "Acme Corp" },
        }}
        onNavigate={vi.fn()}
      />,
    );
    fireEvent.change(screen.getByLabelText("New password"), {
      target: { value: "NewStrongPassword!2026" },
    });
    fireEvent.change(screen.getByLabelText("Confirm new password"), {
      target: { value: "NewStrongPassword!2026" },
    });
    fireEvent.click(screen.getByRole("button", { name: /Update password/i }));
    await screen.findByText("Password updated");
    expect(fetchMock.mock.calls[1][0]).toBe("/auth/password-reset/confirm");
    expect(JSON.parse(fetchMock.mock.calls[1][1].body)).toEqual({
      token: "reset_tok_555",
      new_password: "NewStrongPassword!2026",
    });
  });
});

describe("Tenant login, CSRF, logout, 401 redirect without loop, branding & Demo Lab", () => {
  it("authenticates on tenant host, shows tenant branding, hides Demo Lab in production, sends CSRF on logout", async () => {
    let loggedIn = false;
    const fetchMock = vi.fn(async (url, opts = {}) => {
      if (url === "/tenant/config") {
        return mockJsonResponse({
          host_role: "tenant",
          multi_tenant: true,
          production_mode: true,
          demo_mode: false,
          signup_enabled: true,
          turnstile_site_key: "",
          base_domain: "nexus.example",
          tenant: {
            id: "ten_acme",
            slug: "acme",
            display_name: "Acme Escalations",
            status: "active",
            custom_domain: null,
            custom_domain_verified: false,
          },
        });
      }
      if (url === "/auth/me") {
        if (!loggedIn) return mockJsonResponse({ detail: "Not authenticated" }, 401);
        return mockJsonResponse({
          id: "usr_1",
          email: "alice@acme.io",
          role: "owner",
          tenant_id: "ten_acme",
          tenant_slug: "acme",
          csrf_token: "csrf-in-memory-token",
        });
      }
      if (url === "/auth/login" && opts.method === "POST") {
        loggedIn = true;
        return mockJsonResponse({
          status: "authenticated",
          user: {
            id: "usr_1",
            email: "alice@acme.io",
            role: "owner",
            tenant_id: "ten_acme",
            tenant_slug: "acme",
          },
          csrf_token: "csrf-in-memory-token",
        });
      }
      if (url === "/auth/logout" && opts.method === "POST") {
        loggedIn = false;
        return mockJsonResponse({ status: "logged_out" });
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

    // Unauthenticated tenant host renders branded Login screen at /login
    await screen.findByRole("heading", { name: "Sign in to Acme Escalations" });
    expect(window.location.pathname).toBe("/login");

    fireEvent.change(screen.getByLabelText("Email"), {
      target: { value: "alice@acme.io" },
    });
    fireEvent.change(screen.getByLabelText("Password"), {
      target: { value: "StrongPassword!2026" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));

    // Dashboard renders with tenant branding and Demo Lab hidden
    await screen.findByTestId("tenant-display-name");
    expect(screen.getByTestId("tenant-display-name")).toHaveTextContent(
      "Acme Escalations",
    );
    expect(
      screen.queryByRole("button", { name: /Demo lab/i }),
    ).not.toBeInTheDocument();

    // CSRF token stays strictly in memory, NEVER in localStorage or sessionStorage
    expect(getCsrfToken()).toBe("csrf-in-memory-token");
    expect(localStorage.length).toBe(0);
    expect(sessionStorage.getItem("csrf_token")).toBeNull();
    expect(JSON.stringify(sessionStorage)).not.toContain("csrf-in-memory-token");
    expect(JSON.stringify(sessionStorage)).not.toContain("StrongPassword!2026");

    // Trigger logout via Account Menu and verify X-CSRF-Token + credentials: include
    fireEvent.click(screen.getByRole("button", { name: "Account menu" }));
    const signOutItem = await screen.findByText("Sign out");
    fireEvent.click(signOutItem);

    await screen.findByRole("heading", { name: "Sign in to Acme Escalations" });
    const logoutCall = fetchMock.mock.calls.find(([u]) => u === "/auth/logout");
    expect(logoutCall).toBeDefined();
    expect(logoutCall[1].credentials).toBe("include");
    expect(logoutCall[1].headers["X-CSRF-Token"]).toBe("csrf-in-memory-token");
    expect(getCsrfToken()).toBeNull();
  });

  it("shows Demo Lab in demo mode when production_mode is false", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url) => {
        if (url === "/tenant/config") {
          return mockJsonResponse({
            host_role: "local",
            multi_tenant: false,
            production_mode: false,
            demo_mode: true,
            signup_enabled: true,
            turnstile_site_key: "",
            base_domain: "",
            tenant: {
              id: "ten_def",
              slug: "default",
              display_name: "Default Workspace",
              status: "active",
              custom_domain: null,
              custom_domain_verified: false,
            },
          });
        }
        if (url === "/auth/me") return mockJsonResponse({ detail: "unauth" }, 401);
        if (url === "/history?limit=100") return mockJsonResponse([]);
        if (url === "/tickets/config") {
          return mockJsonResponse({
            mode: "demo",
            simulated_actions: true,
            slack_channel: "#demo",
          });
        }
        return mockJsonResponse({}, 404);
      }),
    );

    render(<App />);
    await screen.findByRole("button", { name: /Demo lab/i });
    expect(screen.getByTestId("tenant-display-name")).toHaveTextContent(
      "Default Workspace",
    );
  });

  it("redirects to /login on 401 without an infinite redirect loop", async () => {
    const pushSpy = vi.spyOn(window.history, "pushState");
    const replaceSpy = vi.spyOn(window.history, "replaceState");

    vi.stubGlobal(
      "fetch",
      vi.fn(async (url) => {
        if (url === "/tenant/config") {
          return mockJsonResponse({
            host_role: "tenant",
            multi_tenant: true,
            production_mode: true,
            demo_mode: false,
            signup_enabled: true,
            turnstile_site_key: "",
            base_domain: "nexus.example",
            tenant: {
              id: "ten_acme",
              slug: "acme",
              display_name: "Acme Corp",
              status: "active",
              custom_domain: null,
              custom_domain_verified: false,
            },
          });
        }
        if (url === "/auth/me") {
          return mockJsonResponse({
            id: "usr_1",
            email: "alice@acme.io",
            role: "owner",
            tenant_id: "ten_acme",
            tenant_slug: "acme",
            csrf_token: "csrf-live-1",
          });
        }
        if (url === "/history?limit=100" || url === "/tickets/config") {
          return mockJsonResponse({ detail: "Session expired" }, 401);
        }
        return mockJsonResponse({ detail: "Session expired" }, 401);
      }),
    );

    render(<App />);
    await screen.findByRole("heading", { name: "Sign in to Acme Corp" });
    expect(window.location.pathname).toBe("/login");
    expect(getCsrfToken()).toBeNull();

    // Firing another 401 while already on /login must NOT cause extra redirects
    const callsBefore = pushSpy.mock.calls.length + replaceSpy.mock.calls.length;
    await act(async () => {
      await expect(apiRequest("/history")).rejects.toThrow("Session expired");
    });
    const callsAfter = pushSpy.mock.calls.length + replaceSpy.mock.calls.length;
    expect(callsAfter).toBe(callsBefore);
  });
});

describe("Onboarding provider validation and save flow", () => {
  it("tests and saves LLM credentials with CSRF, clears secret input, and never persists secrets in browser storage", async () => {
    setCsrfToken("csrf-onboard-1");
    let llmConfigured = false;
    const fetchMock = vi.fn(async (url, opts = {}) => {
      if (url === "/onboarding/status") {
        return mockJsonResponse({
          tenant_id: "ten_acme",
          tenant_slug: "acme",
          settings: {
            llm_provider: "anthropic",
            llm_model: "claude-sonnet-4-20250514",
          },
          providers: [
            {
              provider: "llm",
              configured: llmConfigured,
              key_version: llmConfigured ? 1 : null,
              updated_at: null,
            },
            { provider: "intercom", configured: false, key_version: null, updated_at: null },
            { provider: "sentry", configured: false, key_version: null, updated_at: null },
            { provider: "github", configured: false, key_version: null, updated_at: null },
            { provider: "intercom_webhook", configured: false, key_version: null, updated_at: null },
          ],
          ready_for_pipeline: false,
        });
      }
      if (url === "/onboarding/validate/llm" && opts.method === "POST") {
        return mockJsonResponse({
          valid: true,
          provider: "llm",
          detail: "LLM credentials verified",
          metadata: { llm_provider: "anthropic" },
        });
      }
      if (url === "/onboarding/secrets/llm" && opts.method === "PUT") {
        llmConfigured = true;
        return mockJsonResponse({
          status: "saved",
          provider: "llm",
          configured: true,
          key_version: 1,
        });
      }
      return mockJsonResponse({}, 404);
    });
    vi.stubGlobal("fetch", fetchMock);

    render(
      <Onboarding
        tenantConfig={{
          tenant: { id: "ten_acme", slug: "acme", display_name: "Acme Corp" },
        }}
        user={{ email: "owner@acme.io" }}
        onNavigate={vi.fn()}
        onLogout={vi.fn()}
      />,
    );

    const apiKeyInput = await screen.findByLabelText("LLM API key");
    fireEvent.change(apiKeyInput, {
      target: { value: "sk-ant-super-secret-value" },
    });

    // Test connection
    fireEvent.click(screen.getByRole("button", { name: "Test connection" }));
    await screen.findByText("LLM credentials verified");
    const validateCall = fetchMock.mock.calls.find(
      ([u]) => u === "/onboarding/validate/llm",
    );
    expect(validateCall[1].headers["X-CSRF-Token"]).toBe("csrf-onboard-1");

    // Save & verify
    fireEvent.click(screen.getByRole("button", { name: "Save & verify" }));
    await screen.findByText(/Credential saved and verified \(v1\)/i);

    const saveCall = fetchMock.mock.calls.find(
      ([u]) => u === "/onboarding/secrets/llm",
    );
    expect(saveCall[1].headers["X-CSRF-Token"]).toBe("csrf-onboard-1");
    expect(saveCall[1].credentials).toBe("include");

    // Secret input must be cleared and never stored in localStorage / sessionStorage
    expect(screen.getByLabelText("LLM API key")).toHaveValue("");
    expect(localStorage.length).toBe(0);
    expect(sessionStorage.length).toBe(0);
  });
});

describe("Settings and custom domain TXT verification flow", () => {
  it("updates provider settings, configures custom domain, verifies DNS TXT, and removes domain", async () => {
    setCsrfToken("csrf-settings-1");
    const fetchMock = vi.fn(async (url, opts = {}) => {
      if (url === "/onboarding/status") {
        return mockJsonResponse({
          tenant_id: "ten_acme",
          tenant_slug: "acme",
          settings: {
            llm_provider: "anthropic",
            llm_model: "claude-sonnet-4-20250514",
            sentry_org: "acme-org",
            github_repo: "acme/app",
          },
          providers: [
            { provider: "llm", configured: true, key_version: 1, updated_at: null },
            { provider: "intercom", configured: false, key_version: null, updated_at: null },
            { provider: "sentry", configured: false, key_version: null, updated_at: null },
            { provider: "github", configured: false, key_version: null, updated_at: null },
            { provider: "intercom_webhook", configured: false, key_version: null, updated_at: null },
          ],
          ready_for_pipeline: false,
        });
      }
      if (url === "/tenant/custom-domain" && (!opts.method || opts.method === "GET")) {
        return mockJsonResponse({
          custom_domain: null,
          custom_domain_verified: false,
          txt_record_name: null,
          txt_record_value: null,
          cname_target: "nexus.example",
          instructions: null,
        });
      }
      if (url === "/onboarding/settings" && opts.method === "PUT") {
        return mockJsonResponse({
          status: "updated",
          settings: JSON.parse(opts.body),
        });
      }
      if (url === "/tenant/custom-domain" && opts.method === "PUT") {
        return mockJsonResponse({
          status: "pending_verification",
          custom_domain: "support.acme.io",
          custom_domain_verified: false,
          txt_record_name: "_nexus-verify.support.acme.io",
          txt_record_value: "nexus-verify=abcdef123456",
          cname_target: "nexus.example",
          instructions: {
            txt: {
              type: "TXT",
              host: "_nexus-verify.support.acme.io",
              value: "nexus-verify=abcdef123456",
            },
            cname: {
              type: "CNAME",
              host: "support.acme.io",
              target: "nexus.example",
            },
          },
        });
      }
      if (url === "/tenant/custom-domain/verify" && opts.method === "POST") {
        return mockJsonResponse({
          status: "verified",
          verified: true,
          custom_domain: "support.acme.io",
          custom_domain_verified: true,
          txt_record_name: "_nexus-verify.support.acme.io",
          txt_record_value: "nexus-verify=abcdef123456",
          cname_target: "nexus.example",
          instructions: {
            txt: {
              type: "TXT",
              host: "_nexus-verify.support.acme.io",
              value: "nexus-verify=abcdef123456",
            },
            cname: {
              type: "CNAME",
              host: "support.acme.io",
              target: "nexus.example",
            },
          },
        });
      }
      if (url === "/tenant/custom-domain" && opts.method === "DELETE") {
        return mockJsonResponse({
          status: "removed",
          custom_domain: null,
          custom_domain_verified: false,
        });
      }
      return mockJsonResponse({}, 404);
    });
    vi.stubGlobal("fetch", fetchMock);

    render(
      <Settings
        tenantConfig={{
          tenant: { id: "ten_acme", slug: "acme", display_name: "Acme Corp" },
        }}
        user={{ email: "owner@acme.io" }}
        onNavigate={vi.fn()}
        onLogout={vi.fn()}
      />,
    );

    const sentryInput = await screen.findByLabelText("Sentry organization");
    fireEvent.change(sentryInput, { target: { value: "acme-prod" } });
    fireEvent.click(screen.getByRole("button", { name: "Save settings" }));
    await screen.findByText("Provider configuration updated.");

    // Configure custom domain
    fireEvent.change(screen.getByLabelText("Custom hostname"), {
      target: { value: "support.acme.io" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save domain" }));
    await screen.findByText("_nexus-verify.support.acme.io");
    expect(screen.getByText("nexus-verify=abcdef123456")).toBeInTheDocument();
    expect(screen.getByText("Pending DNS verification")).toBeInTheDocument();

    // Verify DNS
    fireEvent.click(screen.getByRole("button", { name: "Verify DNS" }));
    await screen.findByText(/DNS TXT ownership verified for support\.acme\.io/i);
    expect(screen.getByText("Verified")).toBeInTheDocument();

    // Remove domain
    fireEvent.click(screen.getByRole("button", { name: "Remove domain" }));
    await screen.findByText("Custom domain removed.");
    expect(
      screen.queryByText("_nexus-verify.support.acme.io"),
    ).not.toBeInTheDocument();
  });
});

describe("Platform admin console flow", () => {
  it("logs in as admin, lists tenants, suspends, activates, exports, and deletes with confirmation", async () => {
    let adminAuthed = false;
    let tenants = [
      {
        id: "ten_1",
        slug: "acme",
        display_name: "Acme Corp",
        status: "active",
        custom_domain: "support.acme.io",
        custom_domain_verified: true,
        created_at: "2026-01-15T10:00:00.000000Z",
      },
      {
        id: "ten_2",
        slug: "globex",
        display_name: "Globex Inc",
        status: "suspended",
        custom_domain: null,
        custom_domain_verified: false,
        created_at: "2026-01-16T10:00:00.000000Z",
      },
    ];

    const fetchMock = vi.fn(async (url, opts = {}) => {
      if (url === "/tenant/config") return mockJsonResponse({ detail: "Not Found" }, 404);
      if (url === "/admin/config") {
        return mockJsonResponse({
          host_role: "admin",
          multi_tenant: true,
          production_mode: true,
          demo_mode: false,
          signup_enabled: true,
          turnstile_site_key: "",
          base_domain: "nexus.example",
          tenant: null,
        });
      }
      if (url === "/admin/me") {
        if (!adminAuthed) return mockJsonResponse({ detail: "unauth" }, 401);
        return mockJsonResponse({
          id: "adm_1",
          email: "ops@nexus.example",
          csrf_token: "admin-csrf-1",
        });
      }
      if (url === "/admin/login" && opts.method === "POST") {
        adminAuthed = true;
        return mockJsonResponse({
          status: "authenticated",
          admin: { id: "adm_1", email: "ops@nexus.example", status: "active" },
          csrf_token: "admin-csrf-1",
        });
      }
      if (url.startsWith("/admin/tenants?")) {
        return mockJsonResponse({ tenants });
      }
      if (url === "/admin/tenants/ten_1/suspend" && opts.method === "POST") {
        tenants = tenants.map((t) =>
          t.id === "ten_1" ? { ...t, status: "suspended" } : t,
        );
        return mockJsonResponse({
          tenant: tenants[0],
          revoked_sessions: 2,
        });
      }
      if (url === "/admin/tenants/ten_2/activate" && opts.method === "POST") {
        tenants = tenants.map((t) =>
          t.id === "ten_2" ? { ...t, status: "active" } : t,
        );
        return mockJsonResponse({ tenant: tenants[1] });
      }
      if (url === "/admin/tenants/ten_1/export") {
        return mockJsonResponse({
          tenant: tenants[0],
          incidents: [],
          ticket_reviews: [],
        });
      }
      if (url === "/admin/tenants/ten_1" && opts.method === "DELETE") {
        tenants = tenants.map((t) =>
          t.id === "ten_1" ? { ...t, status: "deleted" } : t,
        );
        return mockJsonResponse({
          tenant_id: "ten_1",
          status: "deleted",
          archived: true,
          data_removed: true,
          revoked_sessions: 0,
        });
      }
      return mockJsonResponse({}, 404);
    });
    vi.stubGlobal("fetch", fetchMock);

    render(<App />);

    // Unauthenticated admin host shows Platform Admin Sign-in
    await screen.findByRole("heading", { name: "Platform admin sign in" });
    fireEvent.change(screen.getByLabelText("Admin email"), {
      target: { value: "ops@nexus.example" },
    });
    fireEvent.change(screen.getByLabelText("Password"), {
      target: { value: "AdminSuperSecret!2026" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: "Sign in to admin console" }),
    );

    // Tenant table loads
    await screen.findByText("Acme Corp");
    expect(screen.getByText("Globex Inc")).toBeInTheDocument();

    // Suspend Acme Corp
    const acmeRow = screen.getByText("Acme Corp").closest("tr");
    fireEvent.click(within(acmeRow).getByRole("button", { name: "Suspend" }));
    await screen.findByText(/Suspended Acme Corp \(2 sessions revoked\)/i);

    const suspendCall = fetchMock.mock.calls.find(
      ([u]) => u === "/admin/tenants/ten_1/suspend",
    );
    expect(suspendCall[1].headers["X-CSRF-Token"]).toBe("admin-csrf-1");

    // Activate Globex Inc
    const globexRow = screen.getByText("Globex Inc").closest("tr");
    fireEvent.click(
      within(globexRow).getByRole("button", { name: "Activate" }),
    );
    await screen.findByText(/Activated Globex Inc/i);

    // Export JSON
    const refreshedAcmeRow = screen.getByText("Acme Corp").closest("tr");
    fireEvent.click(
      within(refreshedAcmeRow).getByRole("button", { name: "Export JSON" }),
    );
    await screen.findByText(/Exported JSON archive for Acme Corp/i);

    // Delete with confirmation dialog: Cancel sends nothing, Confirm sends DELETE
    fireEvent.click(
      within(refreshedAcmeRow).getByRole("button", { name: "Delete" }),
    );
    const dialog = await screen.findByRole("alertdialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() =>
      expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument(),
    );
    expect(
      fetchMock.mock.calls.filter(
        ([u, o]) => u === "/admin/tenants/ten_1" && o?.method === "DELETE",
      ),
    ).toHaveLength(0);

    fireEvent.click(
      within(refreshedAcmeRow).getByRole("button", { name: "Delete" }),
    );
    const confirmDialog = await screen.findByRole("alertdialog");
    fireEvent.click(
      within(confirmDialog).getByRole("button", { name: "Delete tenant" }),
    );
    await screen.findByText(/Deleted and archived Acme Corp/i);
    const deleteCall = fetchMock.mock.calls.find(
      ([u, o]) => u === "/admin/tenants/ten_1" && o?.method === "DELETE",
    );
    expect(deleteCall).toBeDefined();
    expect(deleteCall[1].headers["X-CSRF-Token"]).toBe("admin-csrf-1");
  });
});
