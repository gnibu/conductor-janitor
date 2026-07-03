#!/usr/bin/env python3
"""Conductor workspace janitor.

One interactive tool to reclaim disk from Conductor's leftovers, for whatever
Conductor project you run it in:

  * archived-but-git-tracked WORKTREES  -> `git worktree remove --force`
    (keeps the branch ref, so committed work is never lost)
  * orphaned checkout FOLDERS (not registered worktrees) -> MOVE to a
    per-repo quarantine dir (reversible), sorted by why they're orphaned
  * quarantine lifecycle: list + purge-by-age

The project is auto-detected from the current directory: the cwd is matched
against Conductor's `repos.root_path` / `workspace_path` rows in conductor.db.
Everything (repo root, workspaces dir, quarantine dir, default branch) is
derived from the DB + git. Use --repo-name / --db to override.

Safe by construction:
  - live (Conductor state=ready) workspaces are never touched
  - folder cleanup MOVES, never blind-`rm`s
  - every destructive step asks for confirmation

Run with uv (auto-installs deps):   uv run conductor_workspace_janitor.py
Non-interactive dashboard:            ... --status
"""
from __future__ import annotations

import argparse
import shutil
import sqlite3
import subprocess
from datetime import datetime
from enum import Enum
from pathlib import Path

from pydantic import BaseModel
from rich.console import Console
from rich.panel import Panel
from rich.prompt import Confirm, IntPrompt, Prompt
from rich.table import Table

console = Console()


def default_db() -> Path:
    return (
        Path.home()
        / "Library/Application Support/com.conductor.app/conductor.db"
    )


# --------------------------------------------------------------------------- #
# git helpers
# --------------------------------------------------------------------------- #
def git_out(args: list[str], cwd: Path) -> str:
    r = subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True
    )
    return r.stdout.strip() if r.returncode == 0 else ""


def git_rc(args: list[str], cwd: Path) -> int:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True
    ).returncode


# --------------------------------------------------------------------------- #
# conductor.db
# --------------------------------------------------------------------------- #
def db_query(
    db: Path, sql: str, params: tuple[str, ...] = ()
) -> list[tuple[str, ...]]:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return list(con.execute(sql, params))
    finally:
        con.close()


# --------------------------------------------------------------------------- #
# config / auto-detection
# --------------------------------------------------------------------------- #
class Config(BaseModel):
    db: Path
    repo_id: str
    repo_name: str
    repo: Path          # repos.root_path
    workspaces: Path    # parent of workspace_path rows
    quarantine: Path
    remote_base: str    # e.g. origin/develop


def _detect_remote_base(repo: Path) -> str:
    ref = git_out(["symbolic-ref", "refs/remotes/origin/HEAD"], cwd=repo)
    if ref.startswith("refs/remotes/"):
        return ref[len("refs/remotes/") :]
    for cand in ("origin/develop", "origin/main", "origin/master"):
        if git_rc(["rev-parse", "--verify", cand], cwd=repo) == 0:
            return cand
    return "origin/main"


def detect_config(
    cwd: Path, db: Path, repo_name: str | None = None
) -> Config | None:
    """Resolve the Conductor project from cwd (or an explicit repo_name).

    Returns None when the cwd is outside every Conductor repo/workspace and no
    repo_name was given, so the caller can fall back to an interactive chooser.
    """
    if not db.exists():
        raise SystemExit(f"conductor.db not found: {db}")
    cwd = cwd.resolve()
    repos = db_query(db, "SELECT id, name, root_path FROM repos")

    chosen: tuple[str, str, Path] | None = None
    if repo_name:
        for rid, name, root in repos:
            if name == repo_name and root:
                chosen = (rid, name, Path(root))
                break
        if not chosen:
            raise SystemExit(f"no Conductor repo named {repo_name!r}")
    if not chosen:  # cwd under a repo root
        for rid, name, root in repos:
            if not root:
                continue
            r = Path(root)
            if r == cwd or r in cwd.parents:
                chosen = (rid, name, r)
                break
    if not chosen:  # cwd under a workspace_path of some repo
        for rid, name, root in repos:
            rows = db_query(
                db,
                "SELECT workspace_path FROM workspaces "
                "WHERE repository_id=? AND workspace_path IS NOT NULL",
                (rid,),
            )
            for (wp,) in rows:
                p = Path(wp)
                if p == cwd or p in cwd.parents:
                    chosen = (rid, name, Path(root) if root else p.parent)
                    break
            if chosen:
                break
    if not chosen:
        return None

    rid, name, root_path = chosen
    sample = db_query(
        db,
        "SELECT workspace_path FROM workspaces "
        "WHERE repository_id=? AND workspace_path IS NOT NULL LIMIT 1",
        (rid,),
    )
    workspaces = (
        Path(sample[0][0]).parent
        if sample
        else Path(str(root_path).replace("/repos/", "/workspaces/"))
    )
    quarantine = workspaces.parent / f"_quarantine-{name}"
    return Config(
        db=db,
        repo_id=rid,
        repo_name=name,
        repo=root_path,
        workspaces=workspaces,
        quarantine=quarantine,
        remote_base=_detect_remote_base(root_path),
    )


