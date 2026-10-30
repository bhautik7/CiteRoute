"use client";

import { useReportWebVitals } from "next/web-vitals";

import { reportVital } from "@/lib/vitals";

const VITALS_URL = process.env.NEXT_PUBLIC_VITALS_URL;
const DEV = process.env.NODE_ENV === "development";

/** Reports Web Vitals (see `lib/vitals.ts`); renders nothing. */
export function WebVitals() {
  useReportWebVitals((metric) => {
    reportVital(metric, { url: VITALS_URL, dev: DEV, path: window.location.pathname });
  });
  return null;
}
