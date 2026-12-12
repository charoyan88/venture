"""The clone, the private copy, the snapshot and the intake (ORC-38 p1b), on real temporary Git repositories.

Nothing here starts a `claude`. A clone is written to by the test, the way a hostile worker would write to it.
"""

import errno
import json
import os
import shutil
import socket
import stat
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from orchestrator import lead, runner
from orchestrator.tests.test_runner import GIT_ENV, git

BRANCH = "task/VEN-1-x"
MIB = 1024 * 1024


def tree_paths(repo, tree):
    return sorted(runner.tree_entries(repo, tree))


class TmpBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name).resolve()
        (self.dir / "home").mkdir()
        patcher = mock.patch.dict(os.environ, {**GIT_ENV, "VENTURE_STATE_DIR": str(self.dir / "state"),
                                               "HOME": str(self.dir / "home")})
        patcher.start()
        self.addCleanup(patcher.stop)


class RepoBase(TmpBase):
    """A repository with a few tracked files, an executable and a 100-line text, and a logs dir."""

    def setUp(self):
        super().setUp()
        self.repo = self.dir / "repo"
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.repo)], check=True)
        (self.repo / "README").write_text("readme\n")
        (self.repo / "src").mkdir()
        (self.repo / "src" / "a.py").write_text("a = 1\n")
        (self.repo / "run.sh").write_text("#!/bin/sh\n")
        (self.repo / "run.sh").chmod(0o755)
        self.commit("seed")
        self.logs = self.dir / "logs"
        self.counter = 0

    def commit(self, message="change"):
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", message)
        self.base = git(self.repo, "rev-parse", "HEAD")
        self.base_tree = git(self.repo, "rev-parse", "HEAD^{tree}")

    def clone(self, base=None):
        self.counter += 1
        dest = self.dir / "wt" / f"clone{self.counter}"
        runner.make_clone(self.repo, dest, branch=BRANCH, commit=base or self.base, target=base or self.base)
        return dest

    def snap(self, clone, **kwargs):
        return runner.snapshot_clone(self.repo, clone, self.base, self.logs, **kwargs)


# --- the private copy ----------------------------------------------------------------------------------------------

class CopyTest(TmpBase):
    def setUp(self):
        super().setUp()
        self.src, self.dest = self.dir / "src", self.dir / "dest"
        self.src.mkdir()
        self.caps = dict(max_file=20 * MIB, max_total=500 * MIB, max_entries=100_000)

    def copy(self, **caps):
        shutil.rmtree(self.dest, ignore_errors=True)
        return runner.copy_clone(self.src, self.dest, **{**self.caps, **caps})

    def test_a_symlink_to_outside_is_copied_as_a_link_and_never_followed(self):
        outside = self.dir / "outside"
        outside.mkdir()
        (outside / "secret").write_text("TOPSECRET\n")
        (self.src / "docs").symlink_to(outside)  # absolute, to a directory
        (self.src / "note").symlink_to(outside / "secret")  # absolute, to a file
        (self.src / "up").symlink_to("../outside/secret")  # relative, leaves the clone
        ctx = self.copy()
        self.assertEqual(os.readlink(self.dest / "docs"), str(outside))
        self.assertEqual(os.readlink(self.dest / "up"), "../outside/secret")
        self.assertTrue(all(p.is_symlink() for p in (self.dest / "docs", self.dest / "note", self.dest / "up")))
        self.assertEqual(ctx.skipped, [])
        for path in self.dest.rglob("*"):
            if not path.is_symlink() and path.is_file():
                self.assertNotIn("TOPSECRET", path.read_text())

    def test_dot_git_in_any_case_at_any_level_is_left_out(self):
        for name in (".git", ".GIT", ".Git", "sub/.git", "sub/deep/.gIt"):
            path = self.src / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.mkdir() if name.endswith(("git", "GIT", "Git", "gIt")) and name != "sub/deep/.gIt" else path.write_text("gitdir: /x\n")
        (self.src / "sub" / "keep.txt").write_text("k\n")
        ctx = self.copy()
        self.assertEqual(sorted(str(p.relative_to(self.dest)) for p in self.dest.rglob("*")),
                         ["sub", "sub/deep", "sub/keep.txt"])
        self.assertEqual(ctx.git_entries, 5)

    def test_a_hard_linked_file_is_skipped_with_its_twin(self):
        (self.src / "a").write_text("a\n")
        os.link(self.src / "a", self.src / "b")
        (self.src / "c").write_text("c\n")
        ctx = self.copy()
        self.assertEqual(sorted(path for path, _ in ctx.skipped), ["a", "b"])
        self.assertTrue(all("hard link" in reason for _, reason in ctx.skipped))
        self.assertEqual(sorted(p.name for p in self.dest.iterdir()), ["c"])

    def test_fifos_and_sockets_do_not_hang_the_copy_and_are_skipped(self):
        os.mkfifo(self.src / "pipe")
        os.mkfifo(self.src / ".gitignore")  # the name Git itself would open
        special = [".gitignore", "pipe"]
        try:  # a host whose sandbox forbids sockets still runs the rest
            listener = socket.socket(socket.AF_UNIX)
            self.addCleanup(listener.close)
            listener.bind(str(self.src / "sock"))
            special.append("sock")
        except PermissionError:
            pass
        (self.src / "real").write_text("x\n")
        done = []
        thread = threading.Thread(target=lambda: done.append(self.copy()), daemon=True)
        thread.start()
        thread.join(10)
        self.assertFalse(thread.is_alive(), "the copy hangs on a FIFO")
        self.assertEqual(sorted(path for path, _ in done[0].skipped), sorted(special))
        self.assertEqual(sorted(p.name for p in self.dest.iterdir()), ["real"])

    def test_modes_come_from_the_open_file_not_the_umask(self):
        (self.src / "tool").write_text("#!/bin/sh\n")
        (self.src / "tool").chmod(0o755)
        (self.src / "plain").write_text("x\n")
        (self.src / "plain").chmod(0o600)
        old = os.umask(0o077)
        self.addCleanup(os.umask, old)
        self.copy()
        self.assertEqual(stat.S_IMODE((self.dest / "tool").stat().st_mode), 0o755)
        self.assertEqual(stat.S_IMODE((self.dest / "plain").stat().st_mode), 0o644)

    def test_an_oversize_file_is_skipped_and_reported(self):
        (self.src / "big").write_bytes(b"x" * 2000)
        (self.src / "small").write_bytes(b"x" * 10)
        ctx = self.copy(max_file=1000)
        self.assertEqual([path for path, _ in ctx.skipped], ["big"])
        self.assertIn("size cap", ctx.skipped[0][1])
        self.assertEqual(sorted(p.name for p in self.dest.iterdir()), ["small"])

    def test_a_file_that_grows_while_it_is_read_stops_at_the_cap_and_is_refused(self):
        (self.src / "grows").write_bytes(b"x" * 3000)
        real = os.fstat

        def small(fd):  # what fstat saw a moment before the file was appended to
            info = real(fd)
            return os.stat_result((info.st_mode, info.st_ino, info.st_dev, info.st_nlink, info.st_uid, info.st_gid,
                                   10, info.st_atime, info.st_mtime, info.st_ctime))

        with mock.patch("orchestrator.runner.os.fstat", side_effect=small):
            ctx = self.copy(max_file=1000)
        self.assertEqual([path for path, _ in ctx.skipped], ["grows"])
        self.assertIn("grew", ctx.skipped[0][1])
        self.assertFalse((self.dest / "grows").exists())  # no partial file stays

    def test_the_caps_are_copy_failures(self):
        for number in range(5):
            (self.src / f"f{number}").write_bytes(b"x" * 100)
        with self.assertRaisesRegex(runner.CopyError, "bytes of files"):
            self.copy(max_total=250)
        with self.assertRaisesRegex(runner.CopyError, "entries"):
            self.copy(max_entries=3)
        with self.assertRaisesRegex(runner.CopyError, "longer than"):
            self.copy(timeout=-1)
        deep = self.src
        for _ in range(runner.COPY_MAX_DEPTH + 2):
            deep = deep / "d"
            deep.mkdir()
        with self.assertRaisesRegex(runner.CopyError, "deeper"):
            self.copy()

    def test_the_nesting_failure_names_a_directory_that_is_not_utf8_in_text_that_utf8_can_hold(self):
        deep = self.src
        for _ in range(runner.COPY_MAX_DEPTH + 2):
            deep = deep / os.fsdecode(b"d\xff")
            try:
                deep.mkdir()
            except OSError:
                self.skipTest("this file system refuses a name that is not UTF-8")
        with self.assertRaises(runner.CopyError) as caught:
            self.copy()
        self.assertIn("d\\xff", str(caught.exception))
        str(caught.exception).encode("utf-8")  # a lone surrogate would raise here

    def test_empty_directories_are_kept(self):
        (self.src / "empty" / "inner").mkdir(parents=True)
        self.copy()
        self.assertTrue((self.dest / "empty" / "inner").is_dir())

    def test_a_clone_root_that_is_a_link_is_not_followed(self):
        real = self.dir / "real"
        real.mkdir()
        link = self.dir / "link"
        link.symlink_to(real)
        with self.assertRaises(OSError):
            runner.copy_clone(link, self.dir / "d2", **self.caps)

    def test_a_racing_renamer_never_makes_the_copy_read_outside_the_clone(self):
        """A survivor swaps files and a directory for links to a canary while the copy runs (U5)."""
        outside = self.dir / "outside"
        outside.mkdir()
        for number in range(40):
            (outside / f"f{number}").write_text("TOPSECRET\n")
        (self.dir / "canary").write_text("TOPSECRET\n")
        (self.src / "d").mkdir()
        for number in range(40):
            (self.src / "d" / f"f{number}").write_text("plain\n")
            (self.src / f"top{number}").write_text("plain\n")
        stop = threading.Event()

        def swap():
            tick = 0
            while not stop.is_set():
                tick += 1
                try:
                    for number in range(0, 40, 3):
                        for path in (self.src / "d" / f"f{number}", self.src / f"top{number}"):
                            tmp = path.with_name(path.name + ".tmp")
                            os.symlink(self.dir / "canary", tmp)
                            os.rename(tmp, path)  # a file becomes a link
                            tmp.write_text("plain\n")
                            os.rename(tmp, path)  # and a file again
                    os.rename(self.src / "d", self.src / "d_away")
                    os.symlink(outside, self.src / "d")  # a directory becomes a link
                    os.unlink(self.src / "d")
                    os.rename(self.src / "d_away", self.src / "d")
                except OSError:
                    pass

        thread = threading.Thread(target=swap, daemon=True)
        thread.start()
        try:
            for _ in range(15):
                try:
                    self.copy()
                except (runner.CopyError, OSError):
                    continue
                for path in self.dest.rglob("*"):
                    if path.is_symlink() or not path.is_file():
                        continue
                    self.assertNotIn("TOPSECRET", path.read_text(), str(path))
        finally:
            stop.set()
            thread.join(10)


