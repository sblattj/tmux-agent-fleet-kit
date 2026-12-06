# learn-zoom-out Specification

## Purpose

The human can read, in a minute or two, what they have going on: per subject where it stands, what they decided and
why, and what is open. New outcomes take the place of old ones, and new cards arrive a few a day.

## Requirements

### Requirement: One page by subject
`fleet learn brief [--subject NAME] [--week] [--json]` SHALL write nothing and be open to any role. Without `--subject`
it SHALL be a short page of at most about 600 words: first the calls that need the human's answer (5, and how many more),
then per subject one line each for where it stands, the human's newest decision and what is open or at risk. Named
subjects come first, then the newest. A subject that does not fit keeps only its open line, or else its name under
`Also has news`. `--subject NAME` SHALL show all sections of one subject, with what it is and what was only heard.

#### Scenario: Newest outcome first
- **WHEN** one row says the pump is untested, a later one says it works, and LEARN replaced the first with the second
- **THEN** the page says the pump works and does not say it is untested

### Requirement: Only what is current
Only a taught row (learn-lessons, #396) or a heard line SHALL be on the page; a history row SHALL NOT.
On the short page an open line or a decision older than 7 days SHALL be left out. A subject with no news in 3 days SHALL
show only its open line, or else its name and last date under `Nothing new for you since`. `--subject` SHALL keep an older open line
and say how many days ago it was said.

#### Scenario: An old risk
- **WHEN** a row from 10 days ago says the gate is untested
- **THEN** the short page does not show it, and `--subject` shows it with "said 10 days ago, may be out of date"

### Requirement: Every line is its source's words
Each line SHALL be words from one row's quote, in order, and carry that row's id and date; `--subject` and `--json` also
give its origin and source. Commits, dotted requirement ids, call numbers in brackets and half a bracket SHALL be left
out, and a line whose source goes on SHALL end in `...`. A decision line SHALL show the question asked, lead with the
human's own words when they say the decision, and show a why only when the quote states one. A decision a lane recorded
or the desk settled SHALL come after the human's, be marked so, and stay off the short page.

#### Scenario: No reason given
- **WHEN** a decision's quote has no reason in it
- **THEN** its line has no why

### Requirement: Heard is never decided
Only a confirmed row SHALL be shown as where it stands, decided or open. A heard row SHALL be listed apart as
`heard, not decided` on `--subject`, whatever its kind or tags, and SHALL NOT be on the short page.

#### Scenario: A call line
- **WHEN** a heard row of kind decision says "let's move it to the cloud"
- **THEN** `--subject` has it under "Heard, not decided" and not under "Decided"

### Requirement: Subject map
`fleet learn subject set NAME [--match PATTERN ...] [--about-row L<n>]`, `list` and `remove NAME` SHALL keep which
topics, lanes, repos, tags or row ids belong to a subject. A row is on one subject: a row id wins, then the longest
pattern. A row no pattern matches goes under its part-of root, its repo, its topic or its lane. Only LEARN or the human
may change the map, and a rebuild SHALL keep it.

#### Scenario: A worker
- **WHEN** `FLEET_ROLE=worker fleet learn subject set Shed --match 'shed-*'` runs
- **THEN** it exits 4 and the map is unchanged

### Requirement: Weekly look
`--week` SHALL show only rows new or confirmed in the last 7 days, then name the subjects with no news. A curate or a
bump is not news.

#### Scenario: A quiet subject
- **WHEN** a named subject's newest row is 9 days old
- **THEN** `--week` lists it as quiet

### Requirement: A new outcome replaces an old one
`fleet learn replace L<old> --with L<new>` SHALL take the old row off the page and out of lessons and retire its cards.
The new row must be confirmed, and a row on the manual stack is refused. `--undo` SHALL bring the row and the same cards
back with their schedules. The old row SHALL come back by itself when the new one is dropped. A rebuild SHALL keep it.

#### Scenario: Undo after a rebuild
- **WHEN** a replaced row with a reviewed card is brought back after `fleet learn rebuild`
- **THEN** its card has the same id and schedule as before

### Requirement: Daily cap on new rows
`lesson`, `session`, `digest` and the lesson page SHALL teach at most `learn.json` `newPerDay` (default 5) new auto rows
per local day, counted from the seen records. The rest wait and are not lost. Manual rows are outside the cap, and
`--over-cap` goes past it.

#### Scenario: The cap is reached
- **WHEN** 12 new auto rows wait and the human runs `fleet learn lesson` twice on one day
- **THEN** the first teaches 5, the second teaches none and says how many wait
