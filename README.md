# Claude Session Switch

A zero-dependency Python CLI (`switch_sessions.py`) for safely switching local **Claude Desktop (Code tab)** sessions between accounts/organizations on macOS—for example, moving an active session from a personal account to an organization account when usage runs out, then moving it back later.

## Requirements & Dependencies

- **No third-party dependencies** — uses only the Python 3 standard library (no `pip install` or virtual environment needed).
- **Python 3.9+** (`python3`).
- **macOS** with Claude Desktop (uses built-in `pgrep` to verify Claude Desktop is quit before modifying files).

## How It Works

Claude Desktop stores local Code sessions in two places on macOS:

1. **Workspace sidebar metadata (account/org-scoped):**
   `~/Library/Application Support/Claude/claude-code-sessions/<account-uuid>/<org-uuid>/local_*.json`
2. **Conversation transcripts (shared globally across accounts):**
   `~/.claude/projects/<encoded-cwd>/<cliSessionId>.jsonl`

Because the `.jsonl` transcripts (and shared `side-session-notes/`) are already shared globally on your machine, switching a session between accounts only requires moving or copying its `local_*.json` metadata file (and keeping `archived-sessions.idx` in sync).

### Nested / Child Conversations

Claude Desktop represents spawned side-sessions and forked conversations as separate `local_*.json` files linked to their parent via `spawnedFrom.sessionId` and `forkedFromSessionId`. The CLI is tree-aware:

- **`ls` displays nested conversations as an indented tree** under their parent, with child/nested counts and `[fork]` tags (pass `--flat` for a purely chronological list).
- **Moving, copying, or removing a parent cascades to its children by default:** selecting a parent in `move`, `copy`, `to-org`, `to-personal`, or `remove` automatically includes all of its nested descendants (children, grandchildren, forks, and archived children), keeps `archived-sessions.idx` in sync, and saves the entire tree in one atomic undo snapshot (`restore latest`).
- **Moving a sub-branch:** selecting a child session cascades downward to its own descendants without pulling its parent upward, and prints a note identifying the unselected parent.
- **Opt out or exclude branches:** pass `--no-children` to move/copy/remove only the explicitly selected session(s), or use `-x <#>` to exclude a specific child branch (and its descendants). When children are left behind, the plan prints a warning.
- **Split-tree detection:** `ls` and `status` highlight any child session whose parent lives in a different workspace (`[parent in <ws>]` / `Split conversation trees`).

> [!WARNING]
> **Do not delete a copied session inside the Claude Desktop UI.**
> Both workspaces point to the same `.jsonl` transcript in `~/.claude/projects/`. Deleting the session in one workspace's UI deletes the shared transcript and breaks the session in the other workspace too. Prefer `move` over `copy`, and if you need to remove a duplicate from one sidebar, always use `./switch_sessions.py remove <workspace> ...`.

## Installation & Setup

1. Clone the repository:

   ```bash
   git clone https://github.com/ryanphuang/claude-session-switch.git
   cd claude-session-switch
   ```

2. Sign into each account in Claude Desktop and open the **Code** tab at least once so Claude Desktop creates each `<account-uuid>/<org-uuid>` folder on disk.

3. Run `init` to auto-detect your workspace folders and create a local `config.json` (gitignored):

   ```bash
   ./switch_sessions.py init
   ```

   You can also copy [config.example.json](config.example.json) to `config.json` and fill in your workspace aliases manually.

4. *(Optional)* Symlink the script onto your `PATH`:

   ```bash
   ln -s "$(pwd)/switch_sessions.py" /usr/local/bin/claude-switch
   ```

## Quick Workflow: Switching When Usage Runs Out

### Option A: Move back and forth (Recommended)

Moving keeps each session in **one** sidebar at a time—no stale duplicates, no risk of accidentally deleting a duplicate in the UI, and the latest metadata always travels with the session.

```bash
# 1. Check which session number you want (works while Claude Desktop is open)
./switch_sessions.py ls -n 10

# 2. Quit Claude Desktop (Cmd+Q), then move session #1 (and any nested children) personal -> org
./switch_sessions.py to-org 1

# 3. Reopen Claude Desktop under your org account and keep working

# 4. Later, when personal usage resets: quit Claude Desktop (Cmd+Q), then move it back
./switch_sessions.py ls org
./switch_sessions.py to-personal 1
```

