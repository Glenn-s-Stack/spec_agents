"""Card closing for Forge v2: check a card, pick its tier, merge a green gate, write the ledger.

py -3.12 kit/close.py check --slug S [--base SHA] [--head SHA]   (the property is the card's done_when on the board)
py -3.12 kit/close.py review --slug S --head SHA --verdict accept|fix|park [--blockers N] [--mediums N] [--model M]
py -3.12 kit/close.py advance --slug S [--base SHA] [--head SHA] [--worktree W] [--launches N] [--rounds N]   (check + tier + checking; a --head that descends from card/S is checked and card/S moved to it)
py -3.12 kit/close.py advance-start (advance's flags) [--wait] [--max 540]   advance detached: prints {"advance": id}, or its result when done within --max
py -3.12 kit/close.py advance-wait ID [--max 540]   the result when done (exit 0), or {"advance": id, "running": true} (exit 3); results live in forge/advances/ID.json
py -3.12 kit/close.py advance-stop ID   kill that advance's process tree (before its card is parked); py -3.12 kit/close.py land --slug S [--gate GATE_ID]   (green gate -> merge -> ledger -> cleanup -> done)
(land calls merge(): a high-tier card needs an accepting review record of its tested commit) py -3.12 kit/close.py rebase --slug S   (after a gate conflict: card/S replayed onto main; check it again)
Each prints one JSON object. Run from the target repo or pass --repo. Settings: .claude/forge.toml (see DEFAULTS). State (gates, ledger.jsonl) lives in .claude/forge/, which the target repo gitignores."""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import datetime
import fnmatch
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
    "first_effort": "medium",  # card-loop.js builds a card's first launch at this effort, every later round at medium; "low" or "" in forge.toml
    "full_cmd": "py -3.12 -m pytest -q",
    "pytest_max_files": 5,  # pytest_max_files: the most test files one builder pytest call may name (guard.py narrow-pytest)
    "import_cmd": "",  # e.g. py -3.12 -c "import pkg; print(pkg.__file__)"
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
    "full_globs": ["tests/conftest.py", "pyproject.toml", ".claude/kit/*", "kit/*"],  # a diff touching these (or a high_risk glob) runs the full suite even with select_cmd
    "full_every": 10,  # with select_cmd: the full suite runs once this many selected gates passed since the last full run
    "tmp_root": "",  # the gate's pytest basetemp root ($VARS expand); empty = .claude/forge/gates/<gate>/tmp
    "pin_paths": [],  # v0.6.27 (R1b): globs of the data the pins count (web/data/*, pack/*); a card whose diff touches one also runs pin_tests in its check
    "pin_tests": [],  # v0.6.4 (K14): test files that only pin data (counts, manifests, allow-lists); a gate red on these alone gets a pin round
    "pin_check_tests": [],  # v0.6.36 (K4): the tests a card's check runs when its diff touches pin_paths; empty = pin_tests, as before. The pin round (gate.py pin_only) reads pin_tests only, so that list can stay the pure pin files
    "overlap_low": False,  # v0.6.4 (K14): two low-tier cards whose risk_paths overlap off every serial path build side by side; the gate merges them in turn
    "red_hold_h": 0,  # v0.6.45: hours a test may stay red on main before the queue launches only red cards and Glenn's asks; 0 = never hold
    "serial_paths": [],  # with overlap_low: paths (globs) whose cards never overlap, on top of high_risk (star-import modules, gate scripts)
}
LEDGER_KEYS = ("done", "tier", "first_pass", "rounds", "launches", "rebased", "resolved", "pinned", "minutes", "worktree", "review", "findings")
MEM_HOLD, MEM_RESUME, MEM_HALVE, RERUN_WAIT_S, RERUN_POLL_S = (
    75.0,
    70.0,
    65.0,
    900,
    15,
)  # RERUN_*: a failed head property or seam run waits at most RERUN_WAIT_S (polling every RERUN_POLL_S) for RAM under MEM_RESUME, then runs once more (12-11: four good pf cards parked under 77-82% RAM). v0.6.28 (Glenn 11-27 "keep memory use below 75%": three 0x12B bugchecks on bad RAM pages, the last at 88% used): no card starts at MEM_HOLD until under MEM_RESUME; a gate halves pytest -n at MEM_HALVE


