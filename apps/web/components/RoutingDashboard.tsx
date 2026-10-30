"use client";

import Link from "next/link";
import { useEffect, useState, type CSSProperties, type ReactNode } from "react";

import {
  ApiError,
  getRoutingStats as defaultGetRoutingStats,
  type DayStats,
  type RoutingStats,
} from "@/lib/api";
import type { Role } from "@/lib/auth";

export const WINDOWS = [7, 30, 90] as const;
const DEFAULT_DAYS = 30;

// Series styles. Weak bars are also hatched and the baseline line is dashed, so the
// series differ by more than colour; legends and the table name them in text.
const STRONG_BAR = "bg-indigo-600 dark:bg-indigo-400";
const WEAK_BAR = "bg-teal-500 dark:bg-teal-400";
const HATCH: CSSProperties = {
  backgroundImage:
    "repeating-linear-gradient(135deg, rgb(255 255 255 / 0.45) 0 2px, transparent 2px 6px)",
};
const ACTUAL_LINE = "stroke-indigo-600 dark:stroke-indigo-400";
const BASELINE_LINE = "stroke-slate-500 dark:stroke-slate-400";

const integer = new Intl.NumberFormat("en-US");

export function formatPercent(fraction: number): string {
  return `${Math.round(fraction * 100)}%`;
}

export function formatSavedPct(pct: number): string {
  return `${(Math.round(pct * 10) / 10).toFixed(1)}%`;
}

export function formatLatency(ms: number): string {
  if (ms < 1000) return `${Math.round(ms)} ms`;
  return `${Number((ms / 1000).toFixed(2))} s`;
}

/** USD with cents, or 3 significant digits for sub-cent estimates. */
export function formatUsd(usd: number): string {
  const abs = Math.abs(usd);
  const opts: Intl.NumberFormatOptions =
    abs === 0 || abs >= 0.01
      ? { minimumFractionDigits: 2, maximumFractionDigits: 2 }
      : { maximumSignificantDigits: 3 };
  return new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", ...opts }).format(usd);
}

function isAbort(err: unknown): boolean {
  return err instanceof DOMException && err.name === "AbortError";
}

function shortDate(iso: string): string {
  const [, m, d] = iso.split("-");
  return m && d ? `${Number(m)}/${Number(d)}` : iso;
}

interface Props {
  role: Role;
  /** Injected in tests; defaults to the real API client. */
  getRoutingStats?: (days: number, signal?: AbortSignal) => Promise<RoutingStats>;
}

