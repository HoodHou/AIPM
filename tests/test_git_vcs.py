"""Read-only Git VCS integration tests against real temporary Git repositories (SHA-1, SHA-256, and bare mirrors)."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from hub import git_vcs, merging, planning, vcs
from hub.app import create_app
from hub.people import Refused


def _git(cwd: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Alice Dev",
        "GIT_AUTHOR_EMAIL": "alice@example.com",
        "GIT_COMMITTER_NAME": "Alice Dev",
        "GIT_COMMITTER_EMAIL": "alice@example.com",
        "LC_ALL": "C",
    }
    res = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True, env=env)
    return res.stdout.strip()


def _init_repo(path: Path, *, branch: str = "release", sha256: bool = False) -> None:
    path.mkdir(parents=True, exist_ok=True)
    cmd = ["git", "init", "-b", branch]
    if sha256:
        cmd.append("--object-format=sha256")
    subprocess.run([*cmd, str(path)], capture_output=True, text=True, check=True)
    _git(path, "config", "core.autocrlf", "false")


def _commit(repo: Path, files: dict[str, str], message: str) -> str:
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD").lower()


class RevisionValidationTests(unittest.TestCase):
    def test_accepts_svn_numbers_and_git_shas(self):
        sha1 = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
        sha256 = "f" * 64
        self.assertEqual(
            planning._revision_numbers(["r4317", 4318, "A1B2C3D", "0123456", sha1, sha256]),
            ["4317", "4318", "a1b2c3d", "0123456", sha1, sha256],
        )
        self.assertEqual(vcs.format_revision("4317"), "r4317")
        self.assertEqual(vcs.format_revision(sha1), "a1b2c3d4")
        self.assertEqual(vcs.format_revision(sha1, short=False), sha1)
        self.assertEqual(vcs.format_revision(sha256), "ffffffff")

    def test_rejects_invalid_revisions(self):
        for bad in ("", "abc", "12345z7", "rabc1234", "a" * 65, "not-a-rev"):
            with self.subTest(bad=bad), self.assertRaises(Refused) as ctx:
                planning._revision_numbers([bad])
            self.assertEqual(ctx.exception.status, 422)

    def test_sort_key_handles_mixed_svn_and_git(self):
        revs = ["b1b2c3d", "4320", "12", "a1b2c3d", "4317"]
        self.assertEqual(sorted(revs, key=planning._revision_sort_key), ["12", "4317", "4320", "a1b2c3d", "b1b2c3d"])


class GitLocalRepoTests(unittest.TestCase):
    def test_log_incremental_and_chinese_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "work"
            _init_repo(repo, branch="main")
            c1 = _commit(repo, {"src/app.py": "v1\n"}, "初始化项目 TASK-1")
            c2 = _commit(repo, {"docs/说明.md": "内容\n"}, "补充文档 TASK-2")

            src = git_vcs.Source(str(repo), dev="main")
            self.assertFalse(src.is_remote)
            self.assertEqual(src.newest(), c2)

            initial = src.log(limit=10)
            self.assertEqual([c.sha for c in initial], [c1, c2])
            self.assertEqual(initial[1].files, ("docs/说明.md",))
            self.assertEqual(initial[1].author, "Alice Dev")

            c3 = _commit(repo, {"src/app.py": "v2\n"}, "修复超时 TASK-3")
            delta = src.log(after=c2, limit=10)
            self.assertEqual([c.sha for c in delta], [c3])

    def test_two_branch_snapshot_cherry_pick_and_findings(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "work"
            _init_repo(repo, branch="release")
            base_c = _commit(repo, {"app.py": "base\n", "logo.png": "img0"}, "init")
            _git(repo, "checkout", "-b", "dev")

            c_already = _commit(repo, {"hot.txt": "hot\n"}, "热修 TASK-10")
            c_dep = _commit(repo, {"core.py": "dep\n"}, "基础重构 TASK-11")
            c_earlier = _commit(repo, {"app.py": "early\n", "logo.png": "img1"}, "更早改动 TASK-12")
            c_target = _commit(
                repo, {"app.py": "target\n", "logo.png": "img2"},
                f"实现目标 TASK-13\nDepends: {c_dep[:8]}\n只能跟新包",
            )
            c_fix = _commit(repo, {"app.py": "fix\n"}, f"修目标问题 TASK-14\nFixes: {c_target[:7]}")
            c_fix_live = _commit(repo, {"hot.txt": "hot2\n"}, f"补修已合入提交 TASK-15\nFixes: {c_already[:8]}")

            # Cherry-pick c_already onto release to verify patch-id merged detection.
            _git(repo, "checkout", "release")
            _git(repo, "cherry-pick", c_already)
            _git(repo, "checkout", "dev")

            src = git_vcs.Source(str(repo), dev="dev", base="release")
            snap = src.snapshot([c_already[:8], c_target[:7], "deadbeef"])

            self.assertFalse(snap.single_branch)
            self.assertEqual(snap.resolved[c_target[:7]], c_target)
            self.assertNotIn("deadbeef", snap.resolved)
            self.assertIn(c_already, snap.merged)
            self.assertNotIn(c_already, snap.eligible)
            self.assertIn(c_target, snap.eligible)
            self.assertEqual(snap.commits[c_target].depends, (c_dep,))
            self.assertEqual(snap.commits[c_fix].fixes, (c_target,))
            self.assertTrue(snap.commits[c_target].needs_package)

            # Verify merging._git_findings produces all expected findings cleanly.
            ticked = {c_already: ["TASK-10"], c_target: ["TASK-13"], "deadbeef": ["TASK-99"]}
            readable = set(ticked)
            to_merge = [c_target]
            holders = {
                c_already: ["TASK-10"], c_dep: ["TASK-11"], c_earlier: ["TASK-12"],
                c_target: ["TASK-13"], c_fix: ["TASK-14"], c_fix_live: ["TASK-15"],
            }
            findings = list(merging._git_findings(snap, ticked, readable, to_merge, holders))
            kinds = {f["kind"] for f in findings}
            self.assertEqual(kinds, {"unknown", "merged", "depends", "needs_package", "fix", "fix_live", "earlier"})
            earlier = next(f for f in findings if f["kind"] == "earlier")
            self.assertEqual(earlier["files"][0], "logo.png")
            self.assertIn("容易冲突", earlier["text"])
            # Ensure base commit is untouched.
            self.assertNotIn(base_c, snap.eligible)

    def test_single_branch_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "work"
            _init_repo(repo, branch="main")
            c1 = _commit(repo, {"a.txt": "1\n"}, "TASK-1")

            src = git_vcs.Source(str(repo), dev="main", base="")
            snap = src.snapshot([c1[:8], "cafebabe"])
            self.assertTrue(snap.single_branch)
            self.assertEqual(snap.eligible, frozenset({c1}))
            self.assertEqual(snap.merged, frozenset())
            findings = list(merging._git_findings(snap, {c1: ["TASK-1"], "cafebabe": ["TASK-2"]}, {c1, "cafebabe"}, [c1], {}))
            kinds = [f["kind"] for f in findings]
            self.assertIn("single_branch", kinds)
            self.assertIn("unknown", kinds)

    def test_sha256_repository_supported(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "sha256-repo"
            _init_repo(repo, branch="main", sha256=True)
            c1 = _commit(repo, {"README.md": "hello\n"}, "TASK-100 sha256")
            self.assertEqual(len(c1), 64)

            src = git_vcs.Source(str(repo), dev="main")
            self.assertEqual(src.newest(), c1)
            snap = src.snapshot([c1[:10]])
            self.assertEqual(snap.resolved[c1[:10]], c1)
            self.assertIn(c1, snap.eligible)

    def test_remote_bare_mirror_clone_and_fetch(self):
        with tempfile.TemporaryDirectory() as tmp:
            origin = Path(tmp) / "origin"
            mirror = Path(tmp) / "mirror"
            _init_repo(origin, branch="main")
            c1 = _commit(origin, {"a.py": "1\n"}, "首次提交 TASK-1")

            url = origin.as_uri()
            src = git_vcs.Source(url, dev="main", mirror_dir=mirror)
            self.assertTrue(src.is_remote)
            self.assertEqual([c.sha for c in src.log(limit=10)], [c1])

            c2 = _commit(origin, {"b.py": "2\n"}, "二次提交 TASK-2")
            self.assertEqual([c.sha for c in src.log(after=c1, limit=10, force=True)], [c2])
            self.assertEqual(src.newest(force=True), c2)

    def test_vcs_selector_and_health_endpoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "work"
            _init_repo(repo, branch="main")
            _commit(repo, {"a.txt": "1\n"}, "init")
            env = {
                "AIPM_TOKEN": "test-token",
                "AIPM_ACTOR": "local-dev",
                "AIPM_GIT_REPO": str(repo),
                "AIPM_GIT_DEV": "main",
                "AIPM_SVN_DEV": "svn://example/dev",
                "AIPM_SVN_BASE": "svn://example/base",
            }
            with patch.dict(os.environ, env):
                self.assertEqual(vcs.kind(), "git")
                app = create_app()
                with TestClient(app) as client:
                    self.assertEqual(client.get("/health").json()["vcs"], "git")
                with patch.dict(os.environ, {"AIPM_VCS": "svn"}):
                    self.assertEqual(vcs.kind(), "svn")


if __name__ == "__main__":
    unittest.main()
