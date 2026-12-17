#!/usr/bin/env python3
"""Claude Desktop local Code session manager for switching between accounts/orgs.

Safely lists, moves, copies, syncs, removes, and restores Claude Desktop
`claude-code-sessions` metadata (`local_*.json`) across account/org workspaces
without ever modifying or deleting the shared conversation transcripts in
`~/.claude/projects/`.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Iterable, Sequence

DEFAULT_SESSIONS_ROOT = "~/Library/Application Support/Claude/claude-code-sessions"
DEFAULT_PROJECTS_ROOT = "~/.claude/projects"
DEFAULT_BACKUP_DIR = "~/.claude-session-switch-backups"


@dataclasses.dataclass
class Config:
    sessions_root: Path
    projects_root: Path
    backup_dir: Path
    workspaces: dict[str, str]
    config_path: Path

    def workspace_dir(self, alias: str) -> Path:
        if alias not in self.workspaces:
            known = ", ".join(sorted(self.workspaces)) or "(none)"
            raise SystemExit(
                f"Unknown workspace '{alias}'. Configured workspaces: {known}. "
                f"Run './switch_sessions.py init' or edit {self.config_path}."
            )
        rel = self.workspaces[alias]
        p = Path(rel).expanduser()
        return p if p.is_absolute() else (self.sessions_root / rel)


@dataclasses.dataclass
class Session:
    index: int  # 1-based canonical index within workspace (newest first)
    workspace: str
    filename: str
    path: Path
    session_id: str
    cli_session_id: str
    title: str
    cwd: str
    folder: str
    last_activity_ms: int
    created_ms: int
    completed_turns: int
    is_archived: bool
    has_remote_mcp: bool
    parse_error: str | None = None

    @property
    def sort_ts(self) -> int:
        return self.last_activity_ms or self.created_ms or 0

    def formatted_date(self, with_time: bool = False) -> str:
        if not self.sort_ts:
            return "unknown"
        fmt = "%Y-%m-%d %H:%M" if with_time else "%Y-%m-%d"
        return dt.datetime.fromtimestamp(self.sort_ts / 1000).strftime(fmt)


def script_dir() -> Path:
    return Path(__file__).resolve().parent


def find_config_path(explicit: str | None = None) -> Path:
    if explicit:
        return Path(explicit).expanduser()
    env_path = os.environ.get("CLAUDE_SESSION_SWITCH_CONFIG")
    if env_path:
        return Path(env_path).expanduser()
    local_cfg = script_dir() / "config.json"
    if local_cfg.exists():
        return local_cfg
    xdg_cfg = Path("~/.config/claude-session-switch/config.json").expanduser()
    if xdg_cfg.exists():
        return xdg_cfg
    return local_cfg


def load_config(explicit: str | None = None) -> Config:
    cfg_path = find_config_path(explicit)
    if not cfg_path.exists():
        raise SystemExit(
            f"Config file not found at {cfg_path}.\n"
            f"Run './switch_sessions.py init' to detect your Claude Desktop workspaces and create config.json."
        )
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise SystemExit(f"Failed to parse config file {cfg_path}: {exc}") from exc

    workspaces = raw.get("workspaces") or {}
    if not isinstance(workspaces, dict) or not workspaces:
        raise SystemExit(
            f"No workspaces configured in {cfg_path}. Run './switch_sessions.py init' to configure them."
        )

    return Config(
        sessions_root=Path(raw.get("sessions_root", DEFAULT_SESSIONS_ROOT)).expanduser(),
        projects_root=Path(raw.get("projects_root", DEFAULT_PROJECTS_ROOT)).expanduser(),
        backup_dir=Path(raw.get("backup_dir", DEFAULT_BACKUP_DIR)).expanduser(),
        workspaces={str(k): str(v) for k, v in workspaces.items()},
        config_path=cfg_path,
    )


def default_workspace(cfg: Config) -> str:
    if "personal" in cfg.workspaces:
        return "personal"
    return next(iter(cfg.workspaces))


def claude_desktop_pids() -> list[int]:
    """Return PIDs of running Claude Desktop app processes (macOS)."""
    try:
        res = subprocess.run(
            ["pgrep", "-x", "Claude"],
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError:
        return []
    if res.returncode != 0 or not res.stdout.strip():
        return []
    pids: list[int] = []
    for line in res.stdout.strip().splitlines():
        try:
            pids.append(int(line.strip()))
        except ValueError:
            pass
    return pids


def ensure_claude_not_running(force: bool = False, dry_run: bool = False) -> None:
    if dry_run or force:
        return
    pids = claude_desktop_pids()
    if pids:
        pid_str = ", ".join(str(p) for p in pids)
        raise SystemExit(
            f"ABORT: Claude Desktop is currently running (PID: {pid_str}).\n"
            "Quit Claude Desktop (Cmd+Q) before modifying session files to prevent "
            "conflicts or overwrites.\n"
            "(Use --dry-run to preview without quitting, or --force to override.)"
        )


def build_transcript_index(projects_root: Path) -> dict[str, Path]:
    """Map cliSessionId -> .jsonl transcript path under ~/.claude/projects/."""
    index: dict[str, Path] = {}
    if not projects_root.exists():
        return index
    try:
        for proj_dir in projects_root.iterdir():
            if not proj_dir.is_dir():
                continue
            try:
                for entry in proj_dir.iterdir():
                    if entry.is_file() and entry.suffix == ".jsonl":
                        index[entry.stem] = entry
            except PermissionError:
                continue
    except PermissionError:
        pass
    return index


def load_sessions(cfg: Config, workspace: str) -> list[Session]:
    ws_dir = cfg.workspace_dir(workspace)
    if not ws_dir.exists():
        raise SystemExit(
            f"Workspace directory for '{workspace}' does not exist:\n  {ws_dir}\n"
            "Sign into that account in Claude Desktop and open the Code tab once so "
            "Claude creates the directory, or run './switch_sessions.py init'."
        )

    sessions: list[Session] = []
    for path in ws_dir.iterdir():
        if not (path.is_file() and path.name.startswith("local_") and path.suffix == ".json"):
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            sessions.append(
                Session(
                    index=0,
                    workspace=workspace,
                    filename=path.name,
                    path=path,
                    session_id=path.stem,
                    cli_session_id="",
                    title=f"<unreadable JSON: {exc}>",
                    cwd="",
                    folder="(error)",
                    last_activity_ms=int(path.stat().st_mtime * 1000),
                    created_ms=0,
                    completed_turns=0,
                    is_archived=False,
                    has_remote_mcp=False,
                    parse_error=str(exc),
                )
            )
            continue

        cwd = str(data.get("cwd") or "")
        folder = os.path.basename(cwd.rstrip("/")) if cwd else "(no folder)"
        sessions.append(
            Session(
                index=0,
                workspace=workspace,
                filename=path.name,
                path=path,
                session_id=str(data.get("sessionId") or path.stem),
                cli_session_id=str(data.get("cliSessionId") or ""),
                title=str(data.get("title") or "(untitled)"),
                cwd=cwd,
                folder=folder,
                last_activity_ms=int(data.get("lastActivityAt") or 0),
                created_ms=int(data.get("createdAt") or 0),
                completed_turns=int(data.get("completedTurns") or 0),
                is_archived=bool(data.get("isArchived", False)),
                has_remote_mcp=bool(data.get("remoteMcpServersConfig")),
            )
        )

    # Deterministic canonical sort: newest activity first, then filename.
    sessions.sort(key=lambda s: (-s.sort_ts, s.filename))
    for i, s in enumerate(sessions, 1):
        s.index = i
    return sessions


def discover_session_dirs(sessions_root: Path) -> list[tuple[str, Path, int, list[str]]]:
    """Find all <account-uuid>/<org-uuid> directories under sessions_root."""
    found: list[tuple[str, Path, int, list[str]]] = []
    if not sessions_root.exists():
        return found
    for acc_dir in sorted(sessions_root.iterdir()):
        if not acc_dir.is_dir():
            continue
        for org_dir in sorted(acc_dir.iterdir()):
            if not org_dir.is_dir():
                continue
            rel = f"{acc_dir.name}/{org_dir.name}"
            files = [
                p
                for p in org_dir.iterdir()
                if p.is_file() and p.name.startswith("local_") and p.suffix == ".json"
            ]
            samples: list[tuple[int, str]] = []
            for p in files:
                try:
                    d = json.loads(p.read_text(encoding="utf-8"))
                    ts = int(d.get("lastActivityAt") or d.get("createdAt") or 0)
                    title = str(d.get("title") or "(untitled)")
                    samples.append((ts, title))
                except Exception:
                    continue
            samples.sort(key=lambda t: -t[0])
            top_titles = [t for _, t in samples[:3]]
            found.append((rel, org_dir, len(files), top_titles))
    return found


def expand_token(token: str, sessions: Sequence[Session]) -> list[Session]:
    """Resolve one selector token (index, range, comma list, or ID/filename prefix)."""
    matches: list[Session] = []
    parts = [p.strip() for p in token.split(",") if p.strip()]
    by_idx = {s.index: s for s in sessions}

    for part in parts:
        # Range like 1-5
        m = re.fullmatch(r"(\d+)-(\d+)", part)
        if m:
            start, end = int(m.group(1)), int(m.group(2))
            if start > end:
                start, end = end, start
            for n in range(start, end + 1):
                if n not in by_idx:
                    raise SystemExit(
                        f"Session #{n} does not exist (valid range: 1-{len(sessions)})."
                    )
                matches.append(by_idx[n])
            continue

        # Single integer index
        if part.isdigit():
            n = int(part)
            if n not in by_idx:
                raise SystemExit(
                    f"Session #{n} does not exist (valid range: 1-{len(sessions)})."
                )
            matches.append(by_idx[n])
            continue

        # Filename, sessionId, cliSessionId, or UUID prefix
        needle = part.lower()
        exact = [
            s
            for s in sessions
            if s.filename.lower() == needle
            or s.session_id.lower() == needle
            or s.cli_session_id.lower() == needle
        ]
        if exact:
            matches.extend(exact)
            continue

        prefix = [
            s
            for s in sessions
            if s.filename.lower().startswith(needle)
            or s.session_id.lower().startswith(needle)
            or s.session_id.lower().removeprefix("local_").startswith(needle)
            or (s.cli_session_id and s.cli_session_id.lower().startswith(needle))
        ]
        if len(prefix) == 1:
            matches.append(prefix[0])
        elif len(prefix) > 1:
            choices = ", ".join(f"#{s.index} ({s.filename})" for s in prefix[:5])
            raise SystemExit(f"Ambiguous selector '{part}'; matched multiple sessions: {choices}")
        else:
            raise SystemExit(
                f"No session matched selector '{part}'. "
                "Use index numbers (from 'ls'), UUID prefixes, or --match <text>."
            )

    return matches


def resolve_selection(
    sessions: Sequence[Session],
    selectors: Sequence[str],
    match: str | None = None,
    folder: str | None = None,
    select_all: bool = False,
    exclude: Sequence[str] = (),
    interactive_title: str | None = None,
    other_maps: dict[str, dict[str, Session]] | None = None,
) -> list[Session]:
    if not sessions:
        raise SystemExit("No sessions found in the source workspace.")

    has_explicit = bool(selectors or match or folder or select_all)
    if not has_explicit:
        if not sys.stdin.isatty():
            raise SystemExit(
                "No sessions specified. Pass session numbers (e.g. 1 2-4), --match, --folder, or --all."
            )
        print_session_table(
            sessions,
            other_maps=other_maps or {},
            show_ids=False,
            with_time=False,
        )
        prompt = interactive_title or "Select sessions (e.g. 1, 2-4, a=all, q=cancel): "
        try:
            raw = input(f"\n{prompt}").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            raise SystemExit(0)
        if not raw or raw.lower() in {"q", "quit", "cancel"}:
            print("Cancelled.")
            raise SystemExit(0)
        if raw.lower() in {"a", "all", "*"}:
            select_all = True
        else:
            selectors = raw.split()

    selected: list[Session] = []
    seen: set[str] = set()

    def add(items: Iterable[Session]) -> None:
        for s in items:
            if s.filename not in seen:
                seen.add(s.filename)
                selected.append(s)

    if select_all:
        add(sessions)

    if match:
        q = match.lower()
        matched = [
            s
            for s in sessions
            if q in s.title.lower() or q in s.folder.lower() or q in s.cwd.lower()
        ]
        if not matched:
            raise SystemExit(f"No sessions matched --match '{match}'.")
        add(matched)

    if folder:
        f = folder.lower()
        matched = [s for s in sessions if f in s.folder.lower() or f in s.cwd.lower()]
        if not matched:
            raise SystemExit(f"No sessions matched --folder '{folder}'.")
        add(matched)

    for tok in selectors:
        add(expand_token(tok, sessions))

    if exclude:
        excluded_names: set[str] = set()
        for tok in exclude:
            for s in expand_token(tok, sessions):
                excluded_names.add(s.filename)
        selected = [s for s in selected if s.filename not in excluded_names]

    if not selected:
        raise SystemExit("Selection is empty after applying filters/exclusions.")

    return selected


def truncate(text: str, width: int) -> str:
    if len(text) <= width:
        return text
    if width <= 1:
        return text[:width]
    return text[: width - 1] + "…"


def format_cross_flags(
    s: Session,
    other_maps: dict[str, dict[str, Session]],
    transcripts: dict[str, Path] | None = None,
) -> str:
    flags: list[str] = []
    for other_ws, mapping in other_maps.items():
        if other_ws == s.workspace:
            continue
        peer = mapping.get(s.filename)
        if peer is not None:
            if peer.sort_ts > s.sort_ts:
                flags.append(f"also in {other_ws}: {other_ws} newer")
            elif peer.sort_ts < s.sort_ts:
                flags.append(f"also in {other_ws}: {s.workspace} newer")
            else:
                flags.append(f"also in {other_ws}")
    if s.is_archived:
        flags.append("archived")
    if transcripts is not None and s.cli_session_id and s.cli_session_id not in transcripts:
        flags.append("missing transcript!")
    return f"[{'; '.join(flags)}]" if flags else ""


def print_session_table(
    sessions: Sequence[Session],
    other_maps: dict[str, dict[str, Session]],
    transcripts: dict[str, Path] | None = None,
    show_ids: bool = False,
    with_time: bool = False,
) -> None:
    if not sessions:
        print("(no matching sessions)")
        return

    date_w = 16 if with_time else 10
    folder_w = min(24, max(6, max(len(s.folder) for s in sessions)))
    title_w = 48 if not show_ids else 38

    header = f"{'#':>3}  {'Last Active':<{date_w}}  {'Folder':<{folder_w}}  {'Title':<{title_w}}"
    if show_ids:
        header += f"  {'Filename':<47}"
    header += "  Notes"
    print(header)
    print("-" * min(130, len(header) + 12))

    for s in sessions:
        date_str = s.formatted_date(with_time=with_time)
        folder_str = truncate(s.folder, folder_w)
        title_str = truncate(s.title, title_w)
        notes = format_cross_flags(s, other_maps, transcripts)
        line = f"{s.index:>3}  {date_str:<{date_w}}  {folder_str:<{folder_w}}  {title_str:<{title_w}}"
        if show_ids:
            line += f"  {s.filename:<47}"
        if notes:
            line += f"  {notes}"
        print(line)


class BackupTransaction:
    """Records backups and inverse restore steps in a timestamped folder."""

    def __init__(self, backup_root: Path, action_slug: str, description: str, dry_run: bool) -> None:
        self.dry_run = dry_run
        self.description = description
        ts = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
        base_name = f"{ts}_{action_slug}"
        self.dir = backup_root / base_name
        suffix = 1
        while not dry_run and self.dir.exists():
            suffix += 1
            self.dir = backup_root / f"{base_name}_{suffix}"
        self.operations: list[dict[str, str]] = []
        self._created_dir = False

    def _ensure_dir(self) -> None:
        if not self.dry_run and not self._created_dir:
            self.dir.mkdir(parents=True, exist_ok=True)
            self._created_dir = True

    def backup_for_restore(self, target_path: Path, subdir: str) -> None:
        """Back up an existing file so `restore` puts it back at target_path."""
        rel = f"{subdir}/{target_path.name}"
        if not self.dry_run:
            self._ensure_dir()
            dst = self.dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(target_path, dst)
        self.operations.append(
            {
                "kind": "restore_file",
                "backup_rel": rel,
                "target_path": str(target_path),
            }
        )

    def record_created(self, target_path: Path) -> None:
        """Record a newly created file so `restore` deletes it."""
        self.operations.append(
            {
                "kind": "delete_created",
                "target_path": str(target_path),
            }
        )

    def finalize(self) -> Path | None:
        if self.dry_run or not self.operations:
            return None
        self._ensure_dir()
        manifest = {
            "version": 1,
            "timestamp": dt.datetime.now().isoformat(timespec="seconds"),
            "description": self.description,
            "operations": self.operations,
        }
        manifest_path = self.dir / "manifest.json"
        tmp = self.dir / "manifest.json.tmp"
        tmp.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, manifest_path)
        return self.dir


def update_archived_index(
    ws_dir: Path,
    ws_name: str,
    add_ids: Iterable[str],
    remove_ids: Iterable[str],
    tx: BackupTransaction,
    dry_run: bool,
) -> None:
    add_set = set(add_ids)
    rem_set = set(remove_ids)
    if not add_set and not rem_set:
        return

    idx_path = ws_dir / "archived-sessions.idx"
    existed = idx_path.exists()
    if existed:
        try:
            data = json.loads(idx_path.read_text(encoding="utf-8"))
        except Exception:
            return
        archived = list(data.get("archived") or [])
    else:
        if not add_set:
            return
        data = {"v": 1, "archived": []}
        archived = []

    original = list(archived)
    new_list = [sid for sid in archived if sid not in rem_set]
    for sid in sorted(add_set):
        if sid not in new_list:
            new_list.append(sid)

    if new_list == original:
        return

    if existed:
        tx.backup_for_restore(idx_path, f"idx_{ws_name}")
    else:
        tx.record_created(idx_path)

    if not dry_run:
        data["archived"] = new_list
        tmp = ws_dir / "archived-sessions.idx.tmp"
        tmp.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, idx_path)


def write_session_file(src: Path, dst: Path, strip_remote_mcp: bool) -> None:
    if not strip_remote_mcp:
        shutil.copy2(src, dst)
        return
    data = json.loads(src.read_text(encoding="utf-8"))
    if "remoteMcpServersConfig" in data:
        data["remoteMcpServersConfig"] = []
    tmp = dst.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, dst)
    st = src.stat()
    os.utime(dst, (st.st_atime, st.st_mtime))


def confirm(prompt: str, default_yes: bool = True, assume_yes: bool = False) -> bool:
    if assume_yes:
        return True
    suffix = "[Y/n]" if default_yes else "[y/N]"
    try:
        ans = input(f"{prompt} {suffix}: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return False
    if not ans:
        return default_yes
    return ans in {"y", "yes"}


# ---------------------------------------------------------------------------
# Subcommand handlers
# ---------------------------------------------------------------------------


def cmd_ls(cfg: Config, args: argparse.Namespace) -> None:
    ws_arg = args.workspace or default_workspace(cfg)
    targets = list(cfg.workspaces.keys()) if ws_arg == "all" else [ws_arg]

    all_maps: dict[str, dict[str, Session]] = {}
    all_lists: dict[str, list[Session]] = {}
    for ws in cfg.workspaces:
        ws_dir = cfg.workspace_dir(ws)
        if ws_dir.exists():
            sess_list = load_sessions(cfg, ws)
            all_lists[ws] = sess_list
            all_maps[ws] = {s.filename: s for s in sess_list}

    transcripts = build_transcript_index(cfg.projects_root) if args.check_transcripts else None

    if args.json:
        payload: dict[str, Any] = {}
        for ws in targets:
            ws_sessions = all_lists.get(ws)
            if ws_sessions is None:
                ws_sessions = load_sessions(cfg, ws)
            items = filter_sessions(ws_sessions, args)
            payload[ws] = [dataclasses.asdict(s) | {"path": str(s.path)} for s in items]
        print(json.dumps(payload, indent=2))
        return

    for idx_ws, ws in enumerate(targets):
        if idx_ws > 0:
            print()
        sessions = all_lists.get(ws)
        if sessions is None:
            sessions = load_sessions(cfg, ws)
        filtered = filter_sessions(sessions, args)
        shown = filtered[: args.limit] if args.limit else filtered
        print(f"=== {ws} ({len(sessions)} total; showing {len(shown)}) ===")
        print_session_table(
            shown,
            other_maps=all_maps,
            transcripts=transcripts,
            show_ids=args.ids,
            with_time=args.time,
        )


def filter_sessions(sessions: Sequence[Session], args: argparse.Namespace) -> list[Session]:
    out = list(sessions)
    if args.folder:
        f = args.folder.lower()
        out = [s for s in out if f in s.folder.lower() or f in s.cwd.lower()]
    if args.query:
        q = args.query.lower()
        out = [
            s
            for s in out
            if q in s.title.lower()
            or q in s.folder.lower()
            or q in s.cwd.lower()
            or q in s.filename.lower()
            or q in s.cli_session_id.lower()
        ]
    if args.archived:
        out = [s for s in out if s.is_archived]
    elif args.no_archived:
        out = [s for s in out if not s.is_archived]
    return out


def cmd_status(cfg: Config, _args: argparse.Namespace) -> None:
    pids = claude_desktop_pids()
    if pids:
        print(f"Claude Desktop: RUNNING (PIDs: {', '.join(str(p) for p in pids)})")
    else:
        print("Claude Desktop: not running")
    print(f"Config:         {cfg.config_path}")
    print(f"Backup dir:     {cfg.backup_dir}")
    print()

    loaded: dict[str, list[Session]] = {}
    configured_rels = set(cfg.workspaces.values())
    print("Configured workspaces:")
    for alias, rel in cfg.workspaces.items():
        ws_dir = cfg.workspace_dir(alias)
        if not ws_dir.exists():
            print(f"  - {alias:<12} {rel}  (directory missing)")
            continue
        sessions = load_sessions(cfg, alias)
        loaded[alias] = sessions
        archived = sum(1 for s in sessions if s.is_archived)
        active = len(sessions) - archived
        print(f"  - {alias:<12} {rel}  ({active} active, {archived} archived)")

    discovered = discover_session_dirs(cfg.sessions_root)
    unconfigured = [d for d in discovered if d[0] not in configured_rels]
    if unconfigured:
        print("\nUnconfigured directories found on disk:")
        for rel, _, count, titles in unconfigured:
            sample = f" — e.g. {titles[0]!r}" if titles else ""
            print(f"  - {rel} ({count} sessions{sample})")

    # Report sessions present in multiple workspaces
    by_file: dict[str, list[Session]] = {}
    for ws, sess_list in loaded.items():
        for s in sess_list:
            by_file.setdefault(s.filename, []).append(s)

    shared = [(fn, items) for fn, items in by_file.items() if len(items) > 1]
    if shared:
        print(f"\nSessions present in multiple workspaces ({len(shared)}):")
        for fn, items in sorted(shared, key=lambda pair: -max(s.sort_ts for s in pair[1])):
            items_sorted = sorted(items, key=lambda s: -s.sort_ts)
            newest = items_sorted[0]
            oldest = items_sorted[-1]
            if newest.sort_ts > oldest.sort_ts:
                diff = f"{newest.workspace} newer ({newest.formatted_date(True)} vs {oldest.formatted_date(True)})"
            else:
                diff = "in sync"
            print(f"  - {newest.folder} / {truncate(newest.title, 44)}  [{diff}]  ({fn})")
    else:
        print("\nNo duplicate sessions across workspaces.")


def transfer_sessions(
    cfg: Config,
    src_ws: str,
    dst_ws: str,
    mode: str,  # "move" or "copy"
    args: argparse.Namespace,
) -> None:
    if src_ws == dst_ws:
        raise SystemExit(f"Source and destination workspace cannot be the same ('{src_ws}').")

    ensure_claude_not_running(force=args.force, dry_run=args.dry_run)

    src_sessions = load_sessions(cfg, src_ws)
    dst_sessions = load_sessions(cfg, dst_ws)
    dst_map = {s.filename: s for s in dst_sessions}
    other_maps = {dst_ws: dst_map}

    selected = resolve_selection(
        src_sessions,
        selectors=args.selectors,
        match=args.match,
        folder=args.folder,
        select_all=args.all,
        exclude=args.exclude or (),
        interactive_title=f"Select sessions from '{src_ws}' to {mode} -> '{dst_ws}' (e.g. 1, 2-4, a=all, q=cancel): ",
        other_maps=other_maps,
    )

    plan: list[tuple[Session, str]] = []  # (session, status: create|update|skip_newer|same)
    for s in selected:
        peer = dst_map.get(s.filename)
        if peer is None:
            plan.append((s, "create"))
        elif peer.sort_ts > s.sort_ts and not args.overwrite:
            plan.append((s, "skip_newer"))
        elif peer.sort_ts == s.sort_ts and not args.overwrite and mode == "copy":
            plan.append((s, "same"))
        else:
            plan.append((s, "update"))

    actionable = [(s, st) for s, st in plan if st in {"create", "update"}]
    skipped_newer = [s for s, st in plan if st == "skip_newer"]
    skipped_same = [s for s, st in plan if st == "same"]

    verb = "MOVE" if mode == "move" else "COPY"
    prefix = "[DRY RUN] " if args.dry_run else ""
    print(f"{prefix}{verb} {len(actionable)} session(s): {src_ws} -> {dst_ws}")
    for s, st in plan:
        tag = {
            "create": "new in dest",
            "update": "overwrite older dest (backed up)",
            "skip_newer": f"SKIP: {dst_ws} copy is NEWER (pass --overwrite to force)",
            "same": "SKIP: already identical in dest (pass --overwrite to force)",
        }[st]
        print(f"  #{s.index:<3} {s.folder:<20} {truncate(s.title, 44):<44}  [{tag}]")

    if not actionable:
        print("Nothing to do.")
        return

    if args.dry_run:
        print("\nDry run complete — no files were modified.")
        return

    if not confirm(f"Proceed to {mode} {len(actionable)} session(s)?", default_yes=True, assume_yes=args.yes):
        print("Cancelled.")
        return

    src_dir = cfg.workspace_dir(src_ws)
    dst_dir = cfg.workspace_dir(dst_ws)
    tx = BackupTransaction(
        cfg.backup_dir,
        action_slug=f"{mode}_{src_ws}_to_{dst_ws}",
        description=f"{mode} {len(actionable)} session(s) from {src_ws} to {dst_ws}",
        dry_run=False,
    )

    dst_add_archived: list[str] = []
    src_rem_archived: list[str] = []

    for s, st in actionable:
        src_path = src_dir / s.filename
        dst_path = dst_dir / s.filename

        if mode == "move":
            tx.backup_for_restore(src_path, f"src_{src_ws}")

        if dst_path.exists():
            tx.backup_for_restore(dst_path, f"dst_{dst_ws}")
        else:
            tx.record_created(dst_path)

        write_session_file(src_path, dst_path, strip_remote_mcp=args.strip_remote_mcp)

        # Verify destination JSON is valid before removing source on move.
        if mode == "move":
            if not dst_path.exists():
                raise SystemExit(f"Verification failed: {dst_path} missing after copy.")
            src_path.unlink()
            if s.is_archived:
                src_rem_archived.append(s.session_id)

        if s.is_archived:
            dst_add_archived.append(s.session_id)

    update_archived_index(dst_dir, dst_ws, add_ids=dst_add_archived, remove_ids=(), tx=tx, dry_run=False)
    if mode == "move":
        update_archived_index(src_dir, src_ws, add_ids=(), remove_ids=src_rem_archived, tx=tx, dry_run=False)

    backup_path = tx.finalize()
    past = "Moved" if mode == "move" else "Copied"
    print(f"\nDone! {past} {len(actionable)} session(s) from '{src_ws}' to '{dst_ws}'.")
    if mode == "copy":
        print(
            "Warning: Both workspaces now share the same .jsonl transcript — "
            "do NOT delete this session inside the Claude Desktop UI "
            f"(use './switch_sessions.py remove {dst_ws} ...' instead)."
        )
    if skipped_newer:
        print(f"Skipped {len(skipped_newer)} session(s) where '{dst_ws}' had a newer version.")
    if skipped_same:
        print(f"Skipped {len(skipped_same)} session(s) already identical in '{dst_ws}'.")
    if backup_path:
        print(f"Undo backup saved at: {backup_path}")
        print("Run './switch_sessions.py restore latest' to undo if needed.")


def cmd_move(cfg: Config, args: argparse.Namespace) -> None:
    transfer_sessions(cfg, args.source, args.dest, mode="move", args=args)


def cmd_copy(cfg: Config, args: argparse.Namespace) -> None:
    transfer_sessions(cfg, args.source, args.dest, mode="copy", args=args)


def cmd_to_org(cfg: Config, args: argparse.Namespace) -> None:
    mode = "copy" if args.copy else "move"
    transfer_sessions(cfg, "personal", "org", mode=mode, args=args)


def cmd_to_personal(cfg: Config, args: argparse.Namespace) -> None:
    mode = "copy" if args.copy else "move"
    transfer_sessions(cfg, "org", "personal", mode=mode, args=args)


def cmd_sync(cfg: Config, args: argparse.Namespace) -> None:
    """Sync sessions that exist in both workspaces so the newer side wins."""
    ensure_claude_not_running(force=args.force, dry_run=args.dry_run)

    if bool(args.source) != bool(args.dest):
        raise SystemExit("Both --from and --to must be provided together when forcing sync direction.")

    ws_names = list(cfg.workspaces.keys())
    if args.source and args.dest:
        if args.source == args.dest:
            raise SystemExit(f"Source and destination workspace cannot be the same ('{args.source}').")
        ws_a, ws_b = args.source, args.dest
        forced_dir = True
    else:
        if "personal" in cfg.workspaces and "org" in cfg.workspaces:
            ws_a, ws_b = "personal", "org"
        elif len(ws_names) >= 2:
            ws_a, ws_b = ws_names[0], ws_names[1]
        else:
            raise SystemExit("Need at least two configured workspaces to sync.")
        forced_dir = False

    map_a = {s.filename: s for s in load_sessions(cfg, ws_a)}
    map_b = {s.filename: s for s in load_sessions(cfg, ws_b)}
    common = sorted(set(map_a) & set(map_b))

    if not common:
        print(f"No sessions exist in both '{ws_a}' and '{ws_b}'. Nothing to sync.")
        return

    # Optional query filter
    if args.match:
        q = args.match.lower()
        common = [
            fn
            for fn in common
            if q in map_a[fn].title.lower()
            or q in map_b[fn].title.lower()
            or q in map_a[fn].folder.lower()
        ]

    actions: list[tuple[Session, Session]] = []  # (src, dst)
    skipped_newer: list[tuple[Session, Session]] = []
    for fn in common:
        sa, sb = map_a[fn], map_b[fn]
        if forced_dir:
            if sb.sort_ts > sa.sort_ts and not args.overwrite:
                skipped_newer.append((sa, sb))
            elif sa.sort_ts != sb.sort_ts or sa.is_archived != sb.is_archived or args.overwrite:
                actions.append((sa, sb))
        else:
            if sa.sort_ts > sb.sort_ts:
                actions.append((sa, sb))
            elif sb.sort_ts > sa.sort_ts:
                actions.append((sb, sa))

    if not actions and not skipped_newer:
        print(f"All {len(common)} shared session(s) between '{ws_a}' and '{ws_b}' are already in sync.")
        return

    prefix = "[DRY RUN] " if args.dry_run else ""
    print(f"{prefix}SYNC {len(actions)} shared session(s):")
    for src, dst in actions:
        print(
            f"  {src.folder:<20} {truncate(src.title, 40):<40}  "
            f"{src.workspace} ({src.formatted_date(True)}) -> {dst.workspace} ({dst.formatted_date(True)})"
        )
    for src, dst in skipped_newer:
        print(
            f"  {src.folder:<20} {truncate(src.title, 40):<40}  "
            f"[SKIP: {dst.workspace} is NEWER (pass --overwrite to force)]"
        )

    if not actions:
        print("Nothing to do.")
        return

    if args.dry_run:
        print("\nDry run complete — no files were modified.")
        return

    if not confirm(f"Proceed to sync {len(actions)} session(s)?", default_yes=True, assume_yes=args.yes):
        print("Cancelled.")
        return

    tx = BackupTransaction(
        cfg.backup_dir,
        action_slug="sync",
        description=f"sync {len(actions)} shared session(s)",
        dry_run=False,
    )
    archived_changes: dict[str, tuple[list[str], list[str]]] = {}
    for src, dst in actions:
        tx.backup_for_restore(dst.path, f"dst_{dst.workspace}")
        write_session_file(src.path, dst.path, strip_remote_mcp=args.strip_remote_mcp)
        if src.is_archived != dst.is_archived:
            add_list, rem_list = archived_changes.setdefault(dst.workspace, ([], []))
            if src.is_archived:
                add_list.append(src.session_id)
            else:
                rem_list.append(src.session_id)

    for ws_name, (add_ids, rem_ids) in archived_changes.items():
        update_archived_index(
            cfg.workspace_dir(ws_name),
            ws_name,
            add_ids=add_ids,
            remove_ids=rem_ids,
            tx=tx,
            dry_run=False,
        )

    backup_path = tx.finalize()
    print(f"\nSynced {len(actions)} session(s).")
    if skipped_newer:
        print(f"Skipped {len(skipped_newer)} session(s) where destination had a newer version.")
    if backup_path:
        print(f"Undo backup saved at: {backup_path}")


def cmd_remove(cfg: Config, args: argparse.Namespace) -> None:
    """Safely remove session metadata from one workspace (backed up; never touches .jsonl)."""
    ensure_claude_not_running(force=args.force, dry_run=args.dry_run)

    ws = args.workspace
    sessions = load_sessions(cfg, ws)
    other_maps = {
        other: {s.filename: s for s in load_sessions(cfg, other)}
        for other in cfg.workspaces
        if other != ws and cfg.workspace_dir(other).exists()
    }

    selected = resolve_selection(
        sessions,
        selectors=args.selectors,
        match=args.match,
        folder=args.folder,
        select_all=args.all,
        exclude=args.exclude or (),
        interactive_title=f"Select sessions to REMOVE from '{ws}' sidebar (backed up, transcripts untouched): ",
        other_maps=other_maps,
    )

    prefix = "[DRY RUN] " if args.dry_run else ""
    print(f"{prefix}REMOVE {len(selected)} session(s) from '{ws}' sidebar (shared .jsonl transcripts untouched):")
    only_here = 0
    for s in selected:
        in_others = [o for o, m in other_maps.items() if s.filename in m]
        if in_others:
            note = f"copy exists in: {', '.join(in_others)}"
        else:
            only_here += 1
            note = "WARNING: only in this workspace (still backed up)"
        print(f"  #{s.index:<3} {s.folder:<20} {truncate(s.title, 44):<44}  [{note}]")

    if args.dry_run:
        print("\nDry run complete — no files were modified.")
        return

    if only_here:
        print(f"\nNote: {only_here} selected session(s) are not in any other workspace.")
    if not confirm(f"Move these {len(selected)} file(s) out of '{ws}' to backup?", default_yes=False, assume_yes=args.yes):
        print("Cancelled.")
        return

    ws_dir = cfg.workspace_dir(ws)
    tx = BackupTransaction(
        cfg.backup_dir,
        action_slug=f"remove_{ws}",
        description=f"remove {len(selected)} session(s) from {ws}",
        dry_run=False,
    )
    rem_archived: list[str] = []
    for s in selected:
        tx.backup_for_restore(s.path, f"removed_{ws}")
        s.path.unlink()
        if s.is_archived:
            rem_archived.append(s.session_id)

    update_archived_index(ws_dir, ws, add_ids=(), remove_ids=rem_archived, tx=tx, dry_run=False)
    backup_path = tx.finalize()
    print(f"\nRemoved {len(selected)} session(s) from '{ws}'.")
    if backup_path:
        print(f"Backup saved at: {backup_path}")
        print("Run './switch_sessions.py restore latest' to undo if needed.")


def list_backup_dirs(backup_root: Path) -> list[tuple[Path, dict[str, Any]]]:
    if not backup_root.exists():
        return []
    out: list[tuple[Path, dict[str, Any]]] = []
    for d in sorted(backup_root.iterdir(), reverse=True):
        if not d.is_dir():
            continue
        mf = d / "manifest.json"
        if not mf.exists():
            continue
        try:
            data = json.loads(mf.read_text(encoding="utf-8"))
            out.append((d, data))
        except Exception:
            continue
    return out


def cmd_backups(cfg: Config, _args: argparse.Namespace) -> None:
    items = list_backup_dirs(cfg.backup_dir)
    if not items:
        print(f"No backups found in {cfg.backup_dir}.")
        return
    print(f"Backups in {cfg.backup_dir} (newest first):\n")
    for i, (d, data) in enumerate(items, 1):
        ts = data.get("timestamp", "unknown")
        desc = data.get("description", "")
        ops = len(data.get("operations", []))
        print(f"  {i:>2}. {d.name}  ({ts}) — {desc} [{ops} op(s)]")


def cmd_restore(cfg: Config, args: argparse.Namespace) -> None:
    ensure_claude_not_running(force=args.force, dry_run=args.dry_run)

    items = list_backup_dirs(cfg.backup_dir)
    if not items:
        raise SystemExit(f"No backups found in {cfg.backup_dir}.")

    target_id = args.backup_id
    chosen: tuple[Path, dict[str, Any]] | None = None
    if not target_id or target_id == "latest":
        chosen = items[0]
    elif target_id.isdigit():
        idx = int(target_id)
        if 1 <= idx <= len(items):
            chosen = items[idx - 1]
    else:
        for pair in items:
            if pair[0].name == target_id or pair[0].name.startswith(target_id):
                chosen = pair
                break

    if chosen is None:
        raise SystemExit(f"Backup '{target_id}' not found. Run './switch_sessions.py backups' to list available backups.")

    bdir, data = chosen
    ops = list(reversed(data.get("operations", [])))
    prefix = "[DRY RUN] " if args.dry_run else ""
    print(f"{prefix}RESTORE backup: {bdir.name}")
    print(f"  Original action: {data.get('description', '')} ({data.get('timestamp', '')})")
    print(f"  Steps to undo:   {len(ops)}")

    for op in ops:
        kind = op["kind"]
        target = Path(op["target_path"])
        if kind == "restore_file":
            print(f"    restore  {target.parent.name}/{target.name}")
        elif kind == "delete_created":
            print(f"    remove   {target.parent.name}/{target.name}")

    if args.dry_run:
        print("\nDry run complete — no files were modified.")
        return

    if not confirm("Proceed with restore?", default_yes=True, assume_yes=args.yes):
        print("Cancelled.")
        return

    for op in ops:
        kind = op["kind"]
        target = Path(op["target_path"])
        if kind == "restore_file":
            src = bdir / op["backup_rel"]
            if not src.exists():
                print(f"  WARNING: backup file missing: {src}")
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, target)
        elif kind == "delete_created":
            if target.exists():
                target.unlink()

    print("\nRestore complete.")


def collapse_home(path: Path) -> str:
    home = Path.home()
    try:
        rel = path.relative_to(home)
        return "~" if str(rel) == "." else f"~/{rel}"
    except ValueError:
        return str(path)


def cmd_init(args: argparse.Namespace) -> None:
    cfg_path = find_config_path(args.config)
    sessions_root = Path(args.sessions_root or DEFAULT_SESSIONS_ROOT).expanduser()
    projects_root = Path(args.projects_root or DEFAULT_PROJECTS_ROOT).expanduser()
    backup_dir = Path(args.backup_dir or DEFAULT_BACKUP_DIR).expanduser()

    discovered = discover_session_dirs(sessions_root)
    if not discovered:
        raise SystemExit(
            f"No Claude Code session folders found under:\n  {sessions_root}\n"
            "Make sure you have signed into Claude Desktop and opened the Code tab."
        )

    existing_aliases: dict[str, str] = {}
    if cfg_path.exists():
        try:
            old = json.loads(cfg_path.read_text(encoding="utf-8"))
            existing_aliases = {v: k for k, v in (old.get("workspaces") or {}).items()}
        except Exception:
            pass

    print(f"Discovered {len(discovered)} workspace folder(s) in {sessions_root}:\n")
    workspaces: dict[str, str] = {}
    for i, (rel, _, count, titles) in enumerate(discovered, 1):
        print(f"  {i}. {rel}  ({count} sessions)")
        for t in titles:
            print(f"       • {t}")
        default_name = existing_aliases.get(rel, "")
        prompt = "     Alias name (e.g. personal, org; blank to skip)"
        if default_name:
            prompt += f" [{default_name}]"
        try:
            ans = input(f"{prompt}: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nCancelled.")
            raise SystemExit(0)
        alias = ans or default_name
        if alias:
            workspaces[alias] = rel
        print()

    if not workspaces:
        raise SystemExit("No workspaces assigned. Config not written.")

    payload = {
        "sessions_root": collapse_home(sessions_root),
        "projects_root": collapse_home(projects_root),
        "backup_dir": collapse_home(backup_dir),
        "workspaces": workspaces,
    }
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(f"Saved configuration to {cfg_path}")


# ---------------------------------------------------------------------------
# CLI Argument Parser
# ---------------------------------------------------------------------------


def add_selection_args(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "selectors",
        nargs="*",
        help="Session numbers/ranges (e.g. 1 3-5 8,10) or UUID prefixes; omit for interactive picker.",
    )
    p.add_argument("-m", "--match", help="Select sessions whose title or folder contains this text.")
    p.add_argument("-f", "--folder", help="Select sessions whose project folder contains this text.")
    p.add_argument("-a", "--all", action="store_true", help="Select all sessions in the source workspace.")
    p.add_argument(
        "-x",
        "--exclude",
        action="append",
        help="Exclude specific session numbers/ranges/IDs (repeatable, e.g. -x 2 -x 5-7).",
    )


def add_mutation_args(p: argparse.ArgumentParser, include_overwrite: bool = True, include_mcp: bool = True) -> None:
    p.add_argument("-n", "--dry-run", action="store_true", help="Preview changes without modifying files.")
    p.add_argument("-y", "--yes", action="store_true", help="Skip confirmation prompt.")
    p.add_argument("--force", action="store_true", help="Allow running even if Claude Desktop is open (not recommended).")
    if include_overwrite:
        p.add_argument(
            "--overwrite",
            action="store_true",
            help="Overwrite destination even if destination copy is newer or identical.",
        )
    if include_mcp:
        p.add_argument(
            "--strip-remote-mcp",
            action="store_true",
            help="Clear remoteMcpServersConfig in destination JSON (useful if org connectors error on personal).",
        )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="switch_sessions.py",
        description="Safely switch Claude Desktop local Code sessions between personal and org workspaces.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Quick usage-limit workflow:\n"
            "  1. Quit Claude Desktop (Cmd+Q)\n"
            "  2. ./switch_sessions.py to-org 1          # move latest personal session -> org\n"
            "  3. Reopen Claude Desktop in org and continue working\n"
            "  4. Later: quit Claude Desktop, run ./switch_sessions.py to-personal 1\n"
        ),
    )
    parser.add_argument("--config", help="Path to config.json (default: next to this script).")
    sub = parser.add_subparsers(dest="command", required=True)

    fmt = argparse.RawDescriptionHelpFormatter

    # ls / list
    p_ls = sub.add_parser(
        "ls",
        aliases=["list"],
        formatter_class=fmt,
        help="List sessions in a workspace (newest first).",
        description=(
            "List Claude Desktop local Code sessions in a workspace, sorted newest first.\n"
            "The displayed '#' index is the canonical number used by move/copy/to-org/remove,\n"
            "even when filtered with -q, -f, or --archived."
        ),
        epilog=(
            "Examples:\n"
            "  ./switch_sessions.py ls                  # list personal workspace\n"
            "  ./switch_sessions.py ls org              # list org workspace\n"
            "  ./switch_sessions.py ls all -n 10        # top 10 in each workspace\n"
            "  ./switch_sessions.py ls personal -q App  # search by title/folder/ID"
        ),
    )
    p_ls.add_argument("workspace", nargs="?", help="Workspace alias (e.g. personal, org) or 'all'. Defaults to personal.")
    p_ls.add_argument("-f", "--folder", help="Filter by project folder name.")
    p_ls.add_argument("-q", "--query", help="Filter by title, folder, or ID.")
    p_ls.add_argument("-n", "--limit", type=int, help="Maximum number of sessions to show.")
    p_ls.add_argument("--archived", action="store_true", help="Show only archived sessions.")
    p_ls.add_argument("--no-archived", action="store_true", help="Hide archived sessions.")
    p_ls.add_argument("--ids", action="store_true", help="Show full local_*.json filenames.")
    p_ls.add_argument("--time", action="store_true", help="Show HH:MM timestamps in addition to dates.")
    p_ls.add_argument("--check-transcripts", action="store_true", help="Verify ~/.claude/projects .jsonl transcripts exist.")
    p_ls.add_argument("--json", action="store_true", help="Output JSON.")
    p_ls.set_defaults(func=cmd_ls)

    # status / accounts
    p_status = sub.add_parser(
        "status",
        aliases=["accounts"],
        formatter_class=fmt,
        help="Show workspace counts, duplicates, and Claude status.",
        description=(
            "Show whether Claude Desktop is running, list all configured workspaces with\n"
            "active/archived counts, flag any unconfigured UUID folders on disk, and highlight\n"
            "any sessions currently duplicated across multiple workspaces."
        ),
    )
    p_status.set_defaults(func=cmd_status)

    # to-org shortcut
    p_to_org = sub.add_parser(
        "to-org",
        formatter_class=fmt,
        help="Move (or --copy) sessions from personal -> org.",
        description=(
            "Shortcut for 'move personal org' (or 'copy personal org' with --copy).\n"
            "Moves selected local_*.json metadata from 'personal' to 'org', updates\n"
            "archived-sessions.idx, and saves a reversible undo backup. Shared transcripts\n"
            "in ~/.claude/projects/ are never modified. Requires Claude Desktop to be quit\n"
            "(unless --dry-run is used)."
        ),
        epilog=(
            "Examples:\n"
            "  ./switch_sessions.py to-org 1             # move session #1 personal -> org\n"
            "  ./switch_sessions.py to-org --copy 1-3    # copy sessions #1-#3 instead\n"
            "  ./switch_sessions.py to-org               # interactive picker"
        ),
    )
    p_to_org.add_argument("--copy", action="store_true", help="Copy instead of moving (keeps session in both sidebars).")
    add_selection_args(p_to_org)
    add_mutation_args(p_to_org)
    p_to_org.set_defaults(func=cmd_to_org)

    # to-personal shortcut
    p_to_per = sub.add_parser(
        "to-personal",
        formatter_class=fmt,
        help="Move (or --copy) sessions from org -> personal.",
        description=(
            "Shortcut for 'move org personal' (or 'copy org personal' with --copy).\n"
            "Moves selected local_*.json metadata from 'org' back to 'personal', updates\n"
            "archived-sessions.idx, and saves a reversible undo backup. Shared transcripts\n"
            "in ~/.claude/projects/ are never modified. Requires Claude Desktop to be quit\n"
            "(unless --dry-run is used)."
        ),
        epilog=(
            "Examples:\n"
            "  ./switch_sessions.py to-personal 1        # move session #1 org -> personal\n"
            "  ./switch_sessions.py to-personal --all -x 3-4  # move all except #3-#4\n"
            "  ./switch_sessions.py to-personal          # interactive picker"
        ),
    )
    p_to_per.add_argument("--copy", action="store_true", help="Copy instead of moving (keeps session in both sidebars).")
    add_selection_args(p_to_per)
    add_mutation_args(p_to_per)
    p_to_per.set_defaults(func=cmd_to_personal)

    # move
    p_mv = sub.add_parser(
        "move",
        aliases=["mv"],
        formatter_class=fmt,
        help="Move sessions from one workspace to another.",
        description=(
            "Move selected session metadata (local_*.json) from any configured source\n"
            "workspace to any destination workspace. Works with any alias in config.json.\n"
            "Backs up originals for undo, skips if destination is newer (unless --overwrite),\n"
            "and never touches shared ~/.claude/projects/ transcripts."
        ),
        epilog=(
            "Examples:\n"
            "  ./switch_sessions.py move personal org 1 3-5\n"
            "  ./switch_sessions.py mv org personal --match 'launch plan' --dry-run"
        ),
    )
    p_mv.add_argument("source", help="Source workspace alias (e.g. personal).")
    p_mv.add_argument("dest", help="Destination workspace alias (e.g. org).")
    add_selection_args(p_mv)
    add_mutation_args(p_mv)
    p_mv.set_defaults(func=cmd_move)

    # copy
    p_cp = sub.add_parser(
        "copy",
        aliases=["cp"],
        formatter_class=fmt,
        help="Copy sessions from one workspace to another.",
        description=(
            "Copy selected session metadata (local_*.json) from source to destination,\n"
            "leaving the session visible in both sidebars. Both copies share the same\n"
            "underlying transcript in ~/.claude/projects/. Use 'sync' later if you continue\n"
            "working in one workspace and want the other sidebar's metadata updated.\n"
            "Note: never delete a copied session in the Claude Desktop UI (use 'remove')."
        ),
        epilog=(
            "Examples:\n"
            "  ./switch_sessions.py copy personal org 1\n"
            "  ./switch_sessions.py cp org personal --folder my-app --dry-run"
        ),
    )
    p_cp.add_argument("source", help="Source workspace alias (e.g. personal).")
    p_cp.add_argument("dest", help="Destination workspace alias (e.g. org).")
    add_selection_args(p_cp)
    add_mutation_args(p_cp)
    p_cp.set_defaults(func=cmd_copy)

    # sync
    p_sync = sub.add_parser(
        "sync",
        formatter_class=fmt,
        help="Update duplicate sessions so the newer workspace wins.",
        description=(
            "Reconcile sessions that exist in BOTH workspaces (e.g. after using 'copy').\n"
            "When you continue chatting in one workspace, Claude Desktop updates only that\n"
            "workspace's local_*.json (last activity time, turn count, wrap-up summary, title).\n"
            "'sync' compares each shared session across both workspaces and copies the newer\n"
            "local_*.json over the older one (saving an undo backup first).\n\n"
            "Sessions that exist in only one workspace are untouched (use 'move' or 'copy')."
        ),
        epilog=(
            "Examples:\n"
            "  ./switch_sessions.py sync --dry-run                # preview which side is newer\n"
            "  ./switch_sessions.py sync                          # auto-update older from newer\n"
            "  ./switch_sessions.py sync --from org --to personal # force direction"
        ),
    )
    p_sync.add_argument("--from", dest="source", help="Force source workspace direction (must pair with --to).")
    p_sync.add_argument("--to", dest="dest", help="Force destination workspace direction (must pair with --from).")
    p_sync.add_argument("-m", "--match", help="Only sync shared sessions matching this text.")
    add_mutation_args(p_sync)
    p_sync.set_defaults(func=cmd_sync)

    # remove
    p_rm = sub.add_parser(
        "remove",
        aliases=["rm"],
        formatter_class=fmt,
        help="Safely remove sessions from a workspace sidebar (backed up).",
        description=(
            "Safely remove selected local_*.json metadata files from one workspace sidebar\n"
            "by moving them into a reversible backup snapshot. Unlike deleting inside the\n"
            "Claude Desktop UI, this NEVER touches the shared ~/.claude/projects/*.jsonl\n"
            "transcripts or copies in other workspaces."
        ),
        epilog=(
            "Examples:\n"
            "  ./switch_sessions.py remove org 1 --dry-run\n"
            "  ./switch_sessions.py rm org 1-3"
        ),
    )
    p_rm.add_argument("workspace", help="Workspace alias (e.g. org).")
    add_selection_args(p_rm)
    add_mutation_args(p_rm, include_overwrite=False, include_mcp=False)
    p_rm.set_defaults(func=cmd_remove)

    # backups
    p_bk = sub.add_parser(
        "backups",
        formatter_class=fmt,
        help="List available undo backups.",
        description=(
            "List timestamped undo snapshots saved by previous move, copy, sync, and remove\n"
            "commands in your backup directory (newest first). Use 'restore' to undo one."
        ),
    )
    p_bk.set_defaults(func=cmd_backups)

    # restore
    p_res = sub.add_parser(
        "restore",
        formatter_class=fmt,
        help="Undo a previous operation from a backup snapshot.",
        description=(
            "Undo a previous move, copy, sync, or remove operation using its saved\n"
            "manifest.json: restores backed-up files to their original workspace paths,\n"
            "deletes newly created destination files, and reverts archived-sessions.idx."
        ),
        epilog=(
            "Examples:\n"
            "  ./switch_sessions.py restore latest --dry-run\n"
            "  ./switch_sessions.py restore latest\n"
            "  ./switch_sessions.py restore 2           # restore #2 from 'backups'"
        ),
    )
    p_res.add_argument("backup_id", nargs="?", default="latest", help="'latest', backup number, or folder name.")
    add_mutation_args(p_res, include_overwrite=False, include_mcp=False)
    p_res.set_defaults(func=cmd_restore)

    # init
    p_init = sub.add_parser(
        "init",
        formatter_class=fmt,
        help="Auto-detect Claude Desktop workspaces and create config.json.",
        description=(
            "Scan ~/Library/Application Support/Claude/claude-code-sessions for\n"
            "<account-uuid>/<org-uuid> directories, show sample session titles in each,\n"
            "and interactively assign workspace aliases (e.g. personal, org) into config.json."
        ),
    )
    p_init.add_argument("--sessions-root", help="Override claude-code-sessions root path.")
    p_init.add_argument("--projects-root", help="Override ~/.claude/projects path.")
    p_init.add_argument("--backup-dir", help="Override backup directory path.")
    p_init.set_defaults(func=cmd_init)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "init":
        cmd_init(args)
        return 0
    cfg = load_config(args.config)
    args.func(cfg, args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