def config(repo: Path) -> dict:
    path = repo / ".claude" / "forge.toml"
    own = tomllib.loads(local(path.read_text(encoding="utf-8"))) if path.exists() else {}
    return {**DEFAULTS, **own, "high_risk": list(dict.fromkeys([*DEFAULTS["high_risk"], *own.get("high_risk", [])]))}  # a repo adds to the steering files


def state_dir(repo: Path) -> Path:
    return repo / ".claude" / "forge"


def _git(repo, args) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-c", "core.quotepath=off", "-C", str(repo), *args], capture_output=True, encoding="utf-8", errors="replace")


def git(repo, *args: str, check: bool = True) -> str:
    r = _git(repo, args)
    if check and r.returncode:
        raise RuntimeError(f"git {' '.join(args)}: {r.stderr.strip()}")
    return r.stdout.strip()


def ok(repo, *args: str) -> bool:
    return _git(repo, args).returncode == 0


def run(cmd: str, cwd: Path, extra=(), timeout=None) -> tuple[int, str]:
    """Run a configured command (no shell); return (exit code, UTF-8 output). Over timeout seconds it is killed with its children: TimeoutError. No .pyc: a same-size file swapped within a second would run stale bytecode."""
    try:
        p = subprocess.Popen([*shlex.split(cmd), *extra], cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", errors="replace", env={**os.environ, "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1"})
    except OSError as exc:
        return 127, str(exc)
    try:
        out = p.communicate(timeout=timeout)[0]
        return p.returncode, out
    except subprocess.TimeoutExpired:  # py.exe runs python.exe: kill the whole tree, or a child keeps the pipe open
        subprocess.run(["taskkill", "/T", "/F", "/PID", f"{p.pid}"], capture_output=True) if os.name == "nt" else p.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):  # v0.6.19: a child the kill missed keeps the pipe open (11-26: a probe hung 45 min)
            p.communicate(timeout=30)
        raise TimeoutError(f"{cmd} ran over {timeout:g} s") from None


def matches(path: str, globs) -> bool:
    return any(fnmatch.fnmatch(path, g) for g in globs)


def _path(p: str) -> str:
    return re.sub(r"^(\./)+", "", p.replace("\\", "/")).rstrip("/").lower()  # Windows paths ignore case


def _pairs(a: dict, b: dict) -> list[tuple[str, str]]:
    """The risk paths of a and b that overlap: the same path, a glob matching the other, or a directory holding it."""
    return [(x, y) for x in map(_path, a["risk_paths"]) for y in map(_path, b["risk_paths"]) if x == y or matches(x, [y]) or matches(y, [x]) or x.startswith(y + "/") or y.startswith(x + "/")]


@contextlib.contextmanager
def scratch(repo: Path, name: str, sha: str):
    """A detached worktree at sha under .claude/worktrees/, removed afterwards."""
    path = repo / ".claude" / "worktrees" / f"forge-{name}"
    git(repo, "worktree", "remove", "--force", str(path), check=False)
    git(repo, "worktree", "add", "-q", "--detach", "-f", str(path), sha)
    try:
        yield path
    finally:
        git(repo, "worktree", "remove", "--force", str(path), check=False)
        git(repo, "worktree", "prune", check=False)


def one_at_a_time(cmd: str, cwd: Path, timeout=None) -> tuple[int, str]:  # (exit, output) of a seam run, one at a time on the box
    k = (
        ctypes.windll.kernel32 if os.name == "nt" else None
    )  # v0.6.31 (11-27: three whole-suite collections at once held 6.5 GB): a named mutex the OS frees if its holder dies; v0.6.32: seam runs too; v0.6.43: the test count is gone, seam runs keep the lock
    lock = k and k.CreateMutexW(None, False, "Global\\forge-count-tests")
    try:
        lock and k.WaitForSingleObject(lock, 0xFFFFFFFF)
        return run(cmd, cwd, timeout=timeout)
    finally:
        lock and (k.ReleaseMutex(lock), k.CloseHandle(lock))


