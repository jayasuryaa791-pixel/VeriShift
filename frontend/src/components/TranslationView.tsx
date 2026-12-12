import { useRef } from "react";
import { isActive, isFinalStatus, retryReasonText, runStatusText } from "../lib/verdicts";
import type { RunStatusResponse } from "../types";
import type { Conflict, EditorState } from "../useRunSession";

interface Props {
  run: RunStatusResponse | null;
  cobolName: string;
  cobolText: string;
  editor: EditorState;
  canEdit: boolean;
  busy: boolean;
  newerOnServer: number | null;
  conflict: Conflict | null;
  onChange: (text: string) => void;
  onDiscard: () => void;
  onSave: () => void;
  onResolveConflict: (choice: "load" | "keep") => void;
}

function lineCount(text: string): number {
  return Math.max(1, text.split("\n").length);
}

function editHint(run: RunStatusResponse | null, canEdit: boolean): string {
  if (!run || canEdit) return "";
  if (isActive(run)) return "Editing is disabled while the run is being translated or verified.";
  if (isFinalStatus(run.status)) return `This run is ${runStatusText(run.status).toLowerCase()}; it can no longer be edited.`;
  if (run.retry_blocked_reason === "reference_invalid" || run.retry_blocked_reason === "stored_inputs_corrupted"
    || run.retry_blocked_reason === "stored_reference_corrupted") {
    return `Editing the Python cannot fix this run: ${retryReasonText(run.retry_blocked_reason)}.`;
  }
  return "Editing is not available for this run right now.";
}

export function TranslationView(p: Props) {
  const gutterRef = useRef<HTMLDivElement>(null);
  const loading = !p.editor.baseVersion && p.run && isActive(p.run);
  const hint = editHint(p.run, p.canEdit);

  function discard() {
    if (window.confirm(`Discard your unsaved edits and restore v${p.editor.baseVersion}?`)) p.onDiscard();
  }

  return (
    <div className="split">
      <section className="pane" aria-labelledby="cobol-title">
        <header className="pane-header">
          <div>
            <h2 id="cobol-title">COBOL reference</h2>
            <span className="muted small">{p.cobolName ? <span className="mono">{p.cobolName}</span> : "Original program"} · read-only</span>
          </div>
        </header>
        {p.cobolText ? (
          <ol className="code code-lines" aria-label="COBOL source">
            {p.cobolText.replace(/\r\n/g, "\n").split("\n").map((line, i) => (
              <li key={i}><span className="ln" aria-hidden="true">{i + 1}</span><span className="src">{line || " "}</span></li>
            ))}
          </ol>
        ) : (
          <div className="empty">
            The COBOL source is shown in the browser session that uploaded it. The API does not return it later.
          </div>
        )}
      </section>

      <section className="pane" aria-labelledby="python-title">
        <header className="pane-header">
          <div>
            <h2 id="python-title">
              Python translation <span className="chip mono">v{p.editor.baseVersion ?? "–"}</span>
            </h2>
            {p.editor.dirty ? (
              <span className="unsaved small"><span className="dot" aria-hidden="true" />Unsaved changes</span>
            ) : (
              <span className="muted small">{p.canEdit ? "Editable" : "Read-only"}</span>
            )}
          </div>
          <div className="pane-actions">
            <button className="btn subtle" onClick={discard} disabled={!p.editor.dirty || p.busy}>Discard</button>
            <button className="btn primary" onClick={p.onSave} disabled={!p.canEdit || !p.editor.dirty || p.busy}
              title={p.canEdit ? "Save as a new version and verify it against the same COBOL and inputs" : hint}>
              {p.busy ? "Saving…" : "Save & re-verify"}
            </button>
          </div>
        </header>

        {hint && <div className="pane-note muted small">{hint}</div>}
        {p.newerOnServer !== null && (
          <div className="alert tone-warning" role="status">
            Version v{p.newerOnServer} exists on the server. Your unsaved edits are still based on v{p.editor.baseVersion}.
          </div>
        )}
        {p.conflict && (
          <div className="alert tone-warning" role="alert">
            <p>
              <strong>Not saved.</strong> {p.conflict.message}. Someone saved
              {p.conflict.latestVersion ? ` v${p.conflict.latestVersion}` : " a newer version"} after you started editing.
            </p>
            <div className="alert-actions">
              <button className="btn" onClick={() => p.onResolveConflict("load")}>
                Load {p.conflict.latestVersion ? `v${p.conflict.latestVersion}` : "latest"} — discards my edits
              </button>
              <button className="btn subtle" onClick={() => p.onResolveConflict("keep")}>
                Keep my edits (not saved)
              </button>
            </div>
          </div>
        )}

        {loading ? (
          <div className="empty">Translating COBOL to Python…</div>
        ) : (
          <div className={`editor${p.canEdit ? "" : " readonly"}`}>
            <div className="gutter" ref={gutterRef} aria-hidden="true">
              {Array.from({ length: lineCount(p.editor.text) }, (_, i) => <span key={i}>{i + 1}</span>)}
            </div>
            <textarea
              aria-labelledby="python-title"
              spellCheck={false}
              wrap="off"
              value={p.editor.text}
              readOnly={!p.canEdit}
              onChange={(e) => p.onChange(e.target.value)}
              onScroll={(e) => { if (gutterRef.current) gutterRef.current.scrollTop = e.currentTarget.scrollTop; }}
            />
          </div>
        )}
      </section>
    </div>
  );
}