# --- the Git environment ---------------------------------------------------------------------------------------------

class GitEnvTest(RepoBase):
    def test_every_git_variable_goes_and_the_scrubbed_ones_are_set(self):
        hostile = {"GIT_DIR": "/nonexistent", "GIT_WORK_TREE": "/nonexistent", "GIT_CONFIG_PARAMETERS": "'core.x=1'",
                   "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.fsmonitor", "GIT_CONFIG_VALUE_0": "/bin/false",
                   "GIT_OBJECT_DIRECTORY": "/nonexistent", "GIT_ALTERNATE_OBJECT_DIRECTORIES": "/nonexistent",
                   "GIT_INDEX_FILE": "/nonexistent", "GIT_ATTR_SOURCE": "HEAD~99", "GIT_EXEC_PATH": "/usr/lib/git-core"}
        with mock.patch.dict(os.environ, hostile):
            env = runner.git_env()
            # the operator's own environment cannot steer a call: this one still works
            self.assertEqual(runner.wgit(self.repo, "rev-parse", "HEAD").stdout.strip(), self.base)
        for name in hostile:
            if name != "GIT_EXEC_PATH":
                self.assertNotIn(name, env)
        self.assertEqual((env["GIT_CONFIG_NOSYSTEM"], env["GIT_CONFIG_GLOBAL"], env["GIT_ATTR_NOSYSTEM"]),
                         ("1", os.devnull, "1"))
        self.assertEqual(env["GIT_NO_REPLACE_OBJECTS"], "1")
        self.assertTrue(Path(env["XDG_CONFIG_HOME"]).is_dir())
        self.assertEqual(list(Path(env["XDG_CONFIG_HOME"]).iterdir()), [])

    def test_the_operators_global_config_is_not_read(self):
        global_config = self.dir / "gitconfig"
        global_config.write_text("[alias]\n  boom = !touch %s\n[core]\n  fsmonitor = true\n" % (self.dir / "ran"))
        with mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(global_config)}):
            proc = runner.wgit(self.repo, "config", "--get-all", "alias.boom", check=False)
        self.assertEqual(proc.returncode, 1)

    def test_the_commit_uses_the_operators_identity_from_config_or_environment(self):
        runner._identity.cache_clear()
        with mock.patch.dict(os.environ, {"GIT_AUTHOR_NAME": "Ada L", "GIT_AUTHOR_EMAIL": "ada@example.com"}):
            (self.repo / "x").write_text("x\n")
            runner.wgit(self.repo, "add", "x")
            runner.wgit(self.repo, "commit", "-qm", "by ada")
        self.assertEqual(git(self.repo, "log", "-1", "--format=%an <%ae>"), "Ada L <ada@example.com>")
        runner._identity.cache_clear()

    def test_the_operators_global_ignore_file_still_applies(self):
        excludes = self.dir / "ignore_global"
        excludes.write_text(".pytest_cache/\n.DS_Store\n")
        global_config = self.dir / "gitconfig"
        global_config.write_text(f"[core]\n  excludesFile = {excludes}\n")
        clone = self.clone()
        (clone / ".pytest_cache").mkdir()
        (clone / ".pytest_cache" / "v").write_text("x\n")
        (clone / ".DS_Store").write_text("x\n")
        (clone / "kept.txt").write_text("k\n")
        with mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(global_config)}):
            tree = self.snap(clone).tree
        self.assertEqual([p for p in tree_paths(self.repo, tree) if p not in ("README", "run.sh", "src/a.py")],
                         ["kept.txt"])

    def test_the_default_global_ignore_file_applies_when_the_option_is_unset(self):
        default = Path(os.environ["HOME"]) / ".config" / "git" / "ignore"
        default.parent.mkdir(parents=True)
        default.write_text("*.swp\n")
        clone = self.clone()
        (clone / "a.swp").write_text("x\n")
        self.assertNotIn("a.swp", tree_paths(self.repo, self.snap(clone).tree))

    def test_a_hook_of_the_repository_does_not_run_for_the_orchestrators_git(self):
        marker = self.dir / "hook-ran"
        hook = self.repo / ".git" / "hooks" / "post-checkout"
        hook.write_text(f"#!/bin/sh\ntouch {marker}\n")
        hook.chmod(0o755)
        git(self.repo, "branch", BRANCH)
        runner.wgit(self.repo, "worktree", "add", str(self.dir / "wt-hook"), BRANCH)
        self.assertFalse(marker.exists())


# --- the clone -------------------------------------------------------------------------------------------------------

class CloneTest(RepoBase):
    def test_make_clone_is_a_real_clone_with_no_origin_and_main_where_it_was_told(self):
        clone = self.clone()
        self.assertTrue((clone / ".git").is_dir())
        self.assertEqual(git(clone, "remote"), "")
        self.assertEqual(git(clone, "rev-parse", "--abbrev-ref", "HEAD"), BRANCH)
        self.assertEqual(git(clone, "rev-parse", "refs/remotes/origin/main"), self.base)
        self.assertEqual(git(clone, "config", "core.editor"), "true")
        self.assertEqual(git(clone, "config", "user.name"), "Test")
        self.assertEqual(git(clone, "rev-parse", "HEAD"), self.base)
        self.assertEqual(sorted(p.name for p in clone.iterdir() if p.name != ".git"), ["README", "run.sh", "src"])
        self.assertEqual(list((clone / ".git" / "hooks").glob("*")), [])  # --template= : no hook files

    def test_the_clone_shares_no_object_file_with_the_repo(self):
        clone = self.clone()
        objects = [p for p in (clone / ".git" / "objects").rglob("*") if p.is_file()]
        self.assertTrue(objects)
        self.assertTrue(all(p.stat().st_nlink == 1 for p in objects))

    def test_the_target_is_put_back_after_origin_is_removed(self):
        other = self.base
        (self.repo / "later").write_text("l\n")
        self.commit("later")
        clone = self.clone(base=other)
        runner.make_clone(self.repo, self.dir / "wt" / "rb", branch=BRANCH, commit=other, target=self.base)
        self.assertEqual(git(self.dir / "wt" / "rb", "rev-parse", "refs/remotes/origin/main"), self.base)
        self.assertEqual(git(clone, "rev-parse", "refs/remotes/origin/main"), other)

    def test_a_failed_clone_leaves_nothing_behind(self):
        dest = self.dir / "wt" / "bad"
        with self.assertRaises(runner.RunnerError):
            runner.make_clone(self.repo, dest, branch=BRANCH, commit="0" * 40, target=self.base)
        self.assertFalse(dest.exists())


