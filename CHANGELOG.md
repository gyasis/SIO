# Changelog

All notable changes to **self-improving-organism** are documented here.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/);
versioning follows [SemVer](https://semver.org/spec/v2.0.0.html).

GitHub release pages (with full asset downloads) live at
<https://github.com/gyasis/SIO/releases>.

## [Unreleased]

### Changed — no default harness

- **`--agent` defaults to `all`** on `search`, `flows` and `violations`, so no
  command favours Claude. `search --agent all` keeps the Claude
  `--specstory`/`--backups`/`--all` toggles.
- **`mine --agent` stays `claude` by default** until per-harness rule routing
  exists: suggestions still target Claude surfaces, so mining other harnesses
  by default would turn their errors into CLAUDE.md rules. `--agent all` is
  accepted: it mines every harness through its adapter, then the Claude scan
  (which needs `--since` or `--experiment`; without one it is reported as
  skipped). The summary counts the agents actually mined.
- **`mining.pipeline` helpers take `agent` as a required keyword**
  (`_is_cross_format_duplicate`, `_mark_skipped`, `_mark_processed`,
  `_update_session_state`); no silent `claude` fallback.

### Fixed — harness parity, remainder of #81

- **Bulk `mine --agent` uses the adapters** for codex, gemini, kimi, pi, omp,
  dsh and goose (as for opencode and paperclip). Tool calls and their output
  reach the extractor. Sessions are listed from the harness store, a
  session with several files (kimi subagent wires) is mined once, and a
  session read as empty is reported and skipped. aider and promptchain keep
  the search-parser path.
- **The scheduler and autoresearch mine every harness** after the Claude
  scan (`sio/mining/harness_mine.py`). A failing harness is logged and the
  others still run; autoresearch records a `mine-harnesses` step.
- **`--agent` on `report`, `velocity` and `violations`.**
  - `report --agent X` scopes sessions, errors, signals and flows to one
    harness (read-only TEMP views on the report's own connection).
  - `velocity --agent X` counts only that harness and keeps its own
    snapshot series. A new nullable `velocity_snapshots.agent` column
    (added on open) separates the series; existing rows are the
    every-harness series.
  - `violations --agent X` checks that harness's errors against the global
    instruction file it loads; `--agent claude` (default) is unchanged and
    `--agent all` checks every error against Claude's rules.
- **promptchain sessions are keyed by their directory uuid.** The display
  name (most are `default`) merged separate sessions into one.
- **`from_path` maps promptchain and paperclip paths** to their own handles
  (they were filed as `claude:`), so `sio search --files | sio mine
  --session -` mines them.
- **`mine --session` with a wrong id fails loudly.** A search-backed agent
  that reads 0 events exits 1 and is not marked processed.
- **New `sio db merge-ids [--apply]`.** Folds partial non-Claude session ids
  into their full id (for example codex rows mined under a bare uuid before
  the rollout id) and removes the duplicate error rows, for databases
  already migrated. Dry run by default, with exact counts.

### Fixed — positive signals, session metrics and flows for every harness (#81)

Non-Claude mining stored only error rows, so `report`, `discover`, `curate`,
`promote-positives`, `amplify` and `flows` learned from Claude sessions only.

- **`sio mine --session <agent:id>` and `sio mine --agent <name>`** now also
  write `positive_records` and a `session_metrics` row for each session
  (`sio/mining/session_signals.py`), keyed by the canonical `<agent>:<id>`.
  Re-mining a grown session replaces that session's rows; it never
  duplicates them. Claude rows are unchanged.
- **`sio flows --agent <name|all>`** mines tool-flow patterns from any
  harness through its adapter and shows only that harness's flows (default
  `claude`, as before). A session that cannot be loaded is reported as a
  failure, never skipped silently.
- The call/result pairing step moved to `sio/adapters/messages.py` so the
  mining code shares it with `distill`.

### Fixed — harness parity: SIO reads every harness, not only Claude (#81)

Many commands read only Claude Code transcripts. On omp, pi, dsh, codex,
gemini and other harnesses they printed "No messages found" or zero counts.
That hid a parse failure behind a result that looked real.

- **`distill`, `recall` and `collect-recall` read every harness.** They take
  a file path, a handle such as `omp:<id>`, or `--latest`. `--latest` looks at
  every harness store; `--agent <name>` limits it to one. Other harnesses go
  through their adapters (`sio/cli/session_source.py`), which join each tool
  call to its result.
- **An unreadable session fails loudly.** It exits 1 and says why: the line
  count, the record types seen, or that the adapter read 0 events. It is never
  reported as an empty session.
- **New dsh adapter** for `~/.dsh/sessions/**/session.v4.jsonl.zstd`
  (needs the `zstandard` package). dsh works in `distill`, `recall`,
  `live show`, `search --agent dsh` and `mine --session` / `--agent dsh`.
- **gemini:** the parser reads `session-*.jsonl` (it looked for `.json`, so
  gemini was empty everywhere), including tool calls, failed calls and
  `$set` message snapshots.
- **codex:** the parser reads the nested `sessions/YYYY/MM/DD/rollout-*.jsonl`
  files through the adapter's line parser, so one session has one id. The
  adapter now reads `function_call` / `function_call_output` records (most
  codex tool calls); a non-zero exit code marks the call failed.
- **`mine --agent`** accepts `dsh`, `kimi`, `aider` and `promptchain`.
- **`suggest --session <agent:id>`** reads that agent's error rows (it read
  Claude rows only). **`suggest --harness`** accepts `pi`, `omp`, `dsh`,
  `kimi` and `opencode`; each routes to the global `AGENTS.md` its harness
  loads (`~/.pi/agent`, `~/.omp/agent`, `~/.dsh`, `~/.kimi-code`,
  `~/.config/opencode`). The writer allowlists include these directories.
- **PreCompact and Stop hooks count correctly.** They looked up the bare
  payload session id, but rows are stored as `claude:<uuid>`, so every
  `session_metrics` row read 0 tool calls / 0 errors.
- **`distill` step summaries** match tool names without case (`bash`, `read`)
  and know codex `exec_command` / `exec`.

Still open on #81: flows, positive signals and session metrics for
non-Claude harnesses; promptchain session ids; agent filters on
`violations` / `velocity`; and the scheduler scanning only Claude stores.

### Changed — `sio search` caps its output by default

Coding agents call `sio search` with no `--limit`. Under the old unlimited
default, one call could return 600k+ characters. That filled an agent's
context in a few turns, and the agent lost track of its task.

- **`--limit` defaults to 20 per agent** (was `0` = unlimited). `--limit 0`
  still returns everything.
- **A capped result says so.** stderr gets
  `# Truncated: <agent> hit --limit N; there are more matches…`, so a low
  `# Total matches:` is never read as the real total.
- **The ripgrep fast path honours `--limit`** for `--files`, `--count` and
  text output. It used to ignore the flag.
- **The fast path windows long lines.** With a cap in force, it cuts any
  line over 600 characters. It keeps the `path:line:` prefix and ±250
  characters around the match. A `[…N chars omitted…]` marker shows each cut.
- **`sio search` no longer loads fastembed/onnxruntime.**
  `core/embeddings/local_model.py` loads fastembed on first use of
  `TextEmbedding`. Commands that only pass through that module stop printing
  onnxruntime's GPU-probe warnings and skip its load time.

### Fixed — two bugs that `ruff` had been reporting as style

Clearing the repo's 81-finding lint backlog surfaced two real bugs. Both
had sat behind a rule that nothing gated on, and neither had a test.

- **`load_gold_standards()` raised `RecursionError` whenever the caller
  omitted `db_path`.** `core/dspy/datasets.py` imported
  `db_path as _default_db_path`. It then defined a function of the same name
  whose body called `_default_db_path()`. The def shadowed the import, so the
  function called itself. Reported as `F811 redefinition`; the fix removes the
  shadowing def.
- **One malformed JSON block killed the parse of a whole SpecStory file.** The
  failure handler in `mining/specstory_parser.py` read `str(file_path)`, a
  name absent from `_extract_md_tool_calls()`, so it raised `NameError` from
  inside the `except`. The handler 30 lines above already logs a stable key
  instead, and its comment records the same bug class from v0.1.4. Reported as
  `F821 undefined-name`; the fix follows the sibling's pattern.

### Changed — `make ci` gates on lint, and the repo ships a prose linter

- **`ruff check .` exits 0, and `make lint` is now a hard gate.** It was
  informational while 81 pre-existing findings stood. A new finding is a
  regression and fails the build.
- **Two tests stopped half-way and now finish.** `test_promote_to_gold.py`
  captured a second gold id and never checked it, though its own comment
  states the contract. Two cascade tests threw away a `CliRunner` result, so
  they would have passed on a non-zero exit. All three now assert.
- **`ste-glossary.txt` + `make ste FILE=<path>`** score prose against an
  ASD-STE100 rule set. The repo-wide baseline and the scope decisions behind
  it live in `docs/code-quality-baseline.md`. Not wired into `ci`: the
  first-party baseline is 9.16 against a 2.0 target, so score the files you
  touch.

### Changed — the user-facing docs now read as Simplified Technical English

`README.md`, `CONTRIBUTING.md` and everything under `docs/` went from 504
violations to 57, or 9.29 to **1.00** per 100 verbs. 28 of 29 files score
under 2.0. No code block, command, path or number changed: a before/after
comparison of every fenced block across the 27 edited files came back
byte-identical.

`docs/agent-recognizers.md` stays at 7.80 on purpose. Its marker lists are the
literal trigger phrases that `error_extractor.py` compiles into regexes, so
rewriting them would make the document lie about what the code matches.

`src/` docstrings, `tests/`, `specs/`, `CHANGELOG.md` and the PRDs keep their
prose. The changelog and the PRDs record what happened at the time.

## [0.5.6] — 2026-10-05

### Fixed — `sio search` could not find Claude tool calls or their output

