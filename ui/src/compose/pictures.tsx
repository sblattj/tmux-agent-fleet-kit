// Pictures pasted into a message box (#1018): the one piece DECIDE's box and a lane's box share. They live here, per box,
// so a tab change neither loses them nor hands them to the next lane. In memory only; a reload drops them. The hub
// checks them again (lib/fleet_images.py). Owner: fe-compose.
import { useContext, useSyncExternalStore, type ClipboardEvent, type JSX } from "react";
import { FeaturesContext } from "../api/features";
import type { InputImage } from "../api/types";

// The limits of lib/fleet_images.py, said here before anything is sent.
export const MAX_ONE = 10 * 1024 * 1024;
export const MAX_ALL = 20 * 1024 * 1024;
export const MAX_COUNT = 5;

export interface Picture {
  id: number;
  size: number;
  /** a data: URL (the page allows no blob: ones); "" while the file is still being read */
  url: string;
}
interface Kept {
  pics: Picture[];
  note: string | null;
}

const NONE: Kept = { pics: [], note: null };
const boxes = new Map<string, Kept>();
const listeners = new Set<() => void>();
let lastId = 0;

const get = (key: string): Kept => boxes.get(key) ?? NONE;
function put(key: string, k: Partial<Kept>): void {
  boxes.set(key, { ...get(key), ...k });
  listeners.forEach((f) => f());
}
const subscribe = (f: () => void) => {
  listeners.add(f);
  return () => void listeners.delete(f);
};

/** For tests: forget every picture. */
export function resetPictures(): void {
  boxes.clear();
  listeners.forEach((f) => f());
}

/** Take these out of the box: sent, or removed by the human. One pasted meanwhile stays. */
export function dropPictures(key: string, pics: Picture[]): void {
  put(key, { pics: get(key).pics.filter((p) => !pics.some((q) => q.id === p.id)), note: null });
}

/** What goes to the hub: undefined without pictures, so a message of only text is sent as it always was. */
export const toImages = (pics: Picture[]): InputImage[] | undefined =>
  pics.length ? pics.map((p) => ({ data: p.url.slice(p.url.indexOf(",") + 1) })) : undefined;

/** The type by the first bytes, as they read in base64. A name or a claimed type proves nothing. */
function typeOf(base64: string): string | null {
  if (base64.startsWith("iVBORw0KGg")) return "image/png";
  if (base64.startsWith("/9j/")) return "image/jpeg";
  if (base64.startsWith("R0lGOD")) return "image/gif";
  return base64.startsWith("UklGR") ? "image/webp" : null;
}

const readBase64 = (file: File): Promise<string> =>
  new Promise((done, fail) => {
    const r = new FileReader();
    r.onload = () => done(String(r.result).replace(/^[^,]*,/, ""));
    r.onerror = () => fail(r.error);
    r.readAsDataURL(file);
  });

async function add(key: string, files: File[]): Promise<void> {
  put(key, { note: null });
  for (const file of files) {
    const { pics } = get(key);
    const total = pics.reduce((n, p) => n + p.size, file.size);
    const no =
      file.size > MAX_ONE ? "That picture is over 10 MB, so it was not added."
      : pics.length >= MAX_COUNT ? `At most ${MAX_COUNT} pictures go in one message.`
      : total > MAX_ALL ? "The pictures would be over 20 MB together, so that one was not added."
      : null;
    if (no) {
      put(key, { note: no });
      continue;
    }
    const id = ++lastId;
    put(key, { pics: [...pics, { id, size: file.size, url: "" }] });
    const data = await readBase64(file).catch(() => "");
    const type = typeOf(data);
    if (type) put(key, { pics: get(key).pics.map((p) => (p.id === id ? { ...p, url: `data:${type};base64,${data}` } : p)) });
    else
      put(key, {
        pics: get(key).pics.filter((p) => p.id !== id),
        note: data ? "Only PNG, JPEG, GIF and WebP pictures can be added." : "That picture could not be read, so it was not added.",
      });
  }
}

/** The files of a paste that is a picture. Null for a paste of text, which stays the browser's own: also text that
 *  brings a picture of itself (cells of a table). A file copied in Finder brings its name as text, which is no text. */
function pictureFiles(data: DataTransfer): File[] | null {
  const files = data.files.length
    ? Array.from(data.files)
    : Array.from(data.items ?? []).flatMap((i) => (i.kind === "file" ? (i.getAsFile() ?? []) : []));
  const text = data.getData("text/plain").trim();
  if (!files.length) return null;
  if (!text) return files;
  const names = new Set(files.map((f) => f.name));
  const onlyNames = text.split(/[\r\n]+/).every((line) => names.has(line.trim()));
  return onlyNames && files.some((f) => f.type.startsWith("image/")) ? files : null;
}

export interface PictureBox extends Kept {
  key: string;
  /** every picture is read in, so the message can go */
  ready: boolean;
  onPaste: (e: ClipboardEvent) => void;
}

export function usePictures(key: string): PictureBox {
  const kept = useSyncExternalStore(subscribe, () => get(key));
  // Only a hub known to take them: an older one would send the text and drop the picture without a word.
  const can = useContext(FeaturesContext)?.has("input-images") ?? false;
  return {
    ...kept,
    key,
    ready: kept.pics.every((p) => p.url),
    onPaste: (e) => {
      const files = can ? pictureFiles(e.clipboardData) : null;
      if (!files) return;
      e.preventDefault();
      void add(key, files);
    },
  };
}

/** The small pictures over a message box, each with its remove button. */
export function PictureStrip(p: { box: PictureBox }): JSX.Element | null {
  const { key, pics, note } = p.box;
  if (!pics.length && !note) return null;
  return (
    <div className="pictures">
      {note && (
        <div className="pictures-note" role="status">
          {note}
        </div>
      )}
      {pics.map((pic, i) => (
        <div className="picture" key={pic.id}>
          {pic.url && <img src={pic.url} alt={`Picture ${i + 1}`} />}
          <button
            type="button"
            aria-label={`Remove picture ${i + 1}`}
            title="Remove"
            onClick={(e) => {
              // the button goes away, so the next key belongs in the box again
              e.currentTarget.closest(".pictures")?.parentElement?.querySelector("textarea")?.focus();
              dropPictures(key, [pic]);
            }}
          >
            ×
          </button>
        </div>
      ))}
    </div>
  );
}
