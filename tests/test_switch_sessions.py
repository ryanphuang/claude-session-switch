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
    ) -> Path:
        data = {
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


if __name__ == "__main__":
    unittest.main()