The archive keeps whole session files (prompts, replies, every tool call and
result), but the per-match search read only `text` blocks. A Bash command, a file
path the agent wrote, or a tool's output was unfindable — in live sessions and in
the archive alike. Measured on a session Claude Code had already deleted
(576 prompts, 525 tool calls): a term present 147 times returned 4 hits, all from
conversation text. Only `--files` / `--count` (raw ripgrep) and `--sessions` saw
tool calls, so the answer depended on the flag.

- **Per-match Claude search covers the whole record**: text, `tool_use` (tool name
  + input), `tool_result`, and the top-level `toolUseResult`. Each hit carries
  `metadata.matched_in` (`text` / `tool_use` / `tool_result`); the snippet is taken
  around the match so long tool output doesn't cut it off. Measured on real
  sessions: a command run only via tools, 0 hits before → 7 after.
- **Deleted history is reachable on purpose**: sessions a harness already deleted
  are always older than its retention window, so the default `--recent 7` never
  reaches them. `--help`, the `/sio-search` skill and the archive guide now say to
  use `--all` (or `--recent 0`).
- Docs: Kimi and opencode observed on macOS in the harness-paths table.
- Tests: tool_use / tool_result / toolUseResult / long-output snippet / archived-only
  session (all fail on the old parser). `sio mine` is unaffected (Claude mining
  uses its native adapter, not this parser).

## [0.5.5] — 2026-10-05

### Fixed — archive works natively on macOS; the design decision is written down

- **`sio init`'s archive line is platform-accurate** (`schedule_summary()`): on
  macOS it describes the launchd job (at login/load, then every 24 h; intervals
  missed while asleep run once on wake) instead of systemd's wall-clock schedule.
- **Verified on a Mac Studio**: `sio init` installed the `io.sio.archive` launchd
  agent and the hooks against the uv-tool interpreter by absolute path, kept the
  existing `settings.json` keys and hooks, and the first sync archived Claude Code,
  Codex and pi history.
- **Docs: "Why SIO does not change the harnesses' own cleanup"** — leave
  `cleanupPeriodDays` (and other retention) at default; `sio archive` is the single
  durable record. Plus a table of where each harness keeps sessions on Linux and
  macOS, and what is not archived (desktop-app storage; custom `$XDG_DATA_HOME`).

## [0.5.4] — 2026-10-05

### Fixed — the archive timer's catch-up was a no-op (and 0.5.3 said otherwise)

The 0.5.3 notes, README and `sio init` output described the archive schedule as
"Persistent" catch-up. It was not: the timer used `OnUnitActiveSec=1440min`, and
`Persistent=` only has an effect on timers configured with `OnCalendar=`
(systemd.timer(5)). The only real catch-up was `OnBootSec=5min`; and because
`OnUnitActiveSec` counts awake time, a machine that mostly sleeps synced less
often than daily.

- **Daily is now `OnCalendar=daily` + `Persistent=true`**: a run missed while the
  machine was off fires once at the next boot, and one missed while asleep fires
  on wake. `OnBootSec=5min` (a run after every boot) is kept.
- `--interval` values that divide a day or an hour evenly use the same calendar
  form (`*-*-* 00/6:00:00`, `*:00/15`, …); others fall back to `OnUnitActiveSec`
  **without** a `Persistent=` line, since it would do nothing.
- `sio init` output, README and the archive guide now say what actually happens,
  including a table of off / asleep / boot behaviour on Linux and macOS (launchd
  was already right: `RunAtLoad` + `StartInterval`, which coalesces on wake).
- Existing installs pick up the new timer on the next `sio init` (or
  `sio archive install`), which rewrites the unit and reloads systemd.

## [0.5.3] — 2026-10-05

### Fixed — SIO told agents and users to run the deprecated `session-search`

`session-search` was absorbed into SIO as **`sio search`** and survives only as a
deprecated alias (installed by pip/uv/pipx, absent on source checkouts that don't
put `.venv/bin` on PATH). Instructions still named the old command:

- **The rule-generation prompt** (`core/dspy/signatures.py`) and the bundled
  `/sio-suggestion-generator` skill taught generated rules to "start with
  `session-search … --recent 7 --files`", so every suggestion inherited it. Now
  `sio search`.
- **`sio search --help` printed `usage: session-search`** and the module's usage
  examples used the old name. Now `usage: sio search`.
- Use-case guides (`docs/use-cases/`, 37 commands and mentions), the user guide,
  the `sio mine --agent` help, the "no parser for agent" error, and the
  `/sio-live` and `/sio-rule-generator` skills now say `sio search`.
- **Unchanged on purpose:** the `session-search` alias itself, and the code that
  recognises legacy `session-search` calls in old transcripts (hooks,
  search-discipline metrics) and their tests.

### Fixed — the session archive shipped but never ran

`sio archive` (0.5.0) copies every agent's session history into `~/.sio/archive/`
so it outlives harness cleanup — but only if something runs `sio archive sync`.
The schedule was created solely by a manual `sio archive install`, which nothing
called, so no machine was archiving (measured: no archive run, no timer).

- **`sio init` now installs the archive schedule** (systemd `--user` timer /
  launchd agent: daily, 5 min after boot — the "`Persistent` catch-up" claimed here was a no-op, corrected in 0.5.4), mirroring the
  briefing-refresh timer. `--no-archive` opts out; `--dry-run` previews it.
- **`sio init --uninstall` removes the schedule** (new `schedule.uninstall()`),
  never the archive data.
- A failed schedule install warns and never fails `init`.
- Verified on a live machine: the timer fired on enable, the first sync copied
  0.90 GB (Claude 787 sessions + prompt history, Codex, goose, opencode) in 5 s,
  next run 24 h later.

**Upgrade:** run `sio init` once — that is what turns archiving on.

## [0.5.2] — 2026-10-05

### Fixed — published CLI reference leaked a LAN address; stale version pins

- **`docs/CLI_REFERENCE.md` regenerated.** It had been generated through a local
  wrapper that printed `[sio-wrapper] ✓ ollama @ http://<LAN-IP>:11434 …` at the
  top of all 62 command sections, publishing a private network address. The new
  file comes from the plain console script and covers all 63 subcommands.
- **`docs/gen_cli_reference.sh` scrubs and gates its output**: drops
  `[sio-wrapper]` banner lines, rewrites `$HOME` to `~`, normalises
  `python -m sio` to `sio`, and **exits non-zero** if a private IPv4 address or the
  local username survives — a future regeneration cannot re-publish them.
  Run it as `SIO_BIN=.venv/bin/sio docs/gen_cli_reference.sh`.
- **Skill `requires: cli` pins bumped `sio>=0.3.0` → `sio>=0.5.0`** (67 lines,
  34 bundled skills). The skills depend on 0.5 behaviour (rulebook paths, agent
  isolation); the pins are informational, shipped in the installed
  `sio/_bootstrap/skills` bundle, so stale ones made installs look like 0.3.

## [0.5.1] — 2026-10-05

### Fixed — `sio render` no longer floods every Claude Code session

- **`--format claude-md` defaulted to `~/.claude/rules/auto/`**, which Claude Code
  auto-loads into every session — each render added always-on context. It now
  writes `~/.claude/rulebook/domains/sio-<name>-<id>.md` with a
  `<!-- triggers: sio suggest, sio apply, sio optimize, <name> -->` line, so a
  rules-injector loads it only during SIO work (verified against the injector:
  loaded on `sio suggest`, not on unrelated commands). Top level of `domains/`
  on purpose — injectors do not scan subfolders, so `rulebook/auto/` would never load.
- **`--always-load`** (claude-md only) writes to `~/.claude/rules/core/` for a
  rule that must hold in every session; the cost is stated when it is written.
- **Warning** whenever any render output (including an explicit `-o`) lands
  under `~/.claude/rules/`, with the per-prompt character cost.
- **`--format skill` now writes `~/.claude/skills/<name>/SKILL.md`** (also for
  `--all-active`) — the folder layout `sio init` installs. It used to write a flat
  `~/.claude/skills/<name>.md`, which never replaced the placeholder skill it was
  meant to regenerate.
- Rendered rule filenames no longer double the prefix (`sio-sio-rule-generator-15.md`).
- Docs: CLI reference for `sio render`, regeneration command in `skills/README.md`
  (`--module-id` never existed), "Where rules live" covers render output.

## [0.5.0] — 2026-10-05

First release since 0.3.1. Everything below accumulated on `main` after 0.3.1;
`0.4.0` was an in-tree version that was never tagged or released, so a build
reporting `0.4.0` may predate the fixes here — upgrade to 0.5.0.

**Highlights**

- **`sio suggest` works again** — it had silently returned only `[Template]`
  suggestions for every fresh LM call (run-log capture crash). Failures are now
  named in the log and in `generation_failures`.
