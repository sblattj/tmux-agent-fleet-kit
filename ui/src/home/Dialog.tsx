// A small window over the page (#1078): the focus stays in it, Escape closes it, and the focus goes back where it was.
import { useEffect, useRef, type JSX, type ReactNode } from "react";

export function Dialog(p: { title: string; onClose(): void; children: ReactNode; onKey?(e: React.KeyboardEvent): void }): JSX.Element {
  const box = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const was = document.activeElement as HTMLElement | null;
    if (!box.current?.contains(was)) box.current?.focus();
    return () => {
      if (was?.isConnected) was.focus();
    };
  }, []);
  return (
    <div className="dialog-back" onPointerDown={(e) => e.target === e.currentTarget && p.onClose()}>
      <div
        ref={box}
        className="dialog"
        role="dialog"
        aria-modal="true"
        aria-label={p.title}
        tabIndex={-1}
        onKeyDown={(e) => {
          if (e.nativeEvent.isComposing) return;
          if (e.key === "Escape") {
            e.preventDefault();
            e.stopPropagation();
            p.onClose();
            return;
          }
          if (e.key === "Tab") {
            const all = [...box.current!.querySelectorAll<HTMLElement>("button, input, select, a[href]")].filter((x) => !(x as HTMLButtonElement).disabled);
            const at = all.indexOf(document.activeElement as HTMLElement);
            const to = e.shiftKey ? (at <= 0 ? all.length - 1 : null) : at === all.length - 1 ? 0 : null;
            if (to !== null) {
              e.preventDefault();
              all[to]?.focus();
            }
          }
          p.onKey?.(e);
        }}
      >
        <h2>{p.title}</h2>
        {p.children}
      </div>
    </div>
  );
}
