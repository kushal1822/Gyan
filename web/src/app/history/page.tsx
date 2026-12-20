import * as React from "react";
import type { Metadata } from "next";
import { AppShell } from "@/components/app-shell";
import { HistoryView } from "@/components/history/history-view";
import { Skeleton } from "@/components/ui/skeleton";

export const metadata: Metadata = {
  title: "Session history — Gyan",
  description:
    "View, resume, open reports for, or delete mock interview sessions stored for this browser.",
};

export default function HistoryPage() {
  return (
    <AppShell>
      <React.Suspense
        fallback={
          <div className="space-y-4">
            <Skeleton className="h-10 w-56 bg-[var(--surface)]" />
            <Skeleton className="h-24 w-full bg-[var(--surface)]" />
            <Skeleton className="h-24 w-full bg-[var(--surface)]" />
          </div>
        }
      >
        <HistoryView />
      </React.Suspense>
    </AppShell>
  );
}