TEST_DEF, TEST_FILE = re.compile(r"^[ \t]*(?:async[ \t]+)?def[ \t]+(test\w*)", re.M), re.compile(r"(^|/)(test_[^/]*|[^/]*_test)\.py$", re.I)  # v0.6.43 (12-12 review): any case, as Windows paths


def tests_removed(repo: Path, base: str, head: str, cfg: dict) -> tuple[list[str], list[str]]:
    """v0.6.43: the check's test guard, read from the diff (no pytest collection: two were 36% of check time, 1.6-2.3 GB each, and 10 of 11 alarms were a killed one read as 0). Over the changed test files (test_globs, named test_*.py or *_test.py in any case) the `def test*` count on head is not below base's, and no test file is deleted or renamed away; else each file whose count fell is named. 12-12 review: definitions are counted, not names, so a renamed test passes, a test moved to another changed test file is kept and a method gone from one of two classes is seen. A line regex, not ast: it reads a head that does not parse. Known gaps: a cut parametrize case (the def stays), and a removal netted out by a new test in the set. Returns ("file (N -> M test defs)", the changed test files)."""
    test = lambda p: bool(p and matches(p, cfg["test_globs"]) and TEST_FILE.search(p))  # noqa: E731
    pairs = [(o, n) for o, n in (("" if r[0][0] == "A" else r[1], "" if r[0][0] == "D" else r[-1]) for r in (x.split("\t") for x in git(repo, "diff", "-M", "--name-status", base, head, "--").splitlines())) if test(o) or test(n)]
    got = [(o or n, *(len(TEST_DEF.findall(git(repo, "show", f"{sha}:{p}"))) if test(p) else 0 for sha, p in ((base, o), (head, n))), test(o) and not test(n)) for o, n in pairs]
    fell = [f"{p} ({a} -> {b} test defs)" for p, a, b, gone in got if b < a or gone]
    return fell if any(g[3] for g in got) or sum(g[2] for g in got) < sum(g[1] for g in got) else [], sorted({p for pair in pairs for p in pair if test(p)})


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
    unreadable and not just being written."""
    try:
        text, age = lock.read_text(encoding="utf-8").strip(), time.time() - lock.stat().st_mtime
    except OSError:
        return False
    try:
        pid = json.loads(text)
        pid = int(pid["pid"] if isinstance(pid, dict) else pid)
    except (ValueError, KeyError, TypeError):
        return age > 10
    return age > limit_s or age > uptime_s() or not alive(pid)


def uptime_s() -> float:
    """Seconds since this machine booted (infinity when unknown). A lock written before the boot names a pid the reboot freed: Windows hands it out again, so alive() would trust it (11-26: a 0x1A crash at 23:00 left runner.pid naming 1236, which
    became msedgewebview2.exe; the runner sat busy for 41 minutes until the driver moved the lock)."""
    try:
        if os.name == "nt":
            import ctypes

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
    """The failing ids a pytest run printed (v0.6.12 (R4) RED_LINE: -rfE summary lines, xdist progress and crashed workers, uncollectable files; a parametrized id may hold spaces, the " - " message is cut). Empty when it printed none (a timeout, a crash before any summary): the gate then records the log's tail."""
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
        (tmp := state_dir(repo) / f"{MAIN_REDS}.tmp").write_text(json.dumps({"reds": reds}, ensure_ascii=False, indent=1), encoding="utf-8")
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
    except TimeoutError as exc:
        return {"passes_on_base": None, "error": str(exc), "base_sha": main, "overlay": [], "claims_failed": []}
    return {"passes_on_base": code == 0, "exit": code, "base_sha": main, "overlay": files, "claims_failed": bad}