def choose_config(cwd: Path, db: Path) -> Config:
    """cwd is outside every Conductor project: list them and ask."""
    repos = [
        (name, root)
        for _rid, name, root in db_query(
            db, "SELECT id, name, root_path FROM repos ORDER BY name"
        )
        if root
    ]
    if not repos:
        raise SystemExit(f"no Conductor repos found in {db}")
    console.print(
        f"[yellow]Not inside a Conductor project[/] ({cwd}). "
        "Pick one:"
    )
    t = Table()
    t.add_column("#", justify="right", style="bold")
    t.add_column("name", style="cyan")
    t.add_column("path")
    for i, (name, root) in enumerate(repos, start=1):
        t.add_row(str(i), name, root)
    console.print(t)
    n = IntPrompt.ask(
        "Select a project by number",
        choices=[str(i) for i in range(1, len(repos) + 1)],
        show_choices=False,
        default=1,
    )
    picked_name = repos[n - 1][0]
    cfg = detect_config(cwd, db, repo_name=picked_name)
    assert cfg is not None  # repo_name came from the list
    return cfg


class DbSets(BaseModel):
    ready: set[str]
    archived: set[str]
    live_branches: set[str]


def load_db_sets(cfg: Config) -> DbSets:
    def col(state_sql: str) -> set[str]:
        return {
            r[0]
            for r in db_query(
                cfg.db,
                f"SELECT directory_name FROM workspaces "
                f"WHERE repository_id=? AND {state_sql}",
                (cfg.repo_id,),
            )
            if r[0]
        }

    live_branches = {
        r[0].split("/")[-1]
        for r in db_query(
            cfg.db,
            "SELECT branch FROM workspaces "
            "WHERE repository_id=? AND state='ready' AND branch IS NOT NULL",
            (cfg.repo_id,),
        )
        if r[0]
    }
    return DbSets(
        ready=col("state='ready'"),
        archived=col("state='archived'"),
        live_branches=live_branches,
    )


def registered_worktrees(cfg: Config) -> list[Path]:
    out = git_out(["worktree", "list", "--porcelain"], cwd=cfg.repo)
    return [
        Path(line[len("worktree ") :])
        for line in out.splitlines()
        if line.startswith("worktree ")
    ]


# --------------------------------------------------------------------------- #
# models
# --------------------------------------------------------------------------- #
class WtBucket(str, Enum):
    CLEAN = "CLEAN"
    REVIEW = "REVIEW"
    DIRTY = "DIRTY"


class Worktree(BaseModel):
    path: Path
    name: str
    branch: str
    bucket: WtBucket
    ahead: int


class FolderCat(str, Enum):
    ARCHIVED = "dangling-archived"
    DUP = "stale-dup"
    UNKNOWN = "unknown"


class Folder(BaseModel):
    path: Path
    name: str
    category: FolderCat


def _is_dirty(status: str) -> bool:
    """Real uncommitted edits (M/A/R/C or untracked). Pure `D` ignored."""
    for line in status.splitlines():
        code = line[:2]
        if code == "??":
            return True
        if any(c in "MARC" for c in code):
            return True
    return False


def _ahead(cwd: Path, remote_base: str) -> int:
    out = git_out(["log", f"{remote_base}..HEAD", "--oneline"], cwd=cwd)
    return len(out.splitlines()) if out else 0


