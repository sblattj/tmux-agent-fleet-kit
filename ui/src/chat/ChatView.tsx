// The chat view of one lane, from its transcript (GET /lanes/<n>/transcript every 1 s, `after` = the last cursor).
// A reset page (another session, or an offset past the end) replaces the list; patches update earlier tool rows.
// The view follows the bottom while new lines arrive; scrolling up releases it and shows a "jump to latest" chip.
// Owner: fe-chat.
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type JSX } from "react";
import type { Api } from "../api/client";
import { poll } from "../api/client";
import { MessageRow } from "./MessageRow";
import { WorkGroup } from "./ToolCall";
import { applyPage, emptyTimeline, groupTimeline, type Timeline } from "./model";
import "./chat.css";

/** Within this many pixels of the bottom counts as "at the bottom". */
const STICK_PX = 24;

export function ChatView(p: { lane: string; api: Api }): JSX.Element {
  const [timeline, setTimeline] = useState<Timeline>(emptyTimeline);
  const [error, setError] = useState<string | null>(null);
  const [noSource, setNoSource] = useState(false);
  const [following, setFollowing] = useState(true);
  const followRef = useRef(true);
  const scrollRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    let cursor: string | undefined;
    setTimeline(emptyTimeline());
    setError(null);
    setNoSource(false);
    followRef.current = true;
    setFollowing(true);
    return poll(
      () => p.api.transcript(p.lane, cursor),
      1000,
      (page) => {
        const fresh = page.reset || cursor === undefined;
        cursor = page.cursor ?? undefined;
        setError(null);
        setNoSource(page.source === null);
        setTimeline((prev) => applyPage(prev, page, fresh));
      },
      (err) => setError(err instanceof Error ? err.message : String(err)),
    );
  }, [p.lane, p.api]);

  const scrollToBottom = useCallback(() => {
    const el = scrollRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, []);

  useLayoutEffect(() => {
    if (followRef.current) scrollToBottom();
  }, [timeline, scrollToBottom]);

  const onScroll = useCallback(() => {
    const el = scrollRef.current;
    if (!el) return;
    const atBottom = el.scrollHeight - el.scrollTop - el.clientHeight <= STICK_PX;
    followRef.current = atBottom;
    setFollowing(atBottom);
  }, []);

  const jump = useCallback(() => {
    followRef.current = true;
    setFollowing(true);
    scrollToBottom();
  }, [scrollToBottom]);

  const items = useMemo(() => groupTimeline(timeline.messages), [timeline.messages]);

  return (
    <div className="chat-view">
      <div className="chat-scroll" ref={scrollRef} onScroll={onScroll} data-testid="chat-scroll">
        {noSource && timeline.messages.length === 0 && <div className="chat-empty">No transcript for this lane.</div>}
        <ol className="chat">
          {items.map((it) =>
            it.type === "work" ? <WorkGroup key={it.key} messages={it.messages} /> : <MessageRow key={it.key} message={it.message} />,
          )}
        </ol>
      </div>
      {error && (
        <div className="chat-error" role="status">
          transcript: {error}
        </div>
      )}
      {!following && (
        <button type="button" className="jump-latest" onClick={jump}>
          Jump to latest
        </button>
      )}
    </div>
  );
}
