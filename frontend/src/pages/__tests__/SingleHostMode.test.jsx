import React from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import App from "@/App";
import { clearAuthState, setCsrfToken } from "@/lib/auth";
import Login from "@/pages/Login";
import Onboarding from "@/pages/Onboarding";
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
});
