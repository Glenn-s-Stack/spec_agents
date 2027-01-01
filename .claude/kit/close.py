"""Card closing for Forge v2: check a card, pick its tier, merge a green gate, write the ledger.

py -3.12 kit/close.py check --slug S [--base SHA] [--head SHA]   (the property is the card's done_when on the board)
py -3.12 kit/close.py review --slug S --head SHA --verdict accept|fix|park [--blockers N] [--mediums N] [--model M] [--tier T] [--round N] | verdicts [--since DATE]   (how many reviews gave each verdict, per tier)
py -3.12 kit/close.py advance --slug S [--base SHA] [--head SHA] [--worktree W] [--launches N] [--rounds N]   (check + tier + checking; a --head that descends from card/S is checked and card/S moved to it)
py -3.12 kit/close.py advance-start (advance's flags) [--wait] [--max 540]   advance detached: prints {"advance": id}, or its result when done within --max
py -3.12 kit/close.py advance-wait ID [--max 540]   the result when done (exit 0), or {"advance": id, "running": true} (exit 3); results live in forge/advances/ID.json
py -3.12 kit/close.py advance-stop ID   kill that advance's process tree (before its card is parked); py -3.12 kit/close.py land --slug S [--gate GATE_ID]   (green gate -> merge -> ledger -> cleanup -> done)
(land calls merge(): a high-tier card needs an accepting review record of its tested commit) py -3.12 kit/close.py rebase --slug S   (after a gate conflict: card/S replayed onto main; check it again)
Each prints one JSON object; a refusal's holds "error", exit 1. Run from the target repo or pass --repo. Settings: .claude/forge.toml (see DEFAULTS). State (gates, ledger.jsonl) lives in .claude/forge/, which the target repo gitignores."""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import datetime
import fnmatch
import functools
import glob
import json
import os
import re
import shlex
import subprocess
import sys
import time
import tomllib
from pathlib import Path

from guard import inside, local, repo_roots

DEFAULTS = {
    "main": "main",
    "review_readers": 0,  # 1 to 3: cheap read-only readers (agents/reader.md) look at a high-tier card before its first review; the reviewer runs what they found
    "second_pass": False,  # true: a second builder reads and repairs a green low-tier card with product code once before the gate (card-loop.js stageSecond)
    "full_cmd": "py -3.12 -m pytest -q",
    "fence": False,  # true: a Python that close.run (check, probe, seam, selector, gate) or a builder's session starts cannot reach another machine (kit/fence/sitecustomize.py, which names its limits)
    "fence_private": [],  # with fence: folders or files such a Python cannot open, list or connect to, e.g. ["~/notes", "$ONEDRIVE/tax"]; the run's worktree and the gate's folders stay open. One that is not absolute once ~ and $NAME are expanded, or that holds any other $, stops the run (a share such as //host/C$/x: put it in a $NAME)
    "test_globs": ["tests/*", "*test_*.py", "*_test.py"],
    "high_risk": [".claude/*", "CLAUDE.md", "AGENTS.md", "pyproject.toml", "pytest.ini", "tox.ini", "setup.cfg", "conftest.py", "*/conftest.py", ".pre-commit-config.yaml", ".gitattributes", "scripts/gates.py"],  # a repo's forge.toml adds to these
    "harness_globs": [".claude/*", "kit/*"],
    "suite_timeout_min": 20,  # a gate suite run over this ends the gate as error
    "suites": {},  # [suites] glob = command: a batch whose diff touches the glob also runs that suite in the gate
    "type_cmd": "",  # e.g. py -3.12 -m pyright src: run after the suite; its error count is held to type_baseline
    "type_baseline": 0,
    "rebuild": "",  # e.g. py -3.12 tools/rebuild_data.py: the command that regenerates committed data; builder.md tells builders to run it (and commit the result) when a card changes how that data is made. Optional
    "seam_cmd": "",  # e.g. py -3.12 scripts/seam_tests.py {base} {head} --run: run on the card's head in the check ({base}/{head} = SHAs); a non-zero exit is a check reason. Catches tests the gate skips (browser, offgate). Optional
    "select_cmd": "",  # e.g. py -3.12 scripts/select_tests.py {base} {head}: run in the gate worktree after the merge; stdout = test files (one per line) for full_cmd, `FULL` or a non-zero exit = the full suite. Optional (v0.6.0)
    "full_every": 10,  # with select_cmd: the full suite runs once this many selected gates passed since the last full run
    "tmp_root": "",  # the gate's pytest basetemp root ($VARS expand); empty = .claude/forge/gates/<gate>/tmp
    "pin_paths": [],  # v0.6.27 (R1b): globs of the data the pins count (web/data/*, pack/*); a card whose diff touches one also runs pin_tests in its check
    "pin_tests": [],  # v0.6.4 (K14): test files that only pin data (counts, manifests, allow-lists); a gate red on these alone gets a pin round
    "pin_check_tests": [],  # v0.6.36 (K4): the tests a card's check runs when its diff touches pin_paths; empty = pin_tests, as before. The pin round (gate.py pin_only) reads pin_tests only, so that list can stay the pure pin files
    "overlap_low": False,  # v0.6.4 (K14): two low-tier cards whose risk_paths overlap off every serial path build side by side; the gate merges them in turn
    "serial_paths": [],  # with overlap_low: paths (globs) whose cards never overlap, on top of high_risk (star-import modules, gate scripts)
}
VERDICTS = ("accept", "fix", "park")
LEDGER_KEYS = ("done", "tier", "first_pass", "rounds", "launches", "rebased", "resolved", "pinned", "minutes", "worktree", "review", "findings")
# RERUN_*: a failed head property or seam run waits at most RERUN_WAIT_S (polling every RERUN_POLL_S) for RAM under MEM_RESUME, then runs once more (12-11: four good pf cards parked under 77-82% RAM). v0.6.28 (Glenn 11-27 "keep memory use below 75%": three 0x12B bugchecks on bad RAM pages, the last at 88% used): no card starts at MEM_HOLD until under MEM_RESUME; a gate halves pytest -n at MEM_HALVE
MEM_HOLD, MEM_RESUME, MEM_HALVE, RERUN_WAIT_S, RERUN_POLL_S = 75.0, 70.0, 65.0, 900, 15


def config(repo: Path) -> dict:
    path = repo / ".claude" / "forge.toml"
    own = tomllib.loads(local(path.read_text(encoding="utf-8"))) if path.exists() else {}
    return {**DEFAULTS, **own, "high_risk": list(dict.fromkeys([*DEFAULTS["high_risk"], *own.get("high_risk", [])]))}  # a repo adds to the steering files


def seam_env(repo: Path) -> dict:
    """The settings besides seam_cmd that change what a seam run can do, as forge.toml has them now: run() too reads them there at each run, not from a cfg read earlier."""
    cfg = config(repo)
    return {k: cfg[k] for k in ("fence", "fence_private", "tmp_root")}


def state_dir(repo: Path) -> Path:
    return repo / ".claude" / "forge"


def write_synced(path: Path, text: str, newline: str | None = None) -> None:
    """Write a temp file through to the disk, before the caller swaps it over a state file. Without the fsync a crash can keep the rename and lose the bytes (12-24: a ledger all NUL)."""
    with open(path, "w", encoding="utf-8", newline=newline) as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())