# --- the snapshot ----------------------------------------------------------------------------------------------------

class RepoConfigTest(RepoBase):
    """The snapshot's `add` reads the main repo's own .git/config: a filter, textconv or fsmonitor there is a program
    a worker's .gitattributes could point at."""

    def set_config(self, key, value="true"):
        git(self.repo, "config", "--local", key, value)

    def test_a_clean_repo_has_no_problem(self):
        self.assertIsNone(runner.repo_config_problem(self.repo))
        self.set_config("core.autocrlf")
        self.set_config("diff.x.binary")  # a diff driver without textconv runs nothing
        self.set_config("diff.x.command", "cat")  # external diff: `add` never calls it
        self.set_config("alias.st", "status")
        self.assertIsNone(runner.repo_config_problem(self.repo))

    def test_each_refused_key_is_named_in_one_line(self):
        for key in ("filter.lfs.clean", "filter.lfs.smudge", "filter.lfs.process", "filter.lfs.required",
                    "filter.Mixed.Case.clean", "diff.x.textconv", "diff.some.name.textconv", "core.fsmonitor"):
            with self.subTest(key):
                self.set_config(key, "x")
                problem = runner.repo_config_problem(self.repo)
                self.assertIn(key, problem)  # as `git config --list` gives it: subsection case kept
                self.assertNotIn("\n", problem)
                self.assertIn(str(self.repo), problem)
                git(self.repo, "config", "--local", "--unset", key)
                self.assertIsNone(runner.repo_config_problem(self.repo))

    def test_the_key_is_what_git_lists(self):
        self.set_config("filter.lfs.clean", "git-lfs clean %f")
        self.assertIn("filter.lfs.clean", runner.repo_config_problem(self.repo))
        self.set_config("diff.pdf.textconv", "pdftotext")
        git(self.repo, "config", "--local", "--unset", "filter.lfs.clean")
        self.assertIn("diff.pdf.textconv", runner.repo_config_problem(self.repo))

    def test_a_key_in_an_included_file_counts(self):
        (self.dir / "extra.cfg").write_text("[filter \"x\"]\n\tclean = cat\n")
        self.set_config("include.path", str(self.dir / "extra.cfg"))
        self.assertIn("filter.x.clean", runner.repo_config_problem(self.repo))

    def test_a_filter_in_the_operators_global_config_is_not_this_repos(self):
        (self.dir / "global.cfg").write_text("[filter \"lfs\"]\n\tclean = git-lfs clean %f\n")
        with mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(self.dir / "global.cfg")}):
            self.assertIsNone(runner.repo_config_problem(self.repo))  # wgit's environment ignores it, so does the add

    def test_not_a_repo_is_not_this_checks_business(self):
        self.assertIsNone(runner.repo_config_problem(self.dir / "nowhere"))


