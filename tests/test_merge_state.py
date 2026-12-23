import importlib.util
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location(
    "merge_state", _REPO / "scripts" / "merge_state.py"
)
merge_state = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(merge_state)


class MergeEntryTests(unittest.TestCase):
    def test_status_never_regresses(self):
        merged = merge_state._merge_entry(
            {"id": "m1", "status": "paid", "settlement_tx": "0xabc"},
            {"id": "m1", "status": "submitted", "settlement_tx": None},
        )
        self.assertEqual(merged["status"], "paid")
        self.assertEqual(merged["settlement_tx"], "0xabc")

    def test_advances_status_forward(self):
        merged = merge_state._merge_entry(
            {"id": "m1", "status": "submitted"}, {"id": "m1", "status": "paid"}
        )
        self.assertEqual(merged["status"], "paid")

    def test_paid_confirmed_is_sticky(self):
        merged = merge_state._merge_entry(
            {"id": "p1", "paid_confirmed": True}, {"id": "p1", "paid_confirmed": False}
        )
        self.assertTrue(merged["paid_confirmed"])

    def test_new_fields_are_kept(self):
        merged = merge_state._merge_entry(
            {"id": "m1", "status": "submitted"},
            {"id": "m1", "status": "submitted", "entry_hash": "0xentry"},
        )
        self.assertEqual(merged["entry_hash"], "0xentry")


class MergeStructureTests(unittest.TestCase):
    def test_lists_union_by_id(self):
        a = [{"id": "m1", "status": "paid"}, {"id": "m2"}]
        b = [{"id": "m1", "status": "submitted"}, {"id": "m3"}]
        out = merge_state._merge(a, b)
        by_id = {x["id"]: x for x in out}
        self.assertEqual(set(by_id), {"m1", "m2", "m3"})
        self.assertEqual(by_id["m1"]["status"], "paid")  # no regression

    def test_plain_lists_dedupe(self):
        out = merge_state._merge(["a", "b"], ["b", "c"])
        self.assertEqual(out, ["a", "b", "c"])

    def test_dicts_merge_recursively(self):
        out = merge_state._merge(
            {"seen": {"x": 1}, "runs": 5}, {"seen": {"y": 2}, "runs": 3}
        )
        self.assertEqual(out["seen"], {"x": 1, "y": 2})
        self.assertEqual(out["runs"], 5)  # counters take the max

    def test_none_handling(self):
        self.assertEqual(merge_state._merge(None, {"a": 1}), {"a": 1})
        self.assertEqual(merge_state._merge({"a": 1}, None), {"a": 1})


class RebaseIntegrationTests(unittest.TestCase):
    """End-to-end: reproduce the run-29 conflict and resolve it via the script."""

    def _git(self, cwd, *args):
        # GIT_EDITOR=true mirrors the CI workflow (`GIT_EDITOR=true git rebase --continue`).
        env = dict(os.environ, GIT_EDITOR="true")
        return subprocess.run(
            ["git", *args], cwd=cwd, capture_output=True, text=True,
            check=True, env=env,
        )

    def test_conflicted_state_rebase_is_resolved(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            self._git(repo, "init", "-q", "-b", "main", ".")
            self._git(repo, "config", "user.email", "t@t")
            self._git(repo, "config", "user.name", "t")
            (repo / "data").mkdir()
            (repo / "data" / "state.json").write_text(
                json.dumps({"runs": 1, "seen": {"a": 1},
                            "market_actions": [{"id": "m1", "status": "submitted"}]})
            )
            self._git(repo, "add", "-A")
            self._git(repo, "commit", "-qm", "base")

            # Upstream advances: m1 got paid, new task appeared.
            (repo / "data" / "state.json").write_text(
                json.dumps({"runs": 2, "seen": {"a": 1, "b": 1},
                            "market_actions": [
                                {"id": "m1", "status": "paid", "settlement_tx": "0xs"},
                                {"id": "m2", "status": "submitted"},
                            ]})
            )
            self._git(repo, "commit", "-qam", "upstream")
            upstream_sha = self._git(repo, "rev-parse", "HEAD").stdout.strip()

            # Local diverges from base: different observations.
            self._git(repo, "checkout", "-qb", "local", "HEAD~1")
            (repo / "data" / "state.json").write_text(
                json.dumps({"runs": 1, "seen": {"a": 1, "c": 1},
                            "market_actions": [
                                {"id": "m1", "status": "submitted"},
                                {"id": "m3", "status": "entered"},
                            ]})
            )
            self._git(repo, "commit", "-qam", "local-change")

            # Reproduce run 29: rebase onto upstream -> content conflict.
            proc = subprocess.run(
                ["git", "pull", "--rebase", str(repo), "main"],
                cwd=repo, capture_output=True, text=True,
            )
            self.assertNotEqual(proc.returncode, 0)
            unmerged = self._git(repo, "diff", "--name-only", "--diff-filter=U").stdout
            self.assertIn("data/state.json", unmerged)

            # Apply the CI fix path (script resolves stages via git in cwd).
            proc = subprocess.run(
                ["python3", str(_REPO / "scripts" / "merge_state.py")],
                cwd=repo, capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self._git(repo, "add", "data/")
            # CI runners have no editor: continue the rebase non-interactively.
            self._git(repo, "-c", "core.editor=true", "rebase", "--continue")

            merged = json.loads((repo / "data" / "state.json").read_text())
            by_id = {m["id"]: m for m in merged["market_actions"]}
            self.assertEqual(set(by_id), {"m1", "m2", "m3"})
            self.assertEqual(by_id["m1"]["status"], "paid")  # upstream's paid survives
            self.assertEqual(by_id["m1"]["settlement_tx"], "0xs")
            self.assertEqual(merged["runs"], 2)
            self.assertEqual(set(merged["seen"]), {"a", "b", "c"})
            self.assertEqual(upstream_sha, self._git(repo, "rev-parse", "HEAD~1").stdout.strip())


if __name__ == "__main__":
    unittest.main()
