// A phone or tablet has no mouse to rest on a pick, so nothing shows a pick's downside before the tap (#1078).
import { useSyncExternalStore } from "react";

const query = () => window.matchMedia("(hover: none)");

function subscribe(changed: () => void): () => void {
  const q = query();
  q.addEventListener("change", changed);
  return () => q.removeEventListener("change", changed);
}

/** true on a screen without hover; a mouse plugged in later turns it off. A narrow window on a computer keeps its hover. */
export const useNoHover = (): boolean => useSyncExternalStore(subscribe, () => query().matches);

/** This click was a finger, also on a laptop with a touch screen, which has hover. */
export const byTouch = (e: globalThis.MouseEvent): boolean => (e as PointerEvent).pointerType === "touch";
