// Pictures pasted into the two message boxes (#1018). Each case runs on the real boxes, over a recording Api or onSend.
import { afterEach, beforeEach, describe, expect, test } from "bun:test";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { useState } from "react";
import { createApi } from "../api/client";
import { FeaturesContext } from "../api/features";
import { ApiError, type InputImage, type InputResult } from "../api/types";
import { DecideComposer } from "../home/centre/DecideComposer";
import { resetSends } from "../home/centre/sends";
import { Composer } from "./Composer";
import { recordingApi } from "./fakeApi";
import { MAX_COUNT, MAX_ONE, resetPictures } from "./pictures";

const PNG = [0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 0, 0, 0, 13];
const JPG = [0xff, 0xd8, 0xff, 0xe0, 0, 16, 0x4a, 0x46];
const file = (bytes: number[], name = "image.png", type = "image/png") => new File([new Uint8Array(bytes)], name, { type });
const b64 = (bytes: number[]) => btoa(String.fromCharCode(...bytes));
const box = () => screen.getByRole("textbox") as HTMLTextAreaElement;
const paste = (files: File[], text = "") =>
  fireEvent.paste(box(), { clipboardData: { files, items: [], getData: (t: string) => (t === "text/plain" ? text : "") } });
const enter = () => fireEvent.keyDown(box(), { key: "Enter" });
const type = (value: string) => fireEvent.change(box(), { target: { value } });
const shown = () => screen.queryAllByRole("img") as HTMLImageElement[];
const seen = (n: number) => waitFor(() => expect(shown().length).toBe(n));

type Sent = [string, InputImage[] | undefined];
type Reply = () => Promise<InputResult>;
const ok: Reply = () => Promise.resolve({ ok: true });

function lane(reply: Reply, features: string[]) {
  const sent: Sent[] = [];
  const { api } = recordingApi({ input: (_l, t, _s, images) => (sent.push([t, images]), reply()) });
  const ui = (name: string) => (
    <FeaturesContext.Provider value={new Set(features)}>
      <Composer key={name} lane={name} api={api} />
    </FeaturesContext.Provider>
  );
  const r = render(ui("ROUTE"));
  return { sent, leave: () => r.rerender(ui("demo-api")), back: () => r.rerender(ui("ROUTE")) };
}
function decide(reply: Reply, features: string[]) {
  const sent: Sent[] = [];
  function Home(p: { open: boolean }) {
    const [text, set] = useState("");
    if (!p.open) return null;
    return <DecideComposer desk="DECIDE" text={text} onText={set} onSend={(t, images) => (sent.push([t, images]), reply())} />;
  }
  const ui = (open: boolean) => (
    <FeaturesContext.Provider value={new Set(features)}>
      <Home open={open} />
    </FeaturesContext.Provider>
  );
  const r = render(ui(true));
  return { sent, leave: () => r.rerender(ui(false)), back: () => r.rerender(ui(true)) };
}

beforeEach(() => (resetSends(), resetPictures()));
afterEach(cleanup);

