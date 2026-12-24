"use client";

import Link from "next/link";

import type { Role } from "@/lib/auth";

const NAV = [
  { href: "/", label: "Chat" },
  { href: "/library", label: "Library" },
  { href: "/dashboard", label: "Dashboard" },
] as const;

interface Props {
  role: Role;
  /** The current page's nav href. */
  current: (typeof NAV)[number]["href"];
  onSignOut: () => void;
}

export default function AppHeader({ role, current, onSignOut }: Props) {
  return (
    <header className="flex items-center justify-between gap-3 border-b border-slate-200 bg-white px-4 py-2.5 dark:border-slate-800 dark:bg-slate-950">
      <div className="flex items-center gap-4">
        <span className="hidden text-base font-semibold sm:inline">CiteRoute</span>
        <nav aria-label="Main" className="flex items-center gap-1 text-sm">
          {NAV.map((item) => (
            <Link
              key={item.href}
              href={item.href}
              aria-current={item.href === current ? "page" : undefined}
              className={
                item.href === current
                  ? "rounded-md bg-slate-100 px-2 py-1 font-medium text-slate-900 dark:bg-slate-800 dark:text-slate-100"
                  : "rounded-md px-2 py-1 text-slate-600 hover:bg-slate-100 focus-visible:outline-2 focus-visible:outline-indigo-600 dark:text-slate-300 dark:hover:bg-slate-800"
              }
            >
              {item.label}
            </Link>
          ))}
        </nav>
      </div>
      <div className="flex items-center gap-2 text-sm sm:gap-3">
        <span
          className={
            role === "owner"
              ? "whitespace-nowrap rounded-full bg-indigo-100 px-2.5 py-0.5 text-xs font-medium text-indigo-800 dark:bg-indigo-900/50 dark:text-indigo-200"
              : "whitespace-nowrap rounded-full bg-emerald-100 px-2.5 py-0.5 text-xs font-medium text-emerald-800 dark:bg-emerald-900/50 dark:text-emerald-200"
          }
        >
          {role === "owner" ? (
            "Owner"
          ) : (
            <>
              Demo<span className="hidden sm:inline"> mode</span>
            </>
          )}
        </span>
        <button
          type="button"
          onClick={onSignOut}
          className="whitespace-nowrap rounded-md px-2 py-1 text-slate-600 hover:bg-slate-100 focus-visible:outline-2 focus-visible:outline-indigo-600 dark:text-slate-300 dark:hover:bg-slate-800"
        >
          Sign out
        </button>
      </div>
    </header>
  );
}