# --------------------------------------------------------------------------- #
# scanning
# --------------------------------------------------------------------------- #
def scan_worktrees(cfg: Config, db: DbSets) -> list[Worktree]:
    out: list[Worktree] = []
    for wt in registered_worktrees(cfg):
        if cfg.workspaces not in wt.parents:
            continue
        name = wt.name
        if name in db.ready or name not in db.archived:
            continue
        branch = git_out(["rev-parse", "--abbrev-ref", "HEAD"], cwd=wt) or "?"
        status = git_out(["status", "--porcelain=v1"], cwd=wt)
        if _is_dirty(status):
            bucket = WtBucket.DIRTY
        else:
            tip = git_out(["rev-parse", "HEAD"], cwd=wt)
            merged = bool(tip) and (
                git_rc(
                    ["merge-base", "--is-ancestor", tip, cfg.remote_base],
                    cwd=cfg.repo,
                )
                == 0
            )
            bucket = WtBucket.CLEAN if merged else WtBucket.REVIEW
        out.append(
            Worktree(
                path=wt,
                name=name,
                branch=branch,
                bucket=bucket,
                ahead=_ahead(wt, cfg.remote_base),
            )
        )
    return out


def scan_folders(cfg: Config, db: DbSets) -> tuple[list[Folder], int]:
    reg = {str(p) for p in registered_worktrees(cfg)}
    arch_lc = {a.lower() for a in db.archived}
    branch_lc = {b.lower() for b in db.live_branches}
    folders: list[Folder] = []
    skipped_live = 0
    if not cfg.workspaces.is_dir():
        return folders, skipped_live
    for d in sorted(p for p in cfg.workspaces.iterdir() if p.is_dir()):
        if str(d) in reg:
            continue
        name = d.name
        if name in db.ready:
            skipped_live += 1
            continue
        if name.lower() in arch_lc:
            cat = FolderCat.ARCHIVED
        elif name.lower() in branch_lc:
            cat = FolderCat.DUP
        else:
            cat = FolderCat.UNKNOWN
        folders.append(Folder(path=d, name=name, category=cat))
    return folders, skipped_live


# --------------------------------------------------------------------------- #
# actions
# --------------------------------------------------------------------------- #
def remove_worktrees(cfg: Config, items: list[Worktree]) -> None:
    ok = fail = 0
    for w in items:
        if git_rc(["worktree", "remove", "--force", str(w.path)], cwd=cfg.repo) == 0:
            console.print(f"  [green]removed[/] {w.name}")
            ok += 1
        else:
            console.print(f"  [red]FAILED[/] {w.name}")
            fail += 1
    console.print(
        f"\n[bold]worktrees removed={ok} failed={fail}[/] "
        "(branch refs kept; conductor.db untouched)"
    )


