import type { Metadata } from "next";
import { AppShell } from "@/components/app-shell";
import { SessionFlow } from "@/components/session/session-flow";

export const metadata: Metadata = {
  title: "Interview session — Gyan",
  description:
    "Plan preview, microphone preflight, AI disclosure, and live voice interview room.",
};

export default async function SessionPage({
  params,
}: {
  params: Promise<{ id: string }>;
}) {
  const { id } = await params;

  return (
    <AppShell maxWidthClass="max-w-[1180px]">
      <SessionFlow sessionId={id} />
    </AppShell>
  );
}
