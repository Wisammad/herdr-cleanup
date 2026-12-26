#!/usr/bin/env python3
from __future__ import annotations

import fcntl
import json
import math
import multiprocessing
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import urllib.parse
from collections.abc import Iterator
from concurrent.futures import ProcessPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import TextIO

HOME = Path.home()
MACOS = sys.platform == "darwin"
UTF8 = "en_US.UTF-8" if MACOS else "C.UTF-8"
LONGEST_COMMAND = 600
LONGEST_CHECKOUT = 120
LOCK_REASON = "in the Trash, closed by herdr-cleanup"
RESUME = {"claude": "claude --resume", "codex": "codex resume"}
FOLDERS = {"claude": ("CLAUDE_CONFIG_DIR", ".claude", 2), "codex": ("CODEX_HOME", ".codex", 4)}
SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*")
ADD = re.compile(r"\bgit\s+(?:(?:-c\s+\S+|--\S+)\s+)*(?:-C\s+(\"[^\"]*\"|'[^']*'|\S+)\s+)?(?:(?:-c\s+\S+|--\S+)\s+)*worktree\s+add\s+([^;&|\n`]*)")
WORD = re.compile(r"\"([^\"]*)\"|'([^']*)'|([^\s\"')]+)")
CD = re.compile(r"\bcd\s+(\"[^\"]*\"|'[^']*'|[^\s;&|\"')]+)")
CLAUDE_TREE = re.compile(r".*/\.claude/worktrees/[^/]+")
WORKDIR = re.compile(r"\bworkdir[\"']?\s*:\s*[\"'`]([^\"'`]+)")
BETWEEN_PATHS = re.compile(r"[\s\0\"'`;&|()=]+")
VALUE_OPTIONS = {"-b", "-B", "--reason"}


@dataclass
class Worktree:
    root: str
    git_dir: str
    asked: bool


@dataclass
class Step:
    cwd: str
    command: str
    path: str
    at: float
    ended: float = 0


@dataclass
class Record:
    agent: str
    session: str
    label: str
    cwd: str
    bundle: str
    items: list[str]
    worktrees: list[Worktree]


def obj(value: object) -> dict[str, object]:
    return value if isinstance(value, dict) else {}


def objects(value: object) -> list[dict[str, object]]:
    return [obj(v) for v in value] if isinstance(value, list) else []


def text(value: object) -> str:
    return value if isinstance(value, str) else ""


def run(*args: str) -> str:
    done = subprocess.run(args, capture_output=True, text=True)
    if done.returncode:
        raise RuntimeError(f"{' '.join(args[:4])}: {done.stderr.strip()}")
    return done.stdout


def herdr(*args: str) -> dict[str, object]:
    return obj(obj(json.loads(run(os.environ["HERDR_BIN_PATH"], *args))).get("result"))


def notify(title: str, body: str) -> None:
    print(f"{title}: {body}")
    subprocess.run([os.environ["HERDR_BIN_PATH"], "notification", "show", title, "--body", body, "--sound", "none"],
                   capture_output=True)


def trash() -> Path:
    if MACOS:
        return HOME / ".Trash"
    return Path(os.environ.get("XDG_DATA_HOME") or HOME / ".local/share") / "Trash/files"


def trash_info(bundle: Path) -> Path:
    return trash().parent / "info" / f"{bundle.name}.trashinfo"


def check_trash() -> None:
    trash().mkdir(parents=True, exist_ok=True)
    try:
        os.listdir(trash())
    except PermissionError:
        if not MACOS:
            raise
        raise RuntimeError("macOS does not let Herdr open the Trash. Give your terminal app Full Disk Access in "
                           "System Settings, Privacy & Security, then restart it") from None


def records_dir() -> Path:
    return Path(os.environ["HERDR_PLUGIN_STATE_DIR"]) / "closed"


def lock_file(name: str) -> TextIO:
    path = Path(os.environ["HERDR_PLUGIN_STATE_DIR"]) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    return path.open("w")


