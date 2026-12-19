---
status: accepted
---

# ccsi is the single source of transcript locations; callers still parse the .jsonl themselves

From 2026-12-19, Claude Code transcripts older than 30 days (cut at the Monday of that week) move to an always-inserted SD card at `/Volumes/SD-Archive/claude-projects`, which ccsi indexes through `extra-roots`. A machine-wide inventory found 37 programs that scan transcript history by globbing `~/.claude/projects` themselves. Several weekly analyses with long windows (tool reliability over 180 days, skill triggers over 90 days, a 4-month telemetry trend, the session audit) silently lost the moved sessions. The owner asked for one place to maintain: "讓需要讀session的通通都去用ccsi?這樣我只要維護一個地方就好". History scanners therefore ask `ccsi ls` for the list of transcript paths, and keep parsing the raw `.jsonl` themselves.

## Considered Options

- **Each script reads `extra-roots` and globs every root.** Knowledge of where transcripts live would be copied into every script, and the next storage change would mean editing all of them again.
- **ccsi also serves the content.** The scanners need raw fields that `ccsi events` does not expose (token usage, tool-use and result IDs, line numbers, byte offsets, untruncated text). Events are normalized and cap text at 8,000 characters, so this would turn ccsi into a full raw-JSONL reader.
- **Symlinks from `~/.claude/projects` back to the card.** ccsi deliberately does not follow symlinks, and with the card unmounted the links dangle, so scripts would undercount without noticing.

## Consequences

- The list comes from the index and can lag new or changed files by up to one 15-minute index cycle. Callers that need the newest files pass `--refresh`, which runs an incremental index first (typically 5-12 seconds on the author's machine).
- When a configured root is unavailable, `ccsi ls` still lists what it can and warns on stderr with the number of indexed files it cannot reach. Analyses pass `--strict`, which fails instead of handing out a partial list, so a weekly report is skipped rather than silently undercounted.
- Out of scope: hooks and tools that read one known session (the current transcript passed by Claude Code), code that must detect a newly created session in real time (agent-dispatch seat opening, sidecars), and the claude-mem plugin source.
- ccsi indexes only `.jsonl`. Companion files such as subagent `.meta.json` are derived by callers from the listed path.
