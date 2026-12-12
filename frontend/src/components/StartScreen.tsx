import { useState } from "react";
import { createProject, startRun, uploadFile } from "../api";
import { errorText } from "../useRunSession";

export interface StartedRun {
  runId: string;
  cobolName: string;
  cobolText: string;
}

const ACCEPTED = /\.(cob|cbl)$/i;

export function StartScreen({ onStarted }: { onStarted: (run: StartedRun) => void }) {
  const [projectName, setProjectName] = useState("Payroll Modernization");
  const [file, setFile] = useState<File | null>(null);
  const [text, setText] = useState("");
  const [dragging, setDragging] = useState(false);
  const [starting, setStarting] = useState(false);
  const [error, setError] = useState("");

  async function choose(f: File | null) {
    setError("");
    if (f && !ACCEPTED.test(f.name)) {
      setFile(null);
      setText("");
      setError("Choose a COBOL source file with a .cob or .cbl extension.");
      return;
    }
    setFile(f);
    setText(f ? await f.text() : "");
  }

  async function start() {
    if (!file) return;
    setStarting(true);
    setError("");
    try {
      const proj = await createProject(projectName.trim() || "VeriShift Project");
      await uploadFile(proj.id, "cobol_source", file);
      const created = await startRun(proj.id);
      onStarted({ runId: created.run_id, cobolName: file.name, cobolText: text });
    } catch (err) {
      setError(errorText(err));
      setStarting(false);
    }
  }

  const lines = text ? text.split(/\r?\n/).length : 0;

  return (
    <div className="start">
      <section className="start-card" aria-labelledby="start-title">
        <h1 id="start-title">Start a verification run</h1>
        <p className="muted">
          VeriShift translates a COBOL program to Python, runs both on the same generated inputs and compares their
          outputs case by case.
        </p>

        <label className="field">
          <span className="field-label">Project name</span>
          <input type="text" value={projectName} onChange={(e) => setProjectName(e.target.value)} />
        </label>

        <div className="field">
          <span className="field-label" id="cobol-label">COBOL source</span>
          <label
            className={`dropzone${dragging ? " dragging" : ""}${file ? " has-file" : ""}`}
            onDragOver={(e) => { e.preventDefault(); setDragging(true); }}
            onDragLeave={() => setDragging(false)}
            onDrop={(e) => { e.preventDefault(); setDragging(false); void choose(e.dataTransfer.files?.[0] ?? null); }}
          >
            <input type="file" accept=".cob,.cbl" aria-labelledby="cobol-label" className="visually-hidden"
              onChange={(e) => void choose(e.target.files?.[0] ?? null)} />
            {file ? (
              <span className="file-meta">
                <span className="mono">{file.name}</span>
                <span className="muted">{file.size.toLocaleString()} bytes · {lines} lines · click to change</span>
              </span>
            ) : (
              <span className="muted">Drop a .cob or .cbl file here, or click to choose one</span>
            )}
          </label>
        </div>

        {error && <div className="alert tone-invalid" role="alert">{error}</div>}

        <div className="start-actions">
          <button className="btn primary" onClick={() => void start()} disabled={!file || starting}>
            {starting ? "Starting…" : "Translate & verify"}
          </button>
        </div>
      </section>
    </div>
  );
}
