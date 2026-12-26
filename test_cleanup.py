from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import cleanup

FAKE_HERDR = """#!{python}
import fcntl, json, subprocess, sys
from pathlib import Path
state = Path({state!r})
lock = open(f"{{state}}.lock", "w")
fcntl.flock(lock, fcntl.LOCK_EX)
data = json.loads(state.read_text())
args = sys.argv[1:]
data["calls"].append(args)
out = {{}}
if args[:2] == ["pane", "get"]:
    out = {{"pane": data["panes"][args[2]]}}
elif args[:2] == ["pane", "list"]:
    out = {{"panes": list(data["panes"].values())}}
elif args[:2] == ["pane", "process-info"]:
    out = {{"process_info": {{"foreground_process_group_id": data["agent_pid"]}}}}
elif args[:2] == ["pane", "close"]:
    del data["panes"][args[2]]
    data["panes"].update(data.pop("opened_meanwhile", {{}}))
    for path in data["deleted_on_exit"]:
        subprocess.run(["rm", "-rf", path])
elif args[:2] == ["tab", "create"]:
    out = {{"root_pane": {{"pane_id": "new"}}}}
state.write_text(json.dumps(data))
print(json.dumps({{"result": out}}))
"""
CHAT = "11111111-2222-3333-4444-555555555555"
EARLIER, LATER = "2000-01-01T00:00:00.000Z", "2100-01-01T00:00:00.000Z"
OTHER = "99999999-2222-3333-4444-555555555555"