class SnapshotTest(RepoBase):
    def test_a_repo_with_a_filter_is_refused_before_any_add_and_the_files_are_kept(self):
        marker = self.dir / "filter-ran"
        git(self.repo, "config", "--local", "filter.x.clean", f"touch {marker}; cat")
        clone = self.clone()
        (clone / ".gitattributes").write_text("* filter=x\n")
        (clone / "work.txt").write_text("the work\n")
        with self.assertRaises(runner.TakeError) as caught:
            self.snap(clone)
        self.assertIn("filter.x.clean", str(caught.exception))
        self.assertFalse(marker.exists())  # the filter program never ran
        kept = caught.exception.kept
        self.assertEqual((kept / "work.txt").read_text(), "the work\n")  # the worker's files are kept for a human
        self.assertFalse(any(path.name.lower() == ".git" for path in kept.rglob("*")))
        self.assertFalse((self.logs / "snap.index").exists())

    def test_textconv_and_fsmonitor_are_refused_the_same_way(self):
        for key in ("diff.x.textconv", "core.fsmonitor"):
            with self.subTest(key):
                git(self.repo, "config", "--local", key, "cat")
                clone = self.clone()
                (clone / "work.txt").write_text("w\n")
                with self.assertRaisesRegex(runner.TakeError, key):
                    self.snap(clone)
                git(self.repo, "config", "--local", "--unset", key)

    def test_the_same_repo_without_the_key_takes_the_work(self):
        git(self.repo, "config", "--local", "filter.x.clean", "cat")
        clone = self.clone()
        (clone / "work.txt").write_text("w\n")
        with self.assertRaises(runner.TakeError):
            self.snap(clone)
        git(self.repo, "config", "--local", "--unset", "filter.x.clean")
        self.assertIn("work.txt", tree_paths(self.repo, self.snap(clone).tree))

    def test_an_idle_worker_gives_the_base_tree(self):
        snapshot = self.snap(self.clone())
        self.assertEqual(snapshot.tree, self.base_tree)
        self.assertEqual(snapshot.skipped, [])
        self.assertFalse((self.logs / "snap").exists())  # the copy is removed
        self.assertFalse((self.logs / "snap.index").exists())

    def test_a_tracked_25_mib_file_with_an_idle_worker_gives_an_empty_diff(self):
        (self.repo / "big.bin").write_bytes(b"\0" * (25 * MIB))
        self.commit("big")
        snapshot = self.snap(self.clone())
        self.assertEqual(snapshot.tree, self.base_tree)  # the default cap is the larger of 20 MiB and the biggest blob
        self.assertEqual(snapshot.skipped, [])
        self.assertEqual(git(self.repo, "diff", "--stat", self.base_tree, snapshot.tree), "")

    def test_a_file_over_the_per_repo_cap_keeps_its_branch_version_and_is_reported(self):
        (self.repo / "big.bin").write_bytes(b"\0" * (3 * MIB))
        self.commit("big")
        clone = self.clone()
        (clone / "big.bin").write_bytes(b"\1" * (3 * MIB))  # changed by the worker, but over the cap: not taken
        (clone / "small.txt").write_text("s\n")
        snapshot = self.snap(clone, max_file_mib=1)
        self.assertEqual([path for path, _ in snapshot.skipped], ["big.bin"])
        entries = runner.tree_entries(self.repo, snapshot.tree)
        self.assertEqual(entries["big.bin"][1], runner.tree_entries(self.repo, self.base_tree)["big.bin"][1])
        self.assertIn("small.txt", entries)  # the rest of the work is taken

    def test_a_skipped_path_is_not_a_deletion(self):
        clone = self.clone()
        (clone / "src" / "a.py").unlink()
        os.mkfifo(clone / "src" / "a.py")  # a FIFO where a tracked file was: skipped, so the file stays
        snapshot = self.snap(clone)
        self.assertEqual(snapshot.tree, self.base_tree)
        self.assertEqual([path for path, _ in snapshot.skipped], ["src/a.py"])

    def test_deletions_additions_and_changes_are_recorded(self):
        clone = self.clone()
        (clone / "README").unlink()
        (clone / "src" / "a.py").write_text("a = 2\n")
        (clone / "new.txt").write_text("n\n")
        (clone / "newdir").mkdir()
        (clone / "newdir" / "x").write_text("x\n")
        snapshot = self.snap(clone)
        self.assertEqual(tree_paths(self.repo, snapshot.tree), ["new.txt", "newdir/x", "run.sh", "src/a.py"])
        self.assertEqual(git(self.repo, "show", f"{snapshot.tree}:src/a.py"), "a = 2")

    def test_the_worker_can_only_change_the_files_modes_by_the_executable_bit(self):
        clone = self.clone()
        (clone / "new.sh").write_text("#!/bin/sh\n")
        (clone / "new.sh").chmod(0o755)
        (clone / "new.txt").write_text("t\n")
        (clone / "new.txt").chmod(0o600)
        snapshot = self.snap(clone)
        entries = runner.tree_entries(self.repo, snapshot.tree)
        self.assertEqual((entries["new.sh"][0], entries["new.txt"][0], entries["run.sh"][0]),
                         ("100755", "100644", "100755"))

    def test_dot_git_in_any_case_and_nested_never_reaches_the_snapshot(self):
        clone = self.clone()
        (clone / ".GIT").mkdir()
        (clone / ".GIT" / "config").write_text("[core]\n  fsmonitor = /bin/false\n")
        (clone / "sub" / ".git").mkdir(parents=True)
        (clone / "sub" / ".git" / "HEAD").write_text("ref: refs/heads/x\n")
        (clone / "sub" / ".Git").write_text("gitdir: /etc\n")
        (clone / "ok.txt").write_text("ok\n")
        snapshot = self.snap(clone)
        self.assertEqual([p for p in tree_paths(self.repo, snapshot.tree) if ".git" in p.lower()], [])
        self.assertIn("ok.txt", tree_paths(self.repo, snapshot.tree))

    def test_a_name_git_refuses_ends_in_a_failed_add_and_keeps_the_files_without_dot_git(self):
        clone = self.clone()
        (clone / "sub").mkdir()
        (clone / "sub" / ".git ").mkdir()  # trailing space: core.protectNTFS refuses it at `add`
        (clone / "sub" / ".git " / "config").write_text("x\n")
        (clone / "work.txt").write_text("precious\n")
        with self.assertRaises(runner.TakeError) as caught:
            self.snap(clone)
        kept = caught.exception.kept
        self.assertEqual(kept, self.logs / "snap")
        self.assertEqual((kept / "work.txt").read_text(), "precious\n")
        self.assertFalse(any(p.name.lower() == ".git" for p in kept.rglob("*")))
        self.assertIn("the snapshot failed", str(caught.exception))

    def test_a_failed_copy_keeps_what_was_copied_and_never_a_dot_git(self):
        clone = self.clone()
        (clone / "work.txt").write_text("precious\n")
        with mock.patch("orchestrator.runner.COPY_FILE_MIN_CAP", 1), mock.patch(
                "orchestrator.runner.COPY_TOTAL_EXTRA", 0), mock.patch("orchestrator.runner.COPY_ENTRIES_EXTRA", 0):
            with self.assertRaises(runner.TakeError) as caught:
                self.snap(clone)
        self.assertEqual(caught.exception.kept, self.logs / "snap")
        self.assertIn("copying the clone failed", str(caught.exception))
        self.assertFalse(any(p.name.lower() == ".git" for p in caught.exception.kept.rglob("*")))

    def test_a_hard_link_to_a_tracked_file_is_skipped_and_the_file_keeps_its_branch_version(self):
        clone = self.clone()
        os.link(clone / "src" / "a.py", clone / "twin.py")
        (clone / "src" / "a.py").write_text("a = 99\n")  # written through the link: both names change
        snapshot = self.snap(clone)
        self.assertEqual(sorted(path for path, _ in snapshot.skipped), ["src/a.py", "twin.py"])
        self.assertEqual(snapshot.tree, self.base_tree)

    def test_a_fifo_named_gitignore_and_one_at_a_tracked_path_do_not_hang_the_snapshot(self):
        clone = self.clone()
        os.mkfifo(clone / ".gitignore")
        (clone / "README").unlink()
        os.mkfifo(clone / "README")
        (clone / "work.txt").write_text("w\n")
        done = []
        thread = threading.Thread(target=lambda: done.append(self.snap(clone)), daemon=True)
        thread.start()
        thread.join(30)
        self.assertFalse(thread.is_alive(), "the snapshot hangs on a FIFO")
        entries = tree_paths(self.repo, done[0].tree)
        self.assertIn("README", entries)  # kept at its branch version
        self.assertIn("work.txt", entries)
        self.assertNotIn(".gitignore", entries)

    def test_the_run_notes_in_dot_venture_are_not_taken_and_a_tracked_one_stays(self):
        (self.repo / ".venture").mkdir()
        (self.repo / ".venture" / "tracked.md").write_text("t\n")
        self.commit("tracked notes")
        clone = self.clone()
        (clone / ".venture" / "brief.md").write_text("rule brief\n")
        (clone / ".venture" / "tracked.md").write_text("changed\n")
        snapshot = self.snap(clone)
        self.assertEqual(snapshot.tree, self.base_tree)

    def test_the_staged_files_are_copied_to_the_log_dir_before_the_copy_goes(self):
        clone = self.clone()
        (clone / ".venture-staged" / "dot-claude" / "docs").mkdir(parents=True)
        (clone / ".venture-staged" / "dot-claude" / "docs" / "x.md").write_text("doc\n")
        snapshot = self.snap(clone)
        self.assertEqual((snapshot.staged / "dot-claude" / "docs" / "x.md").read_text(), "doc\n")
        self.assertEqual(snapshot.staged, self.logs.resolve() / "venture-staged")

    def test_a_nested_repo_at_a_base_gitlink_with_a_clean_filter_runs_nothing(self):
        git(self.repo, "update-index", "--add", "--cacheinfo", f"160000,{self.base},sub")
        git(self.repo, "commit", "-qm", "gitlink")
        self.base = git(self.repo, "rev-parse", "HEAD")
        self.base_tree = git(self.repo, "rev-parse", "HEAD^{tree}")
        clone = self.clone()
        marker = self.dir / "filter-ran"
        (clone / "sub").mkdir(exist_ok=True)
        subprocess.run(["git", "init", "-q", str(clone / "sub")], check=True)
        (clone / "sub" / ".git" / "config").write_text(f"[filter \"x\"]\n  clean = touch {marker}; cat\n")
        (clone / "sub" / ".gitattributes").write_text("* filter=x\n")
        (clone / "sub" / "file").write_text("f\n")
        snapshot = self.snap(clone)
        self.assertFalse(marker.exists())
        self.assertEqual(snapshot.tree, self.base_tree)  # the gitlink is unchanged, no nested repo is read

    def work_in_a_clone_with_notes(self):
        """A clone with the run's notes, an edit, a new file and a file the repo's own `*.log` rule ignores."""
        clone = self.clone()
        (clone / ".venture").mkdir()
        (clone / ".venture" / "brief.md").write_text("rule brief\n")
        (clone / "src" / "a.py").write_text("a = 2\n")
        (clone / "new.txt").write_text("n\n")
        (clone / "x.log").write_text("noise\n")
        return clone

    def assert_work_taken_and_notes_left_out(self, tree):
        paths = tree_paths(self.repo, tree)
        self.assertEqual(git(self.repo, "show", f"{tree}:src/a.py"), "a = 2")
        self.assertIn("new.txt", paths)
        self.assertEqual([p for p in paths if p.startswith(".venture/")], [])
        self.assertNotIn("x.log", paths)  # the repo's own ignore rule still holds

    def test_dot_venture_in_the_repos_gitignore_does_not_fail_the_snapshot(self):
        (self.repo / ".gitignore").write_text(".venture/\n*.log\n")
        self.commit("ignore")
        snapshot = self.snap(self.work_in_a_clone_with_notes())
        self.assert_work_taken_and_notes_left_out(snapshot.tree)

    def test_dot_venture_in_the_repos_info_exclude_does_not_fail_the_snapshot(self):
        (self.repo / ".git" / "info").mkdir(exist_ok=True)
        (self.repo / ".git" / "info" / "exclude").write_text(".venture/\n*.log\n")
        snapshot = self.snap(self.work_in_a_clone_with_notes())
        self.assert_work_taken_and_notes_left_out(snapshot.tree)

    def test_a_global_ignore_of_dot_venture_and_claude_md_keeps_the_staged_files_and_reports_the_rest(self):
        ignore = self.dir / "home" / ".config" / "git" / "ignore"
        ignore.parent.mkdir(parents=True)
        ignore.write_text(".venture/\nCLAUDE.md\n*.log\n")
        os.environ.pop("XDG_CONFIG_HOME", None)  # the default place of the global file is under HOME
        runner._excludes.cache_clear()
        self.addCleanup(runner._excludes.cache_clear)
        clone = self.work_in_a_clone_with_notes()
        (clone / ".venture-staged" / "dot-claude" / "docs").mkdir(parents=True)
        (clone / ".venture-staged" / "CLAUDE.md").write_text("staged root\n")
        (clone / ".venture-staged" / "dot-claude" / "docs" / "x.md").write_text("staged doc\n")
        (clone / "docs").mkdir()
        (clone / "docs" / "CLAUDE.md").write_text("plain untracked\n")
        snapshot = self.snap(clone)
        tree = snapshot.tree
        self.assert_work_taken_and_notes_left_out(tree)
        paths = tree_paths(self.repo, tree)
        self.assertEqual(git(self.repo, "show", f"{tree}:.venture-staged/CLAUDE.md"), "staged root")
        self.assertEqual(git(self.repo, "show", f"{tree}:.venture-staged/dot-claude/docs/x.md"), "staged doc")
        self.assertNotIn("docs/CLAUDE.md", paths)  # an ordinary file the global rule covers stays out ...
        note = json.loads((self.logs / "snapshot.json").read_text(encoding="utf-8"))
        self.assertIn("docs/CLAUDE.md", note["ignored"])  # ... and is reported, not dropped silently
        self.assertIn("x.log", note["ignored"])
        self.assertEqual(note["ignored_total"], len(note["ignored"]))
        self.assertEqual(note["tree"], tree)

    def test_the_ignored_list_in_snapshot_json_is_capped_and_the_total_counts_all(self):
        (self.repo / ".gitignore").write_text("*.log\n")
        self.commit("ignore")
        clone = self.clone()
        for n in range(7):
            (clone / f"n{n}.log").write_text("x\n")
        with mock.patch("orchestrator.runner.SNAPSHOT_IGNORED_MAX", 3):
            self.snap(clone)
        note = json.loads((self.logs / "snapshot.json").read_text(encoding="utf-8"))
        self.assertEqual((len(note["ignored"]), note["ignored_total"]), (3, 7))

    def test_an_ignored_file_whose_name_is_not_utf8_does_not_break_snapshot_json(self):
        (self.repo / ".gitignore").write_text("*.log\n")
        self.commit("ignore")
        clone = self.clone()
        try:
            (clone / os.fsdecode(b"bad\xff.log")).write_text("x\n")
        except OSError:
            self.skipTest("this file system refuses a name that is not UTF-8")
        self.snap(clone)
        note = json.loads((self.logs / "snapshot.json").read_text(encoding="utf-8"))
        self.assertEqual((note["ignored_total"], len(note["ignored"])), (1, 1))

    def test_a_timeout_of_the_ignored_listing_costs_only_the_list_not_the_work(self):
        real = runner.wgit

        def ls_files_times_out(repo, *args, **kwargs):
            if "ls-files" in args:
                raise runner.RunnerError("git ls-files -z --others --ignored: timed out after 900s")
            return real(repo, *args, **kwargs)

        clone = self.clone()
        (clone / "src" / "a.py").write_text("a = 2\n")
        with mock.patch.object(runner, "wgit", side_effect=ls_files_times_out):
            snapshot = self.snap(clone)
        self.assertEqual(git(self.repo, "show", f"{snapshot.tree}:src/a.py"), "a = 2")
        self.assertEqual((snapshot.ignored, snapshot.ignored_total), ([], 0))
        self.assertIn("timed out", snapshot.ignored_error)
        note = json.loads((self.logs / "snapshot.json").read_text(encoding="utf-8"))
        self.assertIn("timed out", note["ignored_error"])
        self.assertNotIn("ignored", note)

    def test_a_snapshot_reads_snap_bases_tree_once(self):
        real = runner.wgit
        reads = []

        def counting(repo, *args, **kwargs):
            if "ls-tree" in args and self.base in args:
                reads.append(args)
            return real(repo, *args, **kwargs)

        clone = self.clone()
        (clone / "README").write_text("changed\n")
        os.link(clone / "README", clone / "twin")  # a skipped path: the restore step has work to do
        with mock.patch.object(runner, "wgit", side_effect=counting):
            snapshot = self.snap(clone)
        self.assertEqual([path for path, _ in snapshot.skipped], ["README", "twin"])
        self.assertEqual(len(reads), 1)
        self.assertEqual(git(self.repo, "show", f"{snapshot.tree}:README"), git(self.repo, "show", f"{self.base}:README"))

    def test_a_tracked_dot_venture_under_an_ignore_rule_keeps_its_branch_version(self):
        (self.repo / ".gitignore").write_text(".venture/\n")
        (self.repo / ".venture").mkdir()
        (self.repo / ".venture" / "tracked.md").write_text("t\n")
        git(self.repo, "add", "-f", ".venture/tracked.md")
        self.commit("tracked notes under an ignore rule")
        self.assertIn(".venture/tracked.md", tree_paths(self.repo, self.base_tree))
        clone = self.clone()
        (clone / ".venture" / "brief.md").write_text("rule brief\n")
        (clone / ".venture" / "tracked.md").write_text("changed\n")
        snapshot = self.snap(clone)
        self.assertEqual(snapshot.tree, self.base_tree)

    def ignore_node_modules(self):
        (self.repo / ".gitignore").write_text("node_modules/\n")
        self.commit("ignore node_modules")

    def test_a_file_over_the_cap_in_an_ignored_dir_does_not_fail_the_snapshot(self):
        self.ignore_node_modules()
        clone = self.clone()
        (clone / "node_modules").mkdir()
        (clone / "node_modules" / "big.so").write_bytes(b"\0" * (2 * MIB))
        (clone / "src" / "a.py").write_text("a = 2\n")
        snapshot = self.snap(clone, max_file_mib=1)
        self.assertEqual([(path, "over the size cap" in reason) for path, reason in snapshot.skipped],
                         [("node_modules/big.so", True)])
        paths = tree_paths(self.repo, snapshot.tree)
        self.assertEqual(git(self.repo, "show", f"{snapshot.tree}:src/a.py"), "a = 2")  # the rest of the work is taken
        self.assertNotIn("node_modules/big.so", paths)
        self.assertEqual([p for p in paths if p.startswith("node_modules")], [])

    def test_a_fifo_or_a_hard_link_in_an_ignored_dir_does_not_fail_the_snapshot(self):
        self.ignore_node_modules()
        for kind in ("fifo", "hard link"):
            with self.subTest(kind):
                clone = self.clone()
                (clone / "node_modules").mkdir()
                if kind == "fifo":
                    os.mkfifo(clone / "node_modules" / "pipe")
                    expected = ["node_modules/pipe"]
                else:
                    (clone / "node_modules" / "one").write_text("x\n")
                    os.link(clone / "node_modules" / "one", clone / "node_modules" / "two")
                    expected = ["node_modules/one", "node_modules/two"]
                (clone / "src" / "a.py").write_text("a = 2\n")
                snapshot = self.snap(clone)
                self.assertEqual(sorted(path for path, _ in snapshot.skipped), expected)
                self.assertEqual(git(self.repo, "show", f"{snapshot.tree}:src/a.py"), "a = 2")
                self.assertEqual([p for p in tree_paths(self.repo, snapshot.tree) if p.startswith("node_modules")], [])

    def test_a_tracked_file_in_an_ignored_dir_over_the_cap_keeps_its_branch_version(self):
        self.ignore_node_modules()
        (self.repo / "node_modules").mkdir()
        (self.repo / "node_modules" / "big.so").write_bytes(b"base\n")
        git(self.repo, "add", "-f", "node_modules/big.so")
        self.commit("tracked under an ignore rule")
        base_entry = runner.tree_entries(self.repo, self.base_tree)["node_modules/big.so"]
        clone = self.clone()
        (clone / "node_modules" / "big.so").write_bytes(b"\1" * (2 * MIB))  # changed by the worker, over the cap
        (clone / "src" / "a.py").write_text("a = 2\n")
        snapshot = self.snap(clone, max_file_mib=1)
        self.assertEqual([path for path, _ in snapshot.skipped], ["node_modules/big.so"])
        entries = runner.tree_entries(self.repo, snapshot.tree)
        self.assertEqual(entries["node_modules/big.so"][:2], base_entry[:2])
        self.assertEqual(git(self.repo, "show", f"{snapshot.tree}:src/a.py"), "a = 2")

    def global_excludes_file(self, patterns):
        """A global gitconfig whose core.excludesFile names a file of `patterns`, in the environment until the test ends."""
        ignore = self.dir / "global_ignore"
        ignore.write_text(patterns)
        config = self.dir / "gitconfig"
        config.write_text(f"[core]\n  excludesFile = {ignore}\n")
        patcher = mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(config)})
        patcher.start()
        self.addCleanup(patcher.stop)
        runner._excludes.cache_clear()
        self.addCleanup(runner._excludes.cache_clear)

    def test_an_explicit_core_excludesfile_keeps_the_staged_files_and_reports_the_rest(self):
        self.global_excludes_file(".venture/\nCLAUDE.md\n*.log\n")
        clone = self.work_in_a_clone_with_notes()
        (clone / ".venture-staged").mkdir()
        (clone / ".venture-staged" / "CLAUDE.md").write_text("staged root\n")
        (clone / "docs").mkdir()
        (clone / "docs" / "CLAUDE.md").write_text("plain untracked\n")
        snapshot = self.snap(clone)
        self.assert_work_taken_and_notes_left_out(snapshot.tree)
        self.assertEqual(git(self.repo, "show", f"{snapshot.tree}:.venture-staged/CLAUDE.md"), "staged root")
        self.assertNotIn("docs/CLAUDE.md", tree_paths(self.repo, snapshot.tree))
        note = json.loads((self.logs / "snapshot.json").read_text(encoding="utf-8"))
        self.assertIn("docs/CLAUDE.md", note["ignored"])
        self.assertIn("docs/CLAUDE.md", snapshot.ignored)

    def test_staged_files_that_gitignore_or_info_exclude_ignore_are_still_taken(self):
        (self.repo / ".gitignore").write_text("*.md\n")
        self.commit("ignore md")
        (self.repo / ".git" / "info").mkdir(exist_ok=True)
        (self.repo / ".git" / "info" / "exclude").write_text("*.txt\n")
        clone = self.clone()
        (clone / ".venture-staged" / "dot-claude" / "docs").mkdir(parents=True)
        (clone / ".venture-staged" / "CLAUDE.md").write_text("by gitignore\n")
        (clone / ".venture-staged" / "dot-claude" / "docs" / "x.md").write_text("by gitignore too\n")
        (clone / ".venture-staged" / "notes.txt").write_text("by info/exclude\n")
        (clone / "plain.md").write_text("control\n")  # the rules do work outside .venture-staged/
        (clone / "plain.txt").write_text("control\n")
        tree = self.snap(clone).tree
        self.assertEqual(git(self.repo, "show", f"{tree}:.venture-staged/CLAUDE.md"), "by gitignore")
        self.assertEqual(git(self.repo, "show", f"{tree}:.venture-staged/dot-claude/docs/x.md"), "by gitignore too")
        self.assertEqual(git(self.repo, "show", f"{tree}:.venture-staged/notes.txt"), "by info/exclude")
        paths = tree_paths(self.repo, tree)
        self.assertNotIn("plain.md", paths)
        self.assertNotIn("plain.txt", paths)

    def test_a_gitignore_inside_the_staged_dir_does_not_keep_its_files_out(self):
        clone = self.clone()
        (clone / ".venture-staged" / "dot-claude" / "docs").mkdir(parents=True)
        (clone / ".venture-staged" / ".gitignore").write_text("*\n")
        (clone / ".venture-staged" / "CLAUDE.md").write_text("staged root\n")
        (clone / ".venture-staged" / "dot-claude" / "docs" / "x.md").write_text("staged doc\n")
        tree = self.snap(clone).tree
        self.assertEqual(git(self.repo, "show", f"{tree}:.venture-staged/CLAUDE.md"), "staged root")
        self.assertEqual(git(self.repo, "show", f"{tree}:.venture-staged/dot-claude/docs/x.md"), "staged doc")

    def test_dot_venture_that_is_a_link_or_a_file_under_an_ignore_rule_is_removed_not_followed(self):
        for rule in (".venture/\n", ".venture\n"):
            (self.repo / ".gitignore").write_text(rule)
            self.commit(f"ignore {rule.strip()}")
            for kind in ("link to a directory", "dangling link", "regular file"):
                with self.subTest(rule=rule.strip(), kind=kind):
                    clone = self.clone()
                    if kind == "link to a directory":
                        (clone / ".venture").symlink_to("src")  # relative, inside the tree: not followed, not removed through
                    elif kind == "dangling link":
                        (clone / ".venture").symlink_to("nowhere/at/all")
                    else:
                        (clone / ".venture").write_text("not a directory\n")
                    (clone / "src" / "a.py").write_text("a = 2\n")
                    (clone / "new.txt").write_text("n\n")
                    snapshot = self.snap(clone)
                    paths = tree_paths(self.repo, snapshot.tree)
                    self.assertEqual([p for p in paths if p.startswith(".venture")], [])
                    self.assertEqual(git(self.repo, "show", f"{snapshot.tree}:src/a.py"), "a = 2")  # src is intact
                    self.assertIn("new.txt", paths)

    def test_a_tracked_dot_venture_file_the_worker_deleted_comes_back_at_its_branch_version(self):
        (self.repo / ".venture").mkdir()
        (self.repo / ".venture" / "tracked.md").write_text("t\n")
        self.commit("tracked notes")
        for rule in ("", ".venture/\n"):
            with self.subTest(rule=rule):
                if rule:
                    (self.repo / ".gitignore").write_text(rule)
                    self.commit("ignore the notes")
                clone = self.clone()
                shutil.rmtree(clone / ".venture")
                (clone / "src" / "a.py").write_text("a = 2\n")
                snapshot = self.snap(clone)
                entries = runner.tree_entries(self.repo, snapshot.tree)
                self.assertEqual(entries[".venture/tracked.md"][:2],
                                 runner.tree_entries(self.repo, self.base_tree)[".venture/tracked.md"][:2])
                self.assertEqual(git(self.repo, "show", f"{snapshot.tree}:src/a.py"), "a = 2")

    def test_dot_venture_that_cannot_be_removed_from_the_copy_keeps_the_files_for_a_human(self):
        real = runner._rmtree

        def leaves_the_notes(path):
            if Path(path).name != runner.METADATA_DIR:
                real(path)  # the copy itself still goes the usual way

        def fails_on_the_notes(path):
            if Path(path).name == runner.METADATA_DIR:
                raise OSError(errno.EBUSY, "Device or resource busy")
            real(path)

        for name, replacement in (("it stays", leaves_the_notes), ("it raises", fails_on_the_notes)):
            with self.subTest(name):
                clone = self.work_in_a_clone_with_notes()
                (clone / "work.txt").write_text("precious\n")
                with mock.patch("orchestrator.runner._rmtree", side_effect=replacement):
                    with self.assertRaises(runner.TakeError) as caught:
                        self.snap(clone)
                self.assertEqual(caught.exception.kept, self.logs / "snap")
                self.assertIn("could not be removed", str(caught.exception))
                self.assertEqual((caught.exception.kept / "work.txt").read_text(), "precious\n")
                real(caught.exception.kept)

    def test_git_ls_files_failing_costs_the_list_of_ignored_paths_and_not_the_work(self):
        (self.repo / ".gitignore").write_text("*.log\n")
        self.commit("ignore")
        clone = self.work_in_a_clone_with_notes()
        real = runner.wgit

        def ls_files_fails(repo, *args, **kwargs):
            if "ls-files" in args:
                return subprocess.CompletedProcess(args, 128, stdout=b"", stderr=b"boom")
            return real(repo, *args, **kwargs)

        with mock.patch.object(runner, "wgit", side_effect=ls_files_fails):
            snapshot = self.snap(clone)
        self.assert_work_taken_and_notes_left_out(snapshot.tree)
        self.assertIn("boom", snapshot.ignored_error)
        self.assertEqual((snapshot.ignored, snapshot.ignored_total), ([], 0))
        note = json.loads((self.logs / "snapshot.json").read_text(encoding="utf-8"))
        self.assertIn("boom", note["ignored_error"])
        self.assertNotIn("ignored", note)  # an empty list would claim that nothing was ignored
        self.assertNotIn("ignored_total", note)
        self.assertEqual(note["tree"], snapshot.tree)

    def test_a_skipped_name_that_is_not_utf8_does_not_break_snapshot_json(self):
        name = os.fsdecode(b"bad\xff.bin")
        for kind in ("fifo", "over the cap"):
            with self.subTest(kind):
                clone = self.clone()
                try:
                    if kind == "fifo":
                        os.mkfifo(clone / name)
                    else:
                        (clone / name).write_bytes(b"\0" * (2 * MIB))
                except OSError:
                    self.skipTest("this file system refuses a name that is not UTF-8")
                (clone / "src" / "a.py").write_text("a = 2\n")
                snapshot = self.snap(clone, max_file_mib=1)
                self.assertEqual([path for path, _ in snapshot.skipped], [name])
                self.assertEqual(git(self.repo, "show", f"{snapshot.tree}:src/a.py"), "a = 2")
                note = json.loads((self.logs / "snapshot.json").read_text(encoding="utf-8"))
                self.assertEqual([path for path, _ in note["skipped"]], ["bad\\xff.bin"])  # a backslash escape in the text

    def test_printable_escapes_what_utf8_cannot_hold_and_leaves_the_rest(self):
        self.assertEqual(runner._printable("plain"), "plain")
        self.assertEqual(runner._printable("café/漢"), "café/漢")
        self.assertEqual(runner._printable(os.fsdecode(b"bad\xff")), "bad\\xff")
        lone = runner._printable("a\ud800b")  # a surrogate that no byte of a name gives
        self.assertEqual(lone, "a\\ud800b")
        lone.encode("utf-8")

    def stage(self, name, files):
        worktree = self.dir / name
        for rel, text in files.items():
            (worktree / ".venture-staged" / rel).parent.mkdir(parents=True, exist_ok=True)
            (worktree / ".venture-staged" / rel).write_text(text)
        return worktree

    def test_save_staged_keeps_the_fuller_copy_and_a_superset_refreshes_it(self):
        log_dir = self.dir / "keep-logs"
        log_dir.mkdir()
        full = self.stage("wt-a", {"CLAUDE.md": "root\n", "b.md": "old b\n"})
        copy = runner.save_staged(full, log_dir)
        self.assertEqual(copy, log_dir / "venture-staged")
        truncated = self.stage("wt-b", {"b.md": "new b\n"})  # an intake that lost CLAUDE.md
        self.assertEqual(runner.save_staged(truncated, log_dir), copy)
        self.assertEqual((copy / "CLAUDE.md").read_text(), "root\n")
        self.assertEqual((copy / "b.md").read_text(), "old b\n")  # the fuller copy is untouched
        superset = self.stage("wt-c", {"CLAUDE.md": "root\n", "b.md": "newer b\n", "c.md": "c\n"})
        self.assertEqual(runner.save_staged(superset, log_dir), copy)
        self.assertEqual((copy / "c.md").read_text(), "c\n")
        self.assertEqual((copy / "b.md").read_text(), "newer b\n")