*(You can invoke the script as `./switch_sessions.py ...` or `python3 switch_sessions.py ...`.)*

### Option B: Copy and Sync

If you prefer keeping a session visible in both sidebars, copy it and sync the newer metadata back afterward:

```bash
# Quit Claude Desktop (Cmd+Q)
./switch_sessions.py to-org --copy 1

# After continuing the session in org, quit Claude Desktop (Cmd+Q) and sync newer -> older
./switch_sessions.py sync
```

> [!WARNING]
> **Caveats with `copy`:**
> - **Never delete a copied session in the Claude Desktop UI**—it deletes the shared `.jsonl` transcript for both workspaces. Use `./switch_sessions.py remove <workspace> ...` instead.
> - **Run `sync` before switching back and sending new messages**—if you forget, check that your latest turns from the other workspace are visible before sending, to avoid stale metadata or branching off an older `lastAssistantUuid`.

### Example Output

#### Listing sessions (including nested child trees)

```text
$ ./switch_sessions.py ls personal -n 6
=== personal (12 total; showing 6) ===
  #  Last Active  Folder     Title                                             Notes
------------------------------------------------------------------------------------------
  1  2026-12-25   my-app     API rate limiting and caching refactor            [2 children, 3 nested]
  2  2026-12-25   my-app     ├─ Add Redis token bucket middleware              [1 child]
  3  2026-12-25   my-app     │  └─ Fix burst retry edge case in tests
  4  2026-12-25   my-app     └─ Benchmark cache hit latency                    [fork]
  5  2026-12-24   web-ui     Fix dark mode toggle flicker
  6  2026-12-23   my-app     Product launch checklist                          [archived]
```

#### Moving a parent session (cascades to nested children by default)

```text
$ ./switch_sessions.py to-org 1 --dry-run
[DRY RUN] MOVE 4 session(s): personal -> org (1 selected + 3 nested children)
  #1   my-app               API rate limiting and caching refactor        [new in dest]
  #2   my-app               ├─ Add Redis token bucket middleware          [child of #1; new in dest]
  #3   my-app               │  └─ Fix burst retry edge case in tests      [child of #2; new in dest]
  #4   my-app               └─ Benchmark cache hit latency                [child of #1; new in dest]

Note: 3 nested child session(s) were automatically included with their parent(s) (pass --no-children to move only selected, or -x <#> to exclude specific branches).

Dry run complete — no files were modified.
```

#### Moving only the parent (opting out of child cascading)

```text
$ ./switch_sessions.py to-org 1 --no-children --dry-run
[DRY RUN] MOVE 1 session(s): personal -> org
  #1   my-app               API rate limiting and caching refactor        [new in dest]

Note: 3 nested child session(s) of selected parent(s) will remain in 'personal'.

Dry run complete — no files were modified.
```

#### Moving a parent while excluding one child branch

```text
$ ./switch_sessions.py to-org 1 -x 2 --dry-run
[DRY RUN] MOVE 2 session(s): personal -> org (1 selected + 1 nested child)
  #1   my-app               API rate limiting and caching refactor        [new in dest]
  #4   my-app               └─ Benchmark cache hit latency                [child of #1; new in dest]

Note: 1 nested child session(s) were automatically included with their parent(s) (pass --no-children to move only selected, or -x <#> to exclude specific branches).

Note: 2 nested child session(s) of selected parent(s) will remain in 'personal'.

Dry run complete — no files were modified.
```

## Command Reference

Run `./switch_sessions.py <command> -h` for detailed help and examples on any subcommand.