export default function RoutingDashboard({ role, getRoutingStats = defaultGetRoutingStats }: Props) {
  const [days, setDays] = useState<number>(DEFAULT_DAYS);
  const [attempt, setAttempt] = useState(0);
  const [stats, setStats] = useState<RoutingStats | null>(null);
  // the request (days + attempt) each result belongs to: loading = no result for this one
  const request = `${days}:${attempt}`;
  const [settled, setSettled] = useState<{ request: string; error: string | null } | null>(null);
  const loading = settled?.request !== request;
  const error = settled?.request === request ? settled.error : null;

  useEffect(() => {
    const controller = new AbortController();
    const key = `${days}:${attempt}`;
    getRoutingStats(days, controller.signal)
      .then((next) => {
        if (controller.signal.aborted) return;
        setStats(next);
        setSettled({ request: key, error: null });
      })
      .catch((err: unknown) => {
        if (controller.signal.aborted || isAbort(err)) return;
        const unauthorized = err instanceof ApiError && err.status === 401; // the page redirects
        setSettled({
          request: key,
          error: unauthorized ? null : "Couldn’t load routing stats. Check your connection and try again.",
        });
      });
    return () => controller.abort();
  }, [days, attempt, getRoutingStats]);

  return (
    <section aria-labelledby="stats-heading" aria-busy={loading} className="flex flex-col gap-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h2 id="stats-heading" className="text-sm font-semibold">
          Last {days} days <span className="font-normal text-slate-500 dark:text-slate-400">(UTC)</span>
        </h2>
        <div role="group" aria-label="Time window" className="flex gap-1 text-sm">
          {WINDOWS.map((w) => (
            <button
              key={w}
              type="button"
              aria-pressed={w === days}
              onClick={() => setDays(w)}
              className={
                w === days
                  ? "rounded-md bg-slate-900 px-2.5 py-1 font-medium text-white dark:bg-slate-100 dark:text-slate-900"
                  : "rounded-md px-2.5 py-1 text-slate-600 hover:bg-slate-100 focus-visible:outline-2 focus-visible:outline-indigo-600 dark:text-slate-300 dark:hover:bg-slate-800"
              }
            >
              {w} days
            </button>
          ))}
        </div>
      </div>

      {error && (
        <div
          role="alert"
          className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-sm text-red-800 dark:border-red-900 dark:bg-red-950/50 dark:text-red-200"
        >
          <span>{error}</span>
          <button
            type="button"
            onClick={() => setAttempt((a) => a + 1)}
            className="rounded-md px-2 py-1 font-medium underline hover:no-underline focus-visible:outline-2 focus-visible:outline-red-600"
          >
            Try again
          </button>
        </div>
      )}

      {stats === null ? (
        loading && <p className="text-sm text-slate-500 dark:text-slate-400">Loading stats…</p>
      ) : stats.totals.answers === 0 ? (
        <p className="rounded-lg border border-dashed border-slate-300 px-4 py-8 text-center text-sm text-slate-500 dark:border-slate-700 dark:text-slate-400">
          No answers in the last {stats.days} days yet.{" "}
          <Link href="/" className="font-medium text-indigo-700 underline hover:no-underline dark:text-indigo-300">
            Ask a question
          </Link>{" "}
          and the router’s decisions show up here.
        </p>
      ) : (
        <div className={`flex flex-col gap-4 ${loading ? "opacity-60" : ""}`}>
          <StatCards stats={stats} />
          <AnswersChart stats={stats} />
          <CostChart stats={stats} />
          <DataTable days={stats.by_day} />
        </div>
      )}

      <p className="text-xs text-slate-500 dark:text-slate-400">
        Costs are estimates at providers’ list prices; savings compare each answer’s model with
        sending the same tokens to {stats?.baseline_model || "the strong model"}.{" "}
        {role === "demo"
          ? "The demo runs on free tiers and these stats cover all demo visitors’ answers."
          : "These stats cover your workspace only."}
      </p>
    </section>
  );
}

function StatCards({ stats }: { stats: RoutingStats }) {
  const { totals } = stats;
  const routed = totals.strong + totals.weak;
  const cards = [
    {
      label: "Strong share",
      value: formatPercent(stats.strong_share),
      note: `${integer.format(totals.strong)} of ${integer.format(routed)} routed answers`,
    },
    {
      label: "Cost saved",
      value: formatSavedPct(stats.cost_saved_pct),
      note: `${formatUsd(totals.cost_saved_usd)} vs all-strong`,
    },
    { label: "p95 latency", value: formatLatency(stats.p95_latency_ms), note: "request to saved answer" },
    {
      label: "Answers",
      value: integer.format(totals.answers),
      note: `${integer.format(totals.tokens_in + totals.tokens_out)} tokens`,
    },
  ];
  return (
    <ul aria-label="Summary" className="grid grid-cols-2 gap-3 md:grid-cols-4">
      {cards.map((c) => (
        <li key={c.label}>
          <div className="h-full rounded-lg border border-slate-200 bg-white p-3 dark:border-slate-800 dark:bg-slate-900">
            <p className="text-xs font-medium text-slate-600 dark:text-slate-400">{c.label}</p>
            <p className="mt-1 text-2xl font-semibold tabular-nums">{c.value}</p>
            <p className="mt-0.5 text-xs text-slate-500 dark:text-slate-400">{c.note}</p>
          </div>
        </li>
      ))}
    </ul>
  );
}

