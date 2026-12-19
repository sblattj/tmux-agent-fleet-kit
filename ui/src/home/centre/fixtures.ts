// Made-up DECIDE chat cards for the centre column's tests. No real names, calls or chat text.
import type { CallCard, ChartCard, DecideCard, TableCard, TextCard } from "../../api/types";

/** Minutes past a fixed made-up start, as ISO time. */
export const at = (min: number): string => new Date(Date.UTC(2026, 0, 5, 9, 0) + min * 60_000).toISOString();

export const text = (id: string, min: number, t: string, role: "user" | "assistant" = "assistant"): TextCard => ({
  id, type: "text", at: at(min), role, text: t,
});

export const table: TableCard = {
  id: "t1", type: "table", at: at(3), columns: ["Window", "Traffic"], align: [null, "right"],
  rows: [["Friday", "Medium"], ["Monday", "Low"]],
};

export const chart: ChartCard = {
  id: "c1", type: "chart", at: at(4), kind: "bar", title: "Tokens per dry run", unit: "tokens",
  bars: [{ label: "run 1", value: 1200 }, { label: "run 2", value: 300 }],
};

export const call = (over: Partial<CallCard> = {}): CallCard => ({
  id: "card-118", type: "call", call: "Q118", num: "118", from: "demo-api", at: at(5),
  question: "Move the widget service in which window?",
  options: [
    { letter: "a", text: "Friday", rec: false, downside: null },
    { letter: "b", text: "Monday", rec: true, downside: "two days later" },
  ],
  status: "open", live: true, answer: null, answeredAt: null, refreshedAt: null, ageText: "asked 1h ago", stale: false,
  version: "v1",
  ...over,
});

export const everyKind: DecideCard[] = [
  text("u1", 1, "Which window is **best**?", "user"),
  text("a1", 2, "Monday has the *lowest* traffic."),
  table,
  chart,
  call(),
];