@contextmanager
def locked(name: str = "lock", kind: int = fcntl.LOCK_EX) -> Iterator[None]:
    with lock_file(name) as file:
        fcntl.flock(file, kind)
        yield


def records() -> list[tuple[Path, Record]]:
    out: list[tuple[Path, Record]] = []
    for path in sorted(records_dir().glob("*.json"), reverse=True):
        try:
            raw = obj(json.loads(path.read_text()))
        except json.JSONDecodeError:
            notify("A closed session was skipped", f"{path} cannot be read")
            continue
        items = raw.get("items")
        out.append((path, Record(
            text(raw.get("agent")), text(raw.get("session")), text(raw.get("label")), text(raw.get("cwd")),
            text(raw.get("bundle")), [text(i) for i in items] if isinstance(items, list) else [],
            [Worktree(text(w.get("root")), text(w.get("git_dir")), w.get("asked") is True)
             for w in objects(raw.get("worktrees"))])))
    return out


def chat_id(session: dict[str, object]) -> str:
    value = text(session.get("value"))
    return Path(value).stem[-36:] if session.get("kind") == "path" else value


def usual_folder(agent: str) -> Path:
    variable, name, _ = FOLDERS[agent]
    return Path(os.environ.get(variable) or HOME / name)


def resume_command(record: Record) -> str:
    variable, _, depth = FOLDERS[record.agent]
    chat = next(Path(item) for item in record.items if item.endswith(f"{record.session}.jsonl"))
    folder = chat.parents[depth]
    setting = "" if folder.resolve() == usual_folder(record.agent).resolve() else f"{variable}={shlex.quote(str(folder))} "
    return f"{setting}{RESUME[record.agent]} {record.session}"


def storage(session: dict[str, object]) -> tuple[list[Path], Path | None]:
    agent, chat = text(session.get("agent")), chat_id(session)
    reported = Path(text(session.get("value"))) if session.get("kind") == "path" else None
    if agent not in FOLDERS or not SESSION_ID.fullmatch(chat):
        return [], None
    home = reported.parents[FOLDERS[agent][2]] if reported else usual_folder(agent)
    if agent == "claude":
        temporary = Path("/private/tmp" if MACOS else "/tmp") / f"claude-{os.getuid()}"
        found = [*home.glob(f"projects/*/{chat}.jsonl"), *home.glob(f"projects/*/{chat}"),
                 home / "file-history" / chat, home / "session-env" / chat, *temporary.glob(f"*/{chat}")]
    else:
        found = list(home.glob(f"sessions/*/*/*/rollout-*-{chat}.jsonl"))
    files = [f for f in found if f.exists()]
    return files, next((f for f in files if f.suffix == ".jsonl"), None)


def steps(transcript: Path) -> list[Step]:
    out: list[Step] = []
    calls: dict[str, Step] = {}
    cwd = ""
    for path in (transcript, *transcript.with_suffix("").rglob("*.jsonl")):
        with path.open(errors="replace") as lines:
            for line in lines:
                try:
                    entry = obj(json.loads(line))
                    stamp = text(entry.get("timestamp")).replace("Z", "+00:00")
                    at = datetime.fromisoformat(stamp).timestamp() if stamp else math.inf
                except ValueError:
                    continue
                payload = obj(entry.get("payload"))
                found = text(entry.get("cwd")) or text(payload.get("cwd"))
                if found and found != cwd:
                    cwd = found
                    out.append(Step(cwd, "", "", at))
                for item in objects(obj(entry.get("message")).get("content")):
                    if item.get("type") == "tool_use":
                        given = obj(item.get("input"))
                        out.append(Step(cwd, text(given.get("command")), text(given.get("file_path"))
                                        or text(given.get("notebook_path")) or text(given.get("path")), at))
                        calls[text(item.get("id"))] = out[-1]
                    elif text(item.get("tool_use_id")) in calls:
                        calls[text(item.get("tool_use_id"))].ended = at
                if payload.get("type") in ("function_call", "custom_tool_call"):
                    script = text(payload.get("arguments")) + text(payload.get("input"))
                    script = re.sub(r'\\([n"\\])', lambda found: "\n" if found[1] == "n" else found[1], script)
                    workdir = WORKDIR.search(script)
                    out.append(Step(os.path.join(cwd, workdir.group(1)) if workdir else cwd, script, "", at))
                    calls[text(payload.get("call_id"))] = out[-1]
                elif text(payload.get("call_id")) in calls:
                    calls[text(payload.get("call_id"))].ended = at
    return out