function Swatch({ className, style }: { className: string; style?: CSSProperties }) {
  return <span aria-hidden="true" className={`inline-block size-3 rounded-sm ${className}`} style={style} />;
}

function LineSwatch({ className, dashed }: { className: string; dashed?: boolean }) {
  return (
    <svg aria-hidden="true" width="20" height="8" className="inline-block">
      <line x1="0" y1="4" x2="20" y2="4" strokeWidth="2" strokeDasharray={dashed ? "4 3" : undefined} className={className} />
    </svg>
  );
}

function ChartFrame({
  title,
  legend,
  children,
  first,
  last,
  max,
}: {
  title: string;
  legend: ReactNode;
  children: ReactNode;
  first: string;
  last: string;
  max: string;
}) {
  return (
    <figure className="rounded-lg border border-slate-200 bg-white p-3 dark:border-slate-800 dark:bg-slate-900">
      <figcaption className="flex flex-wrap items-center justify-between gap-x-4 gap-y-1">
        <span className="text-sm font-semibold">{title}</span>
        <span className="flex flex-wrap gap-x-3 gap-y-1 text-xs text-slate-600 dark:text-slate-300">{legend}</span>
      </figcaption>
      <p aria-hidden="true" className="mt-2 text-[11px] tabular-nums text-slate-500 dark:text-slate-400">
        max {max}
      </p>
      {children}
      <div aria-hidden="true" className="mt-1 flex justify-between text-[11px] tabular-nums text-slate-500 dark:text-slate-400">
        <span>{shortDate(first)}</span>
        <span>{shortDate(last)}</span>
      </div>
    </figure>
  );
}

function AnswersChart({ stats }: { stats: RoutingStats }) {
  const days = stats.by_day;
  const max = Math.max(1, ...days.map((d) => d.strong + d.weak));
  const busiest = days.reduce<DayStats | null>((b, d) => (b === null || d.total > b.total ? d : b), null);
  const { strong, weak, other } = stats.totals;
  const label =
    `Answers per day by router tier, last ${stats.days} days: ${strong} strong, ${weak} weak` +
    (other ? `, ${other} without a model` : "") +
    (busiest && busiest.total ? `. Busiest day ${busiest.date} with ${busiest.total} answers.` : ".");
  return (
    <ChartFrame
      title="Answers per day"
      first={days[0]?.date ?? ""}
      last={days[days.length - 1]?.date ?? ""}
      max={`${max} answers`}
      legend={
        <>
          <span className="flex items-center gap-1.5">
            <Swatch className={STRONG_BAR} />
            Strong tier
          </span>
          <span className="flex items-center gap-1.5">
            <Swatch className={WEAK_BAR} style={HATCH} />
            Weak tier
          </span>
        </>
      }
    >
      <div
        role="img"
        aria-label={label}
        className="flex h-40 items-end gap-px border-b border-l border-slate-300 dark:border-slate-700"
      >
        {days.map((d) => (
          <div
            key={d.date}
            title={`${d.date}: ${d.strong} strong, ${d.weak} weak`}
            className="flex h-full min-w-0 flex-1 flex-col justify-end"
          >
            <div className={WEAK_BAR} style={{ ...HATCH, height: `${(d.weak / max) * 100}%` }} />
            <div className={STRONG_BAR} style={{ height: `${(d.strong / max) * 100}%` }} />
          </div>
        ))}
      </div>
    </ChartFrame>
  );
}

function linePoints(values: number[], max: number): string {
  const n = values.length;
  return values
    .map((v, i) => {
      const x = n === 1 ? 50 : (i / (n - 1)) * 100;
      const y = 100 - (v / max) * 100;
      return `${x.toFixed(2)},${y.toFixed(2)}`;
    })
    .join(" ");
}

