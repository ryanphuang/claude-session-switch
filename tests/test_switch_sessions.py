"""Unit tests for the claude-session-switch CLI (`switch_sessions.py`)."""

from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import switch_sessions as mgmt


class ManagementTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.sessions_root = self.root / "claude-code-sessions"
        self.projects_root = self.root / "projects"
        self.backup_dir = self.root / "backups"

        self.personal_rel = "acc-1/org-personal"
        self.org_rel = "acc-1/org-work"
        self.personal_dir = self.sessions_root / self.personal_rel
        self.org_dir = self.sessions_root / self.org_rel
        self.personal_dir.mkdir(parents=True)
        self.org_dir.mkdir(parents=True)
        self.projects_root.mkdir(parents=True)

        self.config_path = self.root / "config.json"
        self.config_path.write_text(
            json.dumps(
                {
                    "sessions_root": str(self.sessions_root),
                    "projects_root": str(self.projects_root),
                    "backup_dir": str(self.backup_dir),
                    "workspaces": {
                        "personal": self.personal_rel,
                        "org": self.org_rel,
                    },
                }
            ),
            encoding="utf-8",
        )

        # Seed sessions in personal
        self._write_session(
            self.personal_dir,
            "local_11111111-0000-0000-0000-000000000001",
            cli_id="cli-1",
            title="Alpha launch plan",
            cwd="/Users/test/Software/Alpha",
            ts=1797500000000,
            turns=10,
            remote_mcp=[{"name": "OrgData"}],
        )
        self._write_session(
            self.personal_dir,
            "local_22222222-0000-0000-0000-000000000002",
            cli_id="cli-2",
            title="Beta bugfix",
            cwd="/Users/test/Software/Beta",
            ts=1797400000000,
            turns=4,
        )
        self._write_session(
            self.personal_dir,
            "local_33333333-0000-0000-0000-000000000003",
            cli_id="cli-3",
            title="Old archived brainstorm",
            cwd="/Users/test/Software/Alpha",
            ts=1797300000000,
            turns=2,
            archived=True,
        )
        (self.personal_dir / "archived-sessions.idx").write_text(
            json.dumps({"v": 1, "archived": ["local_33333333-0000-0000-0000-000000000003"]}),
            encoding="utf-8",
        )

        # Seed one session in org
        self._write_session(
            self.org_dir,
            "local_44444444-0000-0000-0000-000000000004",
            cli_id="cli-4",
            title="Work proposal",
            cwd="/Users/test/Work/Proposal",
            ts=1797200000000,
            turns=6,
        )

        # Create shared .jsonl transcripts
        for proj, cli_id in [
            ("-Users-test-Software-Alpha", "cli-1"),
            ("-Users-test-Software-Beta", "cli-2"),
            ("-Users-test-Software-Alpha", "cli-3"),
            ("-Users-test-Work-Proposal", "cli-4"),
        ]:
            pdir = self.projects_root / proj
            pdir.mkdir(parents=True, exist_ok=True)
            (pdir / f"{cli_id}.jsonl").write_text('{"turn":1}\n', encoding="utf-8")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _write_session(
        self,
        ws_dir: Path,
        session_id: str,
        *,
        cli_id: str,
        title: str,
        cwd: str,
        ts: int,
        turns: int = 1,
        archived: bool = False,
        remote_mcp: list | None = None,
        spawned_from: dict | None = None,
        forked_from: str | None = None,
    ) -> Path:
        data: dict = {
            "recordKind": "ccd",
            "sessionId": session_id,
            "cliSessionId": cli_id,
            "cwd": cwd,
            "title": title,
            "lastActivityAt": ts,
            "createdAt": ts - 10000,
            "completedTurns": turns,
            "isArchived": archived,
            "remoteMcpServersConfig": remote_mcp or [],
        }
        if spawned_from is not None:
            data["spawnedFrom"] = spawned_from
        if forked_from is not None:
            data["forkedFromSessionId"] = forked_from
        p = ws_dir / f"{session_id}.json"
        p.write_text(json.dumps(data), encoding="utf-8")
        return p

    def run_cli(self, *args: str, claude_pids: list[int] | None = None) -> tuple[int, str]:
        buf = io.StringIO()
        pids = claude_pids or []
        with mock.patch.object(mgmt, "claude_desktop_pids", return_value=pids):
            with contextlib.redirect_stdout(buf):
                try:
                    rc = mgmt.main(["--config", str(self.config_path), *args])
                except SystemExit as exc:
                    rc = exc.code if isinstance(exc.code, int) else 1
                    if isinstance(exc.code, str):
                        buf.write(exc.code + "\n")
        return rc, buf.getvalue()

    def test_ls_preserves_canonical_indices_when_filtered(self) -> None:
        rc, out = self.run_cli("ls", "personal", "-q", "Beta", "--check-transcripts")
        self.assertEqual(rc, 0)
        self.assertIn("  2  ", out)
        self.assertIn("Beta bugfix", out)
        self.assertNotIn("missing transcript", out)

    def test_ls_defaults_to_all_workspaces(self) -> None:
        rc, out = self.run_cli("ls")
        self.assertEqual(rc, 0)
        self.assertIn("=== personal (", out)
        self.assertIn("=== org (", out)
        self.assertIn("Alpha launch plan", out)
        self.assertIn("Work proposal", out)

        rc_json, out_json = self.run_cli("ls", "--json")
        self.assertEqual(rc_json, 0)
        parsed = json.loads(out_json)
        self.assertIn("personal", parsed)
        self.assertIn("org", parsed)

    def test_claude_running_blocks_mutation_but_allows_dry_run(self) -> None:
        rc, out = self.run_cli("to-org", "1", "-y", claude_pids=[9999])
        self.assertNotEqual(rc, 0)
        self.assertIn("Claude Desktop is currently running", out)
        self.assertTrue((self.personal_dir / "local_11111111-0000-0000-0000-000000000001.json").exists())

        rc2, out2 = self.run_cli("to-org", "1", "--dry-run", claude_pids=[9999])
        self.assertEqual(rc2, 0)
        self.assertIn("[DRY RUN]", out2)

    def test_round_trip_to_org_and_back_to_personal(self) -> None:
        fn = "local_11111111-0000-0000-0000-000000000001.json"
        # Move #1 personal -> org
        rc, _ = self.run_cli("to-org", "1", "-y")
        self.assertEqual(rc, 0)
        self.assertFalse((self.personal_dir / fn).exists())
        self.assertTrue((self.org_dir / fn).exists())

        # Simulate working on org (newer timestamp & more turns)
        org_file = self.org_dir / fn
        data = json.loads(org_file.read_text(encoding="utf-8"))
        data["lastActivityAt"] = 1797600000000
        data["completedTurns"] = 25
        org_file.write_text(json.dumps(data), encoding="utf-8")

        # Move #1 (now newest in org) back to personal
        rc2, _ = self.run_cli("to-personal", "1", "-y")
        self.assertEqual(rc2, 0)
        self.assertTrue((self.personal_dir / fn).exists())
        self.assertFalse((self.org_dir / fn).exists())

        restored = json.loads((self.personal_dir / fn).read_text(encoding="utf-8"))
        self.assertEqual(restored["completedTurns"], 25)
        self.assertEqual(restored["lastActivityAt"], 1797600000000)
        # Transcript never touched
        self.assertTrue((self.projects_root / "-Users-test-Software-Alpha" / "cli-1.jsonl").exists())

    def test_copy_sync_and_overwrite_protection(self) -> None:
        fn = "local_11111111-0000-0000-0000-000000000001.json"
        rc, out_cp = self.run_cli("to-org", "--copy", "1", "-y")
        self.assertEqual(rc, 0)
        self.assertIn("Copied 1 session(s)", out_cp)
        self.assertIn("do NOT delete this session inside the Claude Desktop UI", out_cp)
        self.assertTrue((self.personal_dir / fn).exists())
        self.assertTrue((self.org_dir / fn).exists())

        # Advance org copy
        org_file = self.org_dir / fn
        data = json.loads(org_file.read_text(encoding="utf-8"))
        data["lastActivityAt"] = 1797700000000
        data["completedTurns"] = 18
        org_file.write_text(json.dumps(data), encoding="utf-8")

        # Trying to copy older personal -> org must skip
        rc_skip, out_skip = self.run_cli("to-org", "--copy", "1", "-y")
        self.assertEqual(rc_skip, 0)
        self.assertIn("SKIP: org copy is NEWER", out_skip)
        self.assertEqual(json.loads(org_file.read_text(encoding="utf-8"))["completedTurns"], 18)

        # `sync` updates personal from newer org
        rc_sync, out_sync = self.run_cli("sync", "-y")
        self.assertEqual(rc_sync, 0)
        self.assertIn("Synced 1 session(s).", out_sync)
        self.assertEqual(
            json.loads((self.personal_dir / fn).read_text(encoding="utf-8"))["completedTurns"],
            18,
        )

    def test_archived_index_and_restore_undo(self) -> None:
        fn = "local_33333333-0000-0000-0000-000000000003.json"
        sid = "local_33333333-0000-0000-0000-000000000003"

        rc, _ = self.run_cli("to-org", "3", "-y")
        self.assertEqual(rc, 0)
        self.assertFalse((self.personal_dir / fn).exists())
        self.assertTrue((self.org_dir / fn).exists())

        p_idx = json.loads((self.personal_dir / "archived-sessions.idx").read_text(encoding="utf-8"))
        o_idx = json.loads((self.org_dir / "archived-sessions.idx").read_text(encoding="utf-8"))
        self.assertNotIn(sid, p_idx["archived"])
        self.assertIn(sid, o_idx["archived"])

        # Restore latest should undo both file move and archived-sessions.idx changes
        rc_res, _ = self.run_cli("restore", "latest", "-y")
        self.assertEqual(rc_res, 0)
        self.assertTrue((self.personal_dir / fn).exists())
        self.assertFalse((self.org_dir / fn).exists())
        p_idx_after = json.loads((self.personal_dir / "archived-sessions.idx").read_text(encoding="utf-8"))
        self.assertIn(sid, p_idx_after["archived"])
        self.assertFalse((self.org_dir / "archived-sessions.idx").exists())

    def test_remove_preserves_transcript_and_strip_mcp(self) -> None:
        fn = "local_11111111-0000-0000-0000-000000000001.json"
        rc, _ = self.run_cli("copy", "personal", "org", "1", "--strip-remote-mcp", "-y")
        self.assertEqual(rc, 0)
        org_data = json.loads((self.org_dir / fn).read_text(encoding="utf-8"))
        self.assertEqual(org_data["remoteMcpServersConfig"], [])

        rc_rm, _ = self.run_cli("remove", "org", "1", "-y")
        self.assertEqual(rc_rm, 0)
        self.assertFalse((self.org_dir / fn).exists())
        # Shared transcript still exists
        self.assertTrue((self.projects_root / "-Users-test-Software-Alpha" / "cli-1.jsonl").exists())

    def test_all_with_exclude(self) -> None:
        rc, _ = self.run_cli("to-org", "--all", "--exclude", "2-3", "-y")
        self.assertEqual(rc, 0)
        self.assertFalse((self.personal_dir / "local_11111111-0000-0000-0000-000000000001.json").exists())
        self.assertTrue((self.personal_dir / "local_22222222-0000-0000-0000-000000000002.json").exists())
        self.assertTrue((self.personal_dir / "local_33333333-0000-0000-0000-000000000003.json").exists())
        self.assertTrue((self.org_dir / "local_11111111-0000-0000-0000-000000000001.json").exists())

    def test_sync_validation_and_archived_index_sync(self) -> None:
        # Partial --from without --to must error cleanly
        rc_bad, out_bad = self.run_cli("sync", "--from", "org")
        self.assertNotEqual(rc_bad, 0)
        self.assertIn("Both --from and --to", out_bad)

        # Same source and dest must error cleanly
        rc_same, out_same = self.run_cli("sync", "--from", "org", "--to", "org")
        self.assertNotEqual(rc_same, 0)
        self.assertIn("cannot be the same", out_same)

        # Syncing an archived change updates archived-sessions.idx on destination
        fn = "local_11111111-0000-0000-0000-000000000001.json"
        sid = "local_11111111-0000-0000-0000-000000000001"
        self.run_cli("to-org", "--copy", "1", "-y")
        org_file = self.org_dir / fn
        data = json.loads(org_file.read_text(encoding="utf-8"))
        data["lastActivityAt"] = 1797800000000
        data["isArchived"] = True
        org_file.write_text(json.dumps(data), encoding="utf-8")

        rc_sync, _ = self.run_cli("sync", "-y")
        self.assertEqual(rc_sync, 0)
        p_idx = json.loads((self.personal_dir / "archived-sessions.idx").read_text(encoding="utf-8"))
        self.assertIn(sid, p_idx["archived"])

    def test_ls_json_output(self) -> None:
        rc, out = self.run_cli("ls", "personal", "--json")
        self.assertEqual(rc, 0)
        parsed = json.loads(out)
        self.assertIn("personal", parsed)
        self.assertEqual(len(parsed["personal"]), 3)

    def _seed_nested_tree(self, ws_dir: Path) -> dict[str, str]:
        """Create a 3-level nested tree in ws_dir and return logical_name -> session_id."""
        ids = {
            "root": "local_aaaa0000-0000-0000-0000-000000000001",
            "child1": "local_aaaa0000-0000-0000-0000-000000000002",
            "grandchild": "local_aaaa0000-0000-0000-0000-000000000003",
            "handoff": "local_aaaa0000-0000-0000-0000-000000000004",
            "fork": "local_aaaa0000-0000-0000-0000-000000000005",
        }
        # Root is slightly older than grandchild so we also verify subtree bubbling.
        self._write_session(
            ws_dir,
            ids["root"],
            cli_id="cli-tree-root",
            title="App design and code review",
            cwd="/Users/test/Software/Paperstroke",
            ts=1798000000000,
        )
        self._write_session(
            ws_dir,
            ids["child1"],
            cli_id="cli-tree-c1",
            title="Save recognised text",
            cwd="/Users/test/Software/Paperstroke",
            ts=1798000010000,
            spawned_from={"sessionId": ids["root"], "sideSession": True},
        )
        self._write_session(
            ws_dir,
            ids["grandchild"],
            cli_id="cli-tree-gc",
            title="Find Arabic text",
            cwd="/Users/test/Software/Paperstroke",
            ts=1798000050000,
            archived=True,
            spawned_from={"sessionId": ids["child1"], "sideSession": True},
        )
        self._write_session(
            ws_dir,
            ids["handoff"],
            cli_id="cli-tree-ho",
            title="Make the licence keys",
            cwd="/Users/test/Software/Paperstroke",
            ts=1798000020000,
            spawned_from={"sessionId": ids["root"], "sideSession": True, "handOff": True},
            forked_from=ids["root"],
        )
        self._write_session(
            ws_dir,
            ids["fork"],
            cli_id="cli-tree-fk",
            title="Standalone fork experiment",
            cwd="/Users/test/Software/Paperstroke",
            ts=1798000015000,
            forked_from=ids["root"],
        )
        idx_path = ws_dir / "archived-sessions.idx"
        if idx_path.exists():
            idx = json.loads(idx_path.read_text(encoding="utf-8"))
        else:
            idx = {"v": 1, "archived": []}
        idx["archived"].append(ids["grandchild"])
        idx_path.write_text(json.dumps(idx), encoding="utf-8")
        return ids

    def test_nested_ls_tree_flat_filter_and_json(self) -> None:
        ids = self._seed_nested_tree(self.personal_dir)

        rc, out = self.run_cli("ls", "personal")
        self.assertEqual(rc, 0)
        # Root bubbles to #1 because its subtree has the newest timestamp
        self.assertIn("  1  ", out)
        self.assertIn("App design and code review", out)
        self.assertIn("3 children, 4 nested", out)
        self.assertIn("├─ Save recognised text", out)
        self.assertIn("│  └─ Find Arabic text", out)
        self.assertIn("├─ Make the licence keys", out)
        self.assertIn("└─ Standalone fork experiment", out)
        self.assertIn("fork", out)

        # --flat hides box-drawing prefixes and annotates parent index
        rc_flat, out_flat = self.run_cli("ls", "personal", "--flat")
        self.assertEqual(rc_flat, 0)
        self.assertNotIn("├─", out_flat)
        self.assertIn("child of #1", out_flat)
        self.assertIn("child of #2", out_flat)

        # Filtering to a deep child shows its parent index note
        rc_q, out_q = self.run_cli("ls", "personal", "-q", "Arabic")
        self.assertEqual(rc_q, 0)
        self.assertIn("Find Arabic text", out_q)
        self.assertIn("child of #2", out_q)

        # JSON output includes hierarchy fields
        rc_json, out_json = self.run_cli("ls", "personal", "--json")
        self.assertEqual(rc_json, 0)
        items = {s["session_id"]: s for s in json.loads(out_json)["personal"]}
        self.assertEqual(items[ids["root"]]["descendant_count"], 4)
        self.assertEqual(items[ids["root"]]["depth"], 0)
        self.assertEqual(items[ids["grandchild"]]["parent_id"], ids["child1"])
        self.assertEqual(items[ids["grandchild"]]["depth"], 2)
        self.assertEqual(items[ids["fork"]]["relation_kind"], "fork")

    def test_move_parent_cascades_children_and_restores_atomically(self) -> None:
        ids = self._seed_nested_tree(self.personal_dir)

        rc, out = self.run_cli("to-org", "1", "-y")
        self.assertEqual(rc, 0)
        self.assertIn("1 selected + 4 nested children", out)
        self.assertIn("pass --no-children to move only selected", out)
        self.assertIn("Moved 5 session(s)", out)
        for sid in ids.values():
            self.assertFalse((self.personal_dir / f"{sid}.json").exists())
            self.assertTrue((self.org_dir / f"{sid}.json").exists())

        # Archived grandchild moved in archived-sessions.idx too
        p_idx = json.loads((self.personal_dir / "archived-sessions.idx").read_text(encoding="utf-8"))
        o_idx = json.loads((self.org_dir / "archived-sessions.idx").read_text(encoding="utf-8"))
        self.assertNotIn(ids["grandchild"], p_idx["archived"])
        self.assertIn(ids["grandchild"], o_idx["archived"])

        # Single restore undoes the entire tree move
        rc_res, _ = self.run_cli("restore", "latest", "-y")
        self.assertEqual(rc_res, 0)
        for sid in ids.values():
            self.assertTrue((self.personal_dir / f"{sid}.json").exists())
            self.assertFalse((self.org_dir / f"{sid}.json").exists())
        p_idx_after = json.loads((self.personal_dir / "archived-sessions.idx").read_text(encoding="utf-8"))
        self.assertIn(ids["grandchild"], p_idx_after["archived"])

    def test_move_no_children_splits_tree_and_status_reports_split(self) -> None:
        ids = self._seed_nested_tree(self.personal_dir)

        rc, out = self.run_cli("to-org", "1", "--no-children", "-y")
        self.assertEqual(rc, 0)
        self.assertIn("4 nested child session(s)", out)
        self.assertIn("will remain in 'personal'", out)
        self.assertFalse((self.personal_dir / f"{ids['root']}.json").exists())
        self.assertTrue((self.org_dir / f"{ids['root']}.json").exists())
        # Children stayed behind
        self.assertTrue((self.personal_dir / f"{ids['child1']}.json").exists())
        self.assertTrue((self.personal_dir / f"{ids['grandchild']}.json").exists())

        # `ls personal` flags orphaned children with parent in org
        rc_ls, out_ls = self.run_cli("ls", "personal")
        self.assertEqual(rc_ls, 0)
        self.assertIn("parent in org", out_ls)

        # `status` highlights split conversation trees
        rc_st, out_st = self.run_cli("status")
        self.assertEqual(rc_st, 0)
        self.assertIn("Split conversation trees", out_st)
        self.assertIn("Save recognised text", out_st)
        self.assertIn("App design and code review", out_st)

    def test_move_subbranch_and_exclude_subbranch(self) -> None:
        ids = self._seed_nested_tree(self.personal_dir)

        # Move parent #1 but exclude branch #2 (child1 -> grandchild)
        rc, out = self.run_cli("to-org", "1", "-x", "2", "-y")
        self.assertEqual(rc, 0)
        self.assertIn("Moved 3 session(s)", out)
        self.assertIn("2 nested child session(s)", out)
        self.assertTrue((self.org_dir / f"{ids['root']}.json").exists())
        self.assertTrue((self.org_dir / f"{ids['handoff']}.json").exists())
        self.assertTrue((self.org_dir / f"{ids['fork']}.json").exists())
        # Both child1 and its grandchild remained in personal
        self.assertTrue((self.personal_dir / f"{ids['child1']}.json").exists())
        self.assertTrue((self.personal_dir / f"{ids['grandchild']}.json").exists())

        # Now move child1 (#1 in personal now) -> cascades to grandchild, notes parent is already in org
        rc2, out2 = self.run_cli("to-org", "1", "-y")
        self.assertEqual(rc2, 0)
        self.assertIn("Moved 2 session(s)", out2)
        self.assertTrue((self.org_dir / f"{ids['child1']}.json").exists())
        self.assertTrue((self.org_dir / f"{ids['grandchild']}.json").exists())

    def test_move_child_alone_notes_unselected_parent(self) -> None:
        ids = self._seed_nested_tree(self.personal_dir)
        # #2 is child1 (under #1 root, with #3 grandchild)
        rc, out = self.run_cli("to-org", "2", "--dry-run")
        self.assertEqual(rc, 0)
        self.assertIn("MOVE 2 session(s)", out)
        self.assertIn("is a child of #1", out)
        self.assertIn("which is not selected", out)
        # Dry run did not move anything
        self.assertTrue((self.personal_dir / f"{ids['child1']}.json").exists())

    def test_copy_sync_match_and_remove_cascade(self) -> None:
        ids = self._seed_nested_tree(self.personal_dir)

        # Copy parent #1 -> copies all 5 sessions
        rc_cp, out_cp = self.run_cli("to-org", "--copy", "1", "-y")
        self.assertEqual(rc_cp, 0)
        self.assertIn("Copied 5 session(s)", out_cp)

        # Advance grandchild in org
        gc_org = self.org_dir / f"{ids['grandchild']}.json"
        data = json.loads(gc_org.read_text(encoding="utf-8"))
        data["lastActivityAt"] = 1799000000000
        data["completedTurns"] = 42
        gc_org.write_text(json.dumps(data), encoding="utf-8")

        # `sync -m "App design"` cascades to shared descendant grandchild
        rc_sync, out_sync = self.run_cli("sync", "-m", "App design", "-y")
        self.assertEqual(rc_sync, 0)
        self.assertIn("Synced 1 session(s).", out_sync)
        gc_personal = json.loads((self.personal_dir / f"{ids['grandchild']}.json").read_text(encoding="utf-8"))
        self.assertEqual(gc_personal["completedTurns"], 42)

        # `remove org 1` cascades to all 5 sessions in org
        rc_rm, out_rm = self.run_cli("remove", "org", "1", "-y")
        self.assertEqual(rc_rm, 0)
        self.assertIn("Removed 5 session(s)", out_rm)
        for sid in ids.values():
            self.assertFalse((self.org_dir / f"{sid}.json").exists())
            self.assertTrue((self.personal_dir / f"{sid}.json").exists())

    def test_cycle_and_missing_parent_are_safe(self) -> None:
        id_a = "local_cccc0000-0000-0000-0000-000000000001"
        id_b = "local_cccc0000-0000-0000-0000-000000000002"
        id_orphan = "local_cccc0000-0000-0000-0000-000000000003"
        self._write_session(
            self.personal_dir,
            id_a,
            cli_id="cli-cyc-a",
            title="Cycle A",
            cwd="/Users/test/Software/Cycle",
            ts=1798500000000,
            spawned_from={"sessionId": id_b},
        )
        self._write_session(
            self.personal_dir,
            id_b,
            cli_id="cli-cyc-b",
            title="Cycle B",
            cwd="/Users/test/Software/Cycle",
            ts=1798400000000,
            spawned_from={"sessionId": id_a},
        )
        self._write_session(
            self.personal_dir,
            id_orphan,
            cli_id="cli-orphan",
            title="Orphaned child",
            cwd="/Users/test/Software/Cycle",
            ts=1798300000000,
            spawned_from={"sessionId": "local_deadbeef-0000-0000-0000-000000000000"},
        )

        rc, out = self.run_cli("ls", "personal")
        self.assertEqual(rc, 0)
        self.assertIn("Cycle A", out)
        self.assertIn("Cycle B", out)
        self.assertIn("Orphaned child", out)
        self.assertIn("parent missing", out)


if __name__ == "__main__":
    unittest.main()