# --- what the tree may hold --------------------------------------------------------------------------------------------

class TreeCheckTest(RepoBase):
    def refused(self, clone):
        with self.assertRaises(runner.TakeError) as caught:
            self.snap(clone)
        self.assertIsNotNone(caught.exception.tree, "a refused snapshot reports its tree id")
        self.assertIsNone(caught.exception.kept)
        self.assertFalse((self.logs / "snap").exists())
        return str(caught.exception)

    def test_an_absolute_symlink_is_refused_with_the_tree_id(self):
        clone = self.clone()
        (clone / "docs").symlink_to("/root/.ssh")
        self.assertIn("is a symlink to '/root/.ssh': its target is absolute", self.refused(clone))

    def test_a_refusal_names_a_path_that_is_not_utf8_in_text_that_utf8_can_hold(self):
        clone = self.clone()
        try:
            (clone / os.fsdecode(b"bad\xff")).symlink_to("/etc")
        except OSError:
            self.skipTest("this file system refuses a name that is not UTF-8")
        message = self.refused(clone)
        self.assertIn("bad\\xff is a symlink to '/etc': its target is absolute", message)
        message.encode("utf-8")  # a lone surrogate would raise here

    def test_a_link_problem_through_a_name_that_is_not_utf8_is_printable(self):
        bad = os.fsdecode(b"bad\xff")
        problem = runner._link_problem("l", {"l": bad, bad: "/etc"})
        self.assertEqual(problem, "it goes through bad\\xff, whose target is absolute")

    def test_an_embedded_repository_with_a_name_that_is_not_utf8_is_refused_in_printable_text(self):
        name = os.fsdecode(b"emb\xff")
        git(self.repo, "update-index", "--add", "--cacheinfo", f"160000,{self.base},{name}")
        tree = git(self.repo, "write-tree")
        git(self.repo, "reset", "-q")
        problem = runner.snapshot_problem(self.repo, tree, self.base)
        self.assertIn("emb\\xff is an embedded repository", problem)
        problem.encode("utf-8")

    def test_a_symlink_that_leaves_the_tree_is_refused(self):
        clone = self.clone()
        (clone / "src" / "up").symlink_to("../../x")
        self.assertIn("leaves the tree", self.refused(clone))

    def test_chained_in_tree_links_cannot_walk_out(self):
        clone = self.clone()
        (clone / "a").mkdir()
        (clone / "a" / "up").symlink_to("..")  # resolves to the root: fine on its own
        (clone / "a" / "up2").symlink_to("up/..")  # a/up2 -> a/up/.. -> root/.. : the textual check misses it
        self.assertIn("a/up2", self.refused(clone))

    def test_a_chain_through_many_links_to_dot_git_is_refused(self):
        clone = self.clone()
        (clone / "x").symlink_to(".git")
        self.assertIn(".git", self.refused(clone))
        shutil.rmtree(self.logs, ignore_errors=True)
        clone = self.clone()
        (clone / "l1").symlink_to("l2")
        (clone / "l2").symlink_to("sub/.GIT/config")
        self.assertIn(".git", self.refused(clone))

    def test_a_link_chain_longer_than_the_limit_is_refused(self):
        clone = self.clone()
        for number in range(runner.LINK_HOPS_MAX + 2):
            (clone / f"c{number}").symlink_to(f"c{number + 1}")
        self.assertIn("links in a chain", self.refused(clone))

    def test_a_link_inside_the_tree_is_fine_and_so_is_a_link_the_branch_already_had(self):
        (self.repo / "old").symlink_to("../elsewhere")  # the branch's own, however odd: not new, not judged
        self.commit("old link")
        clone = self.clone()
        (clone / "ok").symlink_to("src/a.py")
        (clone / "src" / "rel").symlink_to("a.py")
        snapshot = self.snap(clone)
        entries = runner.tree_entries(self.repo, snapshot.tree)
        self.assertEqual((entries["ok"][0], entries["src/rel"][0], entries["old"][0]), ("120000",) * 3)

    def test_a_gitlink_the_base_does_not_have_is_refused(self):
        git(self.repo, "update-index", "--add", "--cacheinfo", f"160000,{self.base},embedded")
        tree = git(self.repo, "write-tree")
        git(self.repo, "reset", "-q")
        problem = runner.snapshot_problem(self.repo, tree, self.base)
        self.assertIn("embedded is an embedded repository", problem)

    def test_a_gitlink_the_base_has_is_not_a_problem(self):
        git(self.repo, "update-index", "--add", "--cacheinfo", f"160000,{self.base},sub")
        git(self.repo, "commit", "-qm", "gitlink")
        head = git(self.repo, "rev-parse", "HEAD")
        self.assertIsNone(runner.snapshot_problem(self.repo, head, head))

    def test_link_problem_resolves_inside_the_tree_itself(self):
        links = {"d/a": "../b", "b": "c", "c": "d", "e": "d/a/../..", "f": "/abs"}
        self.assertIsNone(runner._link_problem("d/a", links))
        self.assertEqual(runner._link_problem("e", links), "its target leaves the tree")  # e -> d/a -> b ... root/..
        self.assertEqual(runner._link_problem("f", links), "its target is absolute")


