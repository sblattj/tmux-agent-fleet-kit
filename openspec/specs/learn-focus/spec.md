# learn-focus Specification

## Purpose

A desk often adds a small set of cards the human needs soon (before a meeting). LEARN lets the quiz focus on that set
by tag, row or card, serve its cards before they are due on request, and move a row ahead inside its stack with a
priority, all without editing `cards.jsonl` (issue #106).

## Requirements

### Requirement: due, quiz and export focus by topic, tag, row and card
`fleet learn due`, `fleet learn quiz` and `fleet learn export` SHALL take `--topic T`, `--tag T`, `--lid L` (or a
range `L<a>-L<b>`) and `--cid C`; `--tag`, `--lid` and `--cid` repeat. Kinds SHALL combine with AND and values of one
kind with OR. Tags match case-insensitively. For export a cid selects its row. A bad card id exits 1.

#### Scenario: A tag focus among many due cards
- **WHEN** eight rows have due cards and two are tagged `prep`
- **THEN** `fleet learn quiz --tag prep` serves and reviews only the cards of those two rows

#### Scenario: Control: no focus
- **WHEN** `fleet learn quiz` runs with no filter on the same state
- **THEN** it reviews cards of all eight rows

### Requirement: Not-due cards on request, teach-first kept
`fleet learn due --include-not-due` and `fleet learn quiz --include-not-due` SHALL also serve focused cards that are
not due yet. A row whose lesson was not seen SHALL still have no cards served. Grading SHALL go through `review()`,
so the schedule moves on from the early review.

#### Scenario: An early card
- **WHEN** a card was reviewed `good` and is due tomorrow, and the quiz runs with `--cid <it> --include-not-due`
- **THEN** the card is served, one review row is appended and `fleet learn proof --check` passes

#### Scenario: Control: without the flag
- **WHEN** the same quiz runs without `--include-not-due`
- **THEN** it says nothing is due

### Requirement: Priority inside a stack, with an expiry
`fleet learn bump <lid> --priority N [--until ISO]` (LEARN or the human; any other role exits 4) SHALL append a new
version of a live row to the ledger with `priority` and `priorityUntil`, keeping the row's `at` and `by`, and SHALL
NOT change `cards.jsonl` or `proof.json`. `fleet learn show <lid>` SHALL list the bump in the history.
`fleet learn add --priority N` (default 0) SHALL set it at creation. Inside each stack a higher effective priority
SHALL serve first, then the two-stack order; at or after `priorityUntil` the row SHALL serve as priority 0. A
priority never moves an auto row ahead of a manual row.

#### Scenario: A bumped row ahead of an older one
- **WHEN** two priority-0 auto rows are due and the newer one is bumped to 5 until a time T
- **THEN** `fleet learn due` and the quiz serve the bumped row first before T, and the older row first again at T

#### Scenario: A manual row ahead of a newer manual request
- **WHEN** an older manual row is bumped
- **THEN** it serves ahead of the newer manual request until its `--until`