def rev_parse(path: Path, *what: str) -> list[Path]:
    done = subprocess.run(["git", "-C", str(path), "rev-parse", "--path-format=absolute", *what],
                          capture_output=True, text=True)
    return [] if done.returncode else [Path(line) for line in done.stdout.splitlines()]


def added_between(tree: Path, start: float, end: float) -> bool:
    if not os.path.isdir(tree):
        return False
    return any((made := git_dir / "commondir").is_file() and start <= made.stat().st_mtime <= end
               for git_dir in rev_parse(tree, "--git-dir"))


def expand(path: str) -> str:
    return os.path.expandvars(os.path.expanduser(path.strip("\"'")))


def visited(cwd: str, command: str) -> list[Path]:
    out = [Path(cwd)]
    for folder in CD.findall(command):
        out.append(out[-1] / expand(folder))
    return out


def created(done: list[Step]) -> set[Path]:
    out: set[Path] = set()
    started = min((step.at for step in done), default=math.inf)
    entered: dict[str, float] = {}
    for step in done:
        made_by_claude = CLAUDE_TREE.match(step.cwd)
        if made_by_claude:
            root = made_by_claude.group()
            entered[root] = min(step.at, entered.get(root, math.inf))
    for root, at in entered.items():
        if added_between(Path(root), max(started, at - LONGEST_CHECKOUT), at + 1):
            out.add(Path(root))
    for step in done:
        command = step.command.replace("\\\n", " ")
        for match in ADD.finditer(command):
            base = visited(step.cwd, command[: match.start()])[-1]
            if match.group(1):
                base = base / expand(match.group(1))
            words = iter("".join(found) for found in WORD.findall(match.group(2)))
            for word in words:
                if word in VALUE_OPTIONS:
                    next(words, None)
                elif not word.startswith("-"):
                    tree = Path(os.path.normpath(base / expand(word)))
                    if added_between(tree, step.at, step.ended + 1 if step.ended else step.at + LONGEST_COMMAND):
                        out.add(tree)
                    break
    return out


def linked(git_dir: Path) -> dict[Path, list[str]]:
    out: dict[Path, list[str]] = {}
    for block in run("git", "-C", str(git_dir), "worktree", "list", "--porcelain").split("\n\n")[1:]:
        lines = block.splitlines()
        if lines:
            out[Path(lines[0][9:]).resolve()] = lines[1:]
    return out


def detail(lines: list[str], key: str) -> str:
    return next((line[len(key):].strip() for line in lines if line == key or line.startswith(f"{key} ")), "")


def session_worktrees(paths: list[Path]) -> dict[Path, Worktree]:
    out: dict[Path, Worktree] = {}
    for path in paths:
        if not path.is_absolute() or not path.is_dir():
            continue
        found = rev_parse(path, "--git-common-dir", "--show-toplevel")
        if not found:
            continue
        git_dir, root = (folder.resolve() for folder in found)
        trees = linked(git_dir)
        for nested in trees:
            if root in trees and nested.is_relative_to(root) and nested.is_dir():
                asked = nested == root or (nested in out and out[nested].asked)
                out[nested] = Worktree(str(nested), str(git_dir), asked)
    return out


@lru_cache(maxsize=None)
def enter(folder: str, name: str) -> str:
    path = os.path.join(folder, name)
    return os.path.realpath(path) if os.path.islink(path) else path