# --- the intake -------------------------------------------------------------------------------------------------------

class IntakeTest(RepoBase):
    def setUp(self):
        super().setUp()
        git(self.repo, "branch", BRANCH)
        self.intake = self.dir / "wt" / "intake"

    def test_the_files_come_back_as_uncommitted_changes_against_the_branch_head(self):
        clone = self.clone()
        (clone / "README").unlink()
        (clone / "src" / "a.py").write_text("a = 2\n")
        (clone / "new.txt").write_text("n\n")
        snapshot = self.snap(clone)
        runner.install_intake(self.repo, self.intake, BRANCH, snapshot.tree)
        self.assertEqual(git(self.intake, "rev-parse", "HEAD"), self.base)
        status = subprocess.run(["git", "-C", str(self.intake), "status", "--porcelain"], capture_output=True,
                                text=True, check=True).stdout.splitlines()  # not git(): it strips the first space
        self.assertEqual(sorted(status), [" D README", " M src/a.py", "?? new.txt"])
        self.assertTrue(os.access(self.intake / "run.sh", os.X_OK))
        self.assertEqual(git(self.repo, "worktree", "list", "--porcelain").count("worktree "), 2)

    def test_an_idle_worker_leaves_a_clean_intake(self):
        runner.install_intake(self.repo, self.intake, BRANCH, self.snap(self.clone()).tree)
        self.assertEqual(git(self.intake, "status", "--porcelain"), "")
        self.assertIsNone(runner.intake_problem(self.intake))

    def test_a_dirty_intake_is_a_problem_and_an_existing_one_is_reused(self):
        runner.install_intake(self.repo, self.intake, BRANCH, self.base_tree)
        (self.intake / "x").write_text("x\n")
        self.assertIn("is not clean", runner.intake_problem(self.intake))
        (self.intake / "x").unlink()
        clone = self.clone()
        (clone / "more.txt").write_text("m\n")
        runner.install_intake(self.repo, self.intake, BRANCH, self.snap(clone).tree, existing=True)
        self.assertEqual(git(self.intake, "status", "--porcelain"), "?? more.txt")

    def test_the_orchestrators_checkout_does_not_write_through_a_link_the_worker_planted(self):
        outside = self.dir / "outside"
        outside.mkdir()
        clone = self.clone()
        (clone / "docs").mkdir()
        (clone / "docs" / "authorized_keys").write_text("evil\n")
        snapshot = self.snap(clone)
        # the branch head itself holds `docs` as a link out: the checkout must not write beyond it
        (self.repo / "docs").symlink_to(outside)
        self.commit("docs link")
        git(self.repo, "branch", "-f", BRANCH, "HEAD")
        runner.install_intake(self.repo, self.intake, BRANCH, snapshot.tree)
        self.assertEqual(list(outside.iterdir()), [])
        self.assertFalse((self.intake / "docs").is_symlink())

    def test_the_rebase_hint_is_three_lstat_calls_on_the_clone(self):
        clone = self.clone()
        self.assertFalse(runner.rebase_unfinished(clone))
        (clone / ".git" / "rebase-merge").mkdir()
        self.assertTrue(runner.rebase_unfinished(clone))