def check_card(repo: Path, slug: str, base: str | None, head: str, prop: str, cfg: dict, board_tier: str = "low", claims=(), risk_paths=()) -> dict:
    """Measure the card's commits ourselves: property red on base (with the card's tests), green on head. The base is where head left main, whatever the builder says; the result is saved for the gate in forge/checks/."""
    cfg = {**cfg, "pin_tests": cfg.get("pin_check_tests") or cfg["pin_tests"]}  # v0.6.36 (K4): in a check, the pin list is the check's own when forge.toml names one
    head = git(repo, "rev-parse", head)
    claimed, base = base, git(repo, "merge-base", cfg["main"], head)
    bad = []  # claims that do not hold on base
    limit = cfg["suite_timeout_min"] * 60  # every run of the check has the suite's timeout
    seam = (cfg.get("seam_cmd") or "").replace("{base}", base).replace("{head}", head)
    pins = f"{cfg['full_cmd']} {' '.join(cfg['pin_tests'])}" if cfg["pin_tests"] and any(matches(p, cfg["pin_paths"]) for p in git(repo, "diff", "--no-renames", "--name-only", f"{base}...{head}", "--").splitlines()) else ""
    seam_head, seam_main, pin_head, steps, reruns, memory, t0 = set(), set(), set(), {}, {}, {}, time.monotonic()
    lap = lambda step, value=None: steps.update({step: max(round(time.monotonic() - t0 - sum(steps.values()), 1), 0.0)}) or value  # noqa: E731  # v0.6.10 (H, row 11): each step's seconds since the one before
    killed = lambda key, why: f"killed under memory: {key} red on both runs ({' then '.join(memory[key])}); a rerun, not a fix round" if all(memory.get(key, [""])) else why  # noqa: E731  # v0.6.43
    removed, scoped = lap("test_diff", tests_removed(repo, base, head, cfg))
    types, tcmd, tbase = None, cfg.get("type_cmd") or "", cfg.get("type_baseline", 0)  # kit-check-runs-types: the card's own type check
    try:
        with scratch(repo, f"check-{slug}", head) as wt:
            lap("worktree")
            head_exit = lap("property_head", twice(lambda: run(prop, wt, timeout=limit), "property_head", steps, reruns, memory)[0])
            seam_exit, seam_out = lap("seam_head", twice(lambda: one_at_a_time(seam, wt, limit), "seam_head", steps, reruns, memory)) if seam else (0, "")
            pin_exit, pin_out = lap("pins_head", run(pins, wt, timeout=limit)) if pins else (0, "")  # v0.6.27 (R1b): the card that moves a count re-pins it, before the gate finds it
            import_root = lap("import", run(cfg["import_cmd"], wt, timeout=limit)[1].strip().splitlines()[-1:]) if cfg["import_cmd"] else []
            import_ok = not cfg["import_cmd"] or bool(import_root) and inside(Path(import_root[0]).resolve(), [wt.resolve()])
            types = {"head": lap("types_head", type_count(tcmd, wt, limit)), "base": None, "baseline": tbase} if tcmd else None
            lap("checkout_base", git(wt, "checkout", "-q", "--detach", "-f", base))
            if types and (types["head"] is None or types["head"] > tbase):  # kit-check-runs-types: over the baseline (or unread), main's count decides; before the card's tests go over it
                types["base"] = lap("types_base", type_count(tcmd, wt, limit))
            if seam_exit and (seam_head := failed_ids(seam_out)):  # v0.6.9 (W17 5): the same picks on base, before the card's tests go over it
                seam_main = failed_ids(lap("seam_base", one_at_a_time(seam, wt, limit))[1])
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
        if not import_ok:
            reasons.append(f"code imports from {import_root[:1]}, not from the card's worktree")
    except TimeoutError as exc:
        reasons, head_exit, base_exit, import_root = ([f"timed out: {exc}"], None, None, [])
    if claimed and git(repo, "rev-parse", claimed, check=False) != base:
        reasons.append(f"base {claimed[:12]} is not where the card left {cfg['main']} ({base[:9]})")
    changed = git(repo, "diff", "--no-renames", "--name-only", f"{base}...{head}", "--").splitlines()
    only_base = len(reasons) == 1 and reasons[0].startswith("property passes on base")  # green on head, no other fault
    code = [p for p in changed if not matches(p, cfg["test_globs"]) or Path(p).name == "conftest.py"] if only_base else []  # product files and conftest.py
    tests_only = only_base and bool(changed) and not code and bool(risk_paths) and all(matches(p, cfg["test_globs"]) and Path(p).name != "conftest.py" for p in risk_paths)  # kit-tests-only-land; v0.6.51 review B1: only a card that declares test paths only goes to the gate
    if tests_only:  # v0.6.9 (W17): green on head and nothing but tests changed
        reasons = []
    elif code:  # v0.6.26 (11-26 pf-gx3d-controls-card: 2,194 lines of product code parked as "tests only")
        reasons = [f"done_when does not test the change: it passes on {cfg['main']} with the card's tests laid over it, but {len(code)} non-test file(s) changed ({', '.join(code[:3])}); name the card's own tests in done_when"]
    elif only_base:  # a diff inside the tests whose card declares code paths (or none): a builder that wrote only tests does not finish a code card
        reasons = [f"tests only: the card names code paths (or none) but card/{slug} changes tests only, and done_when passes on {cfg['main']} with them laid over it; build the change, or merge the branch by hand (git merge --no-ff card/{slug})"]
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
        "count_scope": {"mode": "diff", "why": "def test* lines of the changed test files, base against head (v0.6.43: no collection)", "files": scoped},
        "import_root": import_root[:1],
        "seam_red_on_main": sorted(seam_head & seam_main),  # for the nightly card: no gate runs seam picks, so main carries these until a card fixes them
        "tier": "high" if board_tier == "high" else tier(repo, base, head, cfg)["tier"],
        "outside_risk_paths": [p for p in changed if not _pairs({"risk_paths": [p]}, {"risk_paths": risk_paths})],  # K15-2: none declared, all
        "steps": {**steps, "total": round(time.monotonic() - t0, 1)},  # a timed-out check has the steps it finished
        **({"types": types} if types else {}),  # kit-check-runs-types: head, base (run only over the baseline), baseline
    }  # the board only raises it
    (state_dir(repo) / "checks").mkdir(parents=True, exist_ok=True)
    (state_dir(repo) / "checks" / f"{slug}.json").write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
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
    rec = record(repo, "checks", card["slug"])
    out["tier"], out["tests_only"] = rec.get("tier") or out["tier"], bool(rec.get("tests_only"))  # the tier the check decided, not the board's
    wall = round((datetime.datetime.now() - datetime.datetime.fromisoformat(card["started"])).total_seconds() / 60, 1) if card.get("started") else None  # first launch to merge
    out["minutes"] = wall if card.get("work_min") is None else float(card["work_min"])  # board.move sums building and checking spans; none recorded: the wall span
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
        "date": datetime.datetime.now().isoformat(timespec="seconds"),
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
    """Write a script record under forge/<kind>/: <slug>.json, or <slug>.diff for text."""
    (state_dir(repo) / kind).mkdir(parents=True, exist_ok=True)
    body = rec if text else json.dumps(rec, ensure_ascii=False)
    (state_dir(repo) / kind / f"{slug}.{'diff' if text else 'json'}").write_text(body, encoding="utf-8", newline="")


