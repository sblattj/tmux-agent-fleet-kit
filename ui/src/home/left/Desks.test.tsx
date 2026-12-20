// Every name here is made up, but for the desks' own.
import { afterEach, expect, test } from "bun:test";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { createMockApi } from "../../api/mock";
import type { DesksState, DeskViewRow, Lane, LanesState, PanelProps } from "../../api/types";
import { Desks, desksOf } from "./Desks";

afterEach(cleanup);
const none: PanelProps<DesksState> = { data: null, error: null, unsupported: true, ageS: null };
const rows = () => [...document.querySelectorAll<HTMLElement>("[data-desk]")].map((r) => [r.dataset.desk, r.dataset.state, r.querySelector(".sess-text")!.textContent]);

test("one row per desk, always in the same order; a desk with a problem says the whole reason in its place", async () => {
  const view = { ...none, unsupported: false, data: await createMockApi().desks(), ageS: 1 };
  const tabs: string[] = [];
  render(<Desks view={view} lanes={await createMockApi().lanes()} onOpenTab={(t) => tabs.push(t)} />);
  expect(rows()).toEqual([
    ["ROUTE", "working", "working"],
    ["DECIDE", "idle", "idle"],
    ["AUTH", "idle", "idle"],
    ["OUTBOX", "bad", "stopped: not launched; fleet desks up starts it"],
    ["INBOX", "parked", "off"],
  ]);
  expect([...document.querySelectorAll(".unread")].map((u) => [u.closest<HTMLElement>("[data-desk]")!.dataset.desk, u.textContent])).toEqual([["DECIDE", "1"]]);
  expect(screen.getByRole("button", { name: "Open DECIDE, idle, 1 unread" })).toBeTruthy();
  expect([...document.querySelectorAll<HTMLElement>(".desk-full")].map((r) => r.dataset.desk)).toEqual(["OUTBOX"]);
  expect(screen.getByRole("heading", { name: "Desks · 5" })).toBeTruthy();
  expect(screen.getByText("fleet desk-view")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Open ROUTE, working" }));
  expect(tabs).toEqual(["cmd"]);
  expect(screen.queryByRole("button", { name: /OUTBOX/ })).toBeNull(); // no tab shows it
});

test("the order does not follow the hub's list, a desk this app does not know comes last, and an unknown state is not called healthy", () => {
  const d = (name: string, o: Partial<DeskViewRow>): DeskViewRow => ({ name, state: "live", activity: "idle", healthy: true, reason: null, task: "", unread: 0, ...o });
  const desks = [d("GARDEN", {}), d("ROUTE", {}), d("AUTH", { state: "unknown", activity: null, healthy: null }), d("DECIDE", { state: "stuck", activity: null, healthy: false, reason: "a dialog is open" })];
  const data = { rev: "k", at: "2026-11-30T20:00:00Z", ageSec: 1, loading: false, stale: false, error: null, desks };
  render(<Desks view={{ ...none, unsupported: false, data, ageS: 1 }} lanes={null} onOpenTab={() => {}} />);
  expect(rows().map((r) => r[0])).toEqual(["ROUTE", "DECIDE", "AUTH", "GARDEN"]);
  expect(rows()[2]![2]).toBe("state unknown");
  expect(document.querySelectorAll(".desk-full").length).toBe(2);
});

test("a hub without the desks route: the lanes list says which desks run", () => {
  const lane = (name: string, role: string, o: Partial<Lane> = {}) => ({ name, role, status: "live", activity: "working", unread: 0, ...o }) as Lane;
  const lanes = {
    rev: "r", retired: ["watch"], desks: { route: "ROUTE", decide: null, auth: "AUTH", watch: "WATCH", outbox: null },
    lanes: [lane("ROUTE", "route"), lane("AUTH", "auth", { status: "gone" }), lane("demo-api", "worker")],
  } as unknown as LanesState;
  expect(desksOf(lanes).map((d) => [d.name, d.ok, d.text])).toEqual([["ROUTE", true, "working"], ["DECIDE", false, "not running"], ["AUTH", false, "not running"]]);
  render(<Desks view={none} lanes={lanes} onOpenTab={() => {}} />);
  expect(rows().map((r) => r[0])).toEqual(["ROUTE", "DECIDE", "AUTH"]);
  expect(screen.getByText("fleet ls")).toBeTruthy();
});