# --- run_task: the whole path ---------------------------------------------------------------------------------------------

class WorkerRemovalTest(TmpBase):
    def test_rmtree_removes_a_tree_of_unreadable_directories_and_does_not_follow_links(self):
        outside = self.dir / "outside"
        outside.mkdir()
        (outside / "keep").write_text("k\n")
        tree = self.dir / "tree"
        (tree / "d").mkdir(parents=True)
        (tree / "d" / "f").write_text("f\n")
        (tree / "link").symlink_to(outside)
        (tree / "d").chmod(0o500)
        runner._rmtree(tree)
        self.assertFalse(tree.exists())
        self.assertEqual((outside / "keep").read_text(), "k\n")

    def test_the_handler_works_through_either_rmtree_keyword(self):
        """C16: `onexc` (3.12+) and `onerror` (older) give the same handler the same exception, whatever Python runs."""
        real = shutil.rmtree
        for onexc in (True, False):
            with self.subTest(onexc=onexc):
                tree = self.dir / f"tree-{onexc}"
                (tree / "d").mkdir(parents=True)
                (tree / "d" / "f").write_text("f\n")
                (tree / "d").chmod(0o500)
                seen = []

                def fake(path, ignore_errors=False, onerror=None, onexc=None):
                    if ignore_errors:
                        return real(path, ignore_errors=True)
                    seen.append("onexc" if onexc else "onerror")
                    error = PermissionError(errno.EACCES, "denied")
                    if onexc:
                        onexc(os.unlink, str(tree / "d" / "f"), error)
                    else:
                        onerror(os.unlink, str(tree / "d" / "f"), (PermissionError, error, None))
                    self.assertEqual((tree / "d").stat().st_mode & 0o777, 0o700)  # the handler fixed the directory

                with mock.patch.object(runner, "RMTREE_ONEXC", onexc), mock.patch.object(runner.shutil, "rmtree", fake):
                    runner._rmtree(tree)
                self.assertEqual(seen, ["onexc" if onexc else "onerror"])
                self.assertFalse(tree.exists())