def review(repo: Path, slug: str, head: str, verdict: str, blockers: int, mediums: int, model: str) -> dict:
    """Record one review of the card's commit in forge/reviews/; merge needs an accepting one for a high tier."""
    rec = {"slug": slug, "head_sha": git(repo, "rev-parse", head), "verdict": verdict, "blockers": blockers, "mediums": mediums, "model": model, "date": datetime.datetime.now().isoformat(timespec="seconds")}
    put(repo, "reviews", slug, rec)
    return rec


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


def check_slug(repo: Path, slug: str, base: str | None, head: str | None, cfg: dict) -> tuple[dict, dict]:
    """check_card for a board card: the property, tier and claims come from the board. Returns (card, check)."""
    from board import load  # board imports close, so not at the top

    card = next((c for c in load(repo) if c["slug"] == slug), None)
    if card is None:
        raise SystemExit(f"no card {slug} on the board")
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
    tmp.write_text(json.dumps({**out, "advance": aid}, ensure_ascii=False), encoding="utf-8", newline="")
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
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)  # as gate.start: a hidden console, not DETACHED_PROCESS
    with open(folder / f"{aid}.log", "wb") as log:
        cmd = [sys.executable, str(Path(__file__).resolve()), "--repo", str(repo), "advance-run", aid, *argv]
        proc = subprocess.Popen(cmd, cwd=repo, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, creationflags=flags, start_new_session=os.name != "nt", close_fds=True)
    (folder / f"{aid}.pid").write_text(str(proc.pid), encoding="utf-8")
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
        subprocess.run(["taskkill", "/T", "/F", "/PID", f"{pid}"], capture_output=True) if os.name == "nt" else os.kill(pid, 9)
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
    names = [gate] if gate else sorted((p.name for p in (state_dir(repo) / "gates").glob("g*")), reverse=True)
    for name in names:
        res = read_json(state_dir(repo) / "gates" / name / "result.json", {}, FileNotFoundError)
        if res.get("status") == "green" and slug in [c["slug"] for c in res["included"]]:
            code, out = merge(repo, name, cfg)
            for s in out.get("cards", []):
                move(repo, s, "done", f"merged {out['main'][:9]} in gate {name}")
            return code, out
    return 1, {"merged": False, "reason": f"no green gate includes {slug}"}


