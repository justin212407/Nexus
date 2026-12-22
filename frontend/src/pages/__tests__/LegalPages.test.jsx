import React from "react";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import App from "@/App";
import { clearAuthState } from "@/lib/auth";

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

const APEX_CONFIG = {
  host_role: "apex",
  multi_tenant: true,
  production_mode: true,
  demo_mode: false,
  signup_enabled: true,
  turnstile_site_key: "",
  base_domain: "nexus.example",
  tenant: null,
};

const TENANT_CONFIG = {
  host_role: "tenant",
  multi_tenant: true,
  production_mode: true,
  demo_mode: false,
  signup_enabled: true,
  turnstile_site_key: "",
  base_domain: "nexus.example",
  tenant: {
    id: "ten_pilot",
    slug: "acme",
    display_name: "Acme Support",
    status: "active",
  },
};

const LEGAL_ROUTE_CASES = [
  {
    path: "/terms",
    heading: "Terms of Service",
    snippet: /best-effort basis without a commercial uptime SLA/i,
  },
  {
    path: "/privacy",
    heading: "Privacy Policy",
    snippet: /dedicated SQLite database/i,
  },
  {
    path: "/dpa",
    heading: "Data Processing Addendum",
    snippet: /AES-256-GCM encryption at rest/i,
  },
  {
    path: "/subprocessors",
    heading: "Subprocessor List",
    snippet: /Oracle Cloud Infrastructure/i,
  },
  {
    path: "/security",
    heading: "Security & Responsible Disclosure",
    snippet: /security@nexus\.example/i,
  },
  {
    path: "/status",
    heading: "Pilot Status & Health",
    snippet: /03:15 UTC/i,
  },
];

