import { expect, test } from "bun:test";
import type { DraftRow } from "../api/types";
import { addressTo, fillDraft } from "./centre/fill";
import { addressed, callSummary, draftSummary, splitId, summaryOf } from "./item";

test("a call's summary is the sentence that asks, word for word", () => {
  const q = "The docs build is green. The old theme is gone. Should the docs page ship before the review? It can be undone.";
  expect(summaryOf(q)).toBe("Should the docs page ship before the review?");
});
test("a very short question keeps the sentence before it", () => {
  expect(summaryOf("The page is ready to ship today. OK?")).toBe("The page is ready to ship today. OK?");
});
test("no question: the first sentence; nothing: empty", () => {
  expect(summaryOf("Pick a colour for the dot. Any will do.")).toBe("Pick a colour for the dot.");
  expect([summaryOf(""), summaryOf(null)]).toEqual(["", ""]);
});
test("a machine's name in front is left out; a version or a file name does not end a sentence", () => {
  expect(summaryOf("ask-1219-demo-thing Should v1.0.39 change api.md too?")).toBe("Should v1.0.39 change api.md too?");
  expect(summaryOf("Re-run the demo checks now?")).toBe("Re-run the demo checks now?");
});
test("only a machine's name is taken out of a question, and it is not lost", () => {
  const same = (q: string) => expect(splitId(q)).toEqual({ id: null, text: q });
  expect(splitId("ask-1219-demo-thing Ship it?")).toEqual({ id: "ask-1219-demo-thing", text: "Ship it?" });
  expect(splitId("bread#12 (box-7f3a): Ship it?")).toEqual({ id: "box-7f3a", text: "bread#12: Ship it?" });
  for (const q of ["Ship it (today)?", "bread#12 (the timer): Ship it?", "bread#12: Ship it?", "Re-run the 12 checks?", ""]) same(q);
});
test("a draft's summary: topic and first line, what there is of them", () => {
  const d = (o: Partial<DraftRow>) => ({ id: "demo-1", number: null, topic: "Shed", line: "paint it", rec: null, state: "", ...o }) as DraftRow;
  expect([d({}), d({ line: "" }), d({ topic: null }), d({ topic: "", line: "" })].map(draftSummary)).toEqual(["Shed: paint it", "Shed", "paint it", "demo-1"]);
    const cut = "the beds by the fence get sun from eleven so tomatoes there and the herbs by the kitchen".slice(0, 80);
    expect(draftSummary(d({ line: cut }))).toBe("Shed: the beds by the fence get sun from eleven so tomatoes there and the herbs by…");
});
test("which call a message answers", () => {
  expect(["Q901: yes", "901a", " 901 : no", "901 boxes", "yes: 901", "send 4"].map(addressed)).toEqual(["901", "901", "901", null, null, null]);
});
test("a button never wipes the human's words", () => {
  expect(fillDraft("", "send 4")).toBe("send 4");
  expect(fillDraft("Q901: ", "send 4")).toBe("send 4");
  expect(fillDraft("my words", "send 4")).toBeNull();
  expect(addressTo("", "Q901")).toBe("Q901: ");
  expect(addressTo("send 4", "Q901")).toBe("Q901: ");
  expect(addressTo("not yet", "Q901")).toBe("Q901: not yet");
  expect(addressTo("Q901: not yet", "Q901")).toBe("Q901: not yet");
  expect(addressTo("Q902: not yet", "Q901")).toBeNull();
});
test("the asker's own summary wins; none, or an older hub, falls back to the question", () => {
  const c = { id: "Q1", question: "Long story. Ship it to all customers now?" };
  expect([callSummary({ ...c, summary: "Ship the docs?" }), callSummary({ ...c, summary: null }), callSummary(c), callSummary({ id: "Q1", question: "" })]).toEqual([
    "Ship the docs?", "Ship it to all customers now?", "Ship it to all customers now?", "Q1",
  ]);
});
