import * as React from "react";
import type { Metadata } from "next";
import { AppShell } from "@/components/app-shell";
import { ArchitectureView } from "@/components/architecture/architecture-view";
import { Skeleton } from "@/components/ui/skeleton";

export const metadata: Metadata = {
  title: "System architecture — Gyan",
  description:
    "How Gyan runs real-time AI voice mock interviews, quote verification, privacy controls, and measured latency.",
};

export default function ArchitecturePage() {
  return (
    <AppShell>
      <React.Suspense
        fallback={
          <div className="space-y-4">
            <Skeleton className="h-10 w-64 bg-[var(--surface)]" />
            <Skeleton className="h-48 w-full bg-[var(--surface)]" />
          </div>
        }
      >
        <ArchitectureView />
      </React.Suspense>
    </AppShell>
  );
}
