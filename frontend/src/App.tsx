import { useEffect, useRef, useState, type KeyboardEvent } from "react";
import { FailurePanel } from "./components/FailurePanel";
import { ReviewPanel } from "./components/ReviewPanel";
import { RulesView } from "./components/RulesView";
import { StartScreen, type StartedRun } from "./components/StartScreen";
import { StatusStrip } from "./components/StatusStrip";
import { TranslationView } from "./components/TranslationView";
import { VerificationView } from "./components/VerificationView";
import { allowedActions, resultsAreCurrent, tallyCases } from "./lib/verdicts";
import { useRunSession } from "./useRunSession";

type TabKey = "translation" | "verification" | "rules";
const TABS: { key: TabKey; label: string }[] = [
  { key: "translation", label: "Translation" },
  { key: "verification", label: "Verification" },
  { key: "rules", label: "Rules" },
];

// The current run of THIS browser tab survives a reload (sessionStorage is per tab). The COBOL text is kept
// here because the API does not return the uploaded source.
const SESSION_KEY = "verishift.session.v1";

function loadSession(): StartedRun | null {
  try {
    const raw = window.sessionStorage.getItem(SESSION_KEY);
    const s = raw ? JSON.parse(raw) : null;
    return s && typeof s.runId === "string" ? s : null;
  } catch {
    return null;
  }
}

export default function App() {
  const [session, setSession] = useState<StartedRun | null>(loadSession);
  const [tab, setTab] = useState<TabKey>("translation");
  const [reviewOpen, setReviewOpen] = useState(false);
  const tabRefs = useRef<Record<TabKey, HTMLButtonElement | null>>({ translation: null, verification: null, rules: null });

  const s = useRunSession(session?.runId ?? null);
  const run = s.run;
  const actions = allowedActions(run);
  // Results are evidence only for the attempt the run currently reports (never a stale version or attempt).
  const results = resultsAreCurrent(s.results, run) ? s.results : null;
  const tally = results ? tallyCases(results.cases) : null;

  useEffect(() => {
    if (session) window.sessionStorage.setItem(SESSION_KEY, JSON.stringify(session));
    else window.sessionStorage.removeItem(SESSION_KEY);
  }, [session]);

  // Unsaved edits are never lost silently: the browser asks before leaving the page.
  useEffect(() => {
    if (!s.editor.dirty) return;
    const warn = (e: BeforeUnloadEvent) => { e.preventDefault(); e.returnValue = ""; };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [s.editor.dirty]);

  function newRun() {
    if (s.editor.dirty && !window.confirm("Your Python edits are not saved. Start a new run and discard them?")) return;
    setSession(null);
    setTab("translation");
  }

  function onTabKey(e: KeyboardEvent<HTMLDivElement>) {
    if (e.key !== "ArrowRight" && e.key !== "ArrowLeft") return;
    const i = TABS.findIndex((t) => t.key === tab);
    const next = TABS[(i + (e.key === "ArrowRight" ? 1 : TABS.length - 1)) % TABS.length].key;
    setTab(next);
    tabRefs.current[next]?.focus();
  }

  if (!session) {
    return (
      <div className="app">
        <header className="app-header">
          <span className="brand">VeriShift</span>
        </header>
        <StartScreen onStarted={(r) => { setSession(r); setTab("translation"); }} />
      </div>
    );
  }

  return (
    <div className="app">
      <header className="app-header">
        <span className="brand">VeriShift</span>
        <span className="run-id">
          <span className="muted small">Run</span>
          <code className="mono">{session.runId}</code>
          <button className="btn subtle small" onClick={() => void navigator.clipboard?.writeText(session.runId)}
            aria-label="Copy run ID">Copy</button>
        </span>
        <span className="spacer" />
        <button className="btn" onClick={newRun}>New run</button>
      </header>

      <StatusStrip run={run} tally={tally} onOpenReview={() => setReviewOpen(true)} />

      {(s.connectionError || s.actionError) && (
        <div className="alerts">
          {s.connectionError && <div className="alert tone-invalid" role="alert">{s.connectionError}</div>}
          {s.actionError && (
            <div className="alert tone-invalid" role="alert">
              {s.actionError}
              <button className="btn subtle small" onClick={s.clearActionError}>Dismiss</button>
            </div>
          )}
        </div>
      )}

      <div className="workspace">
        <main className="main">
          {run && (
            <FailurePanel run={run} busy={s.busy !== null} onRetry={() => void s.retry()}
              onEdit={() => setTab("translation")} />
          )}

          <div className="tabs" role="tablist" aria-label="Workspace" onKeyDown={onTabKey}>
            {TABS.map((t) => (
              <button key={t.key} role="tab" id={`tab-${t.key}`} aria-controls={`panel-${t.key}`}
                aria-selected={tab === t.key} tabIndex={tab === t.key ? 0 : -1}
                ref={(el) => { tabRefs.current[t.key] = el; }}
                className={`tab${tab === t.key ? " active" : ""}`} onClick={() => setTab(t.key)}>
                {t.label}
                {t.key === "translation" && s.editor.dirty && <span className="tab-dot" aria-label="unsaved changes" />}
                {t.key === "verification" && results && <span className="tab-count">{results.cases.length}</span>}
                {t.key === "rules" && s.rules.length > 0 && <span className="tab-count">{s.rules.length}</span>}
              </button>
            ))}
          </div>

          <div role="tabpanel" id={`panel-${tab}`} aria-labelledby={`tab-${tab}`} className="tabpanel">
            {tab === "translation" && (
              <TranslationView
                run={run}
                cobolName={session.cobolName}
                cobolText={session.cobolText}
                editor={s.editor}
                canEdit={actions.canEdit}
                busy={s.busy === "save"}
                newerOnServer={s.newerOnServer}
                conflict={s.conflict}
                onChange={s.setText}
                onDiscard={s.discard}
                onSave={() => void s.save()}
                onResolveConflict={(c) => void s.resolveConflict(c)}
              />
            )}
            {tab === "verification" && <VerificationView run={run} results={results} />}
            {tab === "rules" && <RulesView rules={s.rules} />}
          </div>
        </main>

        <ReviewPanel run={run} tally={tally} busy={s.busy} open={reviewOpen}
          onClose={() => setReviewOpen(false)} onReview={s.review} />
        {reviewOpen && <div className="scrim" onClick={() => setReviewOpen(false)} aria-hidden="true" />}
      </div>
    </div>
  );
}