| Command | Description |
|---|---|
| `./switch_sessions.py ls [workspace\|all]` | List sessions newest-first as a tree across all workspaces by default, or one workspace (`-f` folder, `-q` search, `-n` limit, `--flat`, `--ids`, `--time`, `--check-transcripts`, `--json`) |
| `./switch_sessions.py status` | Show Claude Desktop running status, workspace counts, unconfigured UUID folders, duplicate sessions, and split conversation trees |
| `./switch_sessions.py move <from> <to> [selectors...]` | Move sessions between any two workspace aliases in `config.json` (alias: `mv`) |
| `./switch_sessions.py copy <from> <to> [selectors...]` | Copy sessions between any two workspace aliases in `config.json` (alias: `cp`) |
| `./switch_sessions.py to-org [selectors...]` | Shortcut for `move personal org` (pass `--copy` to copy instead) |
| `./switch_sessions.py to-personal [selectors...]` | Shortcut for `move org personal` (pass `--copy` to copy instead) |
| `./switch_sessions.py sync` | Reconcile sessions present in both workspaces so the newer `local_*.json` wins |
| `./switch_sessions.py remove <workspace> [selectors...]` | Safely remove `local_*.json` from a sidebar (backed up; never touches `.jsonl` transcripts; alias: `rm`) |
| `./switch_sessions.py backups` | List all timestamped undo snapshots |
| `./switch_sessions.py restore [latest\|N\|name]` | Undo a previous `move`, `copy`, `sync`, or `remove` operation |
| `./switch_sessions.py init` | Auto-discover `<account-uuid>/<org-uuid>` folders and generate `config.json` |

> **Multiple or custom workspace names:** `to-org` and `to-personal` are shortcuts for the `personal` and `org` aliases. If you use different or additional workspace names in `config.json` (e.g., `work`, `client`), use the generic `move`, `copy`, `ls`, `remove`, and `sync --from <ws1> --to <ws2>` commands.

### Selecting Sessions

All `move`, `copy`, `to-org`, `to-personal`, and `remove` commands support:

- **Interactive picker:** omit selectors (e.g., `./switch_sessions.py to-org`) to pick interactively from a numbered list
- **Numbers & ranges:** `1`, `1,3,5`, `1-4` (always match the canonical `#` shown by `ls`, even when filtered)
- **UUID prefixes or filenames:** `a1b2c3d4` or `local_a1b2c3d4-...json`
- **Filters:** `-m/--match "launch plan"`, `-f/--folder my-app`, `-a/--all`
- **Exclusions:** `-x/--exclude 2 -x 5-7` (also excludes descendants of an excluded parent unless `--no-children` is passed)
- **Nested children:** automatically included when selecting a parent; pass `--no-children` to disable cascading

### Common Flags

- `-n, --dry-run` — Preview changes without modifying any files (works even while Claude Desktop is open)
- `-y, --yes` — Skip the confirmation prompt
- `--no-children` — Do not automatically include nested child/forked sessions of selected parents
- `--overwrite` — Allow overwriting a newer or identical destination copy
- `--strip-remote-mcp` — Clear `remoteMcpServersConfig` in the destination JSON if an org-only remote MCP connector causes errors in another account
- `--force` — Override the running-Claude check (not recommended)

## Safety Guarantees

1. **Transcripts are read-only:** `~/.claude/projects/` is never modified or deleted.
2. **Claude Desktop running guard:** Mutating commands refuse to run while Claude Desktop is open (`pgrep -x Claude`).
3. **Interactive confirmation:** Every mutating command displays its exact plan and asks for confirmation before changing files (pass `-y` to skip).
4. **Newer-version protection:** Never overwrites a newer destination copy unless `--overwrite` is explicitly passed.
5. **Automatic undo snapshots:** Every `move`, `copy`, `sync`, and `remove` saves a timestamped snapshot with a `manifest.json` under `~/.claude-session-switch-backups/`. Run `./switch_sessions.py restore latest` to undo cleanly.

## Known Behavior

> [!NOTE]
> **"Claude can't use thinking from another organization" when resuming a moved or copied session:**
> This notice is expected and harmless. Anthropic's [Preserved Thinking](https://platform.claude.com/docs/en/build-with-claude/preserved-thinking) cryptographically binds earlier thinking blocks to the organization that generated them, so Claude skips reusing those old thinking blocks in the new organization (without deleting them from the `.jsonl` file). Your full conversation, tool calls, and edits remain intact and the session continues normally—just with a one-time extra token/latency cost on the next turn as Claude re-reads the context and generates fresh thinking. Moving the session back to its original organization restores access to the original thinking blocks.

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```

## Disclaimer

This is an unofficial community utility that interacts with Claude Desktop's local session files, whose internal format may change in future app updates. Always comply with your organization's data and IP policies before transferring work sessions between accounts.

## License

[MIT](LICENSE)
