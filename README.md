# chrome-bookmarks

[English](README.md) | [中文](README.zh-CN.md)

A minimal CLI tool and Agent Skill that lets humans and AI agents share the exact same native Google Chrome bookmarks—using flat storage, inline controlled `#tags` in bookmark titles, and a single-file **585-line zero-token (no LLM calls) deterministic Python CLI** that reads and writes your main macOS Chrome profile directly.

> **Architecture deep dive**: [Flat Tags and a Zero-Token Script: Sharing Native Chrome Bookmarks with AI Agents](https://samwei12.com/posts/chrome-bookmarks-flat-tags/)
>
> **Language note**: This repository provides a bilingual `README` (`README.md` and `README.zh-CN.md`). The `SKILL.md` agent instructions and CLI help/error messages are currently written in Chinese—modern English-speaking coding agents can still read and run them directly.

## Core Design

- **One native source of truth**: No sidecar Markdown link list, no third-party bookmark database, and no separate agent browser. Humans keep Chrome's Omnibox search, active sessions, cloud sync, and `#tag`-aware extensions (such as Bookmark Tags) unchanged.
- **Flat titles instead of nested folders**: Every managed bookmark sits flat at the root of `Other Bookmarks` with metadata encoded directly in the title: `Name · Note #tag1 #tag2`. The `Bookmarks Bar` stays untouched for manual shortcuts; the script never moves items off the bar.
- **Deterministic guardrails in Python; semantics in the model**: Title assembly, length/delimiter validation, controlled vocabulary enforcement, URL deduplication (stripping tracking parameters), pre-write backups, and post-write disk verification all run locally in Python at zero token cost. If any item in a batch fails validation, the entire batch aborts with zero partial writes.
- **Read/write split**: Read commands parse Chrome's local `Bookmarks` JSON offline (works even when Chrome is closed). Writes route through macOS `ScriptingBridge` pinned to the unique main Chrome PID so Chrome owns the disk flush and cloud sync—never overwriting the `Bookmarks` JSON directly.

## Requirements

- **OS**: macOS (write path depends on `pyobjc-framework-ScriptingBridge`; read-only commands only parse the local `Bookmarks` JSON)
- **Runtime**: Python 3.11+ and [`uv`](https://docs.astral.sh/uv/) (the 9-line launcher `scripts/bookmarks` prefers `/opt/homebrew/bin/python3` when available—see macOS notes below)
- **Write prerequisite**: Main Google Chrome is running, and your terminal or agent host has been granted macOS **Privacy & Security → Automation → Control Google Chrome** permission

## Quickstart

```bash
git clone https://github.com/samwei12/chrome-bookmarks.git
cd chrome-bookmarks

# 1. Inspect existing tag vocabulary and lint status (offline, Chrome can be closed)
./scripts/bookmarks tags
./scripts/bookmarks lint

# 2. Search by keywords and '#tag' (AND logic; quote '#' in shell), or dump all entries for an agent
./scripts/bookmarks search docs '#tools'
./scripts/bookmarks list

# 3. Add / update / delete (dry-run preview by default; append --apply to commit)
./scripts/bookmarks add \
  --url "https://example.com/docs" \
  --name "Example Docs" \
  --note "Official API parameter reference" \
  --tag docs --tag api --new-tag docs --new-tag api

./scripts/bookmarks add \
  --url "https://example.com/docs" \
  --name "Example Docs" \
  --note "Official API parameter reference" \
  --tag docs --tag api --new-tag docs --new-tag api --apply

# 4. Execute a batch JSON plan (dry-run preview by default; append --apply to commit)
./scripts/bookmarks apply plan.json --apply
```

### Selecting a Chrome Profile

By default, the script reads `profile.last_used` from `~/Library/Application Support/Google/Chrome/Local State` (falling back to the most recently modified `Bookmarks` file if `Local State` cannot be read). To inspect a different profile offline, pass `CHROME_PROFILE`:

```bash
CHROME_PROFILE="Profile 1" ./scripts/bookmarks lint
```

**Cross-profile write protection**: macOS Chrome's `ScriptingBridge` can only mutate the **currently active profile** of the running main Chrome instance. Before executing `--apply`, the script verifies that `CHROME_PROFILE` matches the active profile in `Local State` and refuses cross-profile writes to prevent misdirected mutations. Switch to the target profile inside Chrome first if you need to write to it.

### Using as an Agent Skill

Copy this repository into your agent's skills directory (for example `.agents/skills/chrome-bookmarks/`) and replace `<skill-dir>` in `SKILL.md` with the installed path. Your agent only invokes `./scripts/bookmarks` and adjusts fields from deterministic CLI errors—no raw AppleScript generation required.

**Two-tier approval boundary (`SKILL.md`)**:
- **Auto-apply (tier 1)**: Single-item `add` or `update` operations that use only existing tags run straight through `--apply` once dry-run validation passes.
- **Human confirmation required (tier 2)**: Introducing any new tag (`--new-tag` / `new_tags`), deleting bookmarks, or running batch edits pauses at the dry-run preview until a human explicitly approves.
- **Respect human bar placement**: Bookmarks the user manually placed on the `Bookmarks Bar` or other folders are never relocated by the agent (`lint` only reports them).

## Title Schema & Deterministic Validation Rules

Fixed schema: `Name · Note #tag1 #tag2`

| Field | Constraint | Notes |
| --- | --- | --- |
| `Name` | 1–30 chars; `#` and `·` disallowed | Recognizable site or page name (strip SEO slogans) |
| `Note` | ≤40 chars (`--note` is required on `add`, may be empty); `#` and `·` disallowed | Why you saved it / keywords you will actually search later |
| `Tags` | 1–5 tags, ≤12 chars each; ASCII auto-lowercased | Must come from existing vocabulary; unknown tags are rejected with closest matches + top 15 tags unless explicitly allowed via `--new-tag` / `new_tags` |
| URL dedup | Strips `utm_*`, `spm`, `_tid`, `_k`, `from`, `fromLogin`, and trailing slashes; preserves `#` hash routes | Deleting and re-adding the same URL inside the same batch plan is allowed |

## Implementation Notes & macOS Chrome Quirks

1. **Never edit `Bookmarks` JSON directly while Chrome is running**: Chrome keeps the live bookmark tree in memory and flushes it back to disk, and Chrome Sync can overwrite out-of-band file edits. Reads parse JSON offline; writes go through `ScriptingBridge` so Chrome handles disk persistence and cloud sync. Every write automatically saves a pre-write backup to `~/.local/state/chrome-bookmarks/backups/` and polls `Bookmarks` for up to 30 seconds to verify the change actually landed before returning `ok: true`.
2. **Pin writes to the unique main Chrome PID**: If you also run a headless or isolated automation Chrome with `--user-data-dir`, targeting Chrome by application name can accidentally write to the blank instance. `main_chrome_pid()` filters out `--type`, `--headless`, and `--user-data-dir` processes and aborts unless exactly one main Chrome PID is found.
3. **macOS TCC & `uv`-managed Python permissions**: In some setups, a Python downloaded by `uv` cannot read Chrome's `Application Support` directory under macOS TCC. The 9-line launcher `scripts/bookmarks` prefers `/opt/homebrew/bin/python3` when invoking `uv run --script` to avoid permission failures. After granting macOS Automation permission ("Control Google Chrome") for the first time, restart your terminal or agent host for it to take effect.
4. **No standalone `move` command (Chrome crash workaround)**: Invoking Chrome's ScriptingBridge `move` command reliably crashes Chrome in practice. To relocate a bookmark, put a `delete` followed by an `add` in the same batch JSON plan (allowed by deduplication), at the cost of resetting the bookmark's date-added timestamp.
5. **Fast post-insert ID readback**: Proxy objects created via `ScriptingBridge`'s `alloc().initWithProperties_()` do not expose a valid `id` directly after insertion. The script reads the trailing item `objectAtIndex_(count - 1)` in the target folder, caches the proxy object, and verifies writes in `O(1)` without scanning the full bookmark tree over AppleEvents.
6. **`Mobile Bookmarks` is read-only**: Chrome's scripting bridge can only mutate `Bookmarks Bar` and `Other Bookmarks`. `lint` automatically exempts `Mobile Bookmarks`, and `build_plan()` blocks any update or delete targeting it before execution.

## Running Tests

```bash
uv run --with pytest --with pyobjc-framework-ScriptingBridge pytest tests/
```

Runs 13 test functions (**16 pytest cases**) covering title parsing, validation, controlled vocabulary matching, URL normalization/dedup, batch planning, cross-profile write guards, and `Mobile Bookmarks` exemptions.

## Repository Layout

```text
.
├── LICENSE
├── README.md              # English documentation
├── README.zh-CN.md        # Chinese documentation
├── SKILL.md               # Agent Skill prompt (currently in Chinese)
├── scripts/
│   ├── bookmarks          # 9-line launcher (prefers Homebrew Python)
│   └── bookmarks.py       # 585-line CLI: read/write, validation, backups & verification
└── tests/
    └── test_bookmarks.py  # 13 test functions / 16 pytest cases
```

## License

[MIT](./LICENSE)
