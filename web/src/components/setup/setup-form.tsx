"use client";

import * as React from "react";
import { useRouter, useSearchParams } from "next/navigation";
import {
  AlertCircle,
  ArrowRight,
  FileText,
  Info,
  Upload,
  X,
} from "lucide-react";
import {
  ApiError,
  createSampleSession,
  createSession,
  type SessionDuration,
} from "@/lib/api";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Textarea } from "@/components/ui/textarea";

const MAX_FILE_BYTES = 3 * 1024 * 1024; // 3 MB
const ALLOWED_EXTS = [".pdf", ".docx"];

const FOCUS_OPTIONS = [
  "System design",
  "Debugging & incidents",
  "Database & performance",
  "API & data modelling",
  "Testing & reliability",
  "Leadership & trade-offs",
];

function parseDurationParam(raw: string | null): SessionDuration {
  if (raw === "3") return 3;
  if (raw === "5") return 5;
  if (raw === "10") return 10;
  return 8;
}

function formatFileSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(0)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

export function SetupForm() {
  const router = useRouter();
  const searchParams = useSearchParams();

  const initialDuration = parseDurationParam(searchParams.get("duration"));
  const mockErrorParam = searchParams.get("mockError");
  const mockTrimmedParam = searchParams.get("mockTrimmed") === "1";

  const [resumeTab, setResumeTab] = React.useState<"upload" | "paste">("upload");
  const [resumeFile, setResumeFile] = React.useState<File | null>(null);
  const [resumeText, setResumeText] = React.useState("");
  const [jdText, setJdText] = React.useState("");
  const [duration, setDuration] = React.useState<SessionDuration>(initialDuration);
  const [focus, setFocus] = React.useState<string[]>([
    "System design",
    "Debugging & incidents",
  ]);
  // MUST start unticked — gates Submit (M9 split consent)
  const [dataConsent, setDataConsent] = React.useState(false);

  const [dragActive, setDragActive] = React.useState(false);
  const [submitting, setSubmitting] = React.useState(false);
  const [sampleLoading, setSampleLoading] = React.useState(false);
  const [error, setError] = React.useState<{
    code: string;
    message: string;
  } | null>(() => {
    if (mockErrorParam === "scanned_pdf") {
      return {
        code: "scanned_pdf",
        message:
          "This PDF looks scanned and has no extractable text. Switch to Paste résumé text below.",
      };
    }
    if (mockErrorParam === "too_large") {
      return {
        code: "too_large",
        message:
          "File exceeds the 3 MB limit. Upload a smaller PDF/DOCX or paste your résumé text.",
      };
    }
    return null;
  });
  const [trimmedNotice, setTrimmedNotice] = React.useState<{
    resume: boolean;
    jd: boolean;
  } | null>(mockTrimmedParam ? { resume: true, jd: true } : null);

  const fileInputRef = React.useRef<HTMLInputElement>(null);

  const hasResume =
    resumeTab === "upload" ? resumeFile !== null : resumeText.trim().length >= 30;
  const hasJd = jdText.trim().length >= 30;
  const canSubmit = hasResume && hasJd && dataConsent && !submitting;

  function validateAndSetFile(file: File | null) {
    if (!file) {
      setResumeFile(null);
      return;
    }
    const lower = file.name.toLowerCase();
    const validExt = ALLOWED_EXTS.some((ext) => lower.endsWith(ext));
    if (!validExt) {
      setResumeFile(null);
      setError({
        code: "invalid_file",
        message:
          "Unsupported file type. Upload a PDF or DOCX résumé (≤3 MB), or paste your résumé text.",
      });
      return;
    }
    if (file.size > MAX_FILE_BYTES) {
      setResumeFile(null);
      setError({
        code: "too_large",
        message: `“${file.name}” is ${formatFileSize(file.size)}, above the 3 MB limit. Compress it or paste your résumé text.`,
      });
      return;
    }
    setError(null);
    setResumeFile(file);
  }

  function handleDrop(e: React.DragEvent<HTMLDivElement>) {
    e.preventDefault();
    setDragActive(false);
    const file = e.dataTransfer.files?.[0] ?? null;
    validateAndSetFile(file);
  }

  function toggleFocus(chip: string) {
    setFocus((prev) =>
      prev.includes(chip) ? prev.filter((c) => c !== chip) : [...prev, chip]
    );
  }

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    setError(null);

    if (!dataConsent) {
      setError({
        code: "consent_required",
        message:
          "Please tick the data-processing consent checkbox before submitting.",
      });
      return;
    }
    if (!hasResume) {
      setError({
        code: "invalid_file",
        message:
          resumeTab === "upload"
            ? "Attach a PDF or DOCX résumé (≤3 MB), or switch to Paste résumé text."
            : "Paste at least a short résumé summary (30+ characters).",
      });
      return;
    }
    if (!hasJd) {
      setError({
        code: "invalid_file",
        message: "Paste the target job description (30+ characters).",
      });
      return;
    }

    setSubmitting(true);
    try {
      const res = await createSession({
        resumeFile: resumeTab === "upload" ? resumeFile : null,
        resumeText: resumeTab === "paste" ? resumeText.trim() : undefined,
        jdText: jdText.trim(),
        prefs: {
          duration_min: duration,
          focus,
        },
        dataConsent,
      });

      if (res.trimmed?.resume || res.trimmed?.jd) {
        setTrimmedNotice(res.trimmed);
        try {
          window.sessionStorage.setItem(
            `gyan.trimmed.${res.id}`,
            JSON.stringify(res.trimmed)
          );
        } catch {
          // Ignore storage failures
        }
      }

      router.push(`/s/${encodeURIComponent(res.id)}`);
    } catch (err) {
      if (err instanceof ApiError) {
        if (err.code === "scanned_pdf") {
          setError({
            code: "scanned_pdf",
            message:
              err.message ||
              "This PDF looks scanned and contains no selectable text. Paste your résumé text instead.",
          });
        } else if (err.code === "too_large") {
          setError({
            code: "too_large",
            message:
              err.message ||
              "Your résumé exceeds the 3 MB / 10-page limit. Upload a shorter file or paste text.",
          });
        } else {
          setError({ code: err.code, message: err.message });
        }
      } else {
        setError({
          code: "network_error",
          message:
            "Could not create the session. Check that the voice server is awake and try again.",
        });
      }
      setSubmitting(false);
    }
  }

  async function handleSampleQuickStart() {
    if (sampleLoading) return;
    setSampleLoading(true);
    setError(null);
    try {
      const res = await createSampleSession();
      router.push(`/s/${encodeURIComponent(res.id)}`);
    } catch (err) {
      setError({
        code: err instanceof ApiError ? err.code : "network_error",
        message:
          err instanceof ApiError
            ? err.message
            : "Could not launch the sample interview. The server may still be waking up.",
      });
      setSampleLoading(false);
    }
  }

  return (
    <div className="space-y-8">
      <div className="flex flex-col md:flex-row md:items-end justify-between gap-4">
        <div>
          <h1 className="text-[32px] sm:text-[40px] font-semibold tracking-[-0.035em] leading-[1.05] text-[var(--ink)]">
            Set up your interview
          </h1>
          <p className="mt-2.5 text-[16px] text-[var(--muted-ink)] max-w-[60ch]">
            Add your résumé and the role you’re preparing for. Gyan builds a
            tailored topic plan before your microphone opens.
          </p>
        </div>

        <Button
          type="button"
          variant="secondary"
          onClick={handleSampleQuickStart}
          disabled={sampleLoading}
          className="h-10 rounded-[4px] px-4 text-[14px] font-medium self-start md:self-auto cursor-pointer"
        >
          {sampleLoading ? "Opening sample…" : "Try sample persona instead"}
        </Button>
      </div>

      {/* Trimmed-input notice from POST /api/sessions */}
      {trimmedNotice && (trimmedNotice.resume || trimmedNotice.jd) && (
        <div
          role="status"
          className="rounded-[6px] p-4 flex items-start gap-3 text-[14px]"
          style={{
            backgroundColor: "var(--status-partial-bg)",
            color: "var(--status-partial-fg)",
          }}
        >
          <Info className="size-4 mt-0.5 shrink-0" aria-hidden="true" />
          <div>
            <p className="font-semibold">Input trimmed for planning budget</p>
            <p className="mt-0.5 opacity-90">
              {trimmedNotice.resume && trimmedNotice.jd
                ? "Both your résumé and job description were trimmed to fit the planner’s token budget. Core recent experience and top requirements were kept."
                : trimmedNotice.resume
                  ? "Your résumé was trimmed to the first ~6,000 characters to fit the planner’s token budget."
                  : "Your job description was trimmed to the first ~3,500 characters to fit the planner’s token budget."}
            </p>
          </div>
        </div>
      )}

      {/* Error alert with actionable recovery */}
      {error && (
        <div
          role="alert"
          className="rounded-[6px] p-4 flex flex-col sm:flex-row sm:items-center justify-between gap-3 text-[14px]"
          style={{
            backgroundColor: "var(--status-miss-bg)",
            color: "var(--status-miss-fg)",
          }}
        >
          <div className="flex items-start gap-3">
            <AlertCircle className="size-4 mt-0.5 shrink-0" aria-hidden="true" />
            <div>
              <p className="font-semibold">
                {error.code === "scanned_pdf"
                  ? "Scanned PDF detected"
                  : error.code === "too_large"
                    ? "File too large"
                    : error.code === "capacity" ||
                        error.code === "daily_budget" ||
                        error.code === "rate_limited"
                      ? "Voice server busy"
                      : "Could not start planning"}
              </p>
              <p className="mt-0.5">{error.message}</p>
            </div>
          </div>
          {(error.code === "scanned_pdf" ||
            error.code === "too_large" ||
            error.code === "invalid_file") &&
            resumeTab === "upload" && (
              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={() => {
                  setResumeTab("paste");
                  setError(null);
                }}
                className="shrink-0 bg-[var(--bg)] text-[var(--ink)] border-current/25 cursor-pointer"
              >
                Switch to paste text
              </Button>
            )}
        </div>
      )}

      <form onSubmit={handleSubmit} className="space-y-8" noValidate>
        <div className="grid grid-cols-1 lg:grid-cols-12 gap-6">
          {/* Column 1: Résumé */}
          <section
            aria-labelledby="resume-section-heading"
            className="lg:col-span-6 rounded-[8px] bg-[var(--surface)] p-5 sm:p-6 space-y-4"
          >
            <div className="flex items-baseline justify-between gap-2">
              <h2
                id="resume-section-heading"
                className="text-[18px] font-semibold text-[var(--ink)]"
              >
                Your résumé
              </h2>
              <span
                id="resume-limits-hint"
                className="text-[13px] text-[var(--muted-ink)]"
              >
                PDF or DOCX · max 3 MB, 10 pages
              </span>
            </div>

            <Tabs
              value={resumeTab}
              onValueChange={(v) => {
                setResumeTab(v as "upload" | "paste");
                setError(null);
              }}
            >
              <TabsList className="grid w-full grid-cols-2 bg-[var(--bg)] p-1 rounded-[4px] h-10">
                <TabsTrigger
                  value="upload"
                  className="rounded-[3px] text-[14px] cursor-pointer"
                >
                  Upload file
                </TabsTrigger>
                <TabsTrigger
                  value="paste"
                  className="rounded-[3px] text-[14px] cursor-pointer"
                >
                  Paste text
                </TabsTrigger>
              </TabsList>

              <TabsContent value="upload" className="mt-4">
                <div
                  onDragOver={(e) => {
                    e.preventDefault();
                    setDragActive(true);
                  }}
                  onDragLeave={() => setDragActive(false)}
                  onDrop={handleDrop}
                  className={`rounded-[6px] border-2 border-dashed p-6 text-center transition-colors ${
                    dragActive
                      ? "border-[var(--brand-accent)] bg-[var(--surface-raised)]"
                      : "border-[var(--border)] bg-[var(--bg)]"
                  }`}
                >
                  <input
                    ref={fileInputRef}
                    id="resume-file-input"
                    type="file"
                    accept=".pdf,.docx,application/pdf,application/vnd.openxmlformats-officedocument.wordprocessingml.document"
                    aria-describedby="resume-limits-hint"
                    onChange={(e) =>
                      validateAndSetFile(e.target.files?.[0] ?? null)
                    }
                    className="sr-only"
                  />

                  {resumeFile ? (
                    <div className="flex items-center justify-between gap-3 rounded-[4px] bg-[var(--surface)] px-4 py-3 text-left">
                      <div className="flex items-center gap-3 min-w-0">
                        <FileText
                          className="size-5 shrink-0 text-[var(--brand-accent)]"
                          aria-hidden="true"
                        />
                        <div className="min-w-0">
                          <p className="text-[14px] font-medium text-[var(--ink)] truncate">
                            {resumeFile.name}
                          </p>
                          <p className="text-[13px] text-[var(--muted-ink)] tabular-nums">
                            {formatFileSize(resumeFile.size)}
                          </p>
                        </div>
                      </div>
                      <button
                        type="button"
                        onClick={() => {
                          setResumeFile(null);
                          if (fileInputRef.current) {
                            fileInputRef.current.value = "";
                          }
                        }}
                        aria-label="Remove uploaded résumé"
                        className="inline-flex size-8 items-center justify-center rounded-[4px] text-[var(--muted-ink)] hover:bg-[var(--surface-raised)] hover:text-[var(--ink)] cursor-pointer"
                      >
                        <X className="size-4" aria-hidden="true" />
                      </button>
                    </div>
                  ) : (
                    <div className="py-4 space-y-3">
                      <Upload
                        className="size-6 mx-auto text-[var(--muted-ink)]"
                        aria-hidden="true"
                      />
                      <div className="space-y-1">
                        <p className="text-[15px] font-medium text-[var(--ink)]">
                          Drop your PDF or DOCX résumé here
                        </p>
                        <p className="text-[13px] text-[var(--muted-ink)]">
                          Selectable text only (scanned image PDFs cannot be
                          parsed).
                        </p>
                      </div>
                      <Button
                        type="button"
                        variant="secondary"
                        onClick={() => fileInputRef.current?.click()}
                        className="h-10 rounded-[4px] px-4 text-[14px] cursor-pointer"
                      >
                        Choose file
                      </Button>
                    </div>
                  )}
                </div>
              </TabsContent>

              <TabsContent value="paste" className="mt-4 space-y-2">
                <label htmlFor="resume-paste-textarea" className="sr-only">
                  Paste résumé text
                </label>
                <Textarea
                  id="resume-paste-textarea"
                  value={resumeText}
                  onChange={(e) => setResumeText(e.target.value)}
                  placeholder="Paste your experience, projects, and key technical outcomes…"
                  rows={8}
                  aria-describedby="resume-paste-count"
                  className="bg-[var(--bg)] text-[15px] leading-[1.5] rounded-[4px] min-h-[196px]"
                />
                <div
                  id="resume-paste-count"
                  className="flex items-center justify-between text-[13px] text-[var(--muted-ink)] tabular-nums"
                >
                  <span>
                    {resumeText.length > 6000
                      ? "Past 6,000 characters — planner will trim excess text."
                      : "Contact details (email, phone) are redacted before planning."}
                  </span>
                  <span>{resumeText.length.toLocaleString()} chars</span>
                </div>
              </TabsContent>
            </Tabs>
          </section>

          {/* Column 2: Job Description */}
          <section
            aria-labelledby="jd-section-heading"
            className="lg:col-span-6 rounded-[8px] bg-[var(--surface)] p-5 sm:p-6 flex flex-col space-y-4"
          >
            <div className="flex items-baseline justify-between gap-2">
              <label
                id="jd-section-heading"
                htmlFor="jd-textarea"
                className="text-[18px] font-semibold text-[var(--ink)]"
              >
                Job description
              </label>
              <span className="text-[13px] text-[var(--muted-ink)] tabular-nums">
                {jdText.length.toLocaleString()} chars
              </span>
            </div>

            <Textarea
              id="jd-textarea"
              value={jdText}
              onChange={(e) => setJdText(e.target.value)}
              placeholder="Paste the role title, responsibilities, and must-have requirements…"
              rows={10}
              aria-describedby="jd-hint"
              className="flex-1 bg-[var(--bg)] text-[15px] leading-[1.5] rounded-[4px] min-h-[244px]"
            />

            <p id="jd-hint" className="text-[13px] text-[var(--muted-ink)]">
              {jdText.length > 3500
                ? "Past 3,500 characters — planner will keep the top requirements and trim the rest."
                : "Gyan extracts up to 8 concrete requirements and maps them against your résumé."}
            </p>
          </section>
        </div>

        {/* Preferences row: duration + focus chips */}
        <section
          aria-labelledby="prefs-heading"
          className="rounded-[8px] bg-[var(--surface)] p-5 sm:p-6 grid grid-cols-1 lg:grid-cols-12 gap-6"
        >
          <div className="lg:col-span-5 space-y-3">
            <h2
              id="prefs-heading"
              className="text-[16px] font-semibold text-[var(--ink)]"
            >
              Interview length
            </h2>
            <p className="text-[14px] text-[var(--muted-ink)]">
              8 minutes gives room for 3–4 deep topics. 3 minutes is a quick
              demo check.
            </p>
            <div
              role="group"
              aria-label="Interview duration"
              className="grid grid-cols-4 gap-2 pt-1"
            >
              {([3, 5, 8, 10] as const).map((mins) => {
                const selected = duration === mins;
                return (
                  <button
                    key={mins}
                    type="button"
                    onClick={() => setDuration(mins)}
                    aria-pressed={selected}
                    className={`h-11 rounded-[4px] text-[15px] font-medium tabular-nums transition-colors cursor-pointer ${
                      selected
                        ? "bg-[var(--brand-accent)] text-[var(--brand-accent-ink)] font-semibold"
                        : "bg-[var(--bg)] text-[var(--ink)] hover:bg-[var(--surface-raised)]"
                    }`}
                  >
                    {mins} min
                  </button>
                );
              })}
            </div>
          </div>

          <div className="lg:col-span-7 space-y-3">
            <h3 className="text-[16px] font-semibold text-[var(--ink)]">
              Focus areas{" "}
              <span className="font-normal text-[14px] text-[var(--muted-ink)]">
                (optional)
              </span>
            </h3>
            <p className="text-[14px] text-[var(--muted-ink)]">
              Select topics you want the interviewer to spend extra follow-ups
              on.
            </p>
            <div
              role="group"
              aria-label="Interview focus areas"
              className="flex flex-wrap gap-2 pt-1"
            >
              {FOCUS_OPTIONS.map((chip) => {
                const active = focus.includes(chip);
                return (
                  <button
                    key={chip}
                    type="button"
                    onClick={() => toggleFocus(chip)}
                    aria-pressed={active}
                    className={`h-9 rounded-[4px] px-3.5 text-[14px] font-medium transition-colors cursor-pointer ${
                      active
                        ? "bg-[var(--ink)] text-[var(--bg)]"
                        : "bg-[var(--bg)] text-[var(--ink)] hover:bg-[var(--surface-raised)]"
                    }`}
                  >
                    {chip}
                  </button>
                );
              })}
            </div>
          </div>
        </section>

        {/* Split Data Consent Notice & UNTICKED Checkbox (M9) */}
        <section
          aria-labelledby="data-consent-heading"
          className="rounded-[8px] bg-[var(--surface)] p-5 sm:p-6 space-y-4"
        >
          <h2
            id="data-consent-heading"
            className="text-[18px] font-semibold text-[var(--ink)]"
          >
            Where your data goes
          </h2>

          <div className="grid grid-cols-1 md:grid-cols-3 gap-4 text-[14px] leading-[1.5]">
            <div className="rounded-[6px] bg-[var(--bg)] p-4">
              <p className="font-semibold text-[var(--ink)]">Gnani</p>
              <p className="mt-1 text-[var(--muted-ink)]">
                Handles live speech recognition, voice synthesis, and the live
                interviewer model. Audio streams in real time only.
              </p>
            </div>
            <div className="rounded-[6px] bg-[var(--bg)] p-4">
              <p className="font-semibold text-[var(--ink)]">Groq</p>
              <p className="mt-1 text-[var(--muted-ink)]">
                Receives your redacted résumé and JD text to build the interview
                plan, generate JD-fit feedback, and serve as live failover.
              </p>
            </div>
            <div className="rounded-[6px] bg-[var(--bg)] p-4">
              <p className="font-semibold text-[var(--ink)]">
                Storage & deletion
              </p>
              <p className="mt-1 text-[var(--muted-ink)]">
                Text is saved for 30 days under this browser’s random owner key
                and can be deleted anytime. <strong>No raw audio is stored.</strong>
              </p>
            </div>
          </div>

          <div className="pt-2 flex items-start gap-3">
            <Checkbox
              id="data-consent-checkbox"
              checked={dataConsent}
              onCheckedChange={(checked) => setDataConsent(checked === true)}
              aria-describedby="consent-gate-hint"
              className="mt-1 size-5 rounded-[3px] border-[var(--muted-ink)] data-[state=checked]:bg-[var(--brand-accent)] data-[state=checked]:border-[var(--brand-accent)] data-[state=checked]:text-[var(--brand-accent-ink)] cursor-pointer"
            />
            <label
              htmlFor="data-consent-checkbox"
              className="text-[15px] leading-[1.5] text-[var(--ink)] cursor-pointer select-none"
            >
              I understand that I will speak with an AI interviewer, that my
              résumé, job description, and transcript text are processed by
              Gnani and Groq and kept for 30 days (deletable anytime), and that
              no raw audio is stored.
            </label>
          </div>

          <div className="pt-2 flex flex-col sm:flex-row sm:items-center justify-between gap-4">
            <p
              id="consent-gate-hint"
              className="text-[13px] text-[var(--muted-ink)]"
            >
              {!dataConsent
                ? "Tick the consent box above to unlock planning. Nothing is sent before you submit."
                : !hasResume || !hasJd
                  ? "Add both your résumé and job description to continue."
                  : "Ready to build your tailored interview plan."}
            </p>

            <button
              type="submit"
              disabled={!canSubmit}
              className="inline-flex h-12 min-w-[230px] items-center justify-center gap-2 rounded-[4px] bg-[var(--brand-accent)] px-6 text-[16px] font-semibold text-[var(--brand-accent-ink)] transition-colors hover:bg-[var(--brand-accent-hover)] disabled:opacity-45 disabled:cursor-not-allowed cursor-pointer"
            >
              <span>
                {submitting ? "Creating session…" : "Build my interview plan"}
              </span>
              <ArrowRight className="size-4 shrink-0" aria-hidden="true" />
            </button>
          </div>
        </section>
      </form>
    </div>
  );
}
