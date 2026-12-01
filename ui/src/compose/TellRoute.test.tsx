import { afterEach, describe, expect, test } from "bun:test";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { TellRoute } from "./TellRoute";
import { recordingApi } from "./fakeApi";
import { ApiError } from "../api/types";

afterEach(cleanup);

const input = () => screen.getByRole("textbox") as HTMLInputElement;

describe("TellRoute", () => {
  test("posts tell(lane, text) and clears on success", async () => {
    const { api, seen } = recordingApi();
    render(<TellRoute lane="demo-api" api={api} />);
    fireEvent.change(input(), { target: { value: "park this one" } });
    fireEvent.click(screen.getByRole("button", { name: "Tell ROUTE" }));
    await waitFor(() => expect(input().value).toBe(""));
    expect(seen).toEqual([{ fn: "tell", args: ["demo-api", "park this one"] }]);
    expect(screen.getByRole("status").textContent).toBe("sent: delivered");
  });

  test("a general note sends lane null", async () => {
    const { api, seen } = recordingApi();
    render(<TellRoute lane={null} api={api} />);
    fireEvent.change(input(), { target: { value: "hello" } });
    fireEvent.submit(input().form!);
    await waitFor(() => expect(input().value).toBe(""));
    expect(seen).toEqual([{ fn: "tell", args: [null, "hello"] }]);
  });

  test("a failure keeps the text and shows the error", async () => {
    const { api } = recordingApi({ tell: () => Promise.reject(new ApiError(500, "deliver_failed", "no ROUTE desk")) });
    render(<TellRoute lane="demo-api" api={api} />);
    fireEvent.change(input(), { target: { value: "keep me" } });
    fireEvent.submit(input().form!);
    expect((await screen.findByRole("status")).textContent).toBe("no ROUTE desk");
    expect(input().value).toBe("keep me");
  });

  test("blank text sends nothing", () => {
    const { api, seen } = recordingApi();
    render(<TellRoute lane="demo-api" api={api} />);
    fireEvent.change(input(), { target: { value: "  " } });
    fireEvent.submit(input().form!);
    expect(seen).toEqual([]);
  });
});
