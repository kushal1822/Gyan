import * as React from "react";
import type { Metadata } from "next";
import { AppShell } from "@/components/app-shell";
import { SetupForm } from "@/components/setup/setup-form";
import { Skeleton } from "@/components/ui/skeleton";

export const metadata: Metadata = {
  title: "Set up your interview — Gyan",
  description:
    "Upload or paste your résumé and job description to generate a tailored AI voice mock interview.",
};

export default function SetupPage() {
  return (
    <AppShell>
      <React.Suspense
        fallback={
          <div className="space-y-6">
            <Skeleton className="h-10 w-64 bg-[var(--surface)]" />
            <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
              <Skeleton className="h-72 bg-[var(--surface)]" />
              <Skeleton className="h-72 bg-[var(--surface)]" />
            </div>
          </div>
        }
      >
        <SetupForm />
      </React.Suspense>
    </AppShell>
  );
}
