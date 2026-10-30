import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import DashboardPage from "@/app/dashboard/page";
import RoutingDashboard from "@/components/RoutingDashboard";
import { API_URL, ApiError, type RoutingStats } from "@/lib/api";
import { setAuth } from "@/lib/auth";

const replace = vi.fn();
vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace, push: replace, refresh: vi.fn() }),
}));

function day(date: string, strong: number, weak: number, other = 0, cost = 0, baseline = 0) {
  return {
    date,
    total: strong + weak + other,
    strong,
    weak,
    other,
    tokens_in: 1000 * (strong + weak),
    tokens_out: 200 * (strong + weak),
    cost_usd: cost,
    baseline_cost_usd: baseline,
    cost_saved_usd: baseline - cost,
  };
}

const STATS: RoutingStats = {
  days: 3,
  baseline_model: "gemini-2.5-flash",
  strong_share: 1 / 3,
  cost_saved_pct: 61.1667,
  p95_latency_ms: 1250,
  totals: {
    answers: 4,
    strong: 1,
    weak: 2,
    other: 1,
    tokens_in: 3000,
    tokens_out: 600,
    cost_usd: 0.000932,
    baseline_cost_usd: 0.0024,
    cost_saved_usd: 0.001468,
  },
  by_day: [
    day("2026-10-28", 0, 0, 1),
    day("2026-10-29", 0, 1, 0, 0.000066, 0.0008),
    day("2026-10-30", 1, 1, 0, 0.000866, 0.0016),
  ],
};

const EMPTY: RoutingStats = {
  ...STATS,
  strong_share: 0,
  cost_saved_pct: 0,
  p95_latency_ms: 0,
  totals: {
    answers: 0,
    strong: 0,
    weak: 0,
    other: 0,
    tokens_in: 0,
    tokens_out: 0,
    cost_usd: 0,
    baseline_cost_usd: 0,
    cost_saved_usd: 0,
  },
  by_day: [day("2026-10-28", 0, 0), day("2026-10-29", 0, 0), day("2026-10-30", 0, 0)],
};

beforeEach(() => {
  replace.mockReset();
});

describe("RoutingDashboard", () => {
  it("Dashboard_renders_stats", async () => {
    const getRoutingStats = vi.fn(async () => STATS);
    render(<RoutingDashboard role="owner" getRoutingStats={getRoutingStats} />);

    const cards = await screen.findByRole("list", { name: /summary/i });
    const card = (label: RegExp) => within(cards).getByText(label).closest("div") as HTMLElement;
    expect(within(card(/^strong share$/i)).getByText("33%")).toBeInTheDocument();
    expect(within(card(/^cost saved$/i)).getByText("61.2%")).toBeInTheDocument();
    expect(within(card(/^p95 latency$/i)).getByText("1.25 s")).toBeInTheDocument();
    expect(within(card(/^answers$/i)).getByText("4")).toBeInTheDocument();
    expect(getRoutingStats).toHaveBeenCalledWith(30, expect.any(AbortSignal));
  });

  it("charts_have_accessible_summaries_and_a_table_fallback", async () => {
    render(<RoutingDashboard role="owner" getRoutingStats={async () => STATS} />);

    const bars = await screen.findByRole("img", { name: /answers per day/i });
    expect(bars).toHaveAccessibleName(expect.stringMatching(/1 strong, 2 weak/));
    const cost = screen.getByRole("img", { name: /cost per day/i });
    expect(cost).toHaveAccessibleName(expect.stringMatching(/all-strong baseline/i));
    expect(cost).toHaveAccessibleName(expect.stringMatching(/61\.2% saved/));
    // legends name the series in text, not only by colour
    expect(screen.getAllByText(/^Strong tier$/).length).toBeGreaterThan(0);
    expect(screen.getAllByText(/^Weak tier$/).length).toBeGreaterThan(0);
    expect(screen.getAllByText(/^All-strong baseline$/).length).toBeGreaterThan(0);

    await userEvent.click(screen.getByText(/daily data/i));
    const table = screen.getByRole("table");
    const rows = within(table).getAllByRole("row");
    expect(rows).toHaveLength(1 + 3); // header + one per day
    expect(within(rows[1] as HTMLElement).getByText("2026-10-30")).toBeInTheDocument(); // newest first
  });

  it("switches_the_window", async () => {
    const getRoutingStats = vi.fn(async () => STATS);
    render(<RoutingDashboard role="owner" getRoutingStats={getRoutingStats} />);
    await screen.findByRole("img", { name: /answers per day/i });
    await userEvent.click(screen.getByRole("button", { name: "7 days" }));
    expect(getRoutingStats).toHaveBeenLastCalledWith(7, expect.any(AbortSignal));
    expect(screen.getByRole("button", { name: "7 days" })).toHaveAttribute("aria-pressed", "true");
  });

  it("shows_an_empty_state", async () => {
    render(<RoutingDashboard role="demo" getRoutingStats={async () => EMPTY} />);
    expect(await screen.findByText(/no answers in the last 3 days/i)).toBeInTheDocument();
    expect(screen.queryByRole("img")).not.toBeInTheDocument();
  });

  it("shows_an_error_with_retry", async () => {
    const getRoutingStats = vi
      .fn<(days: number, signal?: AbortSignal) => Promise<RoutingStats>>()
      .mockRejectedValueOnce(new ApiError(500))
      .mockResolvedValueOnce(STATS);
    render(<RoutingDashboard role="owner" getRoutingStats={getRoutingStats} />);
    expect(await screen.findByRole("alert")).toHaveTextContent(/couldn.t load/i);
    await userEvent.click(screen.getByRole("button", { name: /try again/i }));
    expect(await screen.findByRole("img", { name: /answers per day/i })).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("stays_quiet_on_401", async () => {
    render(
      <RoutingDashboard
        role="owner"
        getRoutingStats={async () => {
          throw new ApiError(401);
        }}
      />,
    );
    await new Promise((r) => setTimeout(r, 0));
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });
});

describe("DashboardPage", () => {
  it("redirects_to_login_without_a_token", () => {
    vi.stubGlobal("fetch", vi.fn(async () => Response.json(STATS)));
    render(<DashboardPage />);
    expect(replace).toHaveBeenCalledWith("/login");
  });

  it("loads_stats_for_a_demo_visitor_with_nav", async () => {
    const fetchMock = vi.fn(async () => Response.json(STATS));
    vi.stubGlobal("fetch", fetchMock);
    setAuth("tok", "demo");
    render(<DashboardPage />);
    expect(await screen.findByRole("img", { name: /answers per day/i })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Dashboard" })).toHaveAttribute("aria-current", "page");
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe(`${API_URL}/admin/routing-stats?days=30`);
    expect(new Headers(init.headers).get("Authorization")).toBe("Bearer tok");
    expect(screen.getByText(/all demo visitors/i)).toBeInTheDocument();
  });
});
