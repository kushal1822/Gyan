# Gyan

Gyan is a spoken AI mock-interview practice product that conducts résumé- and job-description-grounded voice interviews and produces quote-verified feedback.

## Voice & Turn-Taking

**Turn**:
One complete speaking contribution by either the interviewer or the candidate within an interview session.
_Avoid_: Message, utterance, segment

**Segment**:
A single speech-recognition transcript fragment emitted when the candidate pauses; several segments may merge into one candidate turn.
_Avoid_: Turn, answer, chunk

**Generation**:
A monotonically increasing identifier assigned to each interviewer spoken reply so outdated audio can be discarded cleanly on interruption.
_Avoid_: Audio ID, stream ID, turn version

**Gate** (End-of-Turn Gate):
The quiet-time threshold that must pass after candidate speech before an interviewer reply becomes audible, adjusted by question type, answer progress, and unfinished endings.
_Avoid_: Timeout, silence timer, debounce

**Commit**:
An explicit candidate signal (Done button or Space) that ends the current answer immediately instead of waiting for silence detection.
_Avoid_: Submit, send, flush

**Barge-In**:
A candidate interrupting the interviewer mid-reply, stopping remaining audio and truncating the interviewer turn to what was actually heard.
_Avoid_: Cut-in, override, cancel

**Spoken Text**:
The portion of an interviewer turn that actually played audibly before completion or barge-in, and the only version kept in conversation history.
_Avoid_: Generated text, full reply

**Echo Mode**:
The audio operating mode (`headset` or `speakers`) selected during preflight to decide whether hands-free barge-in is enabled or the microphone is muted during interviewer playback.
_Avoid_: Mic mode, audio profile

## Session Control & Durability

**Epoch**:
A strictly increasing connection number for a session used to fence out stale tabs or sockets and reject outdated writes after a reconnect.
_Avoid_: Session version, tab ID, token

**Conductor**:
The deterministic rule engine that owns interview clocks, topic transitions, follow-up limits, and resume behaviour, overriding advisory model tags when rules apply.
_Avoid_: Orchestrator agent, router, planner

**Probe**:
A targeted follow-up question on the current topic aimed at eliciting a missing check such as personal ownership, technical mechanism, result, or trade-off judgement.
_Avoid_: Follow-up prompt, drill-down

**Control Tag**:
A leading advisory directive emitted by the live interviewer model (probe, move to next topic, or wrap up) that is stripped before speech synthesis and validated against conductor rules.
_Avoid_: Tool call, function call, command

## Rubric & Assessment

**Plan**:
The structured interview blueprint created from a résumé and job description before the call, containing requirements, an evidence map, ordered topics, opening questions, and recognition keyterms.
_Avoid_: Script, agenda, prompt

**Requirement**:
A concrete job skill or responsibility extracted verbatim from the job description and tracked across planning, interviewing, and feedback.
_Avoid_: Competency, criterion, skill tag

**Coverage**:
Whether a requirement was actually asked during the interview via a delivered opening question or verified candidate evidence.
_Avoid_: Completion, score

**Check**:
One of four binary evidence tests evaluated per requirement: personal actions (`own_actions`), technical mechanism (`mechanism`), measurable outcome (`result`), and trade-off reasoning (`judgement`).
_Avoid_: Sub-score, rubric item

**Verified Quote**:
A verbatim substring from a candidate turn confirmed to exist in the stored transcript without dropping a nearby negation.
_Avoid_: Citation, snippet, paraphrase

**Practice Level**:
A 1–4 coaching rating calculated strictly from the number of verified checks met on an assessed requirement, never a hiring decision or 0–100 score.
_Avoid_: Grade, score, rating out of 100

**Not Assessed**:
The explicit outcome assigned to any requirement that was never asked or had too little candidate speech to judge fairly, excluded from gaps and penalties.
_Avoid_: Failed, zero, missing

## Identity & Privacy

**Owner Key**:
A browser-held secret created once without sign-up that proves ownership of a person's sessions and history.
_Avoid_: Account, user ID, session cookie

**Split Consent**:
The two-stage consent boundary separating permission to process uploaded résumé and job-description text from disclosure and recording consent before activating the microphone.
_Avoid_: Terms checkbox, opt-in

**Quota Ledger**:
The durable per-day provider accounting that enforces free-tier request, token, and speech caps and reserves capacity for live demos.
_Avoid_: Rate limiter, counter