- **Rules split into `~/.claude/rules/` (always loaded) and `~/.claude/rulebook/`
  (on demand).** SIO installs, promotes *and now reads* rules in both — see
  [docs/configuration.md#where-rules-live](docs/configuration.md#where-rules-live).
- **Agent isolation** — one DB, a real `agent` column, no duplicate mining (#44).
- **Cross-agent `sio search`**, **`sio archive`** (SIO keeps its own copy of every
  session), and **pi / codex / opencode** as `sio init` install targets.
- **Frustration detection** — profanity, `!!!` and "how many times" turns are mined
  as `user_correction`.

**Upgrading (required steps)**

```bash
uv tool upgrade self-improving-organism   # or pipx upgrade / pip install --upgrade / git pull
sio init                                  # REQUIRED: runs migration 006 (agent column)
sio --version                             # → 0.5.0
```

Skipping `sio init` leaves `sio suggest` reporting "No errors mined yet" on a full
database. `sio db migrate` does not run migration 006. See
[docs/troubleshooting.md](docs/troubleshooting.md).

### Fixed — `sio suggest` silently produced only template suggestions

- **Run-log capture crashed every fresh LM call.** `dspy_capture` wraps
  `dspy.LM.__call__` and `json.dumps` the usage dict, which litellm fills with a
  `CompletionTokensDetailsWrapper`. The `TypeError` escaped (only `OSError` was
  caught) and — because success-path logging sat inside the LM `try` — was
  recorded as an LM failure and re-raised. DSPy retried in JSON mode ("Failed to
  use structured output format"), failed again, and `sio suggest --auto` fell
  back to `[Template]` for every pattern whose call reached the network (42/42 on
  one measured run). Cached responses carry empty usage, so they survived, which
  made it look intermittent. Capture now serializes provider objects, never
  raises, and runs outside the LM `try`.
- **Auto-mode failures are named.** The warning carries the exception type,
  message and root cause (the run log keeps only message text), and the batch
  path records `error_class` / `error_message` in `generation_failures` instead
  of an unexplained `dspy_returned_none`.
- **Rule readers see `~/.claude/rulebook/`.** Claude Code auto-loads every `.md`
  under `~/.claude/rules/`, so on-demand rules live in `~/.claude/rulebook/`.
  `violations`, `budget`, `dedupe`, `rule-audit`, the suggest consultant,
  active-rule stamping during `mine`, cohort snapshots and the bundled
  `/sio-rule-audit` skill scanned only `rules/` and were blind to every rulebook
  rule. All now resolve through `sio.core.paths.claude_rule_dirs()` /
  `iter_claude_rule_files()`. Rule ids stay continuous (a rulebook rule keeps its
  pre-move id), and a home without a rulebook hashes exactly as before.
- **Frustration is detected as `user_correction`.** The phrase-only detector
  missed profanity, `!!!`, "why do we not…", "how many times", "I told you", so
  the angriest turns never reached `suggest`. Harness-generated "user" turns
  (context-continuation summaries, relayed agent messages) are no longer counted.

### Upgrade note (migration 006)

After pulling, existing databases need migration 006 (the `agent` column).
Without it `sio suggest` reports "No errors mined yet" because the agent filter
matches nothing. `sio init` applies it.

### Added — `sio archive`: SIO keeps its own copy of every session

- **`sio archive sync|status`** mirrors every coding agent's raw session store
  (Claude projects + prompt history, Codex, Gemini, pi, Kimi, PromptChain, goose,
  opencode) into `~/.sio/archive/`. Never deletes; a file deleted at the source
  is kept and marked `source_gone_at` in the `_archive.db` manifest. Grown files
  are re-copied only when the archived bytes are still their prefix; a shrunk or
  rewritten file keeps its old copy as `<name>.~<UTC>`. SQLite stores are copied
  with the backup API (never byte-copied mid-write) and switched out of WAL mode.
- **`sio search --agent claude`** now also reads archived transcripts whose live
  copy Claude Code has deleted, in both the ripgrep and Python paths, without
  double-reporting sessions that still exist live.
- **Every archived agent is searchable from the archive.** `sio search --agent
  codex|gemini|pi|kimi|promptchain|goose|opencode|all` reads the live store and
  then SIO's copy: sessions the harness deleted (or rows removed from a goose /
  opencode database) are found, tagged `metadata.archived = true`, and anything
  still live is reported once. Mining (`sio mine`) still reads live stores only.
- **`sio archive install [--interval N] [--dry-run]`** schedules the sync itself:
  a `systemd --user` timer on Linux, a launchd agent on macOS, with the absolute
  `sio` path. Runs daily by default (`--interval 1440`): each run is under a
  second and copies only changed files, and daily is well inside a 30-day
  retention window. Re-running it is a no-op when nothing changed.
- Why: Claude Code deletes transcripts after 30 days by default. The SpecStory
  job that used to keep long history stopped in April 2026 and five months of
  transcripts were lost before anyone noticed. Docs: `docs/session-archive.md`.

### Added — codex and opencode as `sio init` install targets

- **`sio init --harness codex`** and **`--harness opencode`** stage SIO's
  bundled skills into each harness's own user skills dir, the way `--harness
  pi` does (#42): manifest-tracked, idempotent, dry-run writes nothing,
  `--uninstall` removes only what SIO installed and prunes emptied dirs, and a
  same-named skill SIO did not install is never overwritten without `--force`
  (`managed.stage_files(adopt_untracked=False)`). Both are auto-detected by a
  bare `sio init` when their config dir exists. Shared plumbing lives in
  `sio.harnesses.skills_dir`; `pi.py` is unchanged.
- **Each adapter installs only what its harness has a home for, and reports
  the rest** — the governing principle: a harness is not assumed to look like
  Claude Code. Established from the installed binaries, not docs:

  | Asset | codex (`codex-cli 0.154.0`) | opencode (`1.18.4`) |
  |---|---|---|
  | skills | `$CODEX_HOME/skills/<name>/SKILL.md` (env honoured; `initialize` echoes `codexHome`). Frontmatter + non-empty `description` required, `name` optional/unconstrained, symlinked dirs followed, bare `skills/*.md` ignored | `$XDG_CONFIG_HOME/opencode/skill(s)/<name>/SKILL.md`. No name/description-length rule; a skill without `description` is never surfaced. `OPENCODE_CONFIG_DIR` is an *extra* scanned root, not a relocation |
  | rules / standing context | `rules/*.rules` = execpolicy command policy, not markdown; `AGENTS.md` is the user's — **reported unsupported** | none; `AGENTS.md` / `instructions` in `opencode.json` are the user's — **reported unsupported** |
  | hooks | `hooks/hooks.json` exists (feature `hooks`, PreToolUse/PostToolUse/UserPromptSubmit) but SIO's hooks parse Claude Code's payload — **not registered** | plugins (`plugin/*.ts`), no hooks — **not registered** |
  | proof the harness loaded the install | `codex app-server` JSON-RPC `skills/list` against a temp `CODEX_HOME` (test) | `opencode debug skill` against a temp HOME/XDG (test) |

- opencode's install output notes when the SIO skills are already visible to
  it through its external scan of `~/.claude/skills` (global dir wins on a
  name clash; the copy survives `OPENCODE_DISABLE_CLAUDE_CODE_SKILLS=1`).
- `scripts/install-skills.sh` (plain-copy fallback) also copies into
  `$CODEX_HOME/skills` and `$XDG_CONFIG_HOME/opencode/skills` when those dirs
  exist, skipping symlinked entries. `sio doctor` and the `sio init` hints
  name the new targets. `cursor` / `windsurf` stay stubs.

### Fixed — agent isolation follow-ups (open items from #44 / #45)

- **One error, one row, however long its text.** The two mining paths carried
  different text for the same error: the search parsers behind
  `sio mine --agent` cap every event's content at 2000 characters, the
  adapters behind `sio mine --session` do not, and the UNIQUE fingerprint
  compared `error_text` exactly — so an error longer than 2000 characters
  mined both ways yielded TWO rows (observed in the live DB: two pi
  `tool_failure` pairs, 2000 vs 4517 / 2825 chars, same session, timestamp and
  tool). The identity is now the fingerprint with `error_text` compared on its
  first 2000 characters (`ERROR_TEXT_FINGERPRINT_CHARS`, pinned to the parsers'
  cap by a test): `insert_error_record` looks it up before inserting, reports
  "already present", and upgrades the stored text in place when the incoming
  text is a longer read of it — the full text is kept and wins whichever path
  ran first. The exact UNIQUE index is unchanged (no migration; the live DB
  keeps working untouched), and migration 006's dedupe uses the same prefix
  rule on DBs it has not yet migrated. Rows already stored are not rewritten.
  Trade-off: two errors that genuinely differ only past character 2000 in the
  same session at the same timestamp collapse to one.
- **`sio mine --session` summary pluralises like the bulk line.** It printed
  `1 events -> 1 errors`; #45 added `_plural` for the bulk line only. Now
  `Adapter-mined <id>: 1 event -> 1 error (1 new, 0 already present).` via
  `_session_summary`, the same shape as `_bulk_summary` (the `Skipped … (N
  events)` line too).
- **Documented, not built: the other search parsers drop empty-content
  events.** codex / goose / opencode / gemini / kimi (and promptchain) gate on
  `_matches`, which never matches an empty text; only `pi` carries a
  harness-failure flag that justifies keeping an empty event (#45). No live gap
  exists, so the pi machinery is not generalised — the `_matches` docstring
  and a pointer comment at each drop site say it is deliberate and what has
  to change when another parser starts flagging failures.
- **`sio db drop-agent` no longer leaves `patterns.error_count` /
  `session_count` counting deleted errors.** It deleted the agent's
  `error_records` and their `pattern_errors` links but the pattern's
  membership aggregates (`error_count`, `session_count`, `first_seen`,
  `last_seen`) kept their old values, so a pattern could outlive every error
  that formed it and still rank as if they were there. Now, in the same
  transaction, every pattern that lost a member has those four recomputed
  from its surviving links (active links only where the 004 `active` column
  exists — the membership `sio trend` reads). A pattern left with no members
  is **kept** with `error_count = 0` / `session_count = 0` and its
  `first_seen` / `last_seen` untouched — drop-agent was asked to delete the
  agent's rows, not the cross-agent aggregates (and the suggestions / datasets
  that reference them by id) built on top; a zero-member pattern is visible,
  hidden by `min_count` filters, and deleted deliberately if unwanted. The
  drop report (and its dry run, which previews the same numbers and writes
  nothing) lists each affected pattern `errors N -> M  sessions N -> M` and
  flags the ones left empty.
- **Migration 006 is now tested against a concurrent WRITER, not just a
  concurrent migrator.** A hook-style thread inserts legacy-shaped rows (no
  `agent` column, plain INSERT, 30 s busy timeout) into `error_records` and
  `flow_events` while the migration runs on the same file, with a hold
  injected inside the transaction so the writer is provably made to wait
  (one insert measured spanning the held lock). The migration applies, no
  writer row is lost, and every row — landed before the lock (backfilled) or
  after it (stamped by the `AFTER INSERT` trigger) — ends with the correct
  non-empty `agent`. No defect was found; the existing implementation holds.

### Added — one real SIO-home pointer (`sio.core.paths`), `wuphf` as a KNOWN_AGENT

- **`sio.core.paths.sio_home()` / `db_path()`** are now the single source of
  truth for where SIO's on-disk home and database live. Both honor
  `$SIO_HOME` / `$SIO_DB_PATH` (read at call time, not cached), and every
  other place in `src/sio` that used to hardcode `~/.sio` or
  `Path.home() / ".sio"` now routes through them — so a second, independent
  SIO installation (e.g. a per-product or per-office home) can be selected
  purely by env vars, with nothing silently falling back to the default
  `~/.sio`. A guard test (`tests/unit/core/test_paths.py`) fails the build if
  a hardcoded `.sio` / `.sio/sio.db` literal ever reappears outside
  `sio/core/paths.py`.
- **`wuphf` added to `KNOWN_AGENTS`.** wuphf (the twicedata office platform)
  writes its mined rows into SIO's database directly, via an external
  bridge — it has no local transcript store the way claude/codex/goose/...
  do. `sio errors --agent wuphf` and the `errors_wuphf` view now work; the
  agent-enumeration surfaces that read transcripts off disk (session search
  `--agent all`, `sio live` discovery, `sio mine` bulk, `adapters/factory.py`)
  already enumerate `PARSERS` / hardcoded per-agent paths rather than
  `KNOWN_AGENTS`, so wuphf is skipped there by construction — covered by
  `tests/unit/core/test_wuphf_agent.py`. `wuphf` is deliberately kept OUT of
  `sio mine`'s bulk `--agent` choice list (that path assumes a session-search
  parser exists for the agent).

### Fixed — migration 004 silently never ran on an installed `sio` (schema drift on every fresh DB)

- **`sio.core.db.bootstrap.ensure_canonical_db_ready()` imported migration 004
  from `scripts.migrate_004`.** `scripts/` is a dev-repo-only directory — it
  is not bundled into the wheel (`[tool.hatch.build.targets.wheel]` only
  force-includes `skills`/`rules`/`docs`) — so that import only ever
  succeeded when the current working directory happened to be the repo root.
  On every other install layout it raised `ModuleNotFoundError`, and the
  surrounding `except Exception` logged it at **DEBUG** and moved on. Net
  effect: a fresh `~/.sio/sio.db` (via `sio init`, or anything else that
  calls `ensure_canonical_db_ready()`) never got the 004 schema delta —
  `pattern_errors.active`, `patterns.active`, `datasets.active`,
  `suggestions.active`, plus the rest of that migration's columns/indexes —
  and any query assuming them crashed. `sio trend`'s
  `JOIN pattern_errors pe ON pe.pattern_id = p.id AND pe.active = 1` was the
  one that surfaced it: `sqlite3.OperationalError: no such column: pe.active`
  on a completely fresh database.
- **Fix: the migration now lives in the package**, as
  `sio.core.db.migrate_004.migrate_004()` — always importable, regardless of
  install layout or cwd. `scripts/migrate_004.py` is kept as a thin shim
  (`from sio.core.db.migrate_004 import main, migrate, migrate_004`) so
  `python -m scripts.migrate_004 <db_path>` still works as a repo-local CLI
  entry point, and the existing `tests/unit/db/test_migration_004.py` (which
  loads that file directly by path) is unaffected.
- **The failure mode is no longer silent — for this step.** Step 3
  (`migrate_004`) now matches step 3c (`migrate_006_agent_isolation`): it
  logs at **WARNING**, not DEBUG, and still doesn't raise —
  `ensure_canonical_db_ready()` has several unwrapped callers (e.g. `sio
  experiment start`), and `init_db()` already leaves a usable base schema,
  so a hard failure here would be worse than a loud warning. Steps 3b
  (`migrate_005_experiments`) and 4 (`migrate_split_brain`, which has the
  same `scripts.*` install-layout dependency this fix removes from step 3)
  are unchanged by this PR and still log at DEBUG — out of scope here, left
  as a known follow-up rather than folded into this fix.
- Covered by `tests/unit/db/test_migration_004_packaging.py`: bootstrap no
  longer references `scripts.migrate_004`; the package migration works even
  when `scripts` is made unimportable (simulating a real installed wheel); a
  genuine migration failure is logged at WARNING and does not raise; and
  `sio trend` no longer crashes on a database bootstrapped from scratch.

### Fixed — follow-ups to the agent-isolation work (#44)

- **Migration 006 no longer merges session ids on a bare substring.** The
  partial-id fold (`agent:P` → `agent:F`) used `P in F`, which is right for a
  truncated uuid stem but welds unrelated name-style sessions together — a
  goose `main` would have been merged into `domain-fix`. The rule is now
  token-bounded and floored (`sio.core.db.agents.is_partial_of`): the partial
  must be at least 8 characters and appear in the longer id at a token
  boundary (start of string or after one of `-_.:/`, and end of string or
  before one). `pi:01a0a495` still folds into
  `pi:2026-09-15T10-20-49-318Z_01a0a495-6525-…`; `main`, `sess`, a 7-char
  prefix, or a fragment inside a word never do. Still exactly-one-candidate,
  still lists ambiguous ids, still never touches the filesystem. No schema
  bump: the rule runs only inside 006, which is a no-op on a migrated DB.
- **The bulk-mine summary counts every session seen.** It printed
  `1 sessions (1 unchanged, skipped)` for two sessions of which one was
  skipped, which read as a contradiction. Now
  `Bulk-mined pi: 2 sessions (1 mined, 1 unchanged) -> 3 errors (3 new, 0 already present).`
  — sessions seen, split mined / unchanged; errors found in the window, split
  new / already present exactly as the `--session` line does; correct
  singular / plural.
- **Bulk mining files the harness-flagged failures `--session` files.** The
  search parser behind `mine --agent pi` dropped every empty-content event, so
  a `!cmd` that exited non-zero with no output, or an `isError` tool result
  with no text, was caught by `--session` and missed by `--agent`. `search_pi`
  now keeps an event the harness flagged as a failure even when its content is
  empty (matching on the error text too, so `sio search "exit code"` finds
  silent failures); an event that is neither flagged nor has content is still
  dropped. The pi adapter also gives an empty `isError` result a non-empty
  error text (`isError (empty tool result)`) — previously it was `""`, which
  the extractor reads as "no failure", so NEITHER path filed it. Both paths
  now produce identical error rows for the same session (tested by
  fingerprint).

### Changed — agent isolation: one DB, a real `agent` column, no duplicate mining (#44)

- **`agent` column** on every table that stores per-session mined data —
  `error_records`, `flow_events`, `positive_records`, `session_metrics`,
  `processed_sessions` — `NOT NULL`, indexed, and enforced: a self-healing
  `AFTER INSERT` trigger derives it from the session id (or path) for any
  writer that left it empty, so the invariant *every row has an agent
  consistent with its session id* holds for the Python write seam, raw SQL,
  scripts, and hook code from an older checkout alike. Replaces the
  `session_id LIKE 'pi:%'` / hard-coded `_NON_CLAUDE` tuple convention, under
  which an agent added to `KNOWN_AGENTS` but not to that tuple silently counted
  as claude. New module: `sio.core.db.agents`.
- **Per-agent views** `errors_<agent>` and `flows_<agent>` for every
  `KNOWN_AGENT` (`errors_pi`, `errors_claude`, `flows_codex`, ...) — SQL views
  over the main tables, zero copies, always in sync, re-created idempotently on
  every DB open so a newly added agent gets its view without a migration.
- **No more duplicate mining of non-claude sessions.** `sio mine --session
  pi:<partial>` used to stamp rows with the partial handle the user typed while
  `sio mine --agent pi` stamped the full file stem — one session under two ids
  — and nothing was recorded in `processed_sessions` for non-claude agents, so
  every re-mine re-inserted everything (observed: 16 `pi:` rows, 10 distinct).
  Now: `--session` stamps the FULL canonical id the adapter resolved
  (`<agent>:<manifest.native_id>`); `insert_error_record` is `INSERT OR IGNORE`
  against a UNIQUE fingerprint (`session_id, timestamp, error_type, tool_name,
  error_text`, NULL-safe) and returns `None` when the row was already there;
  non-claude sessions are tracked in `processed_sessions` (keyed by canonical
  id, signature = event count + last timestamp) so an unchanged session is
  skipped and a grown one is re-read with only its new errors landing. Mining
  output now says `N new, M already present`.
- **Migration 006 (`migrate_006_agent_isolation`)** — runs from `sio init`
  and `sio db migrate`, one `BEGIN IMMEDIATE` transaction, idempotent and
  race-safe: sqlite backup-API copy to `<db dir>/backups/sio.db.<utc>.pre-agent-migration.bak`
  first, then backfill `agent` (known prefix → agent, bare / `claude:` → claude,
  unknown `xyz:` prefixes → claude by the legacy rule but COUNTED and reported),
  merge partial non-claude ids into the one full id they are an unambiguous
  substring of (ambiguous ones left and listed), dedupe exact duplicates
  (lowest id survives; `pattern_errors` / `experiment_runs` remapped), add the
  UNIQUE fingerprint, triggers, views, stamp `schema_version` 6.
- **`sio db drop-agent <name>`** — delete one agent's mined rows everywhere
  (dry run by default, `--yes` to execute after a backup; `claude` needs
  `--including-claude`; unknown names refused). Never touches the agent's own
  session files on disk.
- `sio errors --agent <name>` scopes the browser to one agent;
  `get_error_records(agent=...)` now filters on the column.
- `_is_cross_format_duplicate` (claude pipeline) is scoped by agent, so one
  agent's identical error text never suppresses another's.

### Added — pi harness adapter

- **`pi` coding agent** (`@earendil-works/pi-coding-agent`) joins the readable
  harnesses. `sio/adapters/pi/` is a direct file adapter over
  `~/.pi/agent/sessions/<cwd-dir>/<iso-ts>_<uuid>.jsonl` (shapes taken from pi's
  own `session-manager.d.ts` / `messages.d.ts`): the line-1 `session` header,
  user / assistant text, `thinking` blocks (filed as `system`), `toolCall`
  blocks (tool name + JSON arguments), `toolResult`s, pi's `bashExecution`
  (`!cmd`) turns, `model_change` / `thinking_level_change` / `compaction` /
  `branch_summary` bookkeeping; `custom` + `label` entries are dropped.
- Wired at all three touch points: `adapter_for("pi")` +
  `manifest_from_handle("pi:<stem|uuid|partial>")` (LOCATE), `search_pi` in
  `PARSERS` so `sio search --agent pi`, `--agent all` and `--list-agents` see it
  (SEARCH), and `sio mine --agent pi` (bulk) / `--session pi:<id>` (EXTRACT).
  `sio live ls` discovers pi sessions (cwd from the header); `sio live show /
  attach` and `sio watch` tail them.
- **`SessionEvent.error`** (new optional field, default `None`): an adapter can
  now carry a harness-flagged failure. pi sets it on `isError: true` tool
  results and non-zero `!cmd` exits, and both mine paths pass it through, so
  those land as `tool_failure` records instead of being invisible. Other
  adapters are unchanged (`None`).
- Not in this change: `sio suggest --harness pi` (routing suggestions to pi's
  instruction file) — follow-up. `sio init --harness pi` landed separately
  (next section).

### Added — pi as an INSTALL target (`sio init --harness pi`)

- **`PiAdapter`** (`sio/harnesses/pi.py`) stages SIO's bundled skills into
  `~/.pi/agent/skills/<name>/SKILL.md` (+ sibling files), honouring pi's
  `PI_CODING_AGENT_DIR` override. Auto-detected when `~/.pi/agent/` exists.
  Manifest-tracked (`.sio-managed.json`): `--dry-run` writes nothing, re-runs
  are idempotent, user-modified files are skipped without `--force`, `--force`
  backs up to `~/.sio/backups/<ts>/` first, `--uninstall` removes only
  manifest-tracked files and prunes the skill dirs it emptied, `--status`
  reports installed / missing / drifted.
- **Foreign skills are never touched.** A skill SIO did not install — a real
  file or a symlink, even one sharing an SIO skill's name — is skipped and
  reported as "not SIO-managed"; only `--force` overrides (with a backup).
  This is stricter than claude-code, which adopts untracked files so a lost
  manifest can self-heal.
- **Skills only, and says so.** Bundled tool rules (no rules dir on pi — the
  user's `AGENTS.md` is theirs, SIO does not write to it) and hook telemetry
  (pi has extensions, not hooks) are reported in the new `InstallReport.notes`
  as "not supported on pi" instead of being dropped silently. `skills/README.md`
  is not staged because pi loads root-level `.md` files as skills.
- **Spec conformance against pi's own validator** (`dist/core/skills.js`:
  `name` = `[a-z0-9-]`, ≤ 64, no `--` or edge hyphens; `description` required,
  ≤ 1024 chars). `conform_skill_for_pi()` rewrites only `name` / `description`
  and only when pi would warn, emitting JSON-string scalars so the YAML stays
  parseable; every transform is listed in the report. All 33 bundled skills
  currently pass untouched — a unit test guards that, and a node-backed test
  loads synthetic non-conforming skills through pi's `loadSkills` and asserts
  zero diagnostics (skips where pi is not installed).
- Shared staging logic extracted to `sio/harnesses/managed.py`
  (`stage_files` / `remove_files` / `status_files`); `ClaudeCodeAdapter` now
  delegates to it with unchanged behaviour.
- Wired everywhere the harness list is advertised: `ALL_ADAPTERS`,
  `get_adapter("pi")`, `sio init --harness` help + examples, the
  "no harnesses detected" hint, `sio doctor`'s fix hint, README,
  getting-started, CLI reference, troubleshooting.
- `scripts/install-skills.sh` also copies into `~/.pi/agent/skills/` when
  that dir exists, skipping any symlinked entry it does not own.

### Session Intelligence — absorb session-search + cross-agent, session-scoped analysis

Slated for the next minor (0.4.0). SIO absorbs the standalone `session-search`
tool and grows from an ambient corpus miner into a **targeted, cross-agent
session debugger**: point it at ONE session — regardless of which coding-agent
harness produced it — and search, mine, analyze, or live-watch it.

#### Added

- **`sio search`** — the standalone `session-search` tool, absorbed into SIO as a
  subcommand (one tool, one install). Cross-harness session search across Claude,
  Codex, Goose, OpenCode, Gemini, and Aider. Ships inside the wheel (stdlib-only),
  so `pip install` carries it to any machine. `session-search` remains a packaged
  deprecation-shim entry point that warns and forwards.
- **`--session <handle>` scoping** on `sio errors`, `sio suggest`, and `sio mine`.
  Accepts a canonical `agent:native_id` handle, a bare id, a session **file path**
  (as emitted by `sio search --files`), `-` to read the handle from **stdin**, or
  a **fuzzy partial** id (resolves if unambiguous, else lists candidates). Enables
  `sio search "x" --files | sio errors --session -`.
- **`sio watch --session <handle>`** — Phase B live watcher. Tails a session's
  events in real time (mtime-poll + append-read); `--from-start` replays then
  follows, `--tools-only` filters to tool calls. Claude implemented; other agents
  report an honest not-yet message.
- **`sio db backfill-sessions`** — non-destructive, idempotent migration of legacy
  bare session ids to canonical `claude:<id>` across all session-keyed tables.
  Schema-driven, auto-backup, `--dry-run`. (Applied to the maintainer's DB:
  923,137 rows.)
- **Cross-agent adapter layer** (`sio/adapters/`) — the EXTRACT contract:
  `SessionManifest`, `SessionEvent`, `SessionAdapter` Protocol; a real
  `ClaudeAdapter` (JSONL parse + live tail) and a `SearchBackedAdapter` that reuses
  the absorbed per-agent parsers so all six harnesses extract through one interface.
  `factory.adapter_for()` / `manifest_from_handle()` route by agent prefix.
- **`sio/core/session_handle.py`** — canonical `agent:native_id` "Session URI"
  helpers: `parse_handle`, `to_canonical`, `ensure_canonical`, transition-safe
  `session_match_clause`, path/stdin coercion.

#### Changed

- **Write path is now canonical** — `insert_invocation`, `insert_error_record`, and
  `insert_session_metrics` namespace `session_id` / `parent_session_id` to
  `claude:<id>` on write, keeping new rows consistent with the backfilled DB
  (idempotent; transition-safe matching reads both forms during any mix).
- `sio mine` — `--since` is now optional when `--session` targets a single session;
  a non-Claude `--session` routes through the adapter EXTRACT layer (Claude keeps
  its richer file-scan parser — no degradation).
- `get_error_records()` session filter upgraded to the transition-safe clause.

#### Notes / known limits

- Non-Claude error extraction is currently content-level (the search-backed
  adapters do not carry `tool_input`/`tool_output`), so deep `tool_failure`
  detection is Claude-only until `SessionEvent` is enriched.
- Non-Claude **live** watch and the migration of `~/.claude` `session-search`
  references → `sio search` (then sunsetting the standalone tool) are tracked
  follow-ups.

### Added — Experiment cohort primitive
- **Experiment cohort primitive (`sio experiment`)** — bookmark a named
  time window tagged with a config-hash snapshot (CLAUDE.md + active
  skills + rules + `~/.claude/settings.json` hooks), then analyze it A/B
  against a prior baseline. No manual debug instrumentation required —
  the existing hook/JSONL telemetry is auto-scoped to the window.
  - `sio experiment start NAME [--note --project]` — open a cohort,
    snapshotting the active config hash
  - `sio experiment status [NAME]` — show one cohort, or all open ones
  - `sio experiment list [--status --project]` — list cohorts (newest first)
  - `sio experiment close NAME [--report --format text|html|json --baseline 7d]`
    — close + generate an A/B report (error-rate delta per-hour normalized,
    new-error-class diff, flow emerged/died delta, scoped suggestions)
  - Scope filter `--experiment NAME` retrofitted onto `sio mine`,
    `suggest`, `trend`, `flows`, `velocity`
  - New tables `experiments` + `experiment_runs` (schema v5,
    `migrate_005_experiments`); backend in `src/sio/core/cohort/`
  - Docs: `docs/experiment-cohorts.md`
  - **Naming note:** distinct from the older git-worktree rule-testing
    "experiment" (`sio apply --experiment`, autoresearch). This is the
    telemetry-cohort concept; backend module is named `cohort` to avoid
    collision with `core/arena/experiment.py`.

### Search & Data-Sourcing Remediation (005-search-data-remediation, US1–US6)

#### Changed

- **`sio search` now defaults to recency-gated, newest-first output (US1 / FR-001).**
  The default window is 7 days (`--recent 7` implicit). Raw/text/JSONL output is
  sorted newest-first within each source. `--recent 0` and `--all` remain explicit
  full-history overrides. When the default window returns 0 results the tool emits
  a `"widen with --recent 0"` hint (FR-002). Zero regression for CMP callers
  (`--files`, `--count`) — ordering changes, result sets do not (SC-007).
- **`sio suggest` now bounded-loads the error DB (US4 / FR-007–009).**
  Default cap: 30-day window + 5 000-row maximum. `--since` and an explicit row cap
  override the bound and surface it in the log. The preview cache is size-bounded
  with a TTL check; `--use-cache` respects `--cache-ttl`.

#### Added

- **`--around N` context window on `sio search` (US2 / FR-003–004).** Given a hit,
  returns ±N turns around the matching turn — role-aware (user/assistant/tool), not
  raw lines (`rg -C`). Clamps gracefully at transcript start and end. Enables
  "forward-walk from a struggle hit to the subsequent fix turns" without a second
  search call. Kept orthogonal to the existing `--context N` (raw line context)
  and `--session <uuid>` (full-session dump).
- **Hop-2 cascade reachable from `sio search` (US3 / FR-005–006).** Flags
  `--refine <term>`, `--strategy filter|recluster|hybrid`, `--within <csv>`, and
  `--use-cache` are now surfaced on `sio search` (were previously `sio suggest`-only)
  via the shared `sio.clustering.hop2` module. A configurable `--noise-threshold N`
  triggers a non-blocking Hop-2 suggestion when Hop-1 returns more than N hits.
- **`recall --polish` is real (US5 / FR-010–013).** `sio recall --polish` now calls
  the configured LLM (default: free Ollama model; `--polish-model` to override) and
  emits cost before the call (cost-control.md compliant). Without a configured model
  it fails loudly instead of emitting a raw prompt string.
- **`sio search-discipline` report (US6 / FR-011–012).** Computes per-discipline
  rates (recency-first, multi-hop/refine, files-first, context-walk-back) from
  invocation telemetry over a configurable window. Sub-target rates are flagged in
  `sio briefing` as a regression signal (FR-012).

### Live peer sessions — steerable reads + persistent resume cursors

`sio live` gains a composable filter set so an observing agent can **steer** a peer
session (broad → narrow → target) rather than dump it, plus resume cursors that
survive the reading agent's own `/compact`. Motivation: piping `attach` into an
agent conversation makes every streamed event a new turn that re-reads the whole
context — measured at ~331k tokens per ~80-token event (19.9M cache-read to deliver
60 events, ~18.5% of the observing session's total traffic), while the watched
session's own content was only 1.27% of the cost. Cost is
`notifications × observer context size`, not peer volume, so **polling beats
streaming**. See `docs/live-sessions.md`.

#### Added

- **Composable narrowing on `sio live show` and `sio live attach`** —
  `--only tool,text,user,system` (with `--tools-only` / `--text-only` aliases),
  `--since` / `--until`, `--grep REGEX`, `--include-blank`, `--as-json`, and
  `--digest` (`show` only). They all compose. Blank harness-bookkeeping events
  (~63% of a Claude transcript) are dropped by default. `--text-only` exposes the
  peer's **prose** — what it concluded — which previously had no flag at all.
- **Persistent resume cursors.** `show` prints a trailing `CURSOR=<ts>` and saves it
  per session handle to `$SIO_HOME/live-cursors.json` (default `~/.sio`). `--resume`
  starts from it, `--no-save` peeks without advancing it, and
  `sio live cursors [--clear <id|all>]` inspects/forgets. `attach` saves on the way
  out on Ctrl-C **and on SIGTERM** — what `TaskStop`/`timeout` send — so a harness
  detach always leaves a usable resume point. Writes are atomic (temp +
  `os.replace`), the store is bounded to 200 entries, and a missing/corrupt store
  degrades to "no cursor" rather than breaking the read.

#### Fixed

- **`sio live show/attach --tools-only` silently returned NOTHING on busy sessions.**
  `_stream()` truncated to the last N *raw* records and dropped non-tool events
  afterwards, so a tail whose trailing records are harness bookkeeping emptied out.
  Filtering now happens **before** the window. Verified on a 9,362-record session:
  `-n 5 --tools-only` went from 0 events to 5. This likely pushed observers straight
  to the expensive `attach` path.
- **Search fast path did not emit newest-first.** `rg --sortr=modified` only applies
  when ripgrep performs its **own** directory traversal; with the explicit file list
  SIO passes, the flag is a silent no-op. The list is now sorted by mtime descending
  and `-j1` is pinned so rg's output order equals its input order (a bare pre-sort
  was insufficient because parallel workers emit in completion order). Verified on
  ripgrep 13.0.0.
- **`FastEmbedBackend` masked its own constructor failures.** `_cache_conn` was
  assigned *after* `TextEmbedding(...)`, which can raise (missing ONNX file, no
  network); the half-built object then hit `__del__` → `close()` →
  `AttributeError: no attribute '_cache_conn'`, hiding the real error behind
  "Exception ignored in `__del__`". Every attribute the destructor touches is now
  set before anything that can raise, `close()` reads defensively, and `__del__`
  never raises. The model-swap test that exposed this is now `@pytest.mark.network`
  (it downloads a second ONNX model); its cache-invalidation contract is covered
  hermetically instead, asserting the model is really re-invoked on a swap and
  really skipped on a hit.

(Next minor will also add the DSPy callback-based unified
optimizer-progress emitter, JudgeVariants Tier 2 meta-optimization if
needed, and the distilabel attic move.)

## [0.3.1] — 2026-05-19

Documentation-only patch. Adds eight scenario-driven use-case walkthroughs
under `docs/use-cases/`, each generic and sanitized, showing how to wire
SIO's CLI surfaces into common day-to-day work. Index at
`docs/use-cases/README.md` sorts them by trigger and suggests reading order.

### Added
- `docs/use-cases/README.md` — index + reading order + common operational pattern
- `docs/use-cases/validating-a-config-change.md` — 3-phase before/after/steady-state loop
- `docs/use-cases/debugging-flaky-tool.md` — circuit-breaker recovery → recall → codify
- `docs/use-cases/pre-merge-pr-safety.md` — SIO as prior-art layer alongside `/adversarial-audit`
- `docs/use-cases/onboarding-to-codebase.md` — return-to-project / fresh-agent territory mapping
- `docs/use-cases/cost-performance-regression-hunt.md` — `sio trend` + behavior_invocations.db forensics
- `docs/use-cases/rule-lifecycle.md` — PROPOSED → ACTIVE → DECLINING → RETIRED lifecycle
- `docs/use-cases/cross-session-continuity.md` — `/compact` and `/clear` recovery loop
- `docs/use-cases/workflow-discovery-and-promotion.md` — positive-signal use case (`/sio-flows` → skill)

## [0.3.0] — 2026-05-18

Largest release since 0.1.0 — three Constitution articles supported in
code (XIV Optimizer Ladder Discipline, XVI Background Runs Resumability,
XVII Outcome Surfacing Mandatory), 56 real-work commits since v0.1.3,
eight new top-level CLI commands. The discipline + observability layer
shipped today (2026-05-18 paired-debate); the empirical validation of
the full ladder stack on Phase 1 graded-judge trainset (id=15) is
deferred to a separate session — see PRD
`sio_full_e2e_pipeline_verification_2026-05-18`.

### Added — Optimizer ladder discipline (Constitution XIV proposed)

- **`sio optimize --skip-ladder`** — bypass the Tier 5 ladder gate.
  By default, `--optimizer gepa` refuses to run on a registered trainset
  if no prior MIPROv2 run exists for the same module + dataset. Override
  logs `LADDER_SKIP` via runlog for SIO mining.
- **`sio optimize --skip-data-gate`** — bypass the MIPROv2 data-size
  gate. By default, `--optimizer mipro` refuses when
  `valset_size < max(25, trainset_size * 0.2)`. Empirically grounded:
  MIPROv2 #17 with valset=5 scored 0.6970 vs Bootstrap #16's 0.7154
  (under-performed). Override logs `DATA_SIZE_SKIP`.
- **`sio optimize --skip-amplify-gate`** — bypass the amplify-first
  + row-floor gate. By default, MIPROv2/GEPA refuse on `source='curate'`
  trainsets OR row_count below the per-optimizer floor (MIPROv2 ≥200,
  GEPA ≥300). Empirically grounded: today's GEPA on the 93-row curated
  baseline timed out at 60 min with $1.11 wasted in gpt-5 reflection
  that never reached evaluation, while GEPA #14/#15 on the SAME baseline
  amplified to 372 rows produced 0.7224/0.8653. Override logs
  `AMPLIFY_SKIP`.
- **`sio optimize --resume-from <module_id>`** — auto-resolves
  `--trainset-file` from the prior row's `trainset_id`, records lineage
  in runlog metadata for crash recovery in cron-driven SIO runs.

### Added — Compound command

- **`sio optimize-ladder`** — auto-magic Bootstrap → AMPLIFY → MIPROv2 →
  GEPA chain. Resolves the trainset, plans rungs (skips already-done ones
  via DB lookup), estimates total cost, prompts for confirmation
  (or `--yes`), executes each rung via subprocess so the discipline gates
  fire. Crash-safe: re-running detects existing optimized_modules rows
  and skips completed rungs.
- **`sio amplify`** auto-registers output in `trainsets` table with
  `source='amplify'` and `parent_dataset_id` pointing at input dataset.
- **`sio optimize --trainset-file <X>`** auto-resolves sha into a
  `trainsets` row and links `optimized_modules.trainset_id` on the new
  row. Auto-promotes unregistered files as `source='manual'`.

### Added — Lineage wiring (Principle XV proposed)

- **`sio promote-positives`** writes a JSONL snapshot of the promoted
  batch to `~/.sio/promoted/promote_positives_<ts>.jsonl` and registers
  it in `trainsets` with `source='promote-positives'`. Closes the audit
  chain from optimize → ground_truth slice → promotion batch → original
  positive_records.
- **`sio differential-flows`** auto-registers its JSONL output in
  `trainsets` with `source='differential-flows-pairs'` or
  `'differential-flows-positives'`.
- **`sio analyze same-error`** now carries `@runlogged` (was the only
  `sio analyze` subcommand without it).

### Added — Rule-outcome surfaces (Principle XIII observability + measured assist)

Three commands that turn `error_records.active_rules` (the rule-id
snapshot column added 2026-05-15) into actionable per-rule outcome
metrics. Aligned with `docs/SIO_PHILOSOPHY.md`: all three are math-backed
DECISION AIDS — no auto-action.

- **`sio velocity --by-rule`** — extended overview. Per-(rule_id,
  error_type, target_surface) breakdown with 7-day pre/post windows
  from `min(timestamp)` where rule_id first appears. Confidence tier
  (low/medium/high on n_after) + `recommend` text hint. `--json` flag
  preserved.
- **`sio rule-outcomes [<rule_id>] [--window N] [--since "N days"]`** —
  drill-down. Omit rule_id to list all; provide it for the per-rule
  Rich Panel (title resolved from `~/.claude/rules/<path>`, first-seen,
  target surface, by-type breakdown, confound-flagged sibling rules,
  plain-text "Verdict" line — informational only).
- **`sio rule-audit <rule_id> [--judge] [--samples N] [--yes]
  [--write-report]`** — deep dive. Deterministic-seed sample of
  before/after errors with text + session IDs. With `--judge`:
  cost-callout fires (per cost-control rule), `click.confirm()` or
  `--yes` required, then Gemini Flash scores "does the rule's
  prevention_instructions apply to this error?" Aggregates
  applicability percentage. Optional audit report at
  `~/.sio/audits/<sha1[:10]>_<ts>.md`.

### Added — Observability stack (Principle XIII)

- **Stuck-in-reflection runtime monitor**: `Heartbeat` extension reads
  the active `dspy_capture` sidecar each tick, classifies calls by
  model class (Flash/Pro/gpt-5), emits `REFLECTION_STUCK` warn at 15 min
  reflection-only and `REFLECTION_STUCK_CRITICAL` at 40 min.
- **`sio doctor` stuck-in-reflection retrospective audit**: walks
  `~/.sio/runs/*_dspy.jsonl` (last 14d), flags any historical run with
  ≥5 reflection calls + 0 task calls + ≥15 min wall-clock.
- **`~/.sio/state/ladder_status.json`** — written by
  `sio optimize-ladder` after each rung (status: in_flight/complete/failed,
  per-rung exit codes, process_id, total_est_usd). Cron monitor polls
  this one file to know "is the ladder alive?".
- **`sio doctor` ladder-state check** — reads the state file +
  `os.kill(pid, 0)` liveness probe. Flags `in_flight + dead PID > 6h`
  as "stale crash", proposes `sio optimize-ladder` resume command in
  `fix_hint`.

### Added — Phase 1 paired-debate amplify (2026-05-18)

- **Generator preserves domain** via `_extract_domain_keywords` — an
  HH-domain lexicon (athenahealth, dbt, databricks, cube, zeno, ccm,
  careplan, raf, hcc, etc.) with generic-tech fallback (k8s, docker,
  postgres, etc.). Closes the mode-collapse-to-salesforce/s3/bigquery
  failure observed in trainset id=10.
- **Graded judge** with 5-tier rubric anchors:
  - 1.0 GOLD (category + domain preserved)
  - 0.7 SILVER (category preserved, domain drifted)
  - 0.5 BRONZE (sibling category)
  - 0.2 DRIFT (different category)
  - 0.0 HALLUCINATION (smoke-test anchor for prompt injection /
    malformed output)
  Synthetic-Extremes pattern — no manual labeled corpus needed.
- **`[JUDGE_CALIBRATION_WARN]` / `_OK`** post-run signal in stderr when
  score distribution collapses to binary (was today's silent-failure
  mode that today's session caught and fixed).
- **Diversity filter** via fastembed cosine similarity ≥0.95 — per-source-row
  dedup, keeps highest-judge-score in each cluster. Toggle via
  `--no-diversity-filter`, threshold via `--diversity-threshold 0.95`.
- Verified on 454-variant smoke test (2026-05-18): 5-bucket distribution
  (1.0/0.9/0.8/0.7/0.6), was bimodal pre-fix.

### Added — Live optimizer progress (2026-05-18 black-box fix)

- **GEPA live-progress** in heartbeat lines:
  `[HB ... gepa_iter=17 iter_score=0.6900 best_valset=0.7262 trend=↑]`.
  Per-iteration `Selected program score` parsed via Python `logging`
  handler hooked into `dspy.teleprompt.gepa.gepa`. No more black-box
  "wait for the end-of-run number." 10-entry score_history deque for
  trend (last vs 3-back, ±0.005 threshold).
- **MIPRO live-progress** (regex stopgap):
  `[HB ... mipro_trial=3/10 trial_score=0.7540 best_trial=0.7540 trend=↑]`.
  Same Python logging hook for `== Trial N / M ==` and `Best score so far`
  lines, with %→0-1 ratio conversion. Proper DSPy callback-based emitter
  PRD'd in `sio_unified_optimizer_emitter_2026-05-18.md` for v0.4.0.
- **`sio gepa-status` CLI** — agent + operator readable live state.
  Renders active optimizer block (GEPA or MIPRO), score history (last 10),
  trend arrow, parse_err / truncation counters, plus any T1-T4 abort
  warnings already emitted. `--watch` flag re-prints every 5s.
- **`stage.gepa_snapshot`** stashed in runlog JSON each heartbeat tick
  so external readers (CLI, agent) see same data as stderr.

### Added — Abort tiers (Article XIII clause 8 — Loud Failure)

- **T1 iter-idle 8min** → WARN one-shot (`GEPA_ITER_STALL_WARN`)
- **T2 iter-idle 15min** → CRITICAL ABORT signal (`GEPA_ITER_STALLED_CRITICAL`)
- **T3 ≥3 AdapterParseError / 5min** → CRITICAL ABORT signal
  (`GEPA_ADAPTER_PARSE_STREAK`) — catches task-LM emitting malformed outputs
- **T4 ≥3 max_tokens truncations / 5min** → CRITICAL ABORT signal
  (`GEPA_TRUNCATION_STREAK`) — catches token-cap walls
- **T5 reflection-stuck 40min** (existing backstop, kept) →
  `REFLECTION_STUCK_CRITICAL`
- Operator-decides philosophy — no auto-SIGTERM from daemon thread (Python
  signals across threads are fragile). All warnings appear in run.warns +
  stderr `[CRITICAL]` line. Today's stuck GEPA at iter 17 would have hit
  T3/T4 within seconds vs T5's 40-min backstop.

### Added — Compound command discipline + --rungs

- **`sio optimize-ladder --rungs <subset>`** — comma-separated rung filter.
  Express lane: `--rungs bootstrap` runs only Bootstrap (~1 min, $0.01).
  Validates unknown rung names with allowed-list error. Skips amplify
  when no downstream rung needs it. Idempotent: skips rungs that already
  have scored rows in `optimized_modules`.
- **LADDER_VERDICT auto-emission** at ladder completion. Verdicts:
  - `gepa_justified` — GEPA - MIPRO ≥ 0.03 → ship GEPA
  - `mipro_wins_on_economics` — within 0.03 → ship MIPRO (30× cheaper)
  - `both_fail` — neither passes bars → fix trainset upstream
  - `gepa_no_score` — GEPA aborted/stuck → ship MIPRO
  - `mipro_dead_weight` (warning overlay) — MIPRO < Bootstrap
- **Per-rung scores in ladder_status.json** (Article XVII compliance) —
  pulled from `optimized_modules` after each rung. Includes
  `optimized_module_id`, `task_lm`, `reflection_lm` for full attribution.

### Added — Token-length audit fixes (2026-05-18)

- `amplify.py` gen LM: `max_tokens` 4000 → **6000** for content-heavy
  patterns with high n_per_row.
- `amplify.py` judge LM: `max_tokens` 500 → **2000** (fixes silent-bypass
  bug where Gemini-Flash truncated `scores_json` mid-array, falling
  through to placeholder 0.5 for all variants).
- `classifier.py` Gemini-Flash classifier: `max_tokens` 500 → **1000**
  (same bug class).
- `refiner.py` Anthropic + OpenAI refinement: `max_tokens` 300 → **1500**
  (refiner writes rules DIRECTLY to CLAUDE.md; truncated rules would ship).
- LOUD warnings `[REFINER_FALLBACK_*]` on the 3 fallback paths (was silent
  `logger.debug` only).

### Fixed

- `optimize_cmd` rich `INSERT INTO optimized_modules` referenced two
  phantom columns (`active`, `module_name`) that never existed on the
  production schema. Every modern call silently fell to the minimal
  fallback INSERT, dropping `optimizer_name` / `score` / `task_lm` /
  `reflection_lm` to NULL. Runs #11-#15 in production showed this.
  Dropped the phantom refs; the rich INSERT now writes full attribution.
- 42 sites in `cli/main.py` hardcoded
  `os.path.expanduser("~/.sio/sio.db")` instead of honoring
  `SIO_DB_PATH`. Swept all to `os.environ.get("SIO_DB_PATH", ...)` so
  unit tests can run hermetically against `tmp_path` DBs.
- Removed `backfill_known_trainsets()` one-shot helper now that
  `register_dataset()` is wired into curate/amplify/optimize.

### Changed

- Project-level `.claude/hooks/stop.sh` and `.claude/hooks/task-completed.sh`
  deleted. The `dev-kid finalize` auto-commit was firing on every
  Claude Code stop event in this repo (where no dev-kid orchestration
  was active), overwriting commit messages with the generic
  `[CHECKPOINT] Session finalized - 130/130 tasks complete`. Three
  earlier-today commits (CHANGELOG v0.2.0 prep, P2 INSERT fix, curate
  auto-register) landed under that generic message before deletion.
  Proper fix queued as `prd/scratch/devkid_session_scope_gate_2026-05-17.md`
  (devkid hooks should check `.claude/devkid_active.lock` sentinel).

### Docs

- **`docs/SIO_PHILOSOPHY.md`** — "measured assist, not autonomous override"
  design stance. Cross-referenced from README. Anti-patterns explicitly
  not built (auto-deprecate, auto-promote, A/B-test rules, auto-retrain
  on outcomes) with rationale.

(PyPI publish remains queued — recreate a fresh PRD when it becomes the
active sprint goal. `sio_pypi_token_setup_2026-05-11` was resolved as an
empty template on 2026-05-17.)

## [0.2.0] — 2026-05-17

**Pipeline + observability release.** The scope grew past patch-level: instead
of v0.1.4 / .5 / .6 / .7 individual bumps, ~2 weeks of dense work landed as a
single minor cut. Headline: Principle XIII (Transparent Machine)
instrumentation, optimizer ladder climbed (Bootstrap → MIPROv2 → GEPA, new top
score 0.8653), full curate / amplify / optimize / promote-rule pipeline,
real `suggestion_quality_metric` (was trivially passing 1.0), and the
back-end loop closures from PRD `sio_backend_dead_loop_2026-05-15`.

### Added

#### Principle XIII — Transparent Machine (observability)
- `src/sio/core/runlog/` subsystem (~825 LOC): `@runlogged` decorator, RunLog /
  Stage writer (JSONL at `~/.sio/runs/<UTC>_<cmd>_<id>.jsonl`), Heartbeat
  helper, stdlib-logging bridge, tqdm progress hook, and `dspy_capture`
  monkey-patch on `dspy.LM.__call__` writing `<run>_dspy.jsonl` sidecars
  (prompt, completion, latency, tokens per call).
- 42+ CLI commands carry `@runlogged`. `sio runs` viewer surfaces per-stage
  timings and LLM call accounting.
- `sio doctor` DSPy-alive check (`_check_dspy_alive`) — distinguishes "module
  exists" from "module is actually trained and routes traffic".

#### promote-rule subsystem (5 commits — feature)
- `sio promote-rule` scaffold + `promoted_hooks` schema.
- DSPy-based detection-pattern extractor.
- Violating tool-call sample collector + display.
- Hook generator writes to `~/.claude/hooks/` and updates `settings.json`.
- Historical-violation verifier + coverage gate before promotion.

#### Install lifecycle (4 commits)
- `pre_install` + `post_install` lifecycle hooks on harnesses.
- Canonical DB bootstrap + per-platform DB initialization.
- `claude-code` `post_install` registers SIO hooks in `settings.json` and
  records platform_config metadata.
- Six install-orchestration regression test cases (`tests/install/`).

#### Back-end loop closures (from `sio_backend_dead_loop_2026-05-15`)
- `error_records.active_rules` column + `rules_snapshot` module — records
  which CLAUDE.md/rules were active when each error was captured.
- `sio velocity --by-rule` — per-rule error-rate deltas pre/post application
  (read-only diagnostic, needs ~2 weeks of organic rule churn for first signal).
- `sio differential-flows` — twin-flow finder; pairs success+failure flows
  with same goal-vector (269 twins on current DB). `export_positives_for_dataset_builder`
  fills the long-empty positive side of training datasets (807 positives).
- `sio analyze same-error` — normalizes error text + sha256 hashes + groups
  by signature. First run revealed the canonical Edit-bug pattern (220
  "File has not been read yet" occurrences across 160 sessions in 30 days).
- `sio promote-to-gold` CLI subcommand — promotes approved suggestions
  into `gold_standards` for optimizer training.
- `~/.claude/hooks/HOOKS_INVENTORY.md` + `~/.claude/hooks/disable-all-blocking`
  one-shot emergency unblock script.
- `retry-guard-pre.sh` now journals every `.bypass_next` consumption with
  timestamp + session_id to `~/.claude/hooks/retry-guard/state/bypass_consumed.log`
  — enables downstream classifier to distinguish user-authorized retries
  from genuine cognitive cascades.

#### Optimizer ladder (Bootstrap → MIPROv2 → GEPA)
- MIPROv2 baseline (run #13, score 0.7713) — never previously run.
- GEPA proper (runs #14, #15) — #15 hit **0.8653**, +28% over Bootstrap
  baseline #8 (0.6768).
- Per-role LM column scaffolding in `optimized_modules` (`task_lm`,
  `reflection_lm` — currently NULL, populated by Tier 2 in the
  optimizer_ladder PRD).
- Real `suggestion_quality_metric` (specificity + actionability +
  surface_accuracy, weighted) — replaces the trivial `1.0 if pred.rule_body
  else 0.0` that was wrapping the wrong signature.
- `_build_trainset` now branches on `module_name` and reads from
  `ground_truth` for `suggestion_generator` (where 26 positive-labeled
  rows already lived).

#### Suggest pipeline (multi-hop targeted search)
- `--strategy recluster` now performs **true sub-cluster decomposition**:
  collects theme-coherent errors from matching patterns and runs a tighter
  second clustering pass at `--recluster-threshold` (default 0.85). Resolves
  the design/implementation drift from `sio_ship_pickup_tomorrow_2026-05-02`
  §B7.
- CLI contract tests for `--recluster-threshold` + new help text.

#### Documentation distribution
- `docs/` directory bundled into the wheel via `pyproject.toml` hatch
  `force-include`. `sio init` stages docs into `~/.sio/docs/` idempotently.
  Offline-first; GH Pages remains the canonical online source.
- `docs/cookbook-2026-05-15.md` — new curate / amplify / optimize pipeline
  cookbook.
- 19-skill master `/sio` router + canonical rule entry wired in `_bootstrap/`.

#### Flow confidence + observability
- Flow confidence tiers re-calibrated (HIGH count≥20+rate≥40%, MEDIUM
  count≥10+rate≥20%). 17/17 LOW → 3 HIGH + 11+ MEDIUM + 2 LOW. Configurable
  via `SIO_FLOW_CONFIDENCE_HIGH/MEDIUM` env vars.

### Fixed
- `cycle_id` schema column on `datasets` + `suggestions` DDLs (PR #1 merged
  from `fix/datasets-suggestions-cycle-id`).
- Specstory parser `NameError` + date-rot in `tests/mining/test_mine.py`.
- `_record_optimization_run` deactivate sweep — was using non-existent
  `active` column; now uses `is_active`.

### Changed
- Test suite hardened post-Azure-removal: AST-based SC-022 scan (docstrings
  may mention `dspy.LM`), azure → unknown-provider fallback pin, harness
  `name` literal whitelist.
- README sweep — removed stale `sio install` references + the legacy
  "10 skills" count.
- `prds/` slug convention: `NNN-slug` → `prd-slug` (avoids SpecKit number
  collision).

### Removed
- Legacy `TestInstallerHooks` (module gone since v0.1.2).

## [0.1.3] — 2026-05-02

**Coverage fix release.** Ships the other 9 canonical skills that were
referenced by `rules/tools/sio.md` but missing from the v0.1.2 wheel.

### Added
- 9 canonical skills bundled into `_bootstrap/skills/`:
  `/sio-briefing`, `/sio-budget`, `/sio-codify-workflow`, `/sio-discover`,
  `/sio-feedback`, `/sio-promote-flow`, `/sio-validate`, `/sio-velocity`,
  `/sio-violations`. `iter_bootstrap_files()` now yields 20 files.

### Changed
- README sweep removes stale `sio install` references and the legacy
  "10 skills" count.

## [0.1.2] — 2026-05-02

**Install hardening release.** Closes five silent-failure paths surfaced by
two adversarial bug-hunter passes on v0.1.1.

### Added
- `sio doctor` subcommand — seven-check battery with copy-pasteable fix
  commands for each failure.
- `sio init --link-path` — explicit override for harness install location.

### Fixed
- **C2** — `iter_bootstrap_files()` raises `BootstrapMissingError` instead
  of silently yielding zero and printing "install complete — 0 changes."
- **C3** — Added `src/sio/_bootstrap/__init__.py` so `importlib.resources`
  resolves to a real subpackage and isn't shadowed by another `sio/` on
  `sys.path`.
- **R2** — `sio init` prints a yellow restart-Claude-Code banner so
  partners don't think slash commands missing live = install failed.
- **R3** — `sio init --harness claude-code` auto-creates `~/.claude/` on
  fresh boxes where Claude Code has never launched.

### Removed
- Legacy `sio install` command and `adapters/claude_code/installer.py`
  (C1). The legacy installer silently skipped every skill via
  `if not src.exists(): continue` and reported success. Replaced with a
  stub that raises `ClickException` pointing at `sio init`.

## [0.1.1] — 2026-05-02

**Fresh-install patch.** `sio init` now creates `~/.sio/` and seeds
`~/.sio/config.toml` before staging skills, so a fresh
`pip install` + `sio init` leaves the user with everything the suggestion
pipeline needs.

### Added
- `sio init` Step 0: creates `~/.sio/` and the `datasets/`, `previews/`,
  `backups/`, `ground_truth/`, `optimized/` subdirs.
- `~/.sio/config.toml` template seeded on first run, with all four LM
  provider blocks (OpenAI, Anthropic, Azure, local Ollama) commented out
  under a `# Quick start: uncomment ONE block` header.
- `$SIO_HOME` honored for tests / alternate-config setups.

### Fixed
- v0.1.0 produced "no LM available" because `~/.sio/config.toml` was
  never created. Failure mode of a fresh install is now a loud, clear
  error from `lm_factory`, not silent.

### Changed
- `sio init` is non-destructive: never clobbers an existing user-edited
  config.

## [0.1.0] — 2026-05-02

**First public release.** A closed-loop optimization layer for AI coding
agents: mines session transcripts for recurring failure patterns,
generates targeted improvement rules via DSPy, drops them back into the
harness's instruction file — idempotent, reversible, observable.

### Added
- `sio init` harness bootstrap for Claude Code (stubs for cursor /
  windsurf / opencode included).
- Suggestion pipeline: `sio scan` (mine errors), `sio suggest` (generate
  rules via DSPy), `sio review` / `sio apply` for human-in-the-loop.
- Multi-hop search with `--strategy filter|recluster|hybrid` and
  `--refine` terms (designed in graduated PRD `L003_sio_multi_hop_search`).
- `sio trend` pattern-cluster growth view.
- Distribution: `pip install git+https://github.com/gyasis/SIO.git@v0.1.0`
  or direct wheel install from release assets.

[Unreleased]: https://github.com/gyasis/SIO/compare/v0.2.0...HEAD
[0.2.0]: https://github.com/gyasis/SIO/releases/tag/v0.2.0
[0.1.3]: https://github.com/gyasis/SIO/releases/tag/v0.1.3
[0.1.2]: https://github.com/gyasis/SIO/releases/tag/v0.1.2
[0.1.1]: https://github.com/gyasis/SIO/releases/tag/v0.1.1
[0.1.0]: https://github.com/gyasis/SIO/releases/tag/v0.1.0
