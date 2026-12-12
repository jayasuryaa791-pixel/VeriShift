import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, getCode, getResults, getRules, getRun, submitReview, updateCode, verifyCodeVersion } from "./api";
import { codeKey, evidenceKey, isActive } from "./lib/verdicts";
import type { ResultsResponse, RuleItem, RunStatusResponse } from "./types";

const POLL_MS = 1500;

export interface EditorState {
  /** What the user sees and edits. Polling NEVER writes here while `dirty` is true. */
  text: string;
  /** Source of `baseVersion` as last loaded from the server (what Discard restores). */
  serverText: string;
  /** The code version the edit is based on (sent as base_version on save). */
  baseVersion: number | null;
  dirty: boolean;
}

export interface Conflict {
  latestVersion: number | null;
  message: string;
}

export type Busy = null | "save" | "retry" | "accept" | "reject";

export function errorText(err: unknown): string {
  if (err instanceof ApiError) return err.message;
  if (err instanceof Error) return err.message;
  return "Unexpected error.";
}

const EMPTY_EDITOR: EditorState = { text: "", serverText: "", baseVersion: null, dirty: false };

export function useRunSession(runId: string | null) {
  const [run, setRun] = useState<RunStatusResponse | null>(null);
  const [results, setResults] = useState<ResultsResponse | null>(null);
  const [rules, setRules] = useState<RuleItem[]>([]);
  const [editor, setEditor] = useState<EditorState>(EMPTY_EDITOR);
  const [newerOnServer, setNewerOnServer] = useState<number | null>(null);
  const [conflict, setConflict] = useState<Conflict | null>(null);
  const [connectionError, setConnectionError] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [busy, setBusy] = useState<Busy>(null);
  const [pollToken, setPollToken] = useState(0);

  const editorRef = useRef(editor);
  editorRef.current = editor;
  const runIdRef = useRef(runId);
  runIdRef.current = runId;
  const keys = useRef({ evidence: "", code: "" });

  // A new run: forget everything from the previous one.
  useEffect(() => {
    setRun(null);
    setResults(null);
    setRules([]);
    setEditor(EMPTY_EDITOR);
    setNewerOnServer(null);
    setConflict(null);
    setConnectionError(null);
    setActionError(null);
    keys.current = { evidence: "", code: "" };
  }, [runId]);

  /** Loads the latest code version. Replaces the editor only when it has no unsaved edits (or `force`). */
  const loadCode = useCallback(async (id: string, force = false) => {
    const code = await getCode(id);
    if (runIdRef.current !== id) return;
    const ed = editorRef.current;
    if (force || !ed.dirty) {
      setEditor({ text: code.source, serverText: code.source, baseVersion: code.version, dirty: false });
      setNewerOnServer(null);
    } else if (code.version !== ed.baseVersion) {
      setNewerOnServer(code.version); // keep the user's text; tell them a newer version exists
    } else {
      setEditor((e) => ({ ...e, serverText: code.source, dirty: e.text !== code.source }));
    }
  }, []);

  const loadEvidence = useCallback(async (id: string) => {
    const [res, rl] = await Promise.allSettled([getResults(id), getRules(id)]);
    if (runIdRef.current !== id) return;
    if (res.status === "fulfilled") setResults(res.value);
    if (rl.status === "fulfilled") setRules(rl.value);
  }, []);

  // Poll GET /runs/{id} only while the run or its current attempt is active. Code and results are refetched only
  // when their keys change (version, attempt, attempt status, stage), never on every poll.
  useEffect(() => {
    if (!runId) return;
    let cancelled = false;
    let timer: number | undefined;
    const loop = async () => {
      try {
        const latest = await getRun(runId);
        if (cancelled) return;
        setRun(latest);
        setConnectionError(null);
        const ek = evidenceKey(latest);
        if (ek !== keys.current.evidence) {
          keys.current.evidence = ek;
          void loadEvidence(runId).catch(() => undefined);
        }
        const ck = codeKey(latest);
        if (ck !== keys.current.code) {
          keys.current.code = ck;
          void loadCode(runId).catch(() => undefined);
        }
        if (isActive(latest)) timer = window.setTimeout(loop, POLL_MS);
      } catch (err) {
        if (cancelled) return;
        setConnectionError(errorText(err));
        timer = window.setTimeout(loop, POLL_MS * 2);
      }
    };
    void loop();
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [runId, pollToken, loadCode, loadEvidence]);

  const refresh = useCallback(() => setPollToken((t) => t + 1), []);

  const setText = useCallback((text: string) => {
    setEditor((e) => ({ ...e, text, dirty: text !== e.serverText }));
  }, []);

  const discard = useCallback(() => {
    setEditor((e) => ({ ...e, text: e.serverText, dirty: false }));
  }, []);

  const save = useCallback(async () => {
    const ed = editorRef.current;
    if (!runId || ed.baseVersion === null) return;
    setBusy("save");
    setActionError(null);
    try {
      const res = await updateCode(runId, ed.baseVersion, ed.text);
      setEditor({ text: ed.text, serverText: ed.text, baseVersion: res.version, dirty: false });
      setNewerOnServer(null);
      refresh();
    } catch (err) {
      if (err instanceof ApiError && err.status === 409 && err.code === "stale_base_version") {
        const latest = err.details.expected_base_version;
        setConflict({ latestVersion: typeof latest === "number" ? latest : null, message: err.message });
      } else {
        setActionError(errorText(err));
        refresh();
      }
    } finally {
      setBusy(null);
    }
  }, [runId, refresh]);

  /** Conflict resolution: "load" replaces the editor with the server's latest version (edits are discarded). */
  const resolveConflict = useCallback(async (choice: "load" | "keep") => {
    if (choice === "load" && runId) {
      try {
        await loadCode(runId, true);
      } catch (err) {
        setActionError(errorText(err));
      }
    }
    setConflict(null);
  }, [runId, loadCode]);

  const retry = useCallback(async () => {
    if (!runId || !run) return;
    const version = run.latest_verification?.code_version ?? run.code_version;
    if (!version) return;
    setBusy("retry");
    setActionError(null);
    try {
      await verifyCodeVersion(runId, version);
    } catch (err) {
      setActionError(errorText(err));
    } finally {
      setBusy(null);
      refresh();
    }
  }, [runId, run, refresh]);

  const review = useCallback(async (decision: "accept" | "reject", comment: string) => {
    if (!runId || !run?.code_version) return false;
    setBusy(decision);
    setActionError(null);
    try {
      await submitReview(runId, { decision, code_version: run.code_version, comment });
      return true;
    } catch (err) {
      setActionError(errorText(err));
      return false;
    } finally {
      setBusy(null);
      refresh();
    }
  }, [runId, run, refresh]);

  return {
    run, results, rules, editor, newerOnServer, conflict, connectionError, actionError, busy,
    setText, discard, save, resolveConflict, retry, review, refresh,
    clearActionError: () => setActionError(null),
  };
}