class CleanupTest(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name).resolve()
        self.state = self.home / "herdr.json"
        fake = self.home / "herdr"
        fake.write_text(FAKE_HERDR.format(python=sys.executable, state=str(self.state)))
        fake.chmod(0o755)
        self.state.write_text(json.dumps({"calls": [], "panes": {}, "deleted_on_exit": [], "agent_pid": 2**31 - 1}))
        environment = {"HERDR_BIN_PATH": str(fake), "HERDR_PLUGIN_STATE_DIR": str(self.home / "state"),
                       "HOME": str(self.home), "XDG_DATA_HOME": "", "GIT_CONFIG_GLOBAL": "/dev/null",
                       "CLAUDE_CONFIG_DIR": "", "CODEX_HOME": ""}
        for patch in (mock.patch.dict(os.environ, environment), mock.patch.object(cleanup, "HOME", self.home),
                      mock.patch("time.sleep")):
            patch.start()
            self.addCleanup(patch.stop)
        self.started = time.time() - 1
        self.repo = self.home / "repo"
        self.git("init", "-qb", "main", str(self.repo), at=self.home)
        self.git("commit", "-q", "--allow-empty", "-m", "first")
        self.git("update-ref", "refs/remotes/origin/HEAD", "main")
        self.tree = self.home / "feature"
        self.git("worktree", "add", "-q", str(self.tree), "-b", "feature")
        (self.tree / "unsaved.txt").write_text("not committed")

    def git(self, *args: str, at: Path | None = None) -> str:
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(at or self.repo), *args],
                              check=True, capture_output=True, text=True).stdout

    def pane(self, pane_id: str, chat: str, cwd: Path, command: str = "", edits: str = "",
             at: str = "") -> Path:
        transcript = self.home / f".claude/projects/project/{chat}.jsonl"
        transcript.parent.mkdir(parents=True, exist_ok=True)
        tool = {"type": "tool_use", "name": "Bash", "input": {"command": command}}
        edit = {"type": "tool_use", "name": "Edit", "input": {"file_path": edits}}
        transcript.write_text(json.dumps({"timestamp": at or datetime.fromtimestamp(self.started, timezone.utc).isoformat(), "cwd": str(cwd), "message": {"content": [tool, edit]}},
                                         ensure_ascii=False) + "\n")
        data = json.loads(self.state.read_text())
        data["panes"][pane_id] = {"pane_id": pane_id, "cwd": str(cwd), "foreground_cwd": str(cwd), "label": "my/task",
                                  "agent_session": {"agent": "claude", "kind": "id", "value": chat}}
        self.state.write_text(json.dumps(data))
        return transcript

    def calls(self, *start: str) -> list[list[str]]:
        return [c for c in json.loads(self.state.read_text())["calls"] if c[: len(start)] == list(start)]

    def bundles(self) -> list[Path]:
        return sorted(cleanup.trash().iterdir())

    def empty_trash(self) -> None:
        subprocess.run(["rm", "-rf", str(cleanup.trash())], check=True)

    def test_close_then_restore_brings_everything_back(self) -> None:
        nested = self.tree / ".wt/nested"
        self.git("worktree", "add", "-q", str(nested), "-b", "nested")
        self.git("worktree", "lock", "--reason", "claude session x (pid 2147483647)", str(self.tree))
        transcript = self.pane("p", CHAT, self.tree)
        chat = transcript.read_text()
        cleanup.close("p")
        self.assertFalse(self.tree.exists() or transcript.exists())
        self.assertEqual(len(self.bundles()), 1)
        self.git("worktree", "prune")
        cleanup.restore()
        self.assertEqual((self.tree / "unsaved.txt").read_text(), "not committed")
        self.assertEqual(transcript.read_text(), chat)
        self.assertEqual(self.git("branch", "--show-current", at=nested).strip(), "nested")
        self.assertNotIn("locked", self.git("worktree", "list", "--porcelain"))
        self.assertEqual(self.bundles(), [])
        self.assertEqual(self.calls("pane", "run"), [["pane", "run", "new", f"claude --resume {CHAT}"]])
        self.assertIn(str(self.tree), self.calls("tab", "create")[0])

    def test_worktrees_the_chat_created_go_too_but_never_the_main_checkout(self) -> None:
        self.pane("p", CHAT, self.repo, "git worktree add ../feature -b feature")
        cleanup.close("p")
        self.assertFalse(self.tree.exists())
        self.assertTrue((self.repo / ".git").is_dir())

    def test_a_worktree_in_use_is_kept(self) -> None:
        def open_pane() -> None:
            self.pane("other", OTHER, self.tree)

        def used_by_other_chat() -> None:
            self.pane("other", OTHER, self.home, f"ls {self.tree}")

        def edited_by_other_chat() -> None:
            self.pane("other", OTHER, self.repo, edits=str(self.tree / "a.py"))

        def used_from_home() -> None:
            self.pane("other", OTHER, self.repo, "cd ~/feature && ls")

        def used_from_home_variable() -> None:
            self.pane("other", OTHER, self.repo, 'cd "$HOME/feature" && make')

        def edited_through_a_link() -> None:
            (self.home / "code").symlink_to(self.home)
            self.pane("other", OTHER, self.repo, edits=str(self.home / "code/feature/a.py"))

        def entered_through_a_link() -> None:
            (self.home / "code").symlink_to(self.home)
            self.pane("other", OTHER, self.repo, "cd ~/code/feature && make")

        def used_after_moving_home() -> None:
            self.pane("other", OTHER, self.repo, "cd ~ && cat feature/a.py")

        def used_after_two_moves() -> None:
            self.pane("other", OTHER, self.repo, "cd ~ && cd feature && make")

        def used_by_its_bare_name() -> None:
            self.pane("other", OTHER, self.repo, "cd .. && git -C feature status")

        def has_submodules() -> None:
            (self.repo / ".git/worktrees/feature/modules/lib").mkdir(parents=True)

        def has_a_clone_inside() -> None:
            self.git("init", "-q", str(self.tree / "work/other"))

        def has_a_bare_clone_inside() -> None:
            self.git("init", "-q", "--bare", str(self.tree / "other.git"))

        def locked() -> None:
            self.git("worktree", "lock", str(self.tree))

        def locked_by_another_claude() -> None:
            self.git("worktree", "lock", "--reason", f"claude session y (pid {os.getpid()})", str(self.tree))

        def nested_in_use() -> None:
            self.git("worktree", "add", "-q", str(self.tree / "nested"), "-b", "nested")
            self.git("worktree", "lock", str(self.tree / "nested"))

        def program_running() -> None:
            program = subprocess.Popen(["sleep", "60"], cwd=self.tree)
            self.addCleanup(program.wait)
            self.addCleanup(program.kill)

        for number, prepare in enumerate((open_pane, used_by_other_chat, edited_by_other_chat, used_from_home, used_from_home_variable,
                                             edited_through_a_link, entered_through_a_link, used_after_moving_home, used_after_two_moves, used_by_its_bare_name, has_submodules, has_a_clone_inside,
                                             has_a_bare_clone_inside,
                                             locked, locked_by_another_claude, nested_in_use, program_running)):
            with self.subTest(prepare.__name__), mock.patch("time.time", side_effect=range(0, 10**6, 20)):
                if number:
                    self.tearDownCase()
                transcript = self.pane("p", CHAT, self.tree)
                prepare()
                cleanup.close("p")
                self.assertTrue((self.tree / "unsaved.txt").exists())
                self.assertFalse(transcript.exists())

    def tearDownCase(self) -> None:
        self.doCleanups()
        self.setUp()

    def test_emptying_the_trash_clears_git_and_keeps_unmerged_work(self) -> None:
        for branch, merged in (("feature", True), ("unmerged", False)):
            with self.subTest(branch):
                if not merged:
                    self.git("worktree", "add", "-q", str(self.tree), "-b", branch)
                    self.git("commit", "-q", "--allow-empty", "-m", "work", at=self.tree)
                self.pane("p", CHAT, self.tree)
                cleanup.close("p")
                self.empty_trash()
                cleanup.restore()
                self.assertNotIn(str(self.tree), self.git("worktree", "list"))
                self.assertEqual(branch in self.git("branch"), not merged)

    def test_the_message_names_every_worktree_that_stayed(self) -> None:
        self.git("worktree", "add", "-q", str(self.tree / "nested"), "-b", "nested")
        self.git("worktree", "lock", str(self.tree / "nested"))
        self.pane("p", CHAT, self.tree)
        cleanup.close("p")
        body = self.calls("notification")[-1][4]
        self.assertIn("Kept nested: it is locked in Git", body)
        self.assertIn("Kept feature: nested is inside it", body)

    def test_quoted_and_relative_worktree_paths_are_found(self) -> None:
        (self.home / "my repo").mkdir()
        for command in (f'echo "\u2028"; git worktree add "{self.tree}" -b feature', 'git worktree add -b "feature" ../feature',
                        f'cd "{self.home}" && git -C repo worktree add ../feature',
                        f'git -C "{self.home}/my repo" worktree add ../feature',
                        'cd ~ && cd repo && git worktree add ../feature',
                        'git -C ~/repo --no-pager worktree add ../feature', '(cd ~/repo && git -c a.b=c --no-pager worktree add ../feature)', 'git worktree add "$HOME/feature"', "cd $HOME && git -C ${HOME}/repo worktree add ../feature",
                        "git worktree add \\\n  ../feature"):
            with self.subTest(command):
                self.pane("p", CHAT, self.repo, command)
                cleanup.close("p")
                self.assertFalse(self.tree.exists())
                cleanup.restore()

    def test_codex_round_trip(self) -> None:
        self.pane("p", CHAT, self.repo).unlink()
        data = json.loads(self.state.read_text())
        data["panes"]["p"]["agent_session"]["agent"] = "codex"
        self.state.write_text(json.dumps(data))
        transcript = self.home / f".codex/sessions/2026/12/25/rollout-2026-12-25T10-00-00-{CHAT}.jsonl"
        transcript.parent.mkdir(parents=True)
        elsewhere = self.home / "deep/elsewhere"
        elsewhere.mkdir(parents=True)
        call = {"type": "custom_tool_call", "input": 'exec({cmd:"git worktree add -b feature ../feature",workdir:"../../repo"})'}
        transcript.write_text("".join(json.dumps({"timestamp": datetime.fromtimestamp(self.started, timezone.utc).isoformat(), "payload": p}) + "\n" for p in ({"cwd": str(elsewhere)}, call)))
        cleanup.close("p")
        self.assertFalse(self.tree.exists() or transcript.exists())
        cleanup.restore()
        self.assertTrue(self.tree.exists() and transcript.exists())
        self.assertEqual(self.calls("pane", "run"), [["pane", "run", "new", f"codex resume {CHAT}"]])

    def test_worktree_of_a_bare_repository(self) -> None:
        bare, tree = self.home / "bare.git", self.home / "from-bare"
        self.git("clone", "-q", "--bare", str(self.repo), str(bare))
        self.git("worktree", "add", "-q", str(tree), "-b", "other", at=bare)
        self.pane("p", CHAT, tree)
        cleanup.close("p")
        self.assertFalse(tree.exists())
        cleanup.restore()
        self.assertEqual(self.git("branch", "--show-current", at=tree).strip(), "other")

    def test_emptying_the_trash_keeps_commits_without_a_branch(self) -> None:
        self.git("checkout", "-q", "--detach", at=self.tree)
        self.git("commit", "-q", "--allow-empty", "-m", "work", at=self.tree)
        commit = self.git("rev-parse", "HEAD", at=self.tree).strip()
        self.pane("p", CHAT, self.tree)
        cleanup.close("p")
        self.empty_trash()
        cleanup.restore()
        self.assertIn(commit, self.git("for-each-ref", "refs/herdr-cleanup"))

    def test_files_the_agent_deletes_on_exit_do_not_stop_the_cleanup(self) -> None:
        transcript = self.pane("p", CHAT, self.tree)
        history = self.home / ".claude/file-history" / CHAT
        history.mkdir(parents=True)
        data = json.loads(self.state.read_text())
        data["deleted_on_exit"] = [str(history), str(self.tree)]
        self.state.write_text(json.dumps(data))
        cleanup.close("p")
        self.assertFalse(transcript.exists())
        self.assertEqual(len(self.bundles()), 1)

    def test_restore_survives_a_file_the_desktop_left_in_the_folder(self) -> None:
        for leftover, stays in ((".DS_Store", 0), ("mine.txt", 1)):
            with self.subTest(leftover):
                self.pane("p", CHAT, self.tree)
                cleanup.close("p")
                (self.bundles()[0] / leftover).write_text("x")
                cleanup.restore()
                self.assertNotIn("locked", self.git("worktree", "list", "--porcelain"))
                self.assertEqual(len(self.bundles()), stays)

    def test_two_keys_at_once_take_turns(self) -> None:
        self.pane("p", CHAT, self.tree)
        move = cleanup.move
        turns: list[bool] = []

        def check_then_move(pairs: list[tuple[Path, Path]]) -> None:
            with (self.home / "state/lock").open("w") as file:
                try:
                    fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    turns.append(False)
                except BlockingIOError:
                    turns.append(True)
            move(pairs)

        blocker = cleanup.blocker

        def check_then_look(tree: cleanup.Worktree, others: list[dict[str, object]],
                            used: dict[str, set[Path]], processes: list[tuple[str, Path]]) -> str:
            check_then_move([])
            return blocker(tree, others, used, processes)

        with mock.patch.object(cleanup, "move", check_then_move), \
                mock.patch.object(cleanup, "blocker", check_then_look):
            cleanup.close("p")
            cleanup.restore()
        self.assertEqual(turns, [True, True, True])

    def test_a_worktree_made_before_or_long_after_the_command_is_not_the_chats(self) -> None:
        for at in (LATER, EARLIER):
            with self.subTest(at):
                self.pane("p", CHAT, self.repo, "git worktree add ../feature", at=at)
                cleanup.close("p")
                self.assertTrue(self.tree.exists())
                cleanup.restore()

    def test_worktrees_claude_makes_for_its_helpers_go_too(self) -> None:
        tree = self.repo / ".claude/worktrees/agent-1"
        self.git("worktree", "add", "-q", str(tree), "-b", "helper")
        self.git("worktree", "lock", "--reason", "claude agent agent-1 (pid 2147483647)", str(tree))
        transcript = self.pane("p", CHAT, tree / "src", at=datetime.now(timezone.utc).isoformat())
        helper = transcript.with_suffix("") / "subagents/agent-1.jsonl"
        helper.parent.mkdir(parents=True)
        transcript.rename(helper)
        self.pane("p", CHAT, self.repo)
        cleanup.close("p")
        self.assertFalse(tree.exists())

    def test_an_old_session_never_touches_a_newer_worktree_in_the_same_place(self) -> None:
        self.pane("p", CHAT, self.tree)
        cleanup.close("p")
        self.empty_trash()
        self.git("worktree", "add", "-q", "-f", "-f", str(self.tree), "feature")
        self.pane("p", OTHER, self.tree)
        cleanup.close("p")
        cleanup.restore()
        self.assertEqual(self.git("branch", "--show-current", at=self.tree).strip(), "feature")

    def test_deleting_one_session_keeps_the_worktree_of_another_in_the_trash(self) -> None:
        self.pane("p", CHAT, self.tree)
        cleanup.close("p")
        first = self.bundles()[0]
        self.git("worktree", "add", "-q", "-f", "-f", str(self.tree), "feature")
        self.pane("p", OTHER, self.tree)
        cleanup.close("p")
        subprocess.run(["rm", "-rf", str(first)], check=True)
        cleanup.restore()
        self.assertEqual(self.git("branch", "--show-current", at=self.tree).strip(), "feature")

    def test_a_line_with_a_strange_time_is_skipped(self) -> None:
        transcript = self.pane("p", CHAT, self.tree)
        transcript.write_text('{"timestamp": "soon"}\n' + transcript.read_text())
        self.assertEqual(cleanup.steps(transcript)[0].cwd, str(self.tree))

    def test_commits_made_after_leaving_the_branch_are_kept(self) -> None:
        self.pane("p", CHAT, self.tree)
        cleanup.close("p")
        head = self.git("commit-tree", "-m", "late", "HEAD^{tree}").strip()
        (self.repo / ".git/worktrees/feature/HEAD").write_text(head + "\n")
        self.empty_trash()
        cleanup.restore()
        self.assertIn(head, self.git("for-each-ref", "refs/herdr-cleanup"))

    def test_a_kept_worktree_keeps_its_repository(self) -> None:
        folder = self.home / f".claude/projects/project/{CHAT}"
        self.git("init", "-qb", "main", str(folder / "clone"))
        self.git("commit", "-q", "--allow-empty", "-m", "first", at=folder / "clone")
        fix = self.home / "fix"
        self.git("worktree", "add", "-q", str(fix), "-b", "fix", at=folder / "clone")
        self.pane("other", OTHER, fix)
        self.pane("p", CHAT, fix)
        cleanup.close("p")
        self.assertEqual(self.git("branch", "--show-current", at=fix).strip(), "fix")

    def test_a_clone_someone_still_needs_stays(self) -> None:
        folder = self.home / f".claude/projects/project/{CHAT}"
        self.git("init", "-qb", "main", str(folder / "clone"))
        self.git("commit", "-q", "--allow-empty", "-m", "first", at=folder / "clone")
        fix = self.home / "fix"

        def a_worktree_elsewhere() -> None:
            self.git("worktree", "add", "-q", str(fix), "-b", "fix", at=folder / "clone")

        def another_pane() -> None:
            self.empty_trash()
            self.git("worktree", "remove", str(fix), at=folder / "clone")
            self.pane("other", OTHER, folder / "clone")

        for reason, setup in ((f"worktree {fix.resolve()} needs it", a_worktree_elsewhere), ("pane other is in it", another_pane)):
            with self.subTest(reason):
                transcript = self.pane("p", CHAT, self.repo, 'git worktree add "$WT"')
                setup()
                cleanup.close("p")
                self.assertTrue((folder / "clone/.git").is_dir())
                self.assertFalse(transcript.exists())
                self.assertIn(f"Kept {CHAT}: {reason}", self.calls("notification")[-1][4])

    def test_a_clone_a_trashed_worktree_needs_stays(self) -> None:
        clone = self.home / f".claude/projects/project/{OTHER}/clone"
        self.git("init", "-qb", "main", str(clone))
        self.git("commit", "-q", "--allow-empty", "-m", "first", at=clone)
        fix = self.home / "fix"
        self.git("worktree", "add", "-q", str(fix), "-b", "fix", at=clone)
        self.pane("p", CHAT, fix)
        cleanup.close("p")
        self.assertFalse(fix.exists())
        self.pane("q", OTHER, self.repo)
        cleanup.close("q")
        self.assertTrue((clone / ".git").is_dir())

    def test_nothing_moves_when_a_worktree_cannot_be_locked(self) -> None:
        transcript = self.pane("p", CHAT, self.tree)
        info = self.repo / ".git/worktrees/feature"
        info.chmod(0o500)
        self.addCleanup(info.chmod, 0o700)
        with self.assertRaisesRegex(RuntimeError, "lock"):
            cleanup.close("p")
        self.assertTrue(self.tree.exists() and transcript.exists())
        self.assertEqual([path.name for path in cleanup.trash().iterdir()], [])
        self.assertEqual(list(cleanup.records()), [])

    def test_a_worktree_stuck_in_the_trash_stays_locked(self) -> None:
        self.pane("p", CHAT, self.tree)
        rename = Path.rename
        moved: list[Path] = []

        def only_the_first(source: Path, target: Path) -> None:
            if moved:
                raise PermissionError("no")
            moved.append(source)
            rename(source, target)

        with mock.patch.object(Path, "rename", only_the_first), self.assertRaises(OSError):
            cleanup.close("p")
        self.assertIn(f"locked {cleanup.LOCK_REASON}", self.git("worktree", "list", "--porcelain"))
        self.assertEqual(len(list(cleanup.records())), 1)

    def test_what_goes_to_the_trash_stays_private(self) -> None:
        self.pane("p", CHAT, self.tree)
        cleanup.close("p")
        bundle, = (path for path in cleanup.trash().iterdir() if "(Herdr " in path.name)
        self.assertEqual(bundle.stat().st_mode & 0o077, 0)

    def test_a_codex_command_over_two_lines_is_read(self) -> None:
        transcript = self.pane("p", CHAT, self.repo)
        call = {"type": "function_call", "arguments": json.dumps({"cmd": 'git worktree add \\\n"../feature"'})}
        at = datetime.fromtimestamp(self.started, timezone.utc).isoformat()
        transcript.write_text(json.dumps({"timestamp": at, "cwd": str(self.repo), "payload": call}) + "\n")
        self.assertEqual(cleanup.created(cleanup.steps(transcript)), {self.tree})

    def test_words_that_cannot_be_paths_are_no_use(self) -> None:
        for word in ("a/\ud83d", "a/\0"):
            with self.subTest(word=ascii(word)):
                self.assertFalse(cleanup.uses(cleanup.Step(str(self.repo), f"echo {word}", "", 0), self.tree))

    def test_a_path_that_cannot_be_looked_up_is_skipped(self) -> None:
        step = cleanup.Step(str(self.repo), f"ssh host 'git worktree add /{'x' * 300}'", "", self.started)
        self.assertEqual(cleanup.created([step]), set())

    def test_a_path_with_escaped_spaces_counts_as_used(self) -> None:
        step = cleanup.Step(str(self.repo), f"cd {self.home}/my\\ tree && make", "", 0)
        self.assertTrue(cleanup.uses(step, self.home / "my tree"))

    def test_a_nested_worktree_that_stays_is_named(self) -> None:
        self.git("worktree", "add", "-q", str(self.tree / "nested"), "-b", "nested")
        self.pane("other", OTHER, self.tree)
        self.pane("p", CHAT, self.tree)
        cleanup.close("p")
        self.assertIn("Kept nested: the worktree around it stays", self.calls("notification")[-1][4])

    def test_a_linked_home_still_finds_the_worktree(self) -> None:
        linked_home = self.home / "linked"
        linked_home.symlink_to(self.home)
        with mock.patch.object(cleanup, "HOME", linked_home):
            for command in ("make -C ~/feature", f"make --directory={linked_home}/feature"):
                self.assertTrue(cleanup.uses(cleanup.Step(str(self.repo), command, "", 0), self.tree))

    def test_a_linked_settings_folder_resumes_as_usual(self) -> None:
        self.pane("p", CHAT, self.tree)
        (self.home / ".claude").rename(self.home / "dotfiles")
        (self.home / ".claude").symlink_to(self.home / "dotfiles")
        cleanup.close("p")
        cleanup.restore()
        self.assertEqual(self.calls("pane", "run"), [["pane", "run", "new", f"claude --resume {CHAT}"]])

    def test_a_linked_projects_folder_resumes_as_usual(self) -> None:
        transcript = self.pane("p", CHAT, self.tree)
        chats = self.home / ".claude/projects"
        chats.rename(self.home / "chats")
        chats.symlink_to(self.home / "chats")
        cleanup.close("p")
        self.assertFalse(transcript.exists())
        cleanup.restore()
        self.assertTrue(transcript.exists())
        self.assertEqual(self.calls("pane", "run"), [["pane", "run", "new", f"claude --resume {CHAT}"]])

    def test_restore_waits_for_a_close_that_is_still_running(self) -> None:
        self.pane("q", OTHER, self.repo)
        cleanup.close("q")
        self.pane("p", CHAT, self.tree)
        restore = ("import cleanup, pathlib; cleanup.HOME = pathlib.Path(%r); cleanup.restore()" % str(self.home))
        presses: list[subprocess.Popen[str]] = []
        said: list[str] = []
        running = cleanup.running

        def press_restore_twice() -> list[tuple[str, Path]]:
            while len(presses) < 2:
                press = subprocess.Popen([sys.executable, "-uc", restore], text=True, stdout=subprocess.PIPE,
                                         cwd=Path(cleanup.__file__).parent)
                presses.append(press)
                assert press.stdout is not None
                said.append(press.stdout.readline())
                self.assertFalse(self.bundles()[1:])
            return running()

        with mock.patch.object(cleanup, "running", press_restore_twice):
            cleanup.close("p")
        for press in presses:
            press.communicate(timeout=30)
            self.assertEqual(press.returncode, 0)
        self.assertIn("Still busy with a session", said[0])
        self.assertIn("Already on it", said[1])
        self.assertTrue(self.tree.exists())
        self.assertEqual(len(self.bundles()), 1)

    def test_many_paths_in_one_folder_are_looked_up_once_each(self) -> None:
        folder = self.home / "a/b/c/d/e/f"
        command = f"cd {self.repo} && cd {self.home} && ls " + " ".join(f"{folder}/{n}" for n in range(200))
        with mock.patch("os.lstat", wraps=os.lstat) as lookups:
            for root in (self.tree, self.home / "another"):
                self.assertFalse(cleanup.uses(cleanup.Step(str(self.repo), command, "", 0), root))
        self.assertLess(lookups.call_count, 300)

    def test_a_path_through_a_link_and_back_up_counts_as_used(self) -> None:
        (self.tree / "deep").mkdir()
        (self.home / "short").symlink_to(self.tree / "deep")
        for path, used in (("short/../x", True), ("short/x", True), ("short/../../x", False)):
            with self.subTest(path=path):
                self.assertEqual(cleanup.uses(cleanup.Step(str(self.home), f"cat {path}", "", 0), self.tree), used)

    def test_a_shared_worktree_is_not_waited_for(self) -> None:
        self.pane("other", OTHER, self.tree)
        self.pane("p", CHAT, self.tree)
        with mock.patch.object(cleanup, "running", return_value=[("zsh", self.tree)]), mock.patch("time.sleep") as sleep:
            cleanup.close("p")
        self.assertEqual(sleep.call_count, 0)

    def test_started_by_herdr_it_still_reads_the_other_chats(self) -> None:
        self.pane("other", OTHER, self.repo, f"make -C {self.tree}")
        self.pane("p", CHAT, self.tree)
        done = subprocess.run([sys.executable, cleanup.__file__, "close"], env={**os.environ, "HERDR_PANE_ID": "p"},
                              capture_output=True, text=True, timeout=60)
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        self.assertIn("Kept feature: open session 99999999 used it", done.stdout)

    def test_a_quick_second_press_brings_back_the_one_before(self) -> None:
        for pane_id, chat in (("q", OTHER), ("p", CHAT)):
            self.pane(pane_id, chat, self.repo)
            cleanup.close(pane_id)
        restore = ("import cleanup, pathlib; cleanup.HOME = pathlib.Path(%r); cleanup.restore()" % str(self.home))
        presses: list[subprocess.Popen[str]] = []
        move = cleanup.move

        def press_again_then_move(pairs: list[tuple[Path, Path]]) -> None:
            press = subprocess.Popen([sys.executable, "-uc", restore], text=True, stdout=subprocess.PIPE,
                                     cwd=Path(cleanup.__file__).parent)
            presses.append(press)
            assert press.stdout is not None
            self.assertIn("Still busy with a session", press.stdout.readline())
            move(pairs)

        with mock.patch.object(cleanup, "move", press_again_then_move):
            cleanup.restore()
        presses[0].communicate(timeout=30)
        self.assertEqual(self.bundles(), [])

    def test_a_failure_while_restoring_is_not_taken_for_a_second_press(self) -> None:
        with mock.patch.object(cleanup, "bring_back", side_effect=BlockingIOError), self.assertRaises(BlockingIOError):
            cleanup.restore()

    def test_a_program_that_keeps_running_is_checked_ever_less_often(self) -> None:
        self.pane("p", CHAT, self.tree)
        clock = [0.0]

        def pass_time(seconds: float) -> None:
            clock[0] += seconds

        with mock.patch.object(cleanup, "running", return_value=[("server", self.tree)]) as looks, \
                mock.patch("time.time", lambda: clock[0]), mock.patch("time.sleep", pass_time):
            cleanup.close("p")
        self.assertLess(looks.call_count, 25)
        self.assertTrue(self.tree.exists())

    def test_no_close_can_slip_in_before_a_restore(self) -> None:
        def try_to_close() -> None:
            with cleanup.lock_file("closing") as closing, self.assertRaises(BlockingIOError):
                fcntl.flock(closing, fcntl.LOCK_SH | fcntl.LOCK_NB)

        with mock.patch.object(cleanup, "bring_back", side_effect=try_to_close) as bring_back:
            cleanup.restore()
        self.assertEqual(bring_back.call_count, 1)

    def test_nothing_waits_once_the_agent_has_stopped(self) -> None:
        self.pane("p", CHAT, self.tree)
        with mock.patch("time.sleep") as sleep:
            cleanup.close("p")
        self.assertEqual(sleep.call_count, 0)
        self.assertFalse(self.tree.exists())

    def test_a_tab_that_does_not_open_says_how_to_continue(self) -> None:
        transcript = self.pane("p", CHAT, self.tree)
        cleanup.close("p")
        with mock.patch.object(cleanup, "herdr", side_effect=RuntimeError("no such folder")), \
                self.assertRaisesRegex(RuntimeError, f"files are back.*claude --resume {CHAT}"):
            cleanup.restore()
        self.assertTrue(transcript.exists())

    def test_one_broken_record_does_not_stop_the_keys(self) -> None:
        self.pane("p", CHAT, self.tree)
        cleanup.close("p")
        self.empty_trash()
        (self.home / "state/closed/0.json").write_text('{"agent')
        transcript = self.pane("p", OTHER, self.home)
        with mock.patch.object(cleanup, "linked", side_effect=RuntimeError("broken repository")):
            cleanup.close("p")
            self.assertFalse(transcript.exists())
            cleanup.restore()
        self.assertTrue(transcript.exists())
        self.assertEqual(len(self.calls("notification", "show", "Git still lists a deleted worktree")), 2)

    def test_a_claude_worktree_the_chat_only_visited_stays(self) -> None:
        tree = self.repo / ".claude/worktrees/x"
        self.git("worktree", "add", "-q", str(tree), "-b", "x")
        transcript = self.pane("p", CHAT, tree, at=LATER)
        visit = transcript.read_text()
        transcript = self.pane("p", CHAT, self.repo)
        transcript.write_text(transcript.read_text() + visit)
        cleanup.close("p")
        self.assertTrue(tree.exists())

    def test_nothing_moves_when_the_chat_is_opened_again_meanwhile(self) -> None:
        transcript = self.pane("p", CHAT, self.tree)
        data = json.loads(self.state.read_text())
        data["opened_meanwhile"] = {"again": {**data["panes"]["p"], "pane_id": "again", "cwd": str(self.home),
                                              "foreground_cwd": str(self.home)}}
        self.state.write_text(json.dumps(data))
        with self.assertRaisesRegex(RuntimeError, "opened in another pane"):
            cleanup.close("p")
        self.assertTrue(transcript.exists() and self.tree.exists())

    def test_a_record_that_cannot_be_written_leaves_nothing_behind(self) -> None:
        transcript = self.pane("p", CHAT, self.tree)

        def disk_full(path: Path, _: str) -> int:
            path.touch()
            raise OSError("disk full")

        with mock.patch.object(Path, "write_text", disk_full), self.assertRaisesRegex(OSError, "disk full"):
            cleanup.close("p")
        self.assertEqual((cleanup.records(), self.bundles()), ([], []))
        self.assertTrue(transcript.exists() and self.tree.exists())

    def test_a_chat_reported_by_its_file_in_another_claude_folder(self) -> None:
        transcript = self.pane("p", CHAT, self.tree)
        history = self.home / ".claude/file-history" / CHAT
        history.mkdir(parents=True)
        (self.home / ".claude").rename(self.home / "elsewhere")
        data = json.loads(self.state.read_text())
        moved = self.home / "elsewhere" / transcript.relative_to(self.home / ".claude")
        data["panes"]["p"]["agent_session"].update(kind="path", value=str(moved))
        self.state.write_text(json.dumps(data))
        cleanup.close("p")
        self.assertFalse(moved.exists() or (self.home / "elsewhere/file-history" / CHAT).exists())
        cleanup.restore()
        self.assertEqual(self.calls("pane", "run")[0][3], f"CLAUDE_CONFIG_DIR={self.home}/elsewhere claude --resume {CHAT}")

    def test_a_program_in_a_folder_with_accents_is_seen_in_any_locale(self) -> None:
        folder = self.home / "größe"
        folder.mkdir()
        program = subprocess.Popen(["sleep", "60"], cwd=folder)
        self.addCleanup(program.wait)
        self.addCleanup(program.kill)
        with mock.patch.dict(os.environ, {"LC_ALL": "C"}):
            self.assertIn(folder, [cwd for _, cwd in cleanup.running()])

    def test_nothing_moves_when_lsof_lists_nothing(self) -> None:
        self.pane("p", CHAT, self.tree)
        programs = self.home / "bin"
        programs.mkdir()
        (programs / "lsof").write_text("#!/bin/sh\nexit 1\n")
        (programs / "lsof").chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": f"{programs}:{os.environ['PATH']}"}), \
                self.assertRaisesRegex(RuntimeError, "lsof"):
            cleanup.close("p")
        self.assertTrue(self.tree.exists())

    def test_a_folder_the_desktop_restored_is_not_forgotten(self) -> None:
        self.pane("p", CHAT, self.tree)
        cleanup.close("p")
        bundle = self.bundles()[0]
        bundle.rename(self.home / bundle.name)
        cleanup.restore()
        self.assertIn(str(self.tree), self.git("worktree", "list"))
        (self.home / bundle.name).rename(bundle)
        cleanup.restore()
        self.assertTrue(self.tree.exists())

    def test_a_reused_place_is_cleared_from_git_later(self) -> None:
        self.pane("p", CHAT, self.tree)
        cleanup.close("p")
        self.empty_trash()
        self.tree.mkdir()
        cleanup.restore()
        self.tree.rmdir()
        cleanup.restore()
        self.assertNotIn(str(self.tree), self.git("worktree", "list"))

    def test_helper_agents_count_as_the_chat(self) -> None:
        def helper(transcript: Path) -> None:
            folder = transcript.with_suffix("") / "subagents"
            folder.mkdir(parents=True)
            transcript.rename(folder / "agent-1.jsonl")
            transcript.write_text("")

        helper(self.pane("p", CHAT, self.repo, "git worktree add ../feature"))
        other = self.pane("other", OTHER, self.repo, f"ls {self.tree}")
        helper(other)
        cleanup.close("p")
        self.assertTrue(self.tree.exists())
        cleanup.restore()
        data = json.loads(self.state.read_text())
        del data["panes"]["other"]
        data["panes"]["p"] = {"pane_id": "p", "cwd": str(self.repo), "foreground_cwd": str(self.repo),
                              "agent_session": {"agent": "claude", "kind": "id", "value": CHAT}}
        self.state.write_text(json.dumps(data))
        cleanup.close("p")
        self.assertFalse(self.tree.exists())

    def test_a_worktree_inside_a_kept_one_stays_too(self) -> None:
        self.git("worktree", "add", "-q", str(self.tree / "nested"), "-b", "nested")
        self.pane("p", CHAT, self.tree)
        self.pane("other", OTHER, self.tree)
        with mock.patch("time.time", side_effect=range(0, 10**6, 20)):
            cleanup.close("p")
        self.assertTrue((self.tree / "nested").exists())

    def test_a_tag_with_the_same_name_does_not_cost_the_branch(self) -> None:
        self.git("tag", "feature", "main")
        self.git("commit", "-q", "--allow-empty", "-m", "work", at=self.tree)
        self.pane("p", CHAT, self.tree)
        cleanup.close("p")
        self.empty_trash()
        cleanup.restore()
        self.assertIn("feature", self.git("branch"))

    def test_restore_works_after_the_user_unlocked_the_worktree(self) -> None:
        self.pane("p", CHAT, self.tree)
        cleanup.close("p")
        self.git("worktree", "unlock", str(self.tree))
        cleanup.restore()
        self.assertEqual(len(self.calls("pane", "run")), 1)

    def test_nothing_moves_while_the_agent_still_runs(self) -> None:
        transcript = self.pane("p", CHAT, self.tree)
        data = json.loads(self.state.read_text())
        data["agent_pid"] = os.getpid()
        self.state.write_text(json.dumps(data))
        with mock.patch("time.time", side_effect=range(0, 10**6, 20)), self.assertRaisesRegex(RuntimeError, "not stop"):
            cleanup.close("p")
        self.assertTrue(transcript.exists() and self.tree.exists())

    def test_a_worktree_is_the_chats_only_if_its_command_was_running(self) -> None:
        transcript = self.pane("p", CHAT, self.repo)
        asked, rejected, done = (datetime.fromtimestamp(self.started + s, timezone.utc).isoformat() for s in (-3000, -5, 60))
        for name in ("claude", "codex"):
            call = {"type": "tool_use", "id": "1", "input": {"command": "git worktree add ../feature"}}
            result = {"type": "tool_result", "tool_use_id": "1"}
            lines: list[dict[str, object]] = [{"message": {"content": [call]}}, {"message": {"content": [result]}}]
            if name == "codex":
                lines = [{"payload": {"type": "function_call", "call_id": "1", "arguments": "git worktree add ../feature"}},
                         {"payload": {"type": "function_call_output", "call_id": "1"}}]
            for ended, trees in ((done, {self.tree}), (rejected, set())):
                transcript.write_text("".join(json.dumps({"timestamp": at, "cwd": str(self.repo), **line}) + "\n"
                                              for at, line in zip((asked if trees else rejected, ended), lines)))
                with self.subTest(name, ended=ended):
                    self.assertEqual(cleanup.created(cleanup.steps(transcript)), trees)

    def test_a_worktree_in_the_chats_own_folder(self) -> None:
        for locked in (False, True):
            with self.subTest(locked=locked):
                if locked:
                    self.tearDownCase()
                folder = self.home / f".claude/projects/project/{CHAT}"
                tree = folder / "scratchpad/tree"
                self.git("worktree", "add", "-q", str(tree), "-b", "scratch")
                if locked:
                    self.git("worktree", "lock", str(tree))
                self.git("init", "-qb", "main", str(folder / "clone"))
                self.git("commit", "-q", "--allow-empty", "-m", "first", at=folder / "clone")
                self.git("worktree", "add", "-q", str(folder / "clone-tree"), "-b", "inner", at=folder / "clone")
                transcript = self.pane("p", CHAT, self.repo, "git worktree add $SP/tree")
                cleanup.close("p")
                self.assertFalse(transcript.exists())
                self.assertEqual(tree.exists(), locked)
                self.assertEqual(self.git("worktree", "list", "--porcelain").count(cleanup.LOCK_REASON), int(not locked))
                cleanup.restore()
                self.assertEqual(self.git("branch", "--show-current", at=tree).strip(), "scratch")
                if not locked:
                    self.assertEqual(self.git("branch", "--show-current", at=folder / "clone-tree").strip(), "inner")

    def test_a_chat_kept_inside_its_worktree_comes_back(self) -> None:
        self.pane("p", CHAT, self.tree)
        (self.home / ".claude").rename(self.tree / "settings")
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.tree / "settings")}):
            cleanup.close("p")
            self.assertFalse(self.tree.exists())
            cleanup.restore()
        self.assertTrue((self.tree / f"settings/projects/project/{CHAT}.jsonl").exists())

    def test_restore_never_overwrites(self) -> None:
        transcript = self.pane("p", CHAT, self.tree)
        cleanup.close("p")
        self.tree.mkdir()
        with self.assertRaises(FileExistsError):
            cleanup.restore()
        self.assertFalse(transcript.exists())
        self.tree.rmdir()
        cleanup.restore()
        self.assertTrue((self.tree / "unsaved.txt").exists() and transcript.exists())

    def test_a_chat_open_in_two_panes_only_closes_the_pane(self) -> None:
        self.pane("p", CHAT, self.tree)
        transcript = self.pane("twin", CHAT, self.tree)
        cleanup.close("p")
        self.assertTrue(self.tree.exists() and transcript.exists())
        self.assertEqual(self.calls("pane", "close"), [["pane", "close", "p"]])

    def test_a_failed_move_puts_everything_back(self) -> None:
        transcript = self.pane("p", CHAT, self.tree)
        rename = Path.rename

        def fails_on_the_worktree(source: Path, target: Path) -> Path:
            if source == self.tree:
                raise OSError("disk error")
            return rename(source, target)

        with mock.patch.object(Path, "rename", fails_on_the_worktree), self.assertRaises(OSError):
            cleanup.close("p")
        self.assertTrue(self.tree.exists() and transcript.exists())
        self.assertEqual(self.bundles(), [])

    def test_a_trash_that_cannot_be_read_leaves_the_pane_open(self) -> None:
        self.pane("p", CHAT, self.tree)
        with mock.patch.object(cleanup, "MACOS", True), mock.patch("os.listdir", side_effect=PermissionError), self.assertRaisesRegex(RuntimeError, "Full Disk"):
            cleanup.close("p")
        self.assertEqual(self.calls("pane", "close"), [])


if __name__ == "__main__":
    unittest.main()
