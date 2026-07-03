# conductor-janitor

Reclaim disk from [Conductor](https://conductor.build)'s leftovers — stale git
worktrees and orphaned checkout folders — with an interactive, `rich`-powered
TUI. Auto-detects which Conductor project you're in from the current directory.

Conductor archives a workspace in its own DB but doesn't always reap the git
worktree or the on-disk checkout, and older builds named workspace dirs by
branch while newer ones use city names. Over time that leaves hundreds of GB of
orphaned checkouts. This tool finds them, classifies them by *why* they're
orphaned, and cleans them up safely.

## Safety model

- **Worktree removal keeps the branch ref** — `git worktree remove --force`
  drops the checkout, not the commits. Committed work is never lost.
- **Folder cleanup MOVES, never blind-`rm`s** — orphaned folders are relocated
  to a per-repo quarantine dir (`_quarantine-<repo>/`), fully reversible.
  Purge them later by age once you're sure.
- **Live workspaces are never touched** — anything Conductor lists as
  `state=ready` is skipped.
- **Every destructive step asks for confirmation.**

## Install

Straight from GitHub (recommended):

```bash
pipx install git+https://github.com/gnibu/conductor-janitor.git
```

Or from a local clone:

```bash
pipx install /path/to/conductor-janitor
pipx install --editable /path/to/conductor-janitor   # for development
```

Upgrade later:

```bash
pipx reinstall conductor-janitor
```

Then run:

```bash
conductor-janitor            # interactive menu, auto-detects the project
conductor-janitor --status   # print the dashboard and exit (no prompts)
conductor-janitor --list     # list quarantine contents and exit
```

Run without installing (needs [uv](https://docs.astral.sh/uv/)):

```bash
uv run src/conductor_janitor/cli.py --status
```

## How it detects the project

The current directory is matched against Conductor's `repos.root_path` and
`workspace_path` rows in `conductor.db`. From the matched repo it derives the
repo root, workspaces dir, per-repo quarantine dir, and the default branch
(via `origin/HEAD`). If you run it **outside** any Conductor project, it lists
the known repos and lets you pick one by number.

Overrides:

```bash
conductor-janitor --repo-name my-project
conductor-janitor --db "/custom/path/conductor.db"
```

The default DB path is the macOS location
(`~/Library/Application Support/com.conductor.app/conductor.db`); pass `--db`
elsewhere.

## What it classifies

**Archived-but-git-tracked worktrees** (Conductor archived, git still tracks):

| bucket | meaning | action |
|--------|---------|--------|
| `CLEAN`  | merged into the base branch | removable |
| `REVIEW` | squash-merged / unpushed (branch ref kept on removal anyway) | removable |
| `DIRTY`  | real uncommitted edits | never auto-removed |

**Orphan folders** (on disk, not a registered worktree):

| category | meaning |
|----------|---------|
| `dangling-archived` | Conductor `state=archived`, worktree gone |
| `stale-dup` | old-naming-scheme copy; the live workspace runs from its city-named dir |
| `unknown` | no `conductor.db` row and no live-branch match |

## Development

```bash
pip install -e ".[dev]"
mypy src/conductor_janitor/cli.py     # strict, clean
```