def quarantine_folders(cfg: Config, folders: list[Folder]) -> None:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    ok = fail = 0
    for f in folders:
        if cfg.workspaces not in f.path.parents:
            continue
        dest = cfg.quarantine / f.category.value / f.name
        if dest.exists():
            dest = dest.with_name(f"{f.name}__{stamp}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            f.path.rename(dest)
            console.print(f"  [green]moved[/] [{f.category.value}] {dest.name}")
            ok += 1
        except OSError as exc:
            console.print(f"  [red]FAILED[/] {f.name} :: {exc}")
            fail += 1
    console.print(f"\n[bold]folders quarantined={ok} failed={fail}[/] (reversible)")


def quarantine_count(cfg: Config) -> int:
    q = cfg.quarantine
    if not q.exists():
        return 0
    return sum(
        1
        for cat in FolderCat
        for p in (q / cat.value).glob("*")
        if p.is_dir()
    )


def list_quarantine(cfg: Config) -> None:
    q = cfg.quarantine
    if not q.exists():
        console.print(f"[dim]Quarantine empty ({q} absent).[/]")
        return
    t = Table(title=f"Quarantine — {q}")
    t.add_column("category")
    t.add_column("folders", justify="right")
    t.add_column("size", justify="right")
    for cat in FolderCat:
        d = q / cat.value
        if not d.is_dir():
            continue
        subs = [p for p in d.iterdir() if p.is_dir()]
        size = subprocess.run(
            ["du", "-sh", str(d)], capture_output=True, text=True
        ).stdout.split("\t")[0]
        t.add_row(cat.value, str(len(subs)), size or "?")
    console.print(t)


def purge_quarantine(cfg: Config, days: int) -> None:
    q = cfg.quarantine
    if not q.exists():
        console.print("Nothing to purge.")
        return
    cutoff = datetime.now().timestamp() - days * 86400
    victims = [
        p
        for cat in FolderCat
        for p in (q / cat.value).glob("*")
        if p.is_dir() and p.stat().st_mtime < cutoff
    ]
    if not victims:
        console.print(f"[dim]No quarantined folders older than {days}d.[/]")
        return
    for p in victims:
        console.print(f"  {p.relative_to(q)}")
    if not Confirm.ask(
        f"[red bold]rm -rf {len(victims)} folders[/] older than {days}d?",
        default=False,
    ):
        console.print("Aborted.")
        return
    for p in victims:
        if q in p.parents:
            shutil.rmtree(p)
    console.print(f"[bold]purged {len(victims)} folders.[/]")


# --------------------------------------------------------------------------- #
# rendering
# --------------------------------------------------------------------------- #
def render_worktrees(items: list[Worktree]) -> None:
    counts = {b: sum(1 for w in items if w.bucket is b) for b in WtBucket}
    t = Table(
        title="Archived-but-git-tracked worktrees",
        caption="Conductor archived these; git still tracks them. Removing drops the "
        "checkout but keeps the branch ref — committed work is never lost.",
        caption_justify="left",
    )
    t.add_column("bucket")
    t.add_column("n", justify="right")
    t.add_column("meaning")
    t.add_row("[green]CLEAN[/]", str(counts[WtBucket.CLEAN]), "merged into base branch")
    t.add_row(
        "[yellow]REVIEW[/]",
        str(counts[WtBucket.REVIEW]),
        "squash-merged/unpushed (refs kept on removal)",
    )
    t.add_row("[red]DIRTY[/]", str(counts[WtBucket.DIRTY]), "uncommitted edits — never removed")
    console.print(t)


def render_folders(folders: list[Folder], skipped_live: int) -> None:
    counts = {c: sum(1 for f in folders if f.category is c) for c in FolderCat}
    t = Table(
        title="Orphan folders (not registered worktrees)",
        caption="On-disk dirs git no longer tracks as worktrees. Quarantine MOVES "
        "them to a reversible holding dir — never a blind rm.",
        caption_justify="left",
    )
    t.add_column("category")
    t.add_column("n", justify="right")
    t.add_column("meaning")
    t.add_row("dangling-archived", str(counts[FolderCat.ARCHIVED]), "Conductor archived, worktree gone")
    t.add_row("stale-dup", str(counts[FolderCat.DUP]), "old-scheme copy; live uses city dir")
    t.add_row("unknown", str(counts[FolderCat.UNKNOWN]), "no DB row / no live-branch match")
    console.print(t)
    console.print(f"[dim]live workspaces skipped (untouched): {skipped_live}[/]")


def header_panel(cfg: Config) -> None:
    console.print(
        Panel.fit(
            f"[bold]Conductor workspace janitor[/] — [cyan]{cfg.repo_name}[/]\n"
            f"repo: {cfg.repo}\nworkspaces: {cfg.workspaces}\n"
            f"base branch: {cfg.remote_base}   quarantine: {cfg.quarantine}",
            border_style="cyan",
        )
    )


def summary_line(
    wts: list[Worktree], folders: list[Folder], skipped: int
) -> str:
    wc = {b: sum(1 for w in wts if w.bucket is b) for b in WtBucket}
    fc = {c: sum(1 for f in folders if f.category is c) for c in FolderCat}
    return (
        f"[bold]worktrees[/]  [green]{wc[WtBucket.CLEAN]} clean[/] · "
        f"[yellow]{wc[WtBucket.REVIEW]} review[/] · [red]{wc[WtBucket.DIRTY]} dirty[/]"
        f"     [bold]orphan folders[/]  {fc[FolderCat.ARCHIVED]} archived · "
        f"{fc[FolderCat.DUP]} dup · {fc[FolderCat.UNKNOWN]} unknown"
        f"     [dim]live skipped {skipped}[/]"
    )


def dashboard(cfg: Config, db: DbSets) -> tuple[list[Worktree], list[Folder]]:
    header_panel(cfg)
    wts = scan_worktrees(cfg, db)
    folders, skipped = scan_folders(cfg, db)
    render_worktrees(wts)
    render_folders(folders, skipped)
    return wts, folders


# --------------------------------------------------------------------------- #
# interactive menu
# --------------------------------------------------------------------------- #
class MenuItem(BaseModel):
    key: str            # value returned when picked
    label: str          # short name shown in the table
    desc: str = ""      # what it does


def pick(title: str, items: list[MenuItem], default: str | None = None) -> str:
    """Render a numbered menu and return the chosen item's key.

    Accepts either the row number (1..N) or the key word, so the user can
    just hit a digit instead of typing the whole action name.
    """
    t = Table(show_header=False, box=None, padding=(0, 2, 0, 0))
    t.add_column("#", justify="right", style="bold cyan")
    t.add_column("action", style="bold")
    t.add_column("desc", style="dim")
    for i, it in enumerate(items, start=1):
        marker = " [dim](default)[/]" if it.key == default else ""
        t.add_row(str(i), it.label + marker, it.desc)
    console.print(t)

    numbers = [str(i) for i in range(1, len(items) + 1)]
    keys = [it.key for it in items]
    raw = Prompt.ask(
        title,
        choices=numbers + keys,
        default=default,
        show_choices=False,
    )
    if raw is None:
        raw = default or numbers[0]
    if raw in keys:
        return raw
    return items[int(raw) - 1].key


def action_worktrees(cfg: Config, wts: list[Worktree]) -> None:
    clean = [w for w in wts if w.bucket is WtBucket.CLEAN]
    review = [w for w in wts if w.bucket is WtBucket.REVIEW]
    if not clean and not review:
        console.print("[dim]No removable worktrees.[/]")
        return
    console.print(
        f"CLEAN={len(clean)}  REVIEW={len(review)} "
        "(REVIEW = squash-merged; removal keeps branch refs so nothing is lost)"
    )
    choice = pick(
        "Remove which?",
        [
            MenuItem(key="clean", label="clean", desc=f"CLEAN only ({len(clean)})"),
            MenuItem(key="all", label="all", desc=f"CLEAN + REVIEW ({len(clean) + len(review)})"),
            MenuItem(key="cancel", label="cancel", desc="back to menu"),
        ],
        default="cancel",
    )
    if choice == "cancel":
        return
    extra: list[Worktree] = review if choice == "all" else []
    targets = clean + extra
    if not targets:
        return
    if Confirm.ask(
        f"[red]git worktree remove {len(targets)}[/] worktrees?", default=False
    ):
        remove_worktrees(cfg, targets)


def action_folders(cfg: Config, folders: list[Folder]) -> None:
    if not folders:
        console.print("[dim]No orphan folders.[/]")
        return
    n = {c: sum(1 for f in folders if f.category is c) for c in FolderCat}
    cats = pick(
        "Quarantine which categories?",
        [
            MenuItem(key="all", label="all", desc=f"every orphan ({len(folders)})"),
            MenuItem(key="archived", label="archived", desc=f"dangling-archived ({n[FolderCat.ARCHIVED]})"),
            MenuItem(key="dup", label="dup", desc=f"stale-dup ({n[FolderCat.DUP]})"),
            MenuItem(key="unknown", label="unknown", desc=f"unknown ({n[FolderCat.UNKNOWN]})"),
            MenuItem(key="cancel", label="cancel", desc="back to menu"),
        ],
        default="all",
    )
    if cats == "cancel":
        return
    keep = {
        "all": set(FolderCat),
        "archived": {FolderCat.ARCHIVED},
        "dup": {FolderCat.DUP},
        "unknown": {FolderCat.UNKNOWN},
    }[cats]
    targets = [f for f in folders if f.category in keep]
    console.print(f"{len(targets)} folders -> {cfg.quarantine}")
    if Confirm.ask(f"Move {len(targets)} folders to quarantine (reversible)?", default=True):
        quarantine_folders(cfg, targets)


def _folder_size(path: Path) -> str:
    out = subprocess.run(
        ["du", "-sh", str(path)], capture_output=True, text=True
    ).stdout
    return out.split("\t")[0] or "?"


def _folder_git(cfg: Config, path: Path) -> str:
    if not (path / ".git").exists():
        return "not a git checkout"
    branch = git_out(["rev-parse", "--abbrev-ref", "HEAD"], cwd=path) or "?"
    dirty = _is_dirty(git_out(["status", "--porcelain=v1"], cwd=path))
    ahead = _ahead(path, cfg.remote_base)
    state = "[red]dirty[/]" if dirty else "clean"
    return f"{branch} · {ahead} ahead · {state}"


_DIAGNOSIS = {
    FolderCat.ARCHIVED: (
        "Conductor archived this workspace and its git worktree is already "
        "gone — a leftover checkout on disk. Safe to quarantine."
    ),
    FolderCat.DUP: (
        "Old branch-named copy. The live workspace now runs this branch from "
        "a city-named dir, so this one is a stale duplicate."
    ),
    FolderCat.UNKNOWN: (
        "No conductor.db row and its branch is not a live workspace — origin "
        "unknown. Inspect the git column before removing."
    ),
}


def diagnose(
    cfg: Config,
    wts: list[Worktree],
    folders: list[Folder],
    skipped: int,
) -> None:
    console.print(
        Panel.fit(
            "[bold]What this tool found[/]\n"
            "Conductor archives a workspace in its own DB but does not always "
            "reap the leftovers. They come in two forms:\n\n"
            "  [cyan]worktrees[/]  git still tracks, Conductor archived — "
            "removable, branch refs kept\n"
            "  [cyan]folders[/]    on disk, not a registered worktree — "
            "quarantined (moved, reversible)\n\n"
            "The tables below bucket them by [italic]why[/] they are leftover; "
            "the last table diagnoses each orphan folder individually.",
            border_style="cyan",
        )
    )
    render_worktrees(wts)
    render_folders(folders, skipped)
    if not folders:
        console.print("[dim]No orphan folders to inspect individually.[/]")
        return
    t = Table(title="Per-folder diagnosis", show_lines=True)
    t.add_column("name", style="bold", overflow="fold")
    t.add_column("category")
    t.add_column("size", justify="right")
    t.add_column("git")
    t.add_column("why", style="dim", overflow="fold")
    for f in folders:
        t.add_row(
            f.name,
            f.category.value,
            _folder_size(f.path),
            _folder_git(cfg, f.path),
            _DIAGNOSIS[f.category],
        )
    console.print(t)


def menu(cfg: Config) -> None:
    header_panel(cfg)
    while True:
        db = load_db_sets(cfg)
        wts = scan_worktrees(cfg, db)
        folders, skipped = scan_folders(cfg, db)
        removable = sum(1 for w in wts if w.bucket is not WtBucket.DIRTY)
        console.print()
        console.print(summary_line(wts, folders, skipped))
        console.print()
        choice = pick(
            "Action",
            [
                MenuItem(key="diagnose", label="diagnose", desc=f"explain the leftovers, per folder ({len(folders)})"),
                MenuItem(key="worktrees", label="worktrees", desc=f"remove archived worktrees ({removable} removable)"),
                MenuItem(key="folders", label="folders", desc=f"quarantine orphan folders ({len(folders)})"),
                MenuItem(key="list", label="list", desc=f"show quarantine contents ({quarantine_count(cfg)})"),
                MenuItem(key="purge", label="purge", desc="delete old quarantined folders"),
                MenuItem(key="refresh", label="refresh", desc="re-scan"),
                MenuItem(key="quit", label="quit", desc="exit"),
            ],
            default="quit",
        )
        if choice == "quit":
            return
        if choice == "diagnose":
            diagnose(cfg, wts, folders, skipped)
        elif choice == "worktrees":
            action_worktrees(cfg, wts)
        elif choice == "folders":
            action_folders(cfg, folders)
        elif choice == "list":
            list_quarantine(cfg)
        elif choice == "purge":
            purge_quarantine(
                cfg, IntPrompt.ask("Delete quarantined folders older than N days", default=30)
            )
        console.print()


def main() -> None:
    ap = argparse.ArgumentParser(description="Conductor workspace janitor")
    ap.add_argument("--repo-name", help="Conductor repo name (else auto-detect from cwd)")
    ap.add_argument("--db", type=Path, default=default_db(), help="path to conductor.db")
    ap.add_argument("--status", action="store_true", help="print dashboard and exit")
    ap.add_argument("--list", action="store_true", help="list quarantine and exit")
    args = ap.parse_args()

    cwd = Path.cwd()
    cfg = detect_config(cwd, args.db, args.repo_name)
    if cfg is None:
        if args.status or args.list:
            names = [
                r[1]
                for r in db_query(args.db, "SELECT id, name, root_path FROM repos")
                if r[2]
            ]
            raise SystemExit(
                f"could not detect a Conductor project from {cwd}. "
                f"Pass --repo-name (available: {', '.join(sorted(names))})."
            )
        cfg = choose_config(cwd, args.db)

    if args.list:
        list_quarantine(cfg)
        return
    if args.status:
        dashboard(cfg, load_db_sets(cfg))
        return
    menu(cfg)


if __name__ == "__main__":
    main()
