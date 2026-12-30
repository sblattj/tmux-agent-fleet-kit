// The raw terminal of one lane: GET /lanes/<n>/screen every 0.5 s while `active`, drawn through xterm.js, and
// keystrokes sent to POST /lanes/<n>/keys (docs/ui/api-v1.md, "Raw terminal"). The pane is tmux's, so nothing is
// echoed locally: what you type shows on the next screen poll. Owner: fe-term.
import { useEffect, useRef, useState, type JSX } from "react";
import { Terminal } from "@xterm/xterm";
import "@xterm/xterm/css/xterm.css";
import "./terminal.css";
import type { Api } from "../api/client";
import { poll } from "../api/client";
import { ApiError, type Screen } from "../api/types";
import { dataToKeys } from "./keys";
import { useFeature } from "../api/features";

/** Poll interval while the view is active (api-v1: the open tab's screen every 0.5 s in raw mode). */
export const SCREEN_POLL_MS = 500;

/**
 * What to write into a freshly reset terminal for one /screen reply: the captured text without its trailing newline
 * (a trailing newline would scroll the last row away), then the cursor placed with CUP. The cursor is relative to
 * the pane's visible rows, and the capture ends on the pane's last row, so the cursor is anchored from the bottom:
 * with at least `rows` lines that is xterm's viewport row y; a shorter capture (a stub or fixture pane) is drawn
 * from the top, so the cursor row moves up by the missing lines.
 */
export function screenToWrite(s: Screen): string {
  const text = s.text.endsWith("\n") ? s.text.slice(0, -1) : s.text;
  const rows = Math.max(1, s.rows);
  const y = Math.max(0, Math.min(rows - 1, s.cursor.y));
  const x = Math.max(0, Math.min(s.cols - 1, s.cursor.x));
  const lines = text.split("\n").length;
  const row = lines >= rows ? y : Math.max(0, y - (rows - lines));
  return text + `\x1b[0m\x1b[${row + 1};${x + 1}H`;
}

/** Ctrl/Cmd+digit belongs to the tab bar (Cmd/Ctrl+1..9); xterm would turn some into control bytes (Ctrl+3 = ESC). */
function isTabShortcut(e: KeyboardEvent): boolean {
  return (e.ctrlKey || e.metaKey) && !e.altKey && /^[0-9]$/.test(e.key);
}

export function TerminalView(p: { lane: string; api: Api; active: boolean }): JSX.Element {
  const host = useRef<HTMLDivElement>(null);
  const term = useRef<Terminal | null>(null);
  const lastRev = useRef<string | null>(null);
  const [gone, setGone] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [refused, setRefused] = useState<string | null>(null); // the last key's error: stays until a key goes through

  // Latest props for the long-lived xterm callbacks.
  // Without /keys on the hub the terminal is read-only: keystrokes are dropped, not sent into a 501.
  const canKeys = useFeature("keys");
  const target = useRef({ lane: p.lane, api: p.api, canKeys });
  target.current = { lane: p.lane, api: p.api, canKeys };

  // One xterm per mounted view.
  useEffect(() => {
    const el = host.current;
    if (!el) return;
    const t = new Terminal({
      convertEol: true,
      cursorBlink: false,
      disableStdin: false,
      scrollback: 2000,
      fontFamily: "ui-monospace, SFMono-Regular, Menlo, Consolas, monospace",
      fontSize: 13,
    });
    t.attachCustomKeyEventHandler((e) => !isTabShortcut(e));
    t.open(el);
    term.current = t;

    // Keystrokes go out in order through one queue; a failed send shows its error and the queue carries on.
    let queue: Promise<unknown> = Promise.resolve();
    const sub = t.onData((data) => {
      const keys = dataToKeys(data);
      const { lane, api, canKeys: send } = target.current;
      if (keys.length === 0 || !send) return;
      queue = queue.then(() =>
        api.keys(lane, keys).then(
          () => setRefused(null),
          (e: unknown) => {
            if (e instanceof ApiError && e.status === 404) setGone(true);
            else setRefused(e instanceof ApiError ? e.detail || e.message : String(e));
          },
        ),
      );
    });
    return () => {
      sub.dispose();
      t.dispose();
      term.current = null;
      lastRev.current = null;
    };
  }, []);

  // A new lane starts from a blank screen.
  useEffect(() => {
    lastRev.current = null;
    setGone(false);
    setError(null);
    setRefused(null);
    term.current?.reset();
  }, [p.lane]);

  // Poll only while active.
  useEffect(() => {
    if (!p.active) return;
    return poll(
      () => p.api.screen(p.lane),
      SCREEN_POLL_MS,
      (s) => {
        setGone(false);
        setError(null);
        const t = term.current;
        if (!t || s.rev === lastRev.current) return;
        lastRev.current = s.rev;
        if (t.cols !== s.cols || t.rows !== s.rows) t.resize(Math.max(2, s.cols), Math.max(1, s.rows));
        t.reset();
        t.write(screenToWrite(s));
      },
      (e) => {
        if (e instanceof ApiError && e.status === 404) {
          setGone(true);
          lastRev.current = null;
        } else setError(e instanceof ApiError ? e.message : String(e));
      },
    );
  }, [p.lane, p.api, p.active]);

  return (
    <div className="terminal" data-lane={p.lane}>
      <div className="terminal-host" ref={host} />
      {gone && (
        <div className="terminal-gone" role="status">
          pane gone
        </div>
      )}
      {(error || refused) && !gone && (
        <div className="terminal-error" role="status">
          {error || refused}
        </div>
      )}
    </div>
  );
}
