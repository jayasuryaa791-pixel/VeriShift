import { useEffect, useState } from "react";
import {
  ApiError,
  createProject,
  DEMO_FIXTURES,
  getCode,
  getReportUrl,
  getResults,
  getRules,
  getRun,
  startRun,
  submitReview,
  subscribeRunEvents,
  updateCode,
  uploadFile,
} from "./api";
import type {
  RuleItem,
  RunStatusResponse,
  ScanFindingItem,
  TestComparisonItem,
} from "./types";

type TabKey = "source" | "findings" | "translation" | "tests" | "review";

export default function App() {
  const [fixtureMode, setFixtureMode] = useState<boolean>(true);
  const [projectName, setProjectName] = useState<string>("Payroll Modernization");
  const [projectId, setProjectId] = useState<string>("proj_demo_01");
  const [cobolFile, setCobolFile] = useState<File | null>(null);
  const [cobolSource, setCobolSource] = useState<string>(DEMO_FIXTURES.cobolSource);

  const [run, setRun] = useState<RunStatusResponse>({
    run_id: "run_demo_01",
    project_id: "proj_demo_01",
    mode: "verishift",
    status: "awaiting_review",
    stage: "comparing",
    verdict_counts: { MATCH: 1, MISMATCH: 1 },
    code_version: 1,
    errors: [],
  });

  const [activeTab, setActiveTab] = useState<TabKey>("tests");
  const [findings, setFindings] = useState<ScanFindingItem[]>(DEMO_FIXTURES.findings);
  const [rules, setRules] = useState<RuleItem[]>(DEMO_FIXTURES.rules);
  const [pythonSource, setPythonSource] = useState<string>(DEMO_FIXTURES.pythonSource);
  const [codeVersion, setCodeVersion] = useState<number>(1);
  const [tests, setTests] = useState<TestComparisonItem[]>(DEMO_FIXTURES.tests);

  const [decision, setDecision] = useState<"accept" | "reject">("accept");
  const [comment, setComment] = useState<string>("");
  const [ackUnknown, setAckUnknown] = useState<boolean>(false);
  const [banner, setBanner] = useState<string>(
    "Ready in Fixture Demo Mode. Toggle Live API when backend is up."
  );
  const [errorBanner, setErrorBanner] = useState<string>("");

  useEffect(() => {
    if (fixtureMode || !run.run_id || run.run_id.startsWith("run_demo")) {
      return;
    }
    const unsubscribe = subscribeRunEvents(run.run_id, async (stage) => {
      setBanner(`Pipeline stage: ${stage}`);
      try {
        const latest = await getRun(run.run_id);
        setRun(latest);
        if (latest.status === "awaiting_review" || latest.status === "completed") {
          const [rulesData, codeData, resultsData] = await Promise.all([
            getRules(run.run_id).catch(() => ({ findings: [], rules: [] })),
            getCode(run.run_id).catch(() => ({ version: 1, source: pythonSource })),
            getResults(run.run_id).catch(() => []),
          ]);
          if (rulesData.findings.length > 0) setFindings(rulesData.findings);
          if (rulesData.rules.length > 0) setRules(rulesData.rules);
          if (codeData.source) {
            setPythonSource(codeData.source);
            setCodeVersion(codeData.version);
          }
          if (resultsData.length > 0) setTests(resultsData);
        }
      } catch {
        // Ignore transient polling errors
      }
    });
    return unsubscribe;
  }, [fixtureMode, run.run_id, pythonSource]);

  function handleError(err: unknown) {
    if (err instanceof ApiError) {
      setErrorBanner(`[${err.code} / HTTP ${err.status}] ${err.message}`);
    } else if (err instanceof Error) {
      setErrorBanner(err.message);
    } else {
      setErrorBanner("Unexpected error occurred.");
    }
  }

  async function handleFileSelect(file: File | null) {
    setCobolFile(file);
    if (!file) return;
    const text = await file.text();
    setCobolSource(text);
    setBanner(`Loaded ${file.name} (${file.size} bytes).`);
  }

  async function handleStartRun() {
    setErrorBanner("");
    if (fixtureMode) {
      setRun((prev) => ({ ...prev, status: "awaiting_review", stage: "comparing" }));
      setBanner("Loaded fixture run results (MATCH: 1, MISMATCH: 1).");
      return;
    }
    try {
      const proj = await createProject(projectName.trim() || "VeriShift Project");
      setProjectId(proj.id);
      if (cobolFile) {
        await uploadFile(proj.id, "cobol_source", cobolFile);
      }
      const created = await startRun(proj.id, "verishift");
      setRun(created);
      setBanner(`Started run ${created.run_id} (${created.status}).`);
    } catch (err) {
      handleError(err);
    }
  }

  async function handleSaveCode() {
    setErrorBanner("");
    if (fixtureMode) {
      const nextVersion = codeVersion + 1;
      setCodeVersion(nextVersion);
      setRun((prev) => ({
        ...prev,
        code_version: nextVersion,
        status: "awaiting_review",
      }));
      setBanner(`Saved local candidate as code version v${nextVersion} (fixture mode).`);
      return;
    }
    try {
      const res = await updateCode(run.run_id, codeVersion, pythonSource);
      setCodeVersion(res.version);
      setRun((prev) => ({
        ...prev,
        code_version: res.version,
        status: res.verification_run_status,
      }));
      setBanner(
        `Saved code version v${res.version}; re-verification status: ${res.verification_run_status}.`
      );
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        setErrorBanner(
          "Conflict (409): Code version changed on server. Reloading latest version."
        );
        const latest = await getCode(run.run_id);
        setCodeVersion(latest.version);
        setPythonSource(latest.source);
      } else {
        handleError(err);
      }
    }
  }

  async function handleSubmitReview() {
    setErrorBanner("");
    if (decision === "reject" && !comment.trim()) {
      setErrorBanner(
        "A non-empty review comment is required when rejecting a translation."
      );
      return;
    }
    const flags = ackUnknown ? ["UNKNOWN_FINDINGS_ACK"] : [];
    if (fixtureMode) {
      const nextStatus = decision === "accept" ? "accepted" : "rejected";
      setRun((prev) => ({ ...prev, status: nextStatus }));
      setBanner(
        `Review recorded in fixture mode: ${nextStatus.toUpperCase()} (code v${codeVersion}).`
      );
      return;
    }
    try {
      const res = await submitReview(run.run_id, {
        decision,
        code_version: codeVersion,
        comment: comment.trim(),
        acknowledged_flags: flags,
      });
      setRun((prev) => ({ ...prev, status: res.status }));
      setBanner(`Review submitted (${res.review_id}) -> status: ${res.status}.`);
    } catch (err) {
      handleError(err);
    }
  }

  const mismatchCount = tests.filter((t) => t.verdict !== "MATCH").length;

  return (
    <main className="workbench">
      <header className="topbar">
        <div>
          <small className="eyebrow">VERIFICATION-FIRST MODERNIZATION</small>
          <h1>VeriShift Workbench</h1>
        </div>
        <label className="toggle">
          <input
            type="checkbox"
            checked={fixtureMode}
            onChange={(e) => setFixtureMode(e.target.checked)}
          />
          <span>Fixture Demo Mode</span>
        </label>
      </header>

      <section className="panel run-bar">
        <div className="field">
          <label htmlFor="proj-name">Project</label>
          <input
            id="proj-name"
            type="text"
            value={projectName}
            onChange={(e) => setProjectName(e.target.value)}
          />
        </div>
        <div className="field">
          <label htmlFor="cobol-upload">COBOL Source (.cob / .cbl)</label>
          <input
            id="cobol-upload"
            type="file"
            accept=".cob,.cbl"
            onChange={(e) => handleFileSelect(e.target.files?.[0] ?? null)}
          />
        </div>
        <button className="primary" onClick={handleStartRun}>
          Start Run
        </button>
        <div className="run-meta">
          <span>
            Run: <strong>{run.run_id}</strong>
          </span>
          <span>
            Status: <strong className="badge">{run.status}</strong>
          </span>
          <span>Code v{codeVersion}</span>
          <span>
            Mismatches: <strong>{mismatchCount}</strong>
          </span>
        </div>
      </section>

      {banner && <div className="banner info">{banner}</div>}
      {errorBanner && <div className="banner error">{errorBanner}</div>}

      <nav className="tabs" aria-label="Workbench views">
        <button
          className={activeTab === "source" ? "active" : ""}
          onClick={() => setActiveTab("source")}
        >
          Source
        </button>
        <button
          className={activeTab === "findings" ? "active" : ""}
          onClick={() => setActiveTab("findings")}
        >
          Scan & Rules ({findings.length})
        </button>
        <button
          className={activeTab === "translation" ? "active" : ""}
          onClick={() => setActiveTab("translation")}
        >
          Python Translation (v{codeVersion})
        </button>
        <button
          className={activeTab === "tests" ? "active" : ""}
          onClick={() => setActiveTab("tests")}
        >
          Tests & Mismatches ({tests.length})
        </button>
        <button
          className={activeTab === "review" ? "active" : ""}
          onClick={() => setActiveTab("review")}
        >
          Review & Report
        </button>
      </nav>

      {activeTab === "source" && (
        <section className="panel">
          <h2>COBOL Source View</h2>
          <p className="muted">Project ID: {projectId}</p>
          <pre className="code-block">{cobolSource}</pre>
        </section>
      )}

      {activeTab === "findings" && (
        <section className="panel">
          <h2>Scan Findings</h2>
          <table className="data-table">
            <thead>
              <tr>
                <th>Line</th>
                <th>Status</th>
                <th>Statement</th>
                <th>Reason</th>
              </tr>
            </thead>
            <tbody>
              {findings.map((f, idx) => (
                <tr key={`${f.line}-${idx}`}>
                  <td>{f.line}</td>
                  <td>
                    <span className={`pill ${f.status.toLowerCase()}`}>
                      {f.status}
                    </span>
                  </td>
                  <td>
                    <code>{f.statement}</code>
                  </td>
                  <td>{f.reason}</td>
                </tr>
              ))}
            </tbody>
          </table>

          <h3>Extracted Business Rules</h3>
          <ul className="rule-list">
            {rules.map((r) => (
              <li key={r.id}>
                <strong>{r.id}:</strong> {r.description}
                {r.assumptions.length > 0 && (
                  <div className="muted">
                    Assumptions: {r.assumptions.join("; ")}
                  </div>
                )}
              </li>
            ))}
          </ul>
        </section>
      )}

      {activeTab === "translation" && (
        <section className="panel">
          <div className="panel-header">
            <h2>Python Translation (Version {codeVersion})</h2>
            <button className="primary" onClick={handleSaveCode}>
              Save & Re-Verify
            </button>
          </div>
          <textarea
            className="editor"
            rows={16}
            value={pythonSource}
            onChange={(e) => setPythonSource(e.target.value)}
          />
        </section>
      )}

      {activeTab === "tests" && (
        <section className="panel">
          <h2>Test Cases & Differential Comparison</h2>
          <div className="test-grid">
            {tests.map((t) => (
              <article
                key={t.case_id}
                className={`test-card ${
                  t.verdict === "MATCH" ? "match" : "mismatch"
                }`}
              >
                <div className="test-head">
                  <strong>{t.case_id}</strong>
                  <span
                    className={`pill ${
                      t.verdict === "MATCH" ? "supported" : "unsupported"
                    }`}
                  >
                    {t.verdict}
                  </span>
                </div>
                <div className="muted">
                  stdin: <code>{JSON.stringify(t.stdin)}</code>
                </div>
                {t.differences.length > 0 && (
                  <ul className="diff-list">
                    {t.differences.map((d, i) => (
                      <li key={i}>{d}</li>
                    ))}
                  </ul>
                )}
                <div className="io-cols">
                  <div>
                    <strong>COBOL ({t.cobol?.status ?? "n/a"})</strong>
                    <pre>{t.cobol?.stdout ?? ""}</pre>
                  </div>
                  <div>
                    <strong>Python ({t.python?.status ?? "n/a"})</strong>
                    <pre>{t.python?.stdout ?? ""}</pre>
                  </div>
                </div>
              </article>
            ))}
          </div>
        </section>
      )}

      {activeTab === "review" && (
        <section className="panel">
          <h2>Human Verification Review</h2>
          <div className="review-form">
            <label>
              Decision:
              <select
                value={decision}
                onChange={(e) =>
                  setDecision(e.target.value as "accept" | "reject")
                }
              >
                <option value="accept">Accept translation</option>
                <option value="reject">Reject translation</option>
              </select>
            </label>
            <label className="checkbox-row">
              <input
                type="checkbox"
                checked={ackUnknown}
                onChange={(e) => setAckUnknown(e.target.checked)}
              />
              Acknowledge UNKNOWN / UNSUPPORTED findings and remaining mismatches
            </label>
            <label>
              Reviewer Comment{" "}
              {decision === "reject" ? "(required)" : "(optional)"}:
              <textarea
                rows={3}
                value={comment}
                onChange={(e) => setComment(e.target.value)}
                placeholder="Document rounding notes, mismatch reasons, or approval rationale..."
              />
            </label>
            <button className="primary" onClick={handleSubmitReview}>
              Submit Review
            </button>
          </div>

          <div className="report-links">
            <h3>Run Reports</h3>
            <a
              href={getReportUrl(run.run_id, "md")}
              target="_blank"
              rel="noreferrer"
            >
              Markdown
            </a>
            <a
              href={getReportUrl(run.run_id, "html")}
              target="_blank"
              rel="noreferrer"
            >
              HTML
            </a>
            <a
              href={getReportUrl(run.run_id, "json")}
              target="_blank"
              rel="noreferrer"
            >
              JSON
            </a>
          </div>
        </section>
      )}
    </main>
  );
}