def real_path(path: str) -> str:
    real = "/"
    for name in path.split("/"):
        if name == "..":
            real = os.path.dirname(real)
        elif name not in ("", "."):
            real = enter(real, name)
    return real


@lru_cache(maxsize=None)
def reached(cwd: str, command: str, path: str) -> tuple[list[str], set[str], set[str]]:
    folders = list(dict.fromkeys(real_path(str(folder)) for folder in visited(cwd, command)))
    words = {path, *BETWEEN_PATHS.split(f"{command}\n{path}".replace("\\ ", " "))}
    paths = set(folders)
    for word in map(expand, (word for word in words if "/" in word)):
        paths.update(real_path(os.path.join(folder, word)) for folder in (folders[:1] if word.startswith("/") else folders))
    return folders, words, paths


def uses(step: Step, root: Path) -> bool:
    names = {str(root), str(root).removeprefix("/private"), f"../{root.name}"}
    if root.is_relative_to(HOME.resolve()):
        names.update(f"{home}/{root.relative_to(HOME.resolve())}" for home in ("~", "$HOME", "${HOME}", HOME))
    if step.cwd:
        names.add(os.path.relpath(root, real_path(step.cwd)))
    said = f"{step.command}\n{step.path}".replace("\\ ", " ")
    if any(name in said and re.search(rf"(?<![\w-]){re.escape(name)}(?![\w.-])", said) for name in names):
        return True
    folders, words, paths = reached(step.cwd, step.command, step.path)
    named = {real_path(os.path.join(folder, word)) for word in words.intersection(root.parts) for folder in folders}
    return any(f"{path}/".startswith(f"{root}/") for path in paths | named)


def used_roots(transcript: Path, roots: list[Path]) -> set[Path]:
    done = steps(transcript)
    return {root for root in roots if any(uses(step, root) for step in done)}


def used_by_others(others: list[dict[str, object]], roots: list[Path]) -> dict[str, set[Path]]:
    if not roots:
        return {}
    chats = {chat_id(session): transcript for session in (obj(other.get("agent_session")) for other in others)
             if (transcript := storage(session)[1])}
    if not chats:
        return {}
    with ProcessPoolExecutor(min(len(chats), os.cpu_count() or 1), multiprocessing.get_context("spawn")) as pool:
        return dict(zip(chats, pool.map(used_roots, chats.values(), [roots] * len(chats))))


def running() -> list[tuple[str, Path]]:
    out: list[tuple[str, Path]] = []
    name = ""
    # lsof exits 1 when it cannot read some process, so stdout decides.
    for line in subprocess.run(["lsof", "-d", "cwd", "-Fcn"], capture_output=True, encoding="utf-8",
                               errors="surrogateescape", env={**os.environ, "LC_ALL": UTF8}).stdout.splitlines():
        if line.startswith("c"):
            name = line[1:]
        elif line.startswith("n"):
            out.append((name, Path(line[1:])))
    if not out:
        raise RuntimeError("lsof did not list any program, nothing was moved")
    return out


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def repositories(root: Path) -> Iterator[Path]:
    for folder, folders, files in os.walk(root):
        if ".git" in folders or ".git" in files or ("HEAD" in files and {"objects", "refs"} <= set(folders)):
            yield Path(folder)
        folders[:] = [name for name in folders if name != ".git"]


def in_use(root: Path, others: list[dict[str, object]], used: dict[str, set[Path]],
           processes: list[tuple[str, Path]]) -> str:
    for pane in others:
        for key in ("cwd", "foreground_cwd"):
            if text(pane.get(key)) and Path(text(pane.get(key))).resolve().is_relative_to(root):
                return f"pane {text(pane.get('pane_id'))} is in it"
    for session_id, roots in used.items():
        if root in roots:
            return f"open session {session_id[:8]} used it"
    for name, cwd in processes:
        if cwd.is_relative_to(root):
            return f"{name} still runs in it"
    return ""


