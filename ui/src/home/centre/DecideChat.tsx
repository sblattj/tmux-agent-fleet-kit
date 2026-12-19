// Slot for the centre part of the main screen (#989). The centre lane replaces the body; the props are the contract.
import type { JSX } from "react";
import type { AnswerBody, CallCard, DecideCard, InputResult } from "../../api/types";

export interface DecideChatProps {
  /** merged, oldest first */
  cards: DecideCard[];
  /** null while unknown */
  working: boolean | null;
  /** the desk's roster name; null while no desk runs */
  desk: string | null;
  error?: string | null;
  /** Home sends it with the card's version. Rejects with ApiError; on "stale_version" Home has already asked for a reload. */
  onAnswer(card: CallCard, body: AnswerBody): Promise<InputResult>;
  onOlder?: () => Promise<void>;
  hasOlder?: boolean;
}

export function DecideChat(p: DecideChatProps): JSX.Element {
  return <div className="panel-note">{p.cards.length} cards, not built yet</div>;
}