function stubPublicHostFetch(tenantConfig, { healthResponse, readyResponse } = {}) {
  const fetchMock = vi.fn(async (url) => {
    if (url === "/tenant/config") {
      return mockJsonResponse(tenantConfig);
    }
    if (url === "/auth/me") {
      return mockJsonResponse({ detail: "Authentication required" }, 401);
    }
    if (url === "/health") {
      if (healthResponse instanceof Error) throw healthResponse;
      return (
        healthResponse ||
        mockJsonResponse({ status: "ok", mode: "live", version: "1.0.0" }, 200)
      );
    }
    if (url === "/ready") {
      if (readyResponse instanceof Error) throw readyResponse;
      return (
        readyResponse ||
        mockJsonResponse(
          {
            status: "ready",
            checks: {
              database: { ok: true, detail: "sqlite ok" },
              data_directory: { ok: true, detail: "writable" },
              disk_space: { ok: true, detail: "120 GB free" },
              worker: { ok: true, detail: "inline" },
            },
          },
          200,
        )
      );
    }
    return mockJsonResponse({}, 404);
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

describe("Public legal and status pages on apex host", () => {
  for (const { path, heading, snippet } of LEGAL_ROUTE_CASES) {
    it(`renders ${path} without authentication on apex host`, async () => {
      window.history.replaceState(null, "", path);
      stubPublicHostFetch(APEX_CONFIG);

      render(<App />);

      const h1 = await screen.findByRole("heading", { level: 1, name: heading });
      expect(h1).toBeInTheDocument();
      expect(screen.getByText(snippet)).toBeInTheDocument();
      expect(window.location.pathname).toBe(path);
      expect(document.body.textContent).not.toContain("\u2014");
    });
  }

  it("navigates from Marketing footer into legal pages and switches tabs", async () => {
    window.history.replaceState(null, "", "/");
    stubPublicHostFetch(APEX_CONFIG);

    render(<App />);
    await screen.findByText(/Escalation intelligence built for support teams/i);

    const footerNav = screen.getByRole("navigation", {
      name: /Legal and operational links/i,
    });
    fireEvent.click(within(footerNav).getByRole("link", { name: "Subprocessors" }));

    await screen.findByRole("heading", {
      level: 1,
      name: "Subprocessor List",
    });
    expect(window.location.pathname).toBe("/subprocessors");
    expect(screen.getByText("Cloudflare")).toBeInTheDocument();
    expect(screen.getByText("Brevo or Resend")).toBeInTheDocument();

    const docNav = screen.getByRole("navigation", {
      name: /Legal and operational documents/i,
    });
    fireEvent.click(within(docNav).getByRole("link", { name: "DPA" }));

    await screen.findByRole("heading", {
      level: 1,
      name: "Data Processing Addendum",
    });
    expect(window.location.pathname).toBe("/dpa");
  });
});

describe("Public legal and status pages on unauthenticated tenant host", () => {
  for (const { path, heading, snippet } of LEGAL_ROUTE_CASES) {
    it(`allows unauthenticated access to ${path} without redirecting to /login`, async () => {
      window.history.replaceState(null, "", path);
      stubPublicHostFetch(TENANT_CONFIG);

      render(<App />);

      const h1 = await screen.findByRole("heading", { level: 1, name: heading });
      expect(h1).toBeInTheDocument();
      expect(screen.getByText(snippet)).toBeInTheDocument();
      expect(window.location.pathname).toBe(path);
      expect(screen.getByText("Acme Support")).toBeInTheDocument();
      expect(
        screen.getByRole("button", { name: /Workspace sign in/i }),
      ).toBeInTheDocument();
    });
  }

  it("links to legal documents from the unauthenticated tenant login footer", async () => {
    window.history.replaceState(null, "", "/login");
    stubPublicHostFetch(TENANT_CONFIG);

    render(<App />);
    await screen.findByRole("heading", { name: /Sign in to Acme Support/i });

    const footerNav = screen.getByRole("navigation", {
      name: /Legal and operational links/i,
    });
    fireEvent.click(within(footerNav).getByRole("link", { name: "Privacy" }));

    await screen.findByRole("heading", { level: 1, name: "Privacy Policy" });
    expect(window.location.pathname).toBe("/privacy");
  });
});

describe("Pilot /status live health probe rendering", () => {
  it("displays operational status and readiness checks when /health and /ready succeed", async () => {
    window.history.replaceState(null, "", "/status");
    const fetchMock = stubPublicHostFetch(APEX_CONFIG);

    render(<App />);

    await screen.findByText(/All pilot systems operational/i);
    expect(screen.getByText("Operational")).toBeInTheDocument();
    expect(screen.getByText(/v1\.0\.0/i)).toBeInTheDocument();
    expect(screen.getByText(/120 GB free/i)).toBeInTheDocument();
    expect(screen.getByText(/Control and tenant SQLite database/i)).toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalledWith(
      "/health",
      expect.objectContaining({ cache: "no-store" }),
    );
    expect(fetchMock).toHaveBeenCalledWith(
      "/ready",
      expect.objectContaining({ cache: "no-store" }),
    );
  });

  it("renders degraded status when /ready returns 503 with a failed check", async () => {
    window.history.replaceState(null, "", "/status");
    stubPublicHostFetch(APEX_CONFIG, {
      readyResponse: mockJsonResponse(
        {
          status: "not_ready",
          checks: {
            database: { ok: true, detail: "sqlite ok" },
            disk_space: { ok: false, detail: "low disk" },
          },
        },
        503,
      ),
    });

    render(<App />);

    await screen.findByText(/Service degraded/i);
    expect(screen.getByText("Degraded")).toBeInTheDocument();
    expect(screen.getByText(/low disk/i)).toBeInTheDocument();
    expect(screen.getByText("Failed")).toBeInTheDocument();
  });

  it("renders a graceful fallback when /health and /ready fail to connect", async () => {
    window.history.replaceState(null, "", "/status");
    stubPublicHostFetch(APEX_CONFIG, {
      healthResponse: new Error("Network down"),
      readyResponse: new Error("Network down"),
    });

    render(<App />);

    await waitFor(() => {
      expect(
        screen.getByText(/Live health probe unavailable/i),
      ).toBeInTheDocument();
    });
    expect(screen.getByText("Unavailable")).toBeInTheDocument();
    expect(
      screen.getByText(/Unable to reach live health endpoints/i),
    ).toBeInTheDocument();
  });
});