def worktree_outside(folder: Path, gone: list[Path]) -> Path | None:
    for repository in repositories(folder):
        for git_dir in rev_parse(repository, "--git-common-dir"):
            for tree, lines in linked(git_dir).items() if git_dir.resolve().is_relative_to(folder) else ():
                if detail(lines, "locked") == LOCK_REASON or tree.is_dir() and not any(
                        tree.is_relative_to(going) for going in (folder, *gone)):
                    return tree
    return None


def blocker(tree: Worktree, others: list[dict[str, object]], used: dict[str, set[Path]],
            processes: list[tuple[str, Path]]) -> str:
    root = Path(tree.root)
    trees = linked(Path(tree.git_dir))
    lines = trees.get(root, [])
    if any(line.startswith("locked") for line in lines):
        holder = re.fullmatch(r"claude .*\(pid (\d+).*\)", detail(lines, "locked"))
        if not holder or alive(int(holder.group(1))):
            return "it is locked in Git"
    if Path(run("git", "-C", tree.root, "rev-parse", "--path-format=absolute", "--git-dir").strip(), "modules").is_dir():
        return "it has submodules, and Git keeps their commits only with the worktree"
    if os.lstat(root).st_dev != os.stat(trash()).st_dev:
        return "it is on another disk than the Trash"
    repository = next((folder for folder in repositories(root) if folder not in trees), None)
    if repository:
        return f"another repository is inside it, at {repository.relative_to(root)}"
    return in_use(root, others, used, processes)


def move(pairs: list[tuple[Path, Path]]) -> None:
    done: list[tuple[Path, Path]] = []
    try:
        for source, target in pairs:
            if os.path.lexists(target):
                raise FileExistsError(f"{target} already exists")
            target.parent.mkdir(parents=True, exist_ok=True)
            source.rename(target)
            done.append((source, target))
    except OSError:
        for source, target in reversed(done):
            target.rename(source)
        raise


def outermost(paths: list[Path]) -> list[Path]:
    return [p for p in paths if not any(p != o and p.is_relative_to(o) for o in paths)]


def unlock(record: Record) -> None:
    for tree in record.worktrees:
        subprocess.run(["git", "-C", tree.git_dir, "worktree", "unlock", tree.root], capture_output=True)


def bin_session(record: Record) -> None:
    bundle = Path(record.bundle)
    path = records_dir() / f"{time.time_ns()}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    bundle.mkdir(mode=0o700)
    try:
        path.write_text(json.dumps(asdict(record), indent=1))
        if not MACOS:
            info = trash_info(bundle)
            info.parent.mkdir(parents=True, exist_ok=True)
            info.write_text(f"[Trash Info]\nPath={urllib.parse.quote(str(HOME / bundle.name))}\n"
                            f"DeletionDate={time.strftime('%Y-%m-%dT%H:%M:%S')}\n")
        unlock(record)
        for tree in record.worktrees:
            run("git", "-C", tree.git_dir, "worktree", "lock", "--reason", LOCK_REASON, tree.root)
        move([(Path(item), bundle / f"{n} {Path(item).name}") for n, item in enumerate(record.items)])
    except (OSError, RuntimeError):
        bundle.rmdir()
        unlock(record)
        if not MACOS:
            trash_info(bundle).unlink(missing_ok=True)
        path.unlink(missing_ok=True)
        raise


def merged(git_dir: str, commit: str) -> bool:
    return subprocess.run(["git", "-C", git_dir, "merge-base", "--is-ancestor", commit, "refs/remotes/origin/HEAD"],
                          capture_output=True).returncode == 0


