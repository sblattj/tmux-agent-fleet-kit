# Example local add-on for regrounding-on-every-source-before-recommending

Copy this file to the path `fleet skills path regrounding-on-every-source-before-recommending` prints and replace the
placeholders with this box's own sources and people. Every name below is a placeholder. The kit never reads this copy.

Extra guidance for this box can go here as plain text; it is read on top of the skill.

```reground
{
 "builtins": {
  "git": {"repos": ["~/code/project-a"]},
  "code-host": {"repos": ["owner-a/project-a"]},
  "chat": {"cmd": ["~/bin/chat-export", "--since", "2d", "--jsonl"], "maxAgeHours": 12, "timeout": 30},
  "outbox": true
 },
 "sources": [
  {"name": "team-notes", "file": "~/notes/team-notes.jsonl", "maxAgeHours": 48, "covers": "weekly notes"},
  {"name": "ticket-feed", "cmd": ["~/bin/ticket-feed", "--jsonl"], "maxAgeHours": 24, "timeout": 20,
   "covers": "open tickets and their comments"}
 ],
 "areas": [
  {"area": "deploys", "people": ["person-a", "person-b"], "match": ["deploy", "rollout", "canary"]},
  {"area": "pricing", "match": ["price", "pricing", "plan"], "people": [
    {"name": "person-c", "spellings": ["p. c"], "lookup": ["~/bin/search-person", "person-c", "{query}"],
     "timeout": 20}]}
 ]
}
```
