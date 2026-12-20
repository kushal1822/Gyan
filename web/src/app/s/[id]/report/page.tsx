import type { Metadata } from "next";
import { AppShell } from "@/components/app-shell";
import { ReportView } from "@/components/report/report-view";

export const metadata: Metadata = {
  title: "JD-fit report — Gyan",
  description:
    "Quote-verified job description fit breakdown, strengths, 2-minute drills, and full interview transcript.",
};

export default async function ReportPage({
  params,
}: {
  params: Promise<{ id: string }>;
}) {
  const { id } = await params;

  return (
    <AppShell maxWidthClass="max-w-[1160px]">
      <ReportView sessionId={id} />
    </AppShell>
  );
}