def forget(record: Record, in_trash: set[str]) -> bool:
    finished = True
    for tree in record.worktrees:
        git_dir = Path(tree.git_dir)
        lines = linked(git_dir).get(Path(tree.root)) if git_dir.is_dir() else None
        if lines is None or tree.root in in_trash:
            continue
        if os.path.lexists(tree.root):
            finished = finished and detail(lines, "locked") != LOCK_REASON
            continue
        head, branch = detail(lines, "HEAD"), detail(lines, "branch")
        if not branch and not merged(tree.git_dir, head):
            run("git", "-C", tree.git_dir, "update-ref", f"refs/herdr-cleanup/{head}", head)
        run("git", "-C", tree.git_dir, "worktree", "remove", "--force", "--force", tree.root)
        if branch and merged(tree.git_dir, branch):
            subprocess.run(["git", "-C", tree.git_dir, "branch", "-D", "-q", branch.replace("refs/heads/", "", 1)], capture_output=True)
    return finished


def is_kept(bundle: Path) -> bool:
    return os.path.lexists(bundle) or os.path.lexists(HOME / bundle.name)


def forget_emptied() -> None:
    closed = records()
    in_trash = {tree.root for _, record in closed if is_kept(Path(record.bundle)) for tree in record.worktrees}
    for path, record in closed:
        if is_kept(Path(record.bundle)):
            continue
        try:
            if forget(record, in_trash):
                path.unlink()
        except RuntimeError as error:
            notify("Git still lists a deleted worktree", str(error))


def open_panes() -> list[dict[str, object]]:
    return objects(herdr("pane", "list").get("panes"))


def same_chat(session: dict[str, object], panes: list[dict[str, object]]) -> str:
    return next((text(p.get("pane_id")) for p in panes
                 if chat_id(session) and chat_id(obj(p.get("agent_session"))) == chat_id(session)), "")


@locked("closing", fcntl.LOCK_SH)
def close(pane_id: str) -> None:
    herdr_bin = os.environ["HERDR_BIN_PATH"]
    pane = obj(herdr("pane", "get", pane_id).get("pane"))
    session = obj(pane.get("agent_session"))
    twin = same_chat(session, [p for p in open_panes() if p.get("pane_id") != pane_id])
    files, transcript = storage(session)
    if twin or not transcript:
        run(herdr_bin, "pane", "close", pane_id)
        if twin:
            notify("Closed, nothing cleaned up", f"the same chat is still open in pane {twin}")
        elif text(session.get("agent")) in RESUME:
            notify("Closed, nothing cleaned up", "the chat was not found on this disk")
        return
    for tool in ("git", "lsof"):
        if not shutil.which(tool):
            raise RuntimeError(f"{tool} is not installed, the pane stays open")
    with locked():
        check_trash()
        forget_emptied()
    device = os.stat(trash()).st_dev
    if os.lstat(transcript).st_dev != device:
        raise RuntimeError("the chat is on another disk than the Trash, the pane stays open")
    chat = steps(transcript)
    trees = session_worktrees([Path(text(pane.get("cwd"))), Path(text(pane.get("foreground_cwd"))), *created(chat),
                               *(tree for folder in files for tree in repositories(folder))])
    agent = obj(herdr("pane", "process-info", "--pane", pane_id).get("process_info")).get("foreground_process_group_id")
    if not isinstance(agent, int):
        raise RuntimeError("Herdr does not say which program runs in the pane, the pane stays open")
    run(herdr_bin, "pane", "close", pane_id)

    others = open_panes()
    leaving = [root for root in (*trees, *(f.resolve() for f in files)) if not in_use(root, others, {}, [])]
    deadline = time.time() + 30
    while time.time() < deadline and alive(agent):
        time.sleep(0.05)
    pause = 0.05
    while time.time() < deadline and any(cwd.is_relative_to(root) for _, cwd in running() for root in leaving):
        time.sleep(pause)
        pause = min(2 * pause, 2)
    if alive(agent):
        raise RuntimeError("the agent did not stop, nothing was moved")
    with locked():
        others = open_panes()
        if same_chat(session, others):
            raise RuntimeError("the same chat was opened in another pane, nothing was moved")
        if not transcript.exists():
            raise RuntimeError("the agent deleted its own chat, nothing was moved")
        files = [f for f in files if os.path.lexists(f)]
        trees = {root: tree for root, tree in trees.items() if root.is_dir()}
        used = used_by_others(others, [*trees, *(f.resolve() for f in files if f.is_dir())])
        processes = running()
        kept = {root: reason for root, tree in trees.items() if (reason := blocker(tree, others, used, processes))}
        for root in trees:
            inner = next((k for k in kept if k != root and k.is_relative_to(root)), None)
            if inner and root not in kept:
                kept[root] = f"{inner.name} is inside it"
        kept.update({f: "it is on another disk than the Trash" for f in files if os.lstat(f).st_dev != device})
        kept.update({f: reason for f in files if f.is_dir() and (reason := in_use(f.resolve(), others, used, processes))})
        gone = [root for root in trees if root not in kept
                and any(tree.asked and o not in kept and root.is_relative_to(o) for o, tree in trees.items())]
        kept.update({root: "the worktree around it stays" for root in trees if root not in gone and root not in kept})
        kept.update({f: f"worktree {tree} needs it" for f in files if f.is_dir() and (tree := worktree_outside(f.resolve(), gone))})
        files = [f for f in files if f not in kept and not any(k.is_relative_to(f.resolve()) for k in kept)]

        label = text(pane.get("label")) or text(pane.get("terminal_title_stripped")) or chat_id(session)[:8]
        name = re.sub(r"[^\w .,-]", "-", label)[:60].strip(" .") or "session"
        bundle = trash() / f"{name} (Herdr {time.strftime('%Y-%m-%d %H.%M.%S')} {chat_id(session)[:8]})"
        cwd = next((step.cwd for step in chat if step.cwd), text(pane.get("cwd")))
        bin_session(Record(text(session.get("agent")), chat_id(session), label, cwd, str(bundle),
                           [str(p) for p in sorted(files + outermost(gone), key=lambda p: -len(p.resolve().parts))], [trees[root] for root in gone]))
    body = ", ".join(["chat", *(root.name for root in gone)])
    body += "".join(f". Kept {root.name}: {reason}" for root, reason in kept.items())
    notify("Moved to the Trash", body)