# --- the merge helpers that read worker content ------------------------------------------------------------------------

class DiffIdTest(RepoBase):
    def test_a_textconv_driver_of_the_operators_config_cannot_make_two_contents_equal(self):
        from orchestrator import merge
        (self.repo / ".gitattributes").write_text("*.txt diff=strip\n")
        self.commit("attrs")
        for name, text in (("a", "ax\n"), ("b", "a\n")):  # one converter output ("a"), two different contents
            git(self.repo, "checkout", "-q", "-B", name, "main")
            (self.repo / "f.txt").write_text(text)
            git(self.repo, "add", "-A")
            git(self.repo, "commit", "-qm", name)
        git(self.repo, "checkout", "-q", "main")
        global_config = self.dir / "gitconfig"
        global_config.write_text('[diff "strip"]\n  textconv = tr -d x\n')
        with mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(global_config)}):
            self.assertNotEqual(merge._diff_id(self.repo, "main", "a"), merge._diff_id(self.repo, "main", "b"))

    def test_the_branch_paths_are_read_under_the_scrubbed_environment(self):
        from orchestrator import merge
        git(self.repo, "checkout", "-q", "-b", "x")
        (self.repo / "neue Datei é.txt").write_text("n\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "x")
        git(self.repo, "update-ref", "refs/remotes/origin/main", "main")
        git(self.repo, "update-ref", "refs/remotes/origin/x", "x")
        with mock.patch.object(runner, "wgit", wraps=runner.wgit) as spy:
            self.assertEqual(merge._branch_paths(self.repo, "x"), ["neue Datei é.txt"])
        spy.assert_called_once()


# --- the clones map ------------------------------------------------------------------------------------------------------

class ClonesMapTest(RepoBase):
    def entries(self):
        return lead._load_clones()

    def test_a_clone_is_registered_and_its_branch_is_in_use(self):
        clone = self.clone()
        lead.register_clone(clone, self.repo, BRANCH, "VEN-1")
        entry = self.entries()[str(clone.resolve())]
        self.assertEqual((entry["branch"], entry["ref"], entry["pid"], entry["kept"]),
                         (BRANCH, "VEN-1", os.getpid(), False))
        self.assertIn(BRANCH, lead.clone_branches(self.repo))
        self.assertIn(BRANCH, lead._worktree_branches(self.repo))
        self.assertEqual(lead.clone_branches(self.dir), set())  # another repo

    def test_release_removes_the_clone_and_its_entry(self):
        clone = self.clone()
        lead.register_clone(clone, self.repo, BRANCH, "VEN-1")
        lead.release_clone(clone)
        self.assertFalse(clone.exists())
        self.assertEqual(self.entries(), {})
        self.assertEqual(lead._worktree_branches(self.repo), {"main"})

    def test_an_entry_whose_process_is_gone_is_removed_with_its_clone(self):
        clone = self.clone()
        lead.register_clone(clone, self.repo, BRANCH, "VEN-1")
        clones = self.entries()
        clones[str(clone.resolve())].update(pid=2 ** 22 + 12345, pid_start="1")
        lead._write_json(lead.clones_path(), clones)
        self.assertEqual(lead.clone_branches(self.repo), set())
        self.assertFalse(clone.exists())
        self.assertEqual(self.entries(), {})

    def test_a_reused_pid_with_another_start_time_counts_as_gone(self):
        clone = self.clone()
        lead.register_clone(clone, self.repo, BRANCH, "VEN-1")
        clones = self.entries()
        clones[str(clone.resolve())]["pid_start"] = "not-the-start-time-of-this-process"
        lead._write_json(lead.clones_path(), clones)
        if lead._proc_start(os.getpid()) is None:
            self.skipTest("this host cannot tell a process's start time")
        self.assertEqual(lead.clone_branches(self.repo), set())
        self.assertFalse(clone.exists())

    def test_a_clone_of_a_task_still_in_the_registry_is_left_to_finish(self):
        clone = self.clone()
        lead.register_clone(clone, self.repo, BRANCH, "VEN-1")
        clones = self.entries()
        clones[str(clone.resolve())].update(pid=2 ** 22 + 12345, pid_start=None)
        lead._write_json(lead.clones_path(), clones)
        lead.update_worker("VEN-1", repo=str(self.repo), branch=BRANCH)
        self.assertEqual(lead.clone_branches(self.repo), {BRANCH})
        self.assertTrue(clone.exists())

    def test_a_kept_directory_is_never_cleaned_and_makes_no_branch_busy(self):
        clone = self.clone()
        kept = self.dir / "kept"
        kept.mkdir()
        (kept / "work.txt").write_text("precious\n")
        lead.register_clone(clone, self.repo, BRANCH, "VEN-1")
        lead.release_clone(clone, kept=kept)
        entry = self.entries()[str(kept.resolve())]
        self.assertTrue(entry["kept"])
        clones = self.entries()
        clones[str(kept.resolve())].update(pid=2 ** 22 + 12345, pid_start="1")
        lead._write_json(lead.clones_path(), clones)
        self.assertEqual(lead.clone_branches(self.repo), set())
        self.assertEqual((kept / "work.txt").read_text(), "precious\n")
        self.assertIn(str(kept.resolve()), self.entries())


if __name__ == "__main__":
    unittest.main()
