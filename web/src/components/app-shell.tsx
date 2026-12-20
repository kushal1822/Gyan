"use client";

import * as React from "react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import { Menu, X } from "lucide-react";
import { WarmupPill } from "@/components/warmup-pill";
import { ThemeToggle } from "@/components/theme-toggle";

interface AppShellProps {
  children: React.ReactNode;
  maxWidthClass?: string;
  hideWarmup?: boolean;
}

const NAV_ITEMS = [
  { href: "/setup", label: "Setup" },
  { href: "/history", label: "History" },
  { href: "/architecture", label: "Architecture" },
];

export function AppShell({
  children,
  maxWidthClass = "max-w-[1160px]",
  hideWarmup = false,
}: AppShellProps) {
  const pathname = usePathname();
  const [mobileMenuOpen, setMobileMenuOpen] = React.useState(false);

  return (
    <div className="min-h-dvh flex flex-col bg-[var(--bg)] text-[var(--ink)]">
      {/* Signature 6px safety-orange bar */}
      <div
        aria-hidden="true"
        className="h-[6px] w-full bg-[var(--brand-accent)] shrink-0"
      />

      <header className="w-full px-[var(--page-margin)] pt-4 pb-3 border-b border-[var(--border)]">
        <div
          className={`mx-auto ${maxWidthClass} flex items-center justify-between gap-3`}
        >
          <div className="flex items-center gap-7 min-w-0">
            <Link
              href="/"
              className="text-[20px] font-semibold tracking-[-0.03em] text-[var(--ink)] hover:opacity-80 transition-opacity shrink-0"
            >
              Gyan
            </Link>
            <nav
              aria-label="Primary"
              className="hidden md:flex items-center gap-1"
            >
              {NAV_ITEMS.map((item) => {
                const active =
                  pathname === item.href ||
                  pathname.startsWith(`${item.href}/`);
                return (
                  <Link
                    key={item.href}
                    href={item.href}
                    aria-current={active ? "page" : undefined}
                    className={`rounded-[4px] px-3 py-1.5 text-[15px] font-medium transition-colors duration-[180ms] ${
                      active
                        ? "bg-[var(--surface)] text-[var(--ink)]"
                        : "text-[var(--muted-ink)] hover:text-[var(--ink)] hover:bg-[var(--surface)]/60"
                    }`}
                  >
                    {item.label}
                  </Link>
                );
              })}
            </nav>
          </div>

          <div className="flex items-center gap-2 shrink-0">
            {!hideWarmup && <WarmupPill />}
            <ThemeToggle />
            <button
              type="button"
              onClick={() => setMobileMenuOpen((v) => !v)}
              aria-expanded={mobileMenuOpen}
              aria-label={mobileMenuOpen ? "Close menu" : "Open menu"}
              className="md:hidden inline-flex h-10 w-10 items-center justify-center rounded-[4px] bg-[var(--surface)] text-[var(--ink)] cursor-pointer"
            >
              {mobileMenuOpen ? (
                <X className="size-4" aria-hidden="true" />
              ) : (
                <Menu className="size-4" aria-hidden="true" />
              )}
            </button>
          </div>
        </div>

        {mobileMenuOpen && (
          <nav
            aria-label="Mobile navigation"
            className={`md:hidden mx-auto ${maxWidthClass} mt-3 rounded-[6px] bg-[var(--surface)] p-3 flex flex-col gap-1`}
          >
            {NAV_ITEMS.map((item) => {
              const active =
                pathname === item.href || pathname.startsWith(`${item.href}/`);
              return (
                <Link
                  key={item.href}
                  href={item.href}
                  onClick={() => setMobileMenuOpen(false)}
                  aria-current={active ? "page" : undefined}
                  className={`rounded-[4px] px-3 py-2 text-[15px] font-medium ${
                    active
                      ? "bg-[var(--surface-raised)] text-[var(--ink)]"
                      : "text-[var(--muted-ink)]"
                  }`}
                >
                  {item.label}
                </Link>
              );
            })}
          </nav>
        )}
      </header>

      <main className="flex-1 w-full px-[var(--page-margin)] py-8 md:py-10">
        <div className={`mx-auto ${maxWidthClass}`}>{children}</div>
      </main>

      <footer className="w-full px-[var(--page-margin)] py-5 border-t border-[var(--border)]">
        <div
          className={`mx-auto ${maxWidthClass} flex flex-wrap items-center justify-between gap-3 text-[13px] text-[var(--muted-ink)]`}
        >
          <span>Gyan · by gnani.ai</span>
          <span>No raw audio stored · Text kept 30 days</span>
        </div>
      </footer>
    </div>
  );
}