def is_taken(file: TextIO) -> bool:
    try:
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return True


def restore() -> None:
    with lock_file("closing") as closing, lock_file("waiting") as waiting:
        if is_taken(closing):
            if is_taken(waiting):
                notify("Already on it", "this press was skipped, press again once the last closed session is back")
                return
            notify("Still busy with a session", "the last closed one comes back right after, no need to press again")
            fcntl.flock(closing, fcntl.LOCK_EX)
            fcntl.flock(waiting, fcntl.LOCK_UN)
        bring_back()


def bring_back() -> None:
    with locked():
        check_trash()
        forget_emptied()
        waiting = [(path, record) for path, record in records() if Path(record.bundle).is_dir()]
        if not waiting:
            notify("Nothing to bring back", "no closed session is in the Trash")
            return
        path, record = waiting[0]
        bundle = Path(record.bundle)
        move([(bundle / f"{n} {Path(item).name}", Path(item)) for n, item in reversed(list(enumerate(record.items)))])
        path.unlink()
        unlock(record)
        (bundle / ".DS_Store").unlink(missing_ok=True)
        if not any(bundle.iterdir()):
            bundle.rmdir()
            if not MACOS:
                trash_info(bundle).unlink(missing_ok=True)
    command = resume_command(record)
    try:
        created_tab = herdr("tab", "create", "--cwd", record.cwd, "--label", record.label, "--focus")
        pane_id = text(obj(created_tab.get("root_pane")).get("pane_id"))
        run(os.environ["HERDR_BIN_PATH"], "pane", "run", pane_id, command)
    except RuntimeError as error:
        raise RuntimeError(f"the files are back, but the chat did not open. Run: {command} ({error})") from error


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["close"]:
            close(os.environ["HERDR_PANE_ID"])
        elif sys.argv[1:] == ["restore"]:
            restore()
        else:
            sys.exit("usage: cleanup.py close | restore")
    except Exception as error:
        notify("Cleanup failed", str(error))
        raise