def append_rows(path: Path, rows: list[dict]) -> None:
    """Append rows to a .jsonl state file, a line each. A last line a crash cut short stays as it is, and the first row starts on a new line."""
    cut = False
    with contextlib.suppress(OSError), open(path, "rb") as f:  # no file, or an empty one: nothing to end
        f.seek(-1, os.SEEK_END)
        cut = f.read(1) != b"\n"
    with open(path, "a", encoding="utf-8") as f:
        f.write("\n" * cut + "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows))


PLAIN: set[Path] = set()  # the --repo folders that are no checkout top (plain_folder): git started in one would act on the repo around it
GIT_PLACE = {"GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_PREFIX"}  # set inside a git hook: they lead git to the hook's repo, whatever -C says


def _git(repo, args) -> subprocess.CompletedProcess:
    if repo in PLAIN:  # so no ref, worktree or merge of that repo is reached: every git call fails as in a folder in no repo
        return subprocess.CompletedProcess(args, 128, "", f"{repo} is not the top of a git checkout")
    env = {k: v for k, v in os.environ.items() if k not in GIT_PLACE}
    return subprocess.run(["git", "-c", "core.quotepath=off", "-C", str(repo), *args], capture_output=True, encoding="utf-8", errors="replace", env=env)


def git(repo, *args: str, check: bool = True) -> str:
    r = _git(repo, args)
    if check and r.returncode:
        raise RuntimeError(f"git {' '.join(args)}: {r.stderr.strip()}")
    return r.stdout.strip()


def ok(repo, *args: str) -> bool:
    return _git(repo, args).returncode == 0


def plain_folder(given: str | None) -> Path | None:
    """--repo's folder when it is not the top of a git checkout: a command then works on that folder, never on the repo around it (12-25: twelve probe cards on the lane's board). None for a top, or no --repo: guard.repo_roots answers."""
    folder = Path(given or ".").resolve()
    for name in GIT_PLACE:  # gone from this process too: guard.repo_roots, asked next, starts git with the environment as it is
        os.environ.pop(name, None)
    PLAIN.discard(folder)  # asked anew
    top = git(folder, "rev-parse", "--show-toplevel", check=False)
    if not given or top and os.path.normcase(Path(top).resolve()) == os.path.normcase(folder):
        return None
    PLAIN.add(folder)
    return folder


FENCE = Path(__file__).resolve().parent / "fence"
FENCE_PROBE = "import sys; sys.modules['sitecustomize'].FENCED; sys.audit('socket.connect', None, ('192.0.2.1', 9))"  # the event alone, no socket, so nothing is sent when the fence is down
NOT_RUN: list[str] = []  # what run() answered, since the last scratch() began, for a command it did not run because the fence is down


class FenceDown(RuntimeError):
    """A measurement held a command that was not run: its non-zero exit says nothing about the code, so it is never a red."""


def repo_tops(cwd: Path) -> tuple[Path, Path] | None:
    """(the worktree cwd is in, its main repo); None in no repo. Read from the .git files, not through guard.repo_roots: that costs every run two git calls, also where there is no fence. FenceDown for a link that leads to no git folder: the main repo, and so its fence setting, is then unknown."""
    top = main = next((p for p in (cwd.resolve(), *cwd.resolve().parents) if (p / ".git").exists()), None)
    if top and (top / ".git").is_file():  # a worktree: .git names its git folder, whose commondir names the main repo's (none: a submodule, or a git folder kept apart)
        link = common = top / ".git"
        with contextlib.suppress(OSError, ValueError):  # unreadable, not UTF-8 or a NUL in it: common stays a file or a folder without objects
            link = top / link.read_text(encoding="utf-8").partition(":")[2].strip() / "commondir"
            common = link.parent
            if link.exists():
                common, main = (p := (common / link.read_text(encoding="utf-8").strip()).resolve()), p.parent
        if not ((common / "HEAD").is_file() and (common / "objects").is_dir()):  # a worktree's own git folder has no objects
            raise FenceDown(f"forge fence: the worktree link {top / '.git'} -> {link} leads to no git folder")
    return (top, main) if top else None


def fence_on(cwd: Path) -> bool:
    """`fence` in the forge.toml of the main repo cwd is in; False in no repo."""
    return bool((tops := repo_tops(cwd)) and config(tops[1])["fence"])


def private_env(cwd: Path) -> dict:
    """FORGE_FENCE_PRIVATE for a fenced run in cwd: a line "<entry>\\t<path>" for each fence_private entry, one with no entry for each folder that stays open, after the lines this process was itself given (a session opens the main repo; a check it starts in a worktree does not). FenceDown for an entry that names no path."""
    top, main = repo_tops(cwd)
    cfg, lines = config(main), [x for x in os.environ.get("FORGE_FENCE_PRIVATE", "").split("\n") if x and (top == main or x != f"\t{main}")]
    if not isinstance(cfg["fence_private"], list):
        raise FenceDown("forge fence: fence_private in forge.toml is not a list")
    for entry in map(str, cfg["fence_private"]):
        path = re.sub(r"^~(?=[\\/]|$)|\$(\w+|\{\w+\}|)", lambda m: (os.path.expanduser("~") if m[1] is None else os.environ.get(m[1].strip("{}"))) or "\0", entry)  # a $ before no name is refused too
        if not os.path.isabs(path) or re.search(r"[\0-\x1f]", path):
            raise FenceDown(f"forge fence: the fence_private entry {entry!r} in forge.toml does not expand to an absolute path")
        lines.append(f"{entry}\t{os.path.abspath(path)}")
    lines += [f"\t{os.path.abspath(p)}" for p in (top, state_dir(main) / "gates", os.path.expandvars(cfg["tmp_root"])) if p and cfg["fence_private"]]
    return {"FORGE_FENCE_PRIVATE": "\n".join(dict.fromkeys(lines))} if lines else {}


def fenced(env: dict) -> dict | None:
    """env with the network fence first on PYTHONPATH, and there once; None when a Python started with it is not fenced (the file is missing or broken: Python only prints that and runs on)."""
    env = {**env, "PYTHONPATH": os.pathsep.join(filter(None, [str(FENCE), os.pathsep.join(p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p != str(FENCE))]))}
    try:
        r = subprocess.run([sys.executable, "-c", FENCE_PROBE], env=env, stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", errors="replace", timeout=60).stderr
    except (OSError, subprocess.TimeoutExpired):
        return None
    return env if "forge fence: refused 192.0.2.1" in r else None


def fence_env(cwd: Path, env: dict) -> dict:
    """env for a command (run) or a Claude session (run_loop.launch) started in cwd: with `fence = true` in the main repo's forge.toml the fence's settings are added, else it is env as given. FenceDown when the fence cannot be put up."""
    if fence_on(cwd) and (env := fenced({**env, **private_env(cwd)})) is None:
        raise FenceDown(f"forge fence: {FENCE / 'sitecustomize.py'} is missing or broken")
    return env


def kill_tree(pid: int) -> None:
    """End a process and, on Windows, everything it started."""
    with contextlib.suppress(ProcessLookupError):  # already gone, as Popen.kill treats it
        subprocess.run(["taskkill", "/T", "/F", "/PID", f"{pid}"], capture_output=True) if os.name == "nt" else os.kill(pid, 9)


def spawn_detached(argv: list[str], cwd: Path, log: Path, extra_flags: int = 0) -> int:
    """Start a kit process that outlives this one, its output to log; return its pid. Its hidden console is shared by its git and pytest children: no window pops up (DETACHED_PROCESS gave each child its own)."""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | extra_flags
    with open(log, "wb") as out:
        return subprocess.Popen(argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, creationflags=flags, start_new_session=os.name != "nt", close_fds=True).pid


def run(cmd: str, cwd: Path, extra=(), timeout=None) -> tuple[int, str]:
    """Run a configured command (no shell); return (exit code, UTF-8 output). Over timeout seconds it is killed with its children: TimeoutError. No .pyc: a same-size file swapped within a second would run stale bytecode. With `fence = true` in the main repo's forge.toml it runs fenced, or not at all: then the exit is 1, and the scratch() around it raises FenceDown."""
    try:
        env = fence_env(cwd, {**os.environ, "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1"})
    except FenceDown as exc:
        NOT_RUN.append(f"{exc}, so this was not run: {cmd}")
        return 1, NOT_RUN[-1]
    try:
        p = subprocess.Popen([*shlex.split(cmd), *extra], cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", errors="replace", env=env)
    except OSError as exc:
        return 127, str(exc)
    try:
        out = p.communicate(timeout=timeout)[0]
        return p.returncode, out
    except subprocess.TimeoutExpired:  # py.exe runs python.exe: kill the whole tree, or a child keeps the pipe open
        kill_tree(p.pid)
        with contextlib.suppress(subprocess.TimeoutExpired):  # v0.6.19: a child the kill missed keeps the pipe open (11-26: a probe hung 45 min)
            p.communicate(timeout=30)
        raise TimeoutError(f"{cmd} ran over {timeout:g} s") from None


def matches(path: str, globs) -> bool:
    return any(fnmatch.fnmatch(path, g) for g in globs)


def _path(p: str) -> str:
    return re.sub(r"^(\./)+", "", p.replace("\\", "/")).rstrip("/").lower()  # Windows paths ignore case


@functools.cache
def _meet(x: str, y: str) -> bool:
    """Is there a file path both globs match? Both are read side by side, one path character at a time; fnmatch itself judges each character. The characters named in either glob and their neighbours are enough:
    every range starts or ends at one. No file name holds * or ?, and no path starts or ends with a slash or has two in a row."""
    a, b = (re.findall(r"\[!?+\]?+[^\]]*\]|.", p, re.S) for p in (x, y))  # one piece per character or [set], cut where fnmatch cuts
    chars = {chr(ord(c) + d).lower() for c in x + y for d in (-1, 0, 1)} - set("*?\\")
    todo = [(0, 0, True)]  # pieces of a and of b used up, and: is a slash not allowed here (the start, or after a slash)
    seen = set(todo)
    for i, j, slash in todo:
        if (i, j, slash) == (len(a), len(b), False):
            return True
        step = {(i + 1, j, slash)} if a[i : i + 1] == ["*"] else set()
        step |= {(i, j + 1, slash)} if b[j : j + 1] == ["*"] else set()
        if i < len(a) and j < len(b):
            step |= {(i + (a[i] != "*"), j + (b[j] != "*"), c == "/") for c in chars if not (slash and c == "/") and matches(c, [a[i]]) and matches(c, [b[j]])}
        todo += step - seen
        seen |= step
    return False


def _covered(path: str, globs) -> bool:
    """Is this real file (never read as a glob or a folder) one of the risk paths, matched by one, or under one?"""
    p = _path(path)
    return any(p == g or matches(p, [g]) or p.startswith(g + "/") for g in map(_path, globs))


def _reads(p: str) -> list[str]:
    """The globs a risk path stands for: itself and, for a folder, what is under it. Only the text is known: a name with * or ? is no folder, one with an extension (a.css, not .github or v0.6) is a file unless
    it is written with a slash at its end, and any other name (README too) may be a folder, so it keeps the lock."""
    q = _path(p)
    file = set(q) & set("*?") or re.search(r"[^/]\.[a-z0-9]*[a-z][a-z0-9]*$", q) and p[-1:] not in ("/", "\\")
    return [q] if file else [q, glob.escape(q) + "/?*"]


def _pairs(a: dict, b: dict) -> list[tuple[str, str]]:
    """The risk paths of a and b that overlap: some path is covered by both (see _reads), or one's text is covered by the other."""
    both = [(x, y, _path(x), _path(y)) for x in a["risk_paths"] for y in b["risk_paths"]]
    return [(p, q) for x, y, p, q in both if _covered(p, [q]) or _covered(q, [p]) or set(p + q) & set("*?[") and any(_meet(g, h) for g in _reads(x) for h in _reads(y))]


def clear(repo: Path, path: Path) -> None:
    """Free a scratch path: git removes the worktree there; what it cannot remove is renamed to <path>.left-<n> and named on stderr, never deleted. A folder with a junction that leads out of it is not given to git, which would empty the folder the junction points to (12-26, git 2.45). OSError, naming the folder, when the rename fails."""
    links = [path] * os.path.isjunction(path)
    for d, names, _ in () if links else os.walk(path):
        links += [Path(d, n) for n in names if os.path.isjunction(os.path.join(d, n))]
        names[:] = [n for n in names if Path(d, n) not in links]  # os.walk goes into a junction: one back to a folder above it never ends
    if all(inside(os.path.realpath(p), [path.parent.resolve() / path.name]) for p in links):
        git(repo, "worktree", "remove", "--force", str(path), check=False)
    if os.path.lexists(path) and (links[:1] == [path] or path.is_symlink() or not path.is_dir() or os.listdir(path)):  # an empty folder (a child process still holds it) is free: git adds a worktree in it
        to = next(p for n in range(1, 10**6) if not os.path.lexists(p := path.with_name(f"{path.name}.left-{n}")))
        try:
            os.rename(path, to)
        except OSError as e:
            raise OSError(f"could not move the old scratch folder {path}: {e.strerror}") from e  # in the message: the gate records repr(), which leaves out an OSError's file name
        sys.stderr.buffer.write(f"forge: git did not remove an old scratch folder; moved {path} to {to}\n".encode())


@contextlib.contextmanager
def scratch(repo: Path, name: str, sha: str):
    """A detached worktree at sha under .claude/worktrees/, removed afterwards. FenceDown at its end when run() left a command in it unrun: a check, a probe or a gate then errs, whichever exit it read."""
    path = repo / ".claude" / "worktrees" / f"forge-{name}"
    clear(repo, path)
    git(repo, "worktree", "add", "-q", "--detach", "-f", "-f", str(path), sha)  # twice: a check killed inside this add leaves its git folder locked
    NOT_RUN.clear()
    try:
        yield path
        if NOT_RUN:
            raise FenceDown(NOT_RUN[0])
    finally:
        try:
            clear(repo, path)
        except OSError as e:  # the body's own result or error (green, FenceDown, a time-out) is the one its callers read; the next scratch() here raises if the folder is still held
            sys.stderr.buffer.write(f"forge: {e}\n".encode())
        finally:
            git(repo, "worktree", "prune", check=False)


@contextlib.contextmanager
def box_lock():
    """The machine-wide test lock, held for the body (off Windows there is none, so nothing waits). v0.6.31 (11-27: three whole-suite collections at once held 6.5 GB): a named mutex the OS frees if its holder dies; v0.6.32: seam runs too; v0.6.43: the test count is gone, seam runs keep the lock. FORGE_BOX_LOCK names another mutex: only the kit's own tests set it (tests/conftest.py), so they never wait for a real seam run."""
    k = ctypes.windll.kernel32 if os.name == "nt" else None
    lock = k and k.CreateMutexW(None, False, os.environ.get("FORGE_BOX_LOCK") or "Global\\forge-count-tests")
    try:
        lock and k.WaitForSingleObject(lock, 0xFFFFFFFF)
        yield
    finally:
        lock and (k.ReleaseMutex(lock), k.CloseHandle(lock))


def one_at_a_time(cmd: str, cwd: Path, timeout=None, steps: dict | None = None) -> tuple[int, str]:
    """(exit, output) of a seam run, one at a time on the box; the seconds waited for the lock are added to steps["lock_wait"], and steps["seam_env"] is the settings it ran under, when known (the caller takes it out)."""
    t0 = time.monotonic()
    with box_lock():
        if steps is None:
            return run(cmd, cwd, timeout=timeout)
        steps["lock_wait"] = round(steps.get("lock_wait", 0.0) + time.monotonic() - t0, 1)
        main = repo_tops(cwd)[1]  # as run() finds it
        env = seam_env(main)  # after the wait, which has no limit: forge.toml can be edited during it
        got = run(cmd, cwd, timeout=timeout)
        if env == seam_env(main):  # else edited around the run, and which of the two it read is unknown
            steps["seam_env"] = env
        return got


TEST_DEF, TEST_FILE = re.compile(r"^[ \t]*(?:async[ \t]+)?def[ \t]+(test\w*)", re.M), re.compile(r"(^|/)(test_[^/]*|[^/]*_test)\.py$", re.I)  # v0.6.43 (12-12 review): any case, as Windows paths


def diff_pairs(repo: Path, base: str, head: str) -> list[tuple[str, str]]:
    """Each changed file as (path on base, path on head); "" where it is not there."""
    return [("" if r[0][0] == "A" else r[1], "" if r[0][0] == "D" else r[-1]) for r in (x.split("\t") for x in git(repo, "diff", "-M", "--name-status", base, head, "--").splitlines())]


def tests_removed(repo: Path, base: str, head: str, cfg: dict) -> tuple[list[str], list[str]]:
    """v0.6.43: the check's test guard, read from the diff (no pytest collection: two were 36% of check time, 1.6-2.3 GB each, and 10 of 11 alarms were a killed one read as 0). Over the changed test files (test_globs, named test_*.py or *_test.py in any case) the `def test*` count on head is not below base's, and no test file is deleted or renamed away; else each file whose count fell is named. 12-12 review: definitions are counted, not names, so a renamed test passes, a test moved to another changed test file is kept and a method gone from one of two classes is seen. A line regex, not ast: it reads a head that does not parse. Known gaps: a cut parametrize case (the def stays), and a removal netted out by a new test in the set. Returns ("file (N -> M test defs)", the changed test files)."""
    test = lambda p: bool(p and matches(p, cfg["test_globs"]) and TEST_FILE.search(p))  # noqa: E731
    pairs = [(o, n) for o, n in diff_pairs(repo, base, head) if test(o) or test(n)]
    got = [(o or n, *(len(TEST_DEF.findall(git(repo, "show", f"{sha}:{p}"))) if test(p) else 0 for sha, p in ((base, o), (head, n))), test(o) and not test(n)) for o, n in pairs]
    fell = [f"{p} ({a} -> {b} test defs)" for p, a, b, gone in got if b < a or gone]
    return fell if any(g[3] for g in got) or sum(g[2] for g in got) < sum(g[1] for g in got) else [], sorted({p for pair in pairs for p in pair if test(p)})


# kit-check-names-weakened-tests: (skip or expected-failure marks and calls, an assertion), each on a line that is not a comment; skipif, skipIf and skipUnless never match
PY_WEAK = re.compile(r"^(?!\s*#).*?(\bmark\.(?:skip|xfail)\b|\bpytest\.(?:skip|xfail)\(|\bunittest\.(?:skip|expectedFailure)\b)"), re.compile(r"^(?!\s*#)(?:.*[:;])?\s*assert\b|^(?!\s*#).*\bassert[A-Z_]\w*\(")
JS_WEAK = re.compile(r"^(?!\s*(?://|/?\*)).*?(\b(?:it|test|describe)\.skip\(|\bxit\()"), re.compile(r"^(?!\s*(?://|/?\*)).*\bexpect\(")
JS_FILE = re.compile(r"\.[cm]?[jt]sx?$", re.I)


def tests_weakened(repo: Path, base: str, head: str, cfg: dict) -> list[str]:
    """The test files of base (renamed ones too) that the diff switches off or thins out: "file: adds mark.skip" for a skip or expected-failure mark or call on an added line, "file: fewer assertions (N -> M lines)". Read from the diff, no collection; it fails no card, it sends the card to a reviewer."""
    out = []
    for o, n in diff_pairs(repo, base, head):
        kinds = [JS_WEAK if JS_FILE.search(p) else PY_WEAK if TEST_FILE.search(p) else None for p in (o, n) if p and matches(p, cfg["test_globs"])]
        if len(kinds) < 2 or None in kinds:  # a new or deleted file (tests_removed names the deleted), or no test file
            continue
        skip, check = kinds[1]
        added = [x[1:] for x in git(repo, "diff", "-M", "-U0", "--text", "--no-color", "--no-ext-diff", base, head, "--", *{o, n}).split("\n") if x[:1] == "+" and x[:4] != "+++ "]
        if marks := sorted({m[1].rstrip("(") for x in added if (m := skip.search(x))}):
            out.append(f"{n}: adds {', '.join(marks)}")
        a, b = (sum(bool(check.search(x)) for x in git(repo, "show", f"{sha}:{p}").split("\n")) for sha, p in ((base, o), (head, n)))
        out += [f"{n}: fewer assertions ({a} -> {b} lines)"] if b < a else []
    return out


def alive(pid: int) -> bool:
    """Is a process with this pid still running? Windows asks the kernel; os.kill there would end it."""
    if pid <= 0 or os.name != "nt":
        return pid > 0 and Path(f"/proc/{pid}").exists()
    k32 = ctypes.windll.kernel32
    handle = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return k32.GetLastError() == 5  # access denied: it exists
    code = ctypes.c_ulong()
    k32.GetExitCodeProcess(handle, ctypes.byref(code))
    k32.CloseHandle(handle)
    return code.value == 259  # STILL_ACTIVE


def born(pid: int) -> float:
    """When the process with this pid started (epoch seconds), else inf: no such process, or not Windows. A pid the system gave to another program after its owner died was born after its owner's pid file was written (v0.6.10, D)."""
    if pid <= 0 or os.name != "nt":
        return float("inf")
    k32, t = ctypes.windll.kernel32, (ctypes.c_ulonglong * 4)()
    k32.OpenProcess.restype = ctypes.c_void_p  # a HANDLE, not the default int
    handle = ctypes.c_void_p(k32.OpenProcess(0x1000, False, pid))  # PROCESS_QUERY_LIMITED_INFORMATION
    got = handle.value and k32.GetProcessTimes(handle, *(ctypes.byref(t, 8 * i) for i in range(4)))
    handle.value and k32.CloseHandle(handle)
    return (t[0] - 116444736000000000) / 1e7 if got else float("inf")  # FILETIME: 100 ns since 1601


def mem_used() -> float | None:  # v0.6.28: physical RAM used % from GlobalMemoryStatusEx (a DWORD length and load, then 64-bit sizes); None off Windows
    with contextlib.suppress(AttributeError, OSError):
        return round(100 * (1 - b[2] / b[1]), 1) if ctypes.windll.kernel32.GlobalMemoryStatusEx(b := (ctypes.c_ulonglong * 8)(64)) else None
    return None


def guard_killed(t0: float, t1: float) -> str:
    """v0.6.43 (12-12 review): the RAM guard's first KILLED line between t0 and t1 (epoch seconds), else "": the one sign of a red under the guard (RAM read after a run is none: this box sits at 75-91%, and real reds parked). The log (env FORGE_MEM_EVENTS, else %LOCALAPPDATA%/stack-load/mem_guard-events.log) stamps HH:MM:SS with no date: only the lines after its last midnight (where times fall) of a file written that day count; a run across midnight finds none."""
    log, (a, b) = Path(os.environ.get("FORGE_MEM_EVENTS") or Path(os.environ.get("LOCALAPPDATA", ".")) / "stack-load" / "mem_guard-events.log"), (time.strftime("%H:%M:%S", time.localtime(t)) for t in (t0, t1))
    with contextlib.suppress(OSError):
        lines = log.read_text(encoding="utf-8", errors="replace").splitlines() if time.localtime(log.stat().st_mtime)[:3] == time.localtime(t0)[:3] == time.localtime(t1)[:3] else []
        return next((x[:100] for x in lines[max((i for i in range(1, len(lines)) if lines[i][:8] < lines[i - 1][:8]), default=0) :] if " KILLED " in x and a <= x[:8] <= b), "")  # today's lines: after the last place the times fall
    return ""


def twice(fn, key: str, steps: dict, reruns: dict, memory: dict | None = None):
    """A head run (exit, output) that fails waits for RAM under MEM_RESUME (bounded; mem_used None = no wait), then runs once more; the second answer counts, both exits go to reruns[key]. A TimeoutError is not rerun.
    v0.6.43: a first red with a KILLED line of the RAM guard in its window (guard_killed) puts both runs' lines in memory[key]; both signed is "killed under memory", which check_card names instead of the card's fault."""
    t0, got, waited = time.time(), fn(), 0
    if got[0]:
        first, ram = guard_killed(t0, time.time()), mem_used() or 0
        while waited < RERUN_WAIT_S and ram >= MEM_RESUME:
            time.sleep(RERUN_POLL_S)
            waited += RERUN_POLL_S
            ram = mem_used() or 0
        steps["rerun_wait"], t0 = steps.get("rerun_wait", 0) + waited, time.time()
        reruns[key] = [got[0], (got := fn())[0]]
        if first and memory is not None:
            memory[key] = [first, got[0] and guard_killed(t0, time.time()) or ""]
    return got


def stale(lock: Path, limit_s: float) -> bool:
    """One rule for a pid lock (run_loop.pid, gates/LOCK, runner.pid; a bare pid or JSON with "pid"): stale when its owner is dead, or the lock is older than the longest life its owner can have (a reused pid is alive but not it), or it is
    unreadable and not just being written. Also when the pid's process started after the lock was written: a reused pid, with or without a reboot. A start time that cannot be read (born: inf) says nothing."""
    try:
        text, written = lock.read_text(encoding="utf-8").strip(), lock.stat().st_mtime
    except OSError:
        return False
    age = time.time() - written
    try:
        pid = json.loads(text)
        pid = int(pid["pid"] if isinstance(pid, dict) else pid)
    except (ValueError, KeyError, TypeError):
        return age > 10
    return age > limit_s or age > uptime_s() or not alive(pid) or written < born(pid) < float("inf")


def uptime_s() -> float:
    """Seconds since this machine booted (infinity when unknown). A lock written before the boot names a pid the reboot freed: Windows hands it out again, so alive() would trust it (11-26: a 0x1A crash at 23:00 left runner.pid naming 1236, which
    became msedgewebview2.exe; the runner sat busy for 41 minutes until the driver moved the lock)."""
    try:
        if os.name == "nt":
            k32 = ctypes.windll.kernel32
            k32.GetTickCount64.restype = ctypes.c_ulonglong
            return k32.GetTickCount64() / 1000
        return float(Path("/proc/uptime").read_text(encoding="utf-8").split()[0])
    except (OSError, AttributeError, ValueError):
        return float("inf")


def overlay(repo: Path, wt: Path, base: str, head: str, cfg: dict) -> list[str]:
    """Lay the test files (test_globs) the card added or changed since base over the worktree at base."""
    changed = git(repo, "diff", "--name-only", "--diff-filter=AMR", base, head, "--").splitlines()
    if files := [p for p in changed if matches(p, cfg["test_globs"])]:
        git(wt, "checkout", head, "--", *files)
    return files


def type_count(cmd: str, wt: Path, limit: float) -> int | None:
    """Run type_cmd in wt: its error count (the number before "error(s)" on the last line that has one), 0 when none is printed and it exits 0, None when unreadable. The gate and the check read it alike."""
    code, out = run(cmd, wt, timeout=limit)
    return int(found[-1]) if (found := re.findall(r"(\d+) errors?\b", out)) else (None if code else 0)


def claims_failed(wt: Path, claims, limit: float) -> list[str]:
    """A card's claims are "<command> == <value>": run each command in wt; the claim holds when its output (stripped) is the value. Returns the claims that do not hold, each with what the command printed."""
    bad = []
    for claim in claims:
        cmd, _, want = str(claim).rpartition(" == ")
        got = run(cmd, wt, timeout=limit)[1].strip() if cmd else "(no ' == ' in the claim)"
        if got != want.strip():
            bad.append(f"{claim} (got {got[:80]!r})")
    return bad


RED_LINE = re.compile(r"^(?:FAILED|ERROR) (.+?)(?: - .*)?$|^\[gw\d+\] \[\s*\d+%\] (?:FAILED|ERROR) (\S+)|worker '\w+' crashed while running '(.+?)'|^_+ ERROR collecting (.+?) _+$", re.M)
DRIVER_LANDING = "driver_landing.pid"  # v0.6.24 (R3): planning's line.py land holds it (a bare pid or {"pid": n}) while a driver landing runs; stale by close.stale
MAIN_REDS = "main_reds.json"  # v0.6.12 (R3): {"reds": {test id: {first_seen, last_seen, base_sha}}}: the one list of tests red on main; the gate writes it, planning's line.py land reads it


def failed_ids(out: str) -> set[str]:
    """The failing ids a pytest run printed (v0.6.12 (R4) RED_LINE: -rfE summary lines, xdist progress and crashed workers, uncollectable files; a parametrized id may hold spaces, the " - " message is cut). Empty when it printed none (a timeout, a crash before any summary): the gate then records the log's tail. FenceDown for a command that was not run: the gate rewrites main_reds.json on these ids before its scratch() ends."""
    if out in NOT_RUN:
        raise FenceDown(out)
    return {x.strip() for m in RED_LINE.finditer(out) for x in m.groups() if x and x.strip()}


def alone_cmd(cmd: str) -> str:
    """v0.6.12 (R4): cmd for one test alone: pytest's -n/--numprocesses (xdist) and -m (a marker filter could deselect it, which is no pass) go; the interpreter's `-m pytest` stays."""
    head, word, tail = cmd.partition("pytest")
    return head + word + re.sub(r"\s(?:-n\s*\S+|--numprocesses[=\s]\S+|-m\s+(?:\"[^\"]*\"|'[^']*'|\S+))", "", tail)


def main_reds(repo: Path, base: str = "", add=(), drop=()) -> dict:
    """v0.6.12 (R3): the tests known red on main. With add or drop: ids red on main at base are recorded (first_seen kept, last_seen now), ids seen passing there forgotten; the file is written whole."""
    now, data = datetime.datetime.now().isoformat(timespec="seconds"), read_json(state_dir(repo) / MAIN_REDS, {})
    reds = dict(r) if isinstance(data, dict) and isinstance(r := data.get("reds"), dict) else {}
    if add or drop:
        reds = {i: v for i, v in sorted({**reds, **{i: {"first_seen": (reds.get(i) or {}).get("first_seen") or now, "last_seen": now, "base_sha": base} for i in add}}.items()) if i not in drop}
        write_synced(tmp := state_dir(repo) / f"{MAIN_REDS}.tmp", json.dumps({"reds": reds}, ensure_ascii=False, indent=1))
        os.replace(tmp, state_dir(repo) / MAIN_REDS)
    return reds


def probe(repo: Path, slug: str, prop: str, cfg: dict, claims=()) -> dict:
    """Before a card goes to ready: its done_when on main, with card/<slug>'s tests laid over it when that branch exists (check_card's overlay). A property that already passes there tests no change, so the card is refused."""
    main, head = (git(repo, "rev-parse", cfg["main"]), git(repo, "rev-parse", "-q", "--verify", f"card/{slug}", check=False))
    try:
        with scratch(repo, f"probe-{slug}", main) as wt:
            bad = claims_failed(wt, claims, cfg["suite_timeout_min"] * 60)
            files = overlay(repo, wt, git(repo, "merge-base", main, head), head, cfg) if head else []
            code = run(prop, wt, timeout=cfg["suite_timeout_min"] * 60)[0]
    except (TimeoutError, FenceDown) as exc:
        return {"passes_on_base": None, "error": str(exc), "base_sha": main, "overlay": [], "claims_failed": []}
    return {"passes_on_base": code == 0, "exit": code, "base_sha": main, "overlay": files, "claims_failed": bad}


def check_card(repo: Path, slug: str, base: str | None, head: str, prop: str, cfg: dict, board_tier: str = "low", claims=(), risk_paths=()) -> dict:
    """Measure the card's commits ourselves: property red on base (with the card's tests), green on head. The base is where head left main, whatever the builder says; the result is saved for the gate in forge/checks/."""
    cfg = {**cfg, "pin_tests": cfg.get("pin_check_tests") or cfg["pin_tests"]}  # v0.6.36 (K4): in a check, the pin list is the check's own when forge.toml names one
    head = git(repo, "rev-parse", head)
    claimed, base = base, git(repo, "merge-base", cfg["main"], head)
    bad = []  # claims that do not hold on base
    limit = cfg["suite_timeout_min"] * 60  # every run of the check has the suite's timeout
    seam, env = (cfg.get("seam_cmd") or "").replace("{base}", base).replace("{head}", head), None  # env: the settings the last seam_head run had; None when unknown
    pins = f"{cfg['full_cmd']} {' '.join(cfg['pin_tests'])}" if cfg["pin_tests"] and any(matches(p, cfg["pin_paths"]) for p in git(repo, "diff", "--no-renames", "--name-only", f"{base}...{head}", "--").splitlines()) else ""
    seam_head, seam_main, pin_head, steps, reruns, memory, t0 = set(), set(), set(), {"lock_wait": 0.0}, {}, {}, time.monotonic()
    started = datetime.datetime.now().isoformat(timespec="seconds")
    lap = lambda step, value=None: steps.update({step: max(round(time.monotonic() - t0 - sum(steps.values()), 1), 0.0)}) or value  # noqa: E731  # v0.6.10 (H, row 11): each step's seconds since the one before

    def seam_run():
        nonlocal env
        got = one_at_a_time(seam, wt, limit, steps)
        env = steps.pop("seam_env", None)  # out before lap adds up the seconds in steps
        return got

    killed = lambda key, why: f"killed under memory: {key} red on both runs ({' then '.join(memory[key])}); a rerun, not a fix round" if all(memory.get(key, [""])) else why  # noqa: E731  # v0.6.43
    (removed, _), weakened = lap("test_diff", (tests_removed(repo, base, head, cfg), tests_weakened(repo, base, head, cfg)))
    types, tcmd, tbase = None, cfg.get("type_cmd") or "", cfg.get("type_baseline", 0)  # kit-check-runs-types: the card's own type check
    try:
        with scratch(repo, f"seam-{slug}", head) if seam else contextlib.nullcontext() as wt:  # a worktree of its own: a file done_when leaves cannot turn the seam green (a gate leans on that pass), nor one the seam leaves done_when
            seam_exit, seam_out = lap("seam_head", twice(seam_run, "seam_head", steps, reruns, memory)) if seam else (0, "")
            if seam_exit and (seam_head := failed_ids(seam_out)):  # v0.6.9 (W17 5): the same picks on base, without the card's tests
                seam_main = failed_ids(lap("seam_base", (git(wt, "checkout", "-q", "--detach", "-f", base), one_at_a_time(seam, wt, limit, steps), steps.pop("seam_env", None))[1])[1])
        with scratch(repo, f"check-{slug}", head) as wt:
            lap("worktree")
            head_exit = lap("property_head", twice(lambda: run(prop, wt, timeout=limit), "property_head", steps, reruns, memory)[0])
            pin_exit, pin_out = lap("pins_head", run(pins, wt, timeout=limit)) if pins else (0, "")  # v0.6.27 (R1b): the card that moves a count re-pins it, before the gate finds it
            types = {"head": lap("types_head", type_count(tcmd, wt, limit)), "base": None, "baseline": tbase} if tcmd else None
            lap("checkout_base", git(wt, "checkout", "-q", "--detach", "-f", base))
            if types and (types["head"] is None or types["head"] > tbase):  # kit-check-runs-types: over the baseline (or unread), main's count decides; before the card's tests go over it
                types["base"] = lap("types_base", type_count(tcmd, wt, limit))
            pin_main = failed_ids(lap("pins_base", run(pins, wt, timeout=limit))[1]) if pin_exit and (pin_head := failed_ids(pin_out)) else set()  # main's pins, before the card's tests go over it
            bad = lap("claims", claims_failed(wt, claims, limit))
            lap("overlay", overlay(repo, wt, base, head, cfg))
            base_exit = lap("property_base", run(prop, wt, timeout=limit)[0])
        reasons = []
        if head_exit != 0:
            reasons.append(killed("property_head", f"property fails on head (exit {head_exit})"))
        if base_exit == 0:
            reasons.append("property passes on base with the card's tests, so it does not test the change")
        reasons += [f"claim does not hold on base: {c}" for c in bad]
        h, b = (types["head"], types["base"]) if types else (0, None)
        if b is not None if h is None else h > tbase and (b is None or h > b):  # over the baseline and main, or unread where main reads
            reasons.append(f"types: {'no count' if h is None else f'{h} errors'} on head, {'no count' if b is None else b} on {cfg['main']}, baseline {tbase}")
        if seam_exit != 0 and not (seam_head and seam_head <= seam_main):  # every id red on head is red on main too: main's red, not the card's
            reasons.append(killed("seam_head", f"seam tests fail on head (exit {seam_exit}): {cfg['seam_cmd']}" + (f"; not red on {cfg['main']}: {', '.join(sorted(seam_head - seam_main)[:5])}" if seam_head else "")))
        reasons += [f"pin tests fail on head (exit {pin_exit}): re-pin them in this card: {', '.join(sorted(pin_head - pin_main)[:5]) or ' '.join(cfg['pin_tests'])}"] if pin_exit and not (pin_head and pin_head <= pin_main) else []
        reasons += [f"test functions removed on head: {', '.join(removed[:8])}" + (f" and {len(removed) - 8} more" if len(removed) > 8 else "")] if removed else []  # v0.6.43: was the collect-only count
    except (TimeoutError, FenceDown) as exc:
        reasons, head_exit, base_exit = [f"timed out: {exc}" if isinstance(exc, TimeoutError) else str(exc)], None, None
    if claimed and git(repo, "rev-parse", claimed, check=False) != base:
        reasons.append(f"base {claimed[:12]} is not where the card left {cfg['main']} ({base[:9]})")
    changed = git(repo, "diff", "--no-renames", "--name-only", f"{base}...{head}", "--").splitlines()
    only_base = len(reasons) == 1 and reasons[0].startswith("property passes on base")  # green on head, no other fault
    code = [p for p in changed if not matches(p, cfg["test_globs"]) or Path(p).name == "conftest.py"] if only_base else []  # product files and conftest.py
    tests_only = only_base and bool(changed) and not code and bool(risk_paths) and all(matches(p, cfg["test_globs"]) and Path(p).name != "conftest.py" for p in risk_paths)  # v0.6.51 review B1: only a card that declares test paths only
    if tests_only:  # v0.6.9 (W17): green on head and nothing but tests changed
        reasons = []
    elif code:  # v0.6.26 (11-26 pf-gx3d-controls-card: 2,194 lines of product code parked as "tests only")
        reasons = [f"done_when does not test the change: it passes on {cfg['main']} with the card's tests laid over it, but {len(code)} non-test file(s) changed ({', '.join(code[:3])}); name the card's own tests in done_when"]
    elif only_base:  # a diff inside the tests whose card declares code paths (or none): a builder that wrote only tests does not finish a code card
        reasons = [f"tests only: the card names code paths (or none) but card/{slug} changes tests only, and done_when passes on {cfg['main']} with them laid over it; build the change, or merge the branch by hand (git merge --no-ff card/{slug})"]
    outside = [p for p in changed if not _covered(p, risk_paths)]  # K15-2: none declared, all
    out = {
        "slug": slug,
        "ok": not reasons,
        "tests_only": tests_only,
        "reasons": reasons,
        "base_sha": base,
        "head_sha": head,
        "property_exit": {"base": base_exit, "head": head_exit},
        "reruns": reruns,
        "under_memory": memory,  # v0.6.43: the signs of the RAM guard per rerun key
        "tests_removed": removed,
        "tests_weakened": weakened,
        "seam_red_on_main": sorted(seam_head & seam_main),  # for the nightly card: no gate runs seam picks, so main carries these until a card fixes them
        "tier": "high" if board_tier == "high" or outside or weakened else tier(repo, base, head, cfg)["tier"],  # kit-outside-paths-review: a diff outside its risk_paths, or one that weakens a test, is reviewed
        "outside_risk_paths": outside,
        "started": started,
        "ended": datetime.datetime.now().isoformat(timespec="seconds"),
        "steps": {**steps, "total": round(time.monotonic() - t0, 1)},  # a timed-out check has the steps it finished
        **({"seam_cmd": cfg["seam_cmd"]} if "seam_head" in steps else {}),  # the command seam_head ran, as forge.toml had it: a gate leaves out only that very one (gate.seam_passed)
        **({"seam_env": env} if env and "seam_head" in steps else {}),  # and only under the settings it ran under
        **({"types": types} if types else {}),  # kit-check-runs-types: head, base (run only over the baseline), baseline
    }  # the board only raises it
    put(repo, "checks", slug, out)
    return out


def tier(repo: Path, base: str, head: str, cfg: dict) -> dict:
    hits = [p for p in git(repo, "diff", "--no-renames", "--name-only", f"{base}...{head}", "--").splitlines() if matches(p, cfg["high_risk"])]
    return {"tier": "high" if hits else "low", "high_risk_paths": hits}


def ledger_line(repo: Path, card: dict, res: dict, cfg: dict) -> dict:
    product = 0  # changed lines outside the harness globs
    for row in git(repo, "diff", "--no-renames", "--numstat", f"{res['base_sha']}...{card.get('head_sha', _branch(card))}").splitlines():
        added, deleted, path = row.split("\t", 2)
        if not matches(path, cfg["harness_globs"]) and added != "-":
            product += int(added) + int(deleted)
    out = {"card": card["slug"], **{k: card.get(k) for k in LEDGER_KEYS}}
    out |= {"readers": card["readers"]} if card.get("readers") else {}  # what the readers before the first review found; only on a card that had some
    out |= {"second_pass": card["second_pass"]} if card.get("second_pass") else {}  # what the second builder repaired; only on a card that had or skipped the pass
    rec = record(repo, "checks", card["slug"])
    out["tier"], out["tests_only"] = rec.get("tier") or out["tier"], bool(rec.get("tests_only"))  # the tier the check decided, not the board's
    wall = round((datetime.datetime.now() - datetime.datetime.fromisoformat(card["started"])).total_seconds() / 60, 1) if card.get("started") else None  # first launch to merge
    out["minutes"] = wall if card.get("work_min") is None else float(card["work_min"])  # board.move sums building and checking spans; none recorded: the wall span
    date = datetime.datetime.now().isoformat(timespec="seconds")
    if first := card.get("released_first"):  # a card from before board.py kept its release has none of the three
        span = datetime.datetime.fromisoformat(date) - datetime.datetime.fromisoformat(first)
        out |= {"released": card.get("released"), "released_first": first, "release_to_land_min": round(span.total_seconds() / 60, 1)}
    return {
        **out,
        "waited_minutes": None if wall is None or out["minutes"] is None else round(max(wall - out["minutes"], 0), 1),
        "product_lines": product,
        "merged_sha": res["tested_sha"],
        "merge": card.get("merge"),
        "merge_sha": merge_of(repo, card["slug"], res["tested_sha"]) if card.get("merge") == "merged" else None,
        "gate": res["gate"],
        "flaky": res.get("flaky") or [],
        "quarantined": res.get("quarantined") or [],
        "date": date,
    }


def merge_card(wt: Path, slug: str, sha: str) -> str:
    """Merge a card's checked commit with a `Card: <slug>` trailer (--no-ff). "merged": a merge commit was made; "uptodate": the commit is already in the tree, so no merge commit exists; "conflict" otherwise."""
    before = git(wt, "rev-parse", "HEAD")  # a fixed identity: a missing git identity can never be the failure
    r = _git(wt, ["-c", "user.name=forge", "-c", "user.email=forge@localhost", "merge", "--no-ff", "-q", "-m", f"Merge card/{slug}\n\nCard: {slug}", sha])
    if r.returncode:
        if git(wt, "ls-files", "-u"):  # unmerged paths: a real conflict
            return "conflict"
        raise RuntimeError(f"git merge {sha[:9]} failed and left no conflict: {(r.stderr or r.stdout).strip()}")
    return "merged" if git(wt, "rev-parse", "HEAD") != before else "uptodate"


def merge_of(repo: Path, slug: str, ref: str) -> str:
    """The merge commit of a card on ref, found by its trailer line, never by message text."""
    return git(repo, "log", ref, "--first-parent", "--merges", "-1", "--format=%H", f"--grep=^Card: {slug}$", check=False)


def _branch(card: dict) -> str:
    return f"card/{card['slug']}"


def cleanup(repo: Path, card: dict, keep_branch: bool = False) -> None:
    """Remove the card's worktree (named, on its branch, or a worktree-* at its tip), that branch, card/<slug>."""
    if repo in PLAIN:  # no git, so nothing of the card's to remove
        return
    norm = lambda p: os.path.normcase(str(Path(p).resolve()))  # noqa: E731
    tip, wanted = (git(repo, "rev-parse", _branch(card), check=False), str(card.get("worktree") or ""))
    if not norm(wanted or repo).startswith(norm(repo / ".claude" / "worktrees") + os.sep):
        wanted = ""  # the builder names its worktree; only one under .claude/worktrees/ is removed by that name
    for block in git(repo, "worktree", "list", "--porcelain").split("\n\n")[1:]:  # [0] is the main repo
        fields = dict(line.split(" ", 1) for line in block.splitlines() if " " in line)
        path, branch = (fields.get("worktree", ""), fields.get("branch", "").removeprefix("refs/heads/"))
        ours = fields.get("HEAD") == tip and (branch.startswith("worktree-") or not branch and norm(path).startswith(norm(repo / ".claude" / "worktrees") + os.sep))  # v0.6.5: a fix or pin round detaches at the tip
        if path and (branch == _branch(card) or ours or (wanted and norm(path) == norm(wanted))):
            git(repo, "worktree", "remove", "--force", path, check=False)
            if (branch := branch or f"worktree-{Path(path).name}").startswith("worktree-"):  # a detached worktree left its own branch behind
                git(repo, "branch", "-D", branch, check=False)
    if not keep_branch:  # a gate conflict keeps card/<slug>, so the stale work stays visible
        git(repo, "branch", "-D", _branch(card), check=False)


def read_json(path: Path, default, errors=(OSError, ValueError)):
    """The JSON in path, or default when reading raises one of errors (missing, unreadable, not JSON)."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except errors:
        return default


def record(repo: Path, kind: str, slug: str, safe: bool = False) -> dict:
    """A script-written record under forge/<kind>/<slug>.json (checks, reviews), or {}. A corrupt file raises, unless safe (the start of a run, the scope pick): then it, and a record that is not an object, is no record."""
    x = read_json(state_dir(repo) / kind / f"{slug}.json", {}, (OSError, ValueError) if safe else FileNotFoundError)
    return x if isinstance(x, dict) else {}


def put(repo: Path, kind: str, slug: str, rec, text: bool = False) -> None:
    """Write a script record under forge/<kind>/: <slug>.json, or <slug>.diff for text. Synced to a temp file, then swapped in: a crash leaves the old record or the new one."""
    path = state_dir(repo) / kind / f"{slug}.{'diff' if text else 'json'}"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.urandom(8).hex()}.tmp")  # its own name: no other writer swaps it away (random: Windows' time_ns repeats for 15 ms)
    try:
        write_synced(tmp, rec if text else json.dumps(rec, ensure_ascii=False), newline="")
        for tries in range(60, 0, -1):  # Windows refuses the swap while another process reads the record (board.py's _retry)
            try:
                return os.replace(tmp, path)
            except PermissionError:
                if tries == 1:
                    raise
                time.sleep(0.02)
    finally:
        tmp.unlink(missing_ok=True)


def review(repo: Path, slug: str, head: str, verdict: str, blockers: int, mediums: int, model: str, tier_: str = "", round_: int = 0) -> dict:
    """Record one review of the card's commit in forge/reviews/ (the card's last one; merge needs an accepting one for a high tier) and in forge/verdicts/, which keeps every one: a file per round, commit and verdict, so a command run twice is one record."""
    tier_ = tier_ or record(repo, "checks", slug, True).get("tier") or "high"
    rec = {"slug": slug, "head_sha": git(repo, "rev-parse", head), "round": round_, "tier": tier_, "verdict": verdict, "blockers": blockers, "mediums": mediums, "model": model, "date": datetime.datetime.now().isoformat(timespec="seconds")}
    put(repo, "reviews", slug, rec)
    put(repo, "verdicts", f"{slug}-r{round_}-{rec['head_sha'][:9]}-{verdict}", rec)
    return rec


def verdicts(repo: Path, since: str = "") -> dict:
    """The reviews recorded in forge/verdicts/ since a date, counted per tier and verdict."""
    out = {t: dict.fromkeys(VERDICTS, 0) for t in ("high", "low")}
    for path in (state_dir(repo) / "verdicts").glob("*.json"):
        rec = record(repo, "verdicts", path.stem, True)
        if rec and rec["date"] >= since:
            out[rec["tier"]][rec["verdict"]] += 1
    return out


def accepted(rv: dict, head: str) -> bool:
    """A review record that accepts exactly this commit and lists no blocker."""
    return rv.get("head_sha") == head and rv.get("verdict") == "accept" and not rv.get("blockers")


def needs_review(repo: Path, card: dict, base: str, cfg: dict) -> str | None:
    """A high-tier card (by its check record or by its diff; no record counts as high) merges only with an accepting review of the very commit the gate tested, listing no blocker."""
    head = str(card.get("head_sha") or "")
    high = (record(repo, "checks", card["slug"]).get("tier") or "high") == "high"
    high = high or tier(repo, base, head, cfg)["tier"] == "high"
    return f"{card['slug']} is high tier and has no accepting review without blockers of {head[:9]}" if high and not accepted(record(repo, "reviews", card["slug"]), head) else None


def rebase(repo: Path, slug: str, cfg: dict) -> tuple[int, dict]:
    """A card that conflicted in a gate: replay its checked commit's work onto main in a scratch worktree and move card/<slug> there (it must pass close.py check again before any gate). Exit 1: a real conflict; nothing moves."""
    ref, main = f"refs/heads/card/{slug}", git(repo, "rev-parse", cfg["main"])
    head = git(repo, "rev-parse", "-q", "--verify", ref, check=False)
    if not head or record(repo, "checks", slug).get("head_sha") != head:
        return 1, {"ok": False, "slug": slug, "reason": f"card/{slug} is not the commit its last check measured"}
    with scratch(repo, f"rebase-{slug}", head) as wt:
        if not ok(wt, "-c", "user.name=forge", "-c", "user.email=forge@localhost", "rebase", "-q", main):
            git(wt, "rebase", "--abort", check=False)
            diff = _git(repo, ["diff", f"{main}...{head}"]).stdout  # unstripped, so it ends with its newline and applies
            if len(diff) > 200_000:  # cut between files, never mid-hunk
                diff = diff[: diff.rfind("\ndiff --git", 0, 200_000) + 1 or 200_000]  # one file over the cap: cut raw, never save an empty diff
            put(repo, "conflicts", slug, diff, text=True)  # for the rebuild
            return 1, {"ok": False, "slug": slug, "reason": f"{head[:9]} does not rebase onto {cfg['main']} {main[:9]}"}
        new = git(wt, "rev-parse", "HEAD")
    git(repo, "update-ref", ref, new, head)  # only from the head that was checked
    if (rv := record(repo, "reviews", slug)).get("head_sha") == head and rv.get("verdict") == "accept":
        put(repo, "reviews", slug, {**rv, "rebased_to": new})  # kept by advance once the rebased commit checks green
    return 0, {"ok": True, "slug": slug, "base_sha": main, "head_sha": new}


def board_card(repo: Path, slug: str) -> dict:
    """The board's card of this slug. A slug that is not on the board, or could name a path, is refused: records are files named after it."""
    from board import SLUG, load  # board imports close, so not at the top

    card = next((c for c in load(repo) if c["slug"] == slug and SLUG.fullmatch(slug)), None)
    if card is None:
        raise SystemExit(f"no card {slug} on the board")
    return card


def check_slug(repo: Path, slug: str, base: str | None, head: str | None, cfg: dict) -> tuple[dict, dict]:
    """check_card for a board card: the property, tier and claims come from the board. Returns (card, check)."""
    card = board_card(repo, slug)
    prop, tier_, claims = card["done_when"], str(card.get("tier") or "low"), card.get("claims") or ()
    return card, check_card(repo, slug, base, head or f"card/{slug}", prop, cfg, tier_, claims, card.get("risk_paths") or ())


def advance(repo: Path, a, cfg: dict, guard: bool = False) -> tuple[int, dict]:
    """check -> tier -> ready for review in one call: close.py check (its record carries the tier), and when it passes the board card is recorded as checking with the build's base, the checked head, worktree, launches and rounds. With guard (the
    detached run), a card the board moved while the check ran (parked, returned, or synced to ready and rebuilt by a later run: v0.6.10, D) is not moved."""
    from board import load, move  # board imports close, so not at the top

    ref, given = f"refs/heads/card/{a.slug}", getattr(a, "head", None)  # v0.6.12 (R2): the builder's HEAD, which its sandbox could not move card/<slug> to
    tip, head = git(repo, "rev-parse", "-q", "--verify", ref, check=False), given and git(repo, "rev-parse", "-q", "--verify", f"{given}^{{commit}}", check=False)
    if given and (why := f"head {given[:12]} is not a commit" if not head else f"head {head[:9]} is not a descendant of card/{a.slug} ({tip[:9]}); not checked" if tip and not ok(repo, "merge-base", "--is-ancestor", tip, head) else ""):
        return 1, {"slug": a.slug, "ok": False, "reasons": [why], "head_sha": tip or head or "", "property_exit": {}}
    card, out = check_slug(repo, a.slug, a.base, head, cfg)
    rv = record(repo, "reviews", a.slug)  # a clean rebase keeps the accepting review once the new commit checks green
    out["review_kept"] = out["ok"] and rv.get("rebased_to") == out["head_sha"]
    if out["review_kept"]:
        put(repo, "reviews", a.slug, {**{k: v for k, v in rv.items() if k != "rebased_to"}, "head_sha": out["head_sha"], "rebased_from": rv["head_sha"]})
    if guard and out["ok"] and next((c.get("moved") for c in load(repo) if c["slug"] == a.slug), None) != card.get("moved"):
        return 1, {**out, "ok": False, "reasons": [f"card {a.slug} was moved while its check ran (it was in {card['status']}); not moved"], "status": card["status"]}
    if given and out["ok"] and out["head_sha"] != tip and not ok(repo, "update-ref", ref, out["head_sha"], tip or "0" * 40):  # v0.6.12 (R2): the kit moves card/<slug> to the checked commit, only from the tip it saw (none: created)
        out.update(ok=False, reasons=[f"card/{a.slug} moved while its check ran; not moved to {out['head_sha'][:9]}"])
        put(repo, "checks", a.slug, out)  # the gate merges only a passing check's head
        return 1, {**out, "status": card["status"]}
    if out["ok"]:
        sets = [f"{k}={v}" for k, v in (("base_sha", out["base_sha"]), ("head_sha", out["head_sha"]), ("worktree", a.worktree), ("launches", a.launches), ("rounds", a.rounds)) if v not in (None, "")]
        move(repo, a.slug, "checking", f"checked {out['head_sha'][:9]}, {out['tier']} tier: ready for review", sets)
    return (0 if out["ok"] else 1), {**out, "status": "checking" if out["ok"] else card["status"]}


def _forward(a) -> list[str]:
    """advance's own flags, rebuilt from the parsed ones for the detached process."""
    flags = [("--slug", a.slug), ("--base", a.base), ("--head", a.head), ("--worktree", a.worktree), ("--launches", a.launches), ("--rounds", a.rounds)]
    return [t for k, v in flags if v not in (None, "") for t in (k, str(v))]


def advance_path(repo: Path, aid: str) -> Path:
    if not re.fullmatch(r"a[\w-]{1,40}", aid):
        raise SystemExit(f"bad advance id {aid!r}")
    return state_dir(repo) / "advances" / f"{aid}.json"


def advance_run(repo: Path, aid: str, a, cfg: dict) -> int:
    """The detached half: advance, then its one JSON result to advances/<id>.json (tmp, then rename: a waiter never reads half of it)."""
    try:
        code, out = advance(repo, a, cfg, guard=True)
    except (Exception, SystemExit) as exc:  # noqa: BLE001  # a crash is still a result: the waiter parks the card with it
        code, out = 1, {"slug": a.slug, "error": f"advance crashed: {exc}"[:300]}
    path = advance_path(repo, aid)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    write_synced(tmp, json.dumps({**out, "advance": aid}, ensure_ascii=False), newline="")
    os.replace(tmp, path)
    return code


def advance_start(repo: Path, argv: list[str]) -> dict:
    """Launch advance detached, as gate.start does a gate: a check can outlast the runner's 10-minute tool limit. The id is new per attempt, so an older result of the same slug is never this one's."""
    folder = state_dir(repo) / "advances"
    folder.mkdir(parents=True, exist_ok=True)
    for old in folder.glob("a*"):  # results are read within hours; a day-old one is litter
        with contextlib.suppress(OSError):
            if time.time() - old.stat().st_mtime > 86400:
                old.unlink()
    aid = time.strftime("a%Y%m%d-%H%M%S-") + os.urandom(2).hex()
    pid = spawn_detached([sys.executable, str(Path(__file__).resolve()), "--repo", str(repo), "advance-run", aid, *argv], repo, folder / f"{aid}.log")
    (folder / f"{aid}.pid").write_text(str(pid), encoding="utf-8")
    return {"advance": aid}


def advance_pid(repo: Path, aid: str) -> int:
    try:
        return int(advance_path(repo, aid).with_suffix(".pid").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0


def advance_stop(repo: Path, aid: str) -> dict:
    """End the detached advance and everything it started (its pytest children), so a parked card's worktree is not used after it is cleaned."""
    pid = advance_pid(repo, aid)
    if pid and alive(pid):
        kill_tree(pid)
    return {"advance": aid, "stopped": bool(pid) and not alive(pid)}


def advance_wait(repo: Path, aid: str, max_s: float) -> dict:
    """Poll for the result; max_s stays under the 10-minute tool limit. Still running: {"advance": id, "running": true}."""
    path, deadline = advance_path(repo, aid), time.time() + max_s
    while (res := read_json(path, None)) is None and time.time() < deadline:  # a half-open file (sharing violation) is not yet a result
        if (pid := advance_pid(repo, aid)) and not alive(pid) and read_json(path, None) is None:  # killed (reboot, taskkill): no result will come
            return {"advance": aid, "error": "advance process died"}
        time.sleep(1)
    return res if isinstance(res, dict) and res.get("advance") == aid else {"advance": aid, "running": True}


def land(repo: Path, slug: str, gate: str, cfg: dict) -> tuple[int, dict]:
    """gate pass -> merge -> ledger -> cleanup -> board done, in one call, for the green gate that holds the card (--gate, else the newest). The merge takes the gate's other cards too; a card already in the ledger is a no-op."""
    from board import ledger, move

    if any(r.get("card") == slug for r in ledger(repo)):
        with contextlib.suppress(KeyError):  # merged, but a crash before the board moved it
            move(repo, slug, "done", "merged (landed earlier)")
        return 0, {"merged": True, "already": True, "cards": [slug]}
    for name in [gate] if gate else sorted((p.name for p in (state_dir(repo) / "gates").glob("g*")), reverse=True):
        res = read_json(state_dir(repo) / "gates" / name / "result.json", {}, FileNotFoundError)
        if res.get("status") == "green" and slug in [c["slug"] for c in res["included"]]:
            code, out = merge(repo, name, cfg)
            for s in out.get("cards", []):
                move(repo, s, "done", f"merged {out['main'][:9]} in gate {name}")
            return code, out
    return 1, {"merged": False, "reason": f"no green gate includes {slug}"}


def not_the_batch(repo: Path, res: dict) -> str:
    """What makes the tested commit other than the gate's base plus the kit's own merge of each included card, in order; "" when nothing does."""
    base = at = res["base_sha"]
    chain = git(repo, "rev-list", "--reverse", "--first-parent", f"{base}..{res['tested_sha']}").split()
    for card in res["included"]:
        head = card.get("head_sha") or ""
        if card.get("merge") == "uptodate" and ok(repo, "merge-base", "--is-ancestor", head, base):
            continue
        sha = chain.pop(0) if chain and card.get("merge") == "merged" else ""
        parents, _, body = git(repo, "log", "-1", "--format=%P%n%B", sha).partition("\n") if sha else ("", "", "")
        if parents.split() != [at, head] or [x for x in body.splitlines() if x.startswith("Card:")] != [f"Card: {card['slug']}"]:
            return f"no merge of {card['slug']} at {head[:9]} where the result says"
        if git(repo, "merge-tree", "--write-tree", at, head, check=False) != git(repo, "rev-parse", f"{sha}^{{tree}}"):  # the right parents, other files
            return f"the merge of {card['slug']} holds more or less than its two sides"
        at = sha
    return f"{len(chain)} commit(s) no card made" if chain else "" if at == res["tested_sha"] else "it is not named by its full sha"


def first_five(paths: list[str]) -> str:
    return ", ".join(paths[:5]) + (f", and {len(paths) - 5} more" if len(paths) > 5 else "")


def fast_forward(repo: Path, main: str, base: str, tested: str) -> str:
    """Move main from base to tested, in its folder too when that is on main; "" when done, else why not (main has not moved; a merge git gave up part-way leaves files it wrote, which the reason names and nothing puts back). git keeps an uncommitted edit to a file the landing leaves alone, but overwrites a staged file whose name differs from a landed one only in letter case, or that stands where the landing puts a folder (or the other way round): those count as the same file."""
    state = Path(git(repo, "rev-parse", "--absolute-git-dir"))
    rebased = [p.read_text(encoding="utf-8", errors="replace").strip() for p in state.glob("rebase-*/head-name")]  # HEAD is detached in a rebase, which ends by moving its branch
    if git(repo, "symbolic-ref", "--short", "-q", "HEAD", check=False) != main and f"refs/heads/{main}" not in rebased:
        git(repo, "update-ref", f"refs/heads/{main}", tested, base)
        return ""
    diff = ("diff", "--no-renames", "--name-only", "-z")  # --no-renames: a renamed file counts under both of its names
    got = [_git(repo, x) for x in (("ls-files", "-u", "-z"), (*diff, "--"), (*diff, "--cached", "--"), (*diff, base, tested, "--"))]  # not git(): its strip() eats a first path's leading space
    unmerged, folder, index, landed = ({*r.stdout.split("\0")} - {""} for r in got)
    if half := [n for n in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply") if (state / n).exists()] + ["unmerged index entries"] * bool(unmerged):
        return f"main's working tree has a half-finished git operation: {', '.join(half)}"
    if failed := [r.stderr.strip() for r in got if r.returncode]:  # no list is not an empty list
        return f"main's working tree could not be compared with this landing: {failed[0]}"
    over = lambda paths: {p[:i] for p in map(str.casefold, paths) for i in range(1, len(p) + 1) if p[i : i + 1] in ("", "/")}  # noqa: E731  # each path and every folder above it
    files, folders = {p.casefold() for p in landed}, over(landed)
    if both := sorted(p for p in folder | index if p.casefold() in folders or over([p]) & files):
        return f"main's working tree has uncommitted changes in files this landing changes: {first_five(both)}"
    absent = {p for p in landed if not os.path.lexists(repo / p)}
    r = _git(repo, ("merge", "--ff-only", "--no-autostash", "-q", tested))  # an autostash would unstage and rewrite the edits
    if not r.returncode:
        return ""
    differ = {*_git(repo, (*diff, "HEAD", "--")).stdout.split("\0")} & landed  # none did before the merge (both, above)
    wrote = sorted(differ | {p for p in absent if os.path.lexists(repo / p)})  # git diff does not show a file the landing adds
    return f"git refused the fast-forward of main: {(r.stderr + r.stdout).strip()}" + (f"; main's folder may be half written, these files now differ from main's commit: {first_five(wrote)}" if wrote else "")


def merge(repo: Path, gate: str, cfg: dict) -> tuple[int, dict]:
    """Move main to a green gate's tested commit. Exit 1: refused; exit 3: main moved, gate again."""
    from board import HELD, load

    if (res := read_json(state_dir(repo) / "gates" / gate / "result.json", ..., FileNotFoundError)) is ...:  # a null file is not missing
        return 1, {"merged": False, "reason": f"no result for gate {gate}"}
    base, tested, main = res.get("base_sha"), res.get("tested_sha"), cfg["main"]
    if res.get("status") != "green" or not tested:
        return 1, {"merged": False, "reason": f"gate is {res.get('status')}; a red batch never merges"}
    if not ok(repo, "merge-base", "--is-ancestor", base, tested):
        return 1, {"merged": False, "reason": "tested commit does not descend from the gate's base"}
    if why := not_the_batch(repo, res):
        return 1, {"merged": False, "reason": f"the tested commit is not the gate's base plus the merges of its cards: {why}"}
    for card in res["included"]:
        if why := needs_review(repo, card, base, cfg):
            return 1, {"merged": False, "reason": why}
    lock = state_dir(repo) / DRIVER_LANDING  # v0.6.24 (R3): a live driver landing lands first; this gate waits for it up to 8 minutes, then gates again (11-26: gate merges moved pf main under batch-a twice)
    busy = all(lock.exists() and not stale(lock, 4 * 3600) and not time.sleep(10) for _ in range(48))
    status = {c["slug"]: c["status"] for c in load(repo)}  # read after that wait, and before any "gate again": a new gate would move the card
    if held := [f"{c['slug']} is on hold ({status[c['slug']]})" for c in res["included"] if status.get(c["slug"]) in HELD]:  # the tested commit holds its code: the batch cannot land without it
        return 1, {"merged": False, "reason": f"{', '.join(held)}; the gate's commit holds its code, so nothing of it lands"}
    if busy:
        return 3, {"merged": False, "regate": True, "reason": f"a driver landing runs ({DRIVER_LANDING}); gate again"}
    if git(repo, "rev-parse", main) != base:
        return 3, {"merged": False, "regate": True, "reason": "main moved during the gate; gate again"}
    if moved := [c["slug"] for c in res["included"] if (tip := git(repo, "rev-parse", "-q", "--verify", f"refs/heads/{_branch(c)}", check=False)) and tip != c["head_sha"]]:  # v0.6.46: landing the old head would close the card and lose the new one
        return 3, {"merged": False, "regate": True, "reason": f"card/{moved[0]} moved since the gate tested it; gate again"}
    lines = [ledger_line(repo, card, res, cfg) for card in res["included"]]  # before main moves: a failure leaves main alone
    if why := fast_forward(repo, main, base, tested):
        return 1, {"merged": False, "reason": why}
    append_rows(state_dir(repo) / "ledger.jsonl", lines)
    errors = {}
    for card in res["included"]:  # main has moved: a failed cleanup is reported, never allowed to stop the rest
        try:
            cleanup(repo, card)
        except Exception as exc:  # noqa: BLE001
            errors[card["slug"]] = str(exc)
    return 0, {"merged": True, "main": tested, "cards": [c["slug"] for c in res["included"]], "cleanup_errors": errors}


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="close.py")
    p.add_argument("--repo")
    sub = p.add_subparsers(dest="cmd", required=True)
    cmds = {name: sub.add_parser(name) for name in ("check", "review", "verdicts", "advance", "advance-start", "advance-run", "advance-stop", "advance-wait", "land", "rebase")}
    for names, flags, how in (  # advance-start: advance, detached; prints {"advance": id}. advance-run: what it launches
        ("check review advance advance-start advance-run land rebase", "--slug", {"required": True}),
        ("advance-run advance-stop advance-wait", "aid", {}),
        ("check advance advance-start advance-run", "--base --head", {}),  # --head: the builder's HEAD (v0.6.12, R2). The property comes from the board, never from the caller
        ("advance advance-start advance-run", "--worktree", {"default": ""}),
        ("advance advance-start advance-run", "--launches --rounds", {"type": int}),
        ("advance-start", "--wait", {"action": "store_true", "help": "then wait up to --max seconds, as advance-wait does"}),
        ("advance-start advance-wait", "--max", {"type": float, "default": 540}),
        ("review", "--head", {"required": True}),
        ("review", "--verdict", {"required": True, "choices": VERDICTS}),
        ("review", "--blockers --mediums --round", {"type": int, "default": 0}),  # --round: fix rounds before this review
        ("review", "--tier", {"default": "", "choices": ("", "low", "high")}),  # not given: the check record's
        ("review", "--model", {"default": ""}),
        ("verdicts", "--since", {"default": ""}),
        ("land", "--gate", {"default": ""}),
    ):
        for name, flag in ((n, f) for n in names.split() for f in flags.split()):
            cmds[name].add_argument(flag, **how)
    a = p.parse_args(argv)
    try:
        code, out = answer(a)
    except (RuntimeError, ValueError, KeyError, TypeError, AttributeError, OSError, SystemExit) as exc:
        # a refusal is an answer too. RuntimeError: a git call failed; SystemExit: check_slug, advance_path; TypeError, AttributeError: a state file of the wrong shape
        why = str(exc) if isinstance(exc, (RuntimeError, SystemExit)) else f"{type(exc).__name__}: {exc}"
        code, out = 1, {"error": why, "reason": why}  # reason: what card-loop.js reads of a land
        sys.stderr.buffer.write((" ".join(why.split()) + "\n").encode("utf-8", "replace"))
    if out is not None:
        sys.stdout.buffer.write((json.dumps(out, ensure_ascii=False) + "\n").encode("utf-8", "replace"))
    return code


def answer(a) -> tuple[int, dict | None]:
    """The parsed command's exit code and JSON answer; None for advance-run, whose answer is its result file."""
    repo = plain_folder(a.repo) or repo_roots(Path(a.repo or ".").resolve(), os.environ)[0]  # the main repo, even from a worktree
    cfg = config(repo)
    if a.cmd == "check":
        out = check_slug(repo, a.slug, a.base, a.head, cfg)[1]
        code = 0 if out["ok"] else 1
    elif a.cmd == "review":
        board_card(repo, a.slug)
        code, out = 0, review(repo, a.slug, a.head, a.verdict, a.blockers, a.mediums, a.model, a.tier, a.round)
    elif a.cmd == "verdicts":
        code, out = 0, verdicts(repo, a.since)
    elif a.cmd == "rebase":
        code, out = rebase(repo, a.slug, cfg)
    elif a.cmd == "advance":
        code, out = advance(repo, a, cfg)
    elif a.cmd == "advance-run":
        code, out = advance_run(repo, a.aid, a, cfg), None
    elif a.cmd == "advance-stop":
        code, out = 0, advance_stop(repo, a.aid)
    elif a.cmd in ("advance-start", "advance-wait"):
        out = advance_start(repo, _forward(a)) if a.cmd == "advance-start" else {"advance": a.aid}
        if a.cmd == "advance-wait" or a.wait:  # start --wait is the first poll
            out = advance_wait(repo, out["advance"], a.max)
        code = 3 if out.get("running") else 0
    else:
        code, out = land(repo, a.slug, a.gate, cfg)
    return code, out


if __name__ == "__main__":
    sys.exit(main())