for (const [name, open] of [["a lane's box", lane], ["DECIDE's box", decide]] as const) {
  const setup = (reply: Reply = ok, features = ["input", "input-images"]) => open(reply, features);

  describe(name, () => {
    test("a pasted picture shows small, and goes with the text", async () => {
      const { sent } = setup();
      type("what is this?");
      expect(paste([file(PNG)])).toBe(false); // the box itself pastes nothing
      await seen(1);
      expect(shown()[0]!.src).toBe("data:image/png;base64," + b64(PNG));
      enter();
      await waitFor(() => expect(box().value).toBe(""));
      expect(sent).toEqual([["what is this?", [{ data: b64(PNG) }]]]);
      await seen(0);
    });

    test("two pictures, one taken out again, and no text at all", async () => {
      const { sent } = setup();
      paste([file(PNG)]);
      paste([file(JPG, "photo.jpg", "image/jpeg")]);
      await seen(2);
      enter();
      await seen(0);
      expect(sent).toEqual([["", [{ data: b64(PNG) }, { data: b64(JPG) }]]]);
      paste([file(PNG), file(JPG)]);
      await seen(2);
      fireEvent.click(screen.getByRole("button", { name: "Remove picture 1" }));
      await seen(1);
      enter();
      await seen(0);
      expect(sent[1]).toEqual(["", [{ data: b64(JPG) }]]);
    });

    test("too big, not a picture, or one too many: a plain line, and nothing is added", async () => {
      const { sent } = setup();
      const big = file(PNG);
      Object.defineProperty(big, "size", { value: MAX_ONE + 1 });
      paste([big]);
      await screen.findByText("That picture is over 10 MB, so it was not added.");
      paste([file([0x25, 0x50, 0x44, 0x46], "fake.png")]); // a PDF that calls itself a PNG
      await screen.findByText("Only PNG, JPEG, GIF and WebP pictures can be added.");
      expect(shown()).toEqual([]);
      enter();
      expect(sent).toEqual([]);
      paste(Array.from({ length: MAX_COUNT + 1 }, () => file(PNG)));
      await seen(MAX_COUNT);
      await screen.findByText("At most 5 pictures go in one message.");
    });

    test("a refused send keeps the text and the picture, and Enter tries again", async () => {
      let fail = true;
      const { sent } = setup(() => (fail ? Promise.reject(new ApiError(409, "busy", "the box holds text")) : ok()));
      type("look");
      paste([file(PNG)]);
      await seen(1);
      enter();
      await screen.findByText("Not sent. the box holds text. Your text and picture are still here.");
      expect([box().value, shown().length]).toEqual(["look", 1]);
      fail = false;
      enter();
      await waitFor(() => expect(box().value).toBe(""));
      await seen(0);
      expect(sent[1]).toEqual(sent[0]!);
    });

    test("a picture stays with its box over a tab change", async () => {
      const { leave, back } = setup();
      paste([file(PNG)]);
      await seen(1);
      leave();
      expect(shown()).toEqual([]);
      back();
      expect(shown().length).toBe(1);
    });

    test("a picture pasted while a message is on its way stays for the next one", async () => {
      let done: (r: InputResult) => void = () => {};
      setup(() => new Promise((r) => (done = r)));
      paste([file(PNG)]);
      await seen(1);
      enter();
      paste([file(JPG)]);
      await seen(2);
      done({ ok: true });
      await seen(1);
      expect(shown()[0]!.src).toContain(b64(JPG));
    });

    test("text pastes as before, also with a picture of it beside it, and goes without any pictures", async () => {
      const { sent } = setup();
      expect(paste([], "words")).toBe(true);
      expect(paste([file(PNG)], "cells of a table")).toBe(true);
      expect(paste([file([1, 2], "notes.pdf", "application/pdf")], "notes.pdf")).toBe(true);
      expect(shown()).toEqual([]);
      type("words");
      enter();
      await waitFor(() => expect(box().value).toBe(""));
      expect(sent).toEqual([["words", undefined]]);
      expect(paste([file(PNG, "a.png")], "a.png")).toBe(false); // a file copied in Finder: the text is only its name
      await seen(1);
    });

    test("an older hub, which would drop the picture without a word: the box takes none", async () => {
      setup(ok, ["input"]);
      expect(paste([file(PNG)])).toBe(true);
      await new Promise((r) => setTimeout(r, 30));
      expect(shown()).toEqual([]);
    });
  });
}

test("no clear answer: Enter does not repeat the same picture to DECIDE, the button does", async () => {
  const { sent } = decide(() => Promise.reject(new TypeError("dropped")), ["input-images"]);
  paste([file(PNG)]);
  await seen(1);
  enter();
  await screen.findByText(/may or may not have been sent.*Your picture is still here\./);
  enter();
  expect(sent.length).toBe(1);
  fireEvent.click(screen.getByRole("button", { name: "Send again" }));
  await waitFor(() => expect(sent.length).toBe(2));
});

test("the request body has images only when there are some", async () => {
  const bodies: string[] = [];
  const api = createApi("", "t", async (_u, init) => (bodies.push(String(init?.body)), new Response('{"ok":true}')));
  await api.input("ROUTE", "hi", true);
  await api.input("ROUTE", "hi", true, [{ data: "AA==" }]);
  expect(bodies).toEqual(['{"text":"hi","submit":true}', '{"text":"hi","submit":true,"images":[{"data":"AA=="}]}']);
});