function CostChart({ stats }: { stats: RoutingStats }) {
  const days = stats.by_day;
  const max = Math.max(...days.map((d) => Math.max(d.cost_usd, d.baseline_cost_usd)), 0) || 1;
  const { cost_usd, baseline_cost_usd } = stats.totals;
  const label =
    `Estimated cost per day vs the all-strong baseline, last ${stats.days} days: ` +
    `${formatUsd(cost_usd)} with routing vs ${formatUsd(baseline_cost_usd)} all-strong baseline, ` +
    `${formatSavedPct(stats.cost_saved_pct)} saved.`;
  return (
    <ChartFrame
      title="Estimated cost per day"
      first={days[0]?.date ?? ""}
      last={days[days.length - 1]?.date ?? ""}
      max={formatUsd(max)}
      legend={
        <>
          <span className="flex items-center gap-1.5">
            <LineSwatch className={ACTUAL_LINE} />
            With routing
          </span>
          <span className="flex items-center gap-1.5">
            <LineSwatch className={BASELINE_LINE} dashed />
            All-strong baseline
          </span>
        </>
      }
    >
      <svg
        role="img"
        aria-label={label}
        viewBox="0 0 100 100"
        preserveAspectRatio="none"
        className="block h-40 w-full overflow-visible border-b border-l border-slate-300 dark:border-slate-700"
      >
        <polyline
          points={linePoints(
            days.map((d) => d.baseline_cost_usd),
            max,
          )}
          fill="none"
          strokeWidth="2"
          strokeDasharray="5 4"
          vectorEffect="non-scaling-stroke"
          className={BASELINE_LINE}
        />
        <polyline
          points={linePoints(
            days.map((d) => d.cost_usd),
            max,
          )}
          fill="none"
          strokeWidth="2.5"
          strokeLinejoin="round"
          vectorEffect="non-scaling-stroke"
          className={ACTUAL_LINE}
        />
      </svg>
    </ChartFrame>
  );
}

function DataTable({ days }: { days: DayStats[] }) {
  const rows = [...days].reverse();
  return (
    <details className="rounded-lg border border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900">
      <summary className="cursor-pointer px-3 py-2 text-sm font-medium focus-visible:outline-2 focus-visible:outline-indigo-600">
        Daily data (table)
      </summary>
      <div className="overflow-x-auto border-t border-slate-200 dark:border-slate-800">
        <table className="w-full text-left text-sm tabular-nums">
          <caption className="sr-only">Answers and estimated cost per UTC day, newest first</caption>
          <thead className="border-b border-slate-200 text-xs uppercase tracking-wide text-slate-500 dark:border-slate-800 dark:text-slate-400">
            <tr>
              <th scope="col" className="px-3 py-2 font-medium">Date</th>
              <th scope="col" className="px-3 py-2 text-right font-medium">Strong</th>
              <th scope="col" className="px-3 py-2 text-right font-medium">Weak</th>
              <th scope="col" className="px-3 py-2 text-right font-medium">Other</th>
              <th scope="col" className="px-3 py-2 text-right font-medium">Cost</th>
              <th scope="col" className="px-3 py-2 text-right font-medium">All-strong</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-100 dark:divide-slate-800">
            {rows.map((d) => (
              <tr key={d.date}>
                <th scope="row" className="whitespace-nowrap px-3 py-1.5 font-normal">
                  {d.date}
                </th>
                <td className="px-3 py-1.5 text-right">{d.strong}</td>
                <td className="px-3 py-1.5 text-right">{d.weak}</td>
                <td className="px-3 py-1.5 text-right">{d.other}</td>
                <td className="whitespace-nowrap px-3 py-1.5 text-right">{formatUsd(d.cost_usd)}</td>
                <td className="whitespace-nowrap px-3 py-1.5 text-right">{formatUsd(d.baseline_cost_usd)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </details>
  );
}