def merge(repo: Path, gate: str, cfg: dict) -> tuple[int, dict]:
    """Move main to a green gate's tested commit. Exit 1: refused; exit 3: main moved, gate again."""
    if (res := read_json(state_dir(repo) / "gates" / gate / "result.json", ..., FileNotFoundError)) is ...:  # a null file is not missing
        return 1, {"merged": False, "reason": f"no result for gate {gate}"}
    base, tested, main = res.get("base_sha"), res.get("tested_sha"), cfg["main"]
    if res.get("status") != "green" or not tested:
        return 1, {"merged": False, "reason": f"gate is {res.get('status')}; a red batch never merges"}
    if not ok(repo, "merge-base", "--is-ancestor", base, tested):
        return 1, {"merged": False, "reason": "tested commit does not descend from the gate's base"}
    for card in res["included"]:
        if why := needs_review(repo, card, base, cfg):
            return 1, {"merged": False, "reason": why}
    lock = state_dir(repo) / DRIVER_LANDING  # v0.6.24 (R3): a live driver landing lands first; this gate waits for it up to 8 minutes, then gates again (11-26: gate merges moved pf main under batch-a twice)
    if all(lock.exists() and not stale(lock, 4 * 3600) and not time.sleep(10) for _ in range(48)):
        return 3, {"merged": False, "regate": True, "reason": f"a driver landing runs ({DRIVER_LANDING}); gate again"}
    if git(repo, "rev-parse", main) != base:
        return 3, {"merged": False, "regate": True, "reason": "main moved during the gate; gate again"}
    if moved := [c["slug"] for c in res["included"] if (tip := git(repo, "rev-parse", "-q", "--verify", f"refs/heads/{_branch(c)}", check=False)) and tip != c["head_sha"]]:  # v0.6.46: landing the old head would close the card and lose the new one
        return 3, {"merged": False, "regate": True, "reason": f"card/{moved[0]} moved since the gate tested it; gate again"}
    lines = [ledger_line(repo, card, res, cfg) for card in res["included"]]  # before main moves: a failure leaves main alone
    if git(repo, "symbolic-ref", "--short", "-q", "HEAD", check=False) == main:
        if git(repo, "status", "--porcelain", "--untracked-files=no"):
            return 1, {"merged": False, "reason": "main's working tree has uncommitted changes"}
        git(repo, "merge", "--ff-only", "-q", tested)
    else:
        git(repo, "update-ref", f"refs/heads/{main}", tested, base)
    state_dir(repo).mkdir(parents=True, exist_ok=True)
    with open(state_dir(repo) / "ledger.jsonl", "a", encoding="utf-8") as f:
        f.writelines(json.dumps(line, ensure_ascii=False) + "\n" for line in lines)
    errors = {}
    for card in res["included"]:  # main has moved: a failed cleanup is reported, never allowed to stop the rest
        try:
            cleanup(repo, card)
        except Exception as exc:  # noqa: BLE001
            errors[card["slug"]] = str(exc)
    return 0, {"merged": True, "main": tested, "cards": [c["slug"] for c in res["included"]], "cleanup_errors": errors}


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="close.py")
    p.add_argument("--repo", default=".")
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check")
    c.add_argument("--slug", required=True)
    for flag in ("--base", "--head"):  # the property comes from the board, never from the caller
        c.add_argument(flag)
    r = sub.add_parser("review")
    r.add_argument("--slug", required=True)
    r.add_argument("--head", required=True)
    r.add_argument("--verdict", required=True, choices=("accept", "fix", "park"))
    r.add_argument("--blockers", type=int, default=0)
    r.add_argument("--mediums", type=int, default=0)
    r.add_argument("--model", default="")
    ad = sub.add_parser("advance")
    st = sub.add_parser("advance-start")  # advance, detached; prints {"advance": id}
    ar = sub.add_parser("advance-run")  # what advance-start launches
    ar.add_argument("aid")
    for x in (ad, st, ar):
        x.add_argument("--slug", required=True)
        x.add_argument("--base")
        x.add_argument("--head")  # v0.6.12 (R2): the builder's HEAD
        x.add_argument("--worktree", default="")
        x.add_argument("--launches", type=int)
        x.add_argument("--rounds", type=int)
    st.add_argument("--wait", action="store_true", help="then wait up to --max seconds, as advance-wait does")
    st.add_argument("--max", type=float, default=540)
    sub.add_parser("advance-stop").add_argument("aid")
    aw = sub.add_parser("advance-wait")
    aw.add_argument("aid")
    aw.add_argument("--max", type=float, default=540)
    ld = sub.add_parser("land")
    ld.add_argument("--slug", required=True)
    ld.add_argument("--gate", default="")
    sub.add_parser("rebase").add_argument("--slug", required=True)
    a = p.parse_args(argv)
    repo = repo_roots(Path(a.repo).resolve(), os.environ)[0]  # the main repo, even from a worktree
    cfg = config(repo)
    if a.cmd == "check":
        out = check_slug(repo, a.slug, a.base, a.head, cfg)[1]
        code = 0 if out["ok"] else 1
    elif a.cmd == "review":
        code, out = 0, review(repo, a.slug, a.head, a.verdict, a.blockers, a.mediums, a.model)
    elif a.cmd == "rebase":
        code, out = rebase(repo, a.slug, cfg)
    elif a.cmd == "advance":
        code, out = advance(repo, a, cfg)
    elif a.cmd == "advance-run":
        return advance_run(repo, a.aid, a, cfg)
    elif a.cmd == "advance-stop":
        code, out = 0, advance_stop(repo, a.aid)
    elif a.cmd in ("advance-start", "advance-wait"):
        out = advance_start(repo, _forward(a)) if a.cmd == "advance-start" else {"advance": a.aid}
        if a.cmd == "advance-wait" or a.wait:  # start --wait is the first poll
            out = advance_wait(repo, out["advance"], a.max)
        code = 3 if out.get("running") else 0
    else:
        code, out = land(repo, a.slug, a.gate, cfg)
    sys.stdout.buffer.write((json.dumps(out, ensure_ascii=False) + "\n").encode("utf-8"))
    return code


if __name__ == "__main__":
    sys.exit(main())
