"""Batch gate for Forge v2: merge up to 3 cards in a scratch worktree, run the full suite, find culprits.

py -3.12 kit/gate.py start --slugs S [S ...] [--wait]   prints {"gate": id}; the suite runs detached; py -3.12 kit/gate.py wait GATE [--max 540]      prints the result when done (exit 0), status "lost" when its process died without one, or exit 3 if still running; GATE may be a card in gate (its gate, when the id was lost)
py -3.12 kit/gate.py text NAME HEX   keeps one run field that is prose (review, findings, readers, second_pass) in .claude/forge/gate_text/NAME.json for `start --text NAME`: no hook that reads command text ever sees what a reviewer quoted. NAME is <slug>.<key>.<fnv of the line>, HEX the UTF-8 bytes of the line `<slug>.<key>=<value>`
batch.json (start() writes it): {"cards": [{"slug": ..., plus ledger fields such as done, tier, worktree}]}; each card merges the head sha its last passing close.py check recorded.
With select_cmd set (v0.6.0) result.json also holds scope ("selected" or "full"), selected (the test files) and scope_why (why full); unset, the gate is as v0.5.9.
result.json: gate, status (green, red, empty or error), base_sha, tested_sha, included, conflicts, unchecked, failed_ids, flaky, quarantined, culprits, duration_s. close.py merge reads it; only green merges. Also named_skipped (only when a suite was skipped): [{cmd, ended}], each named suite left out because the card's check, which ended then, passed the same command on the same files (seam_passed).
test_seconds (test file: seconds, slowest first, at most SECONDS_TOP) and test_seconds_rest (the other files' sum) are the first whole run's, from its junit-001.xml; each later pytest run has the next number. Absent when that file is missing or cut short, or a test's file is not known for sure.
v0.6.12: a red names its ids (named suites' too), else `reason` holds the log's last 40 lines; a named suite's failing id is rerun once alone (passes: flaky); quarantined ids go to forge/main_reds.json. v0.6.36 (K1): a first run whose every failing id is already listed in main_reds.json runs those ids on the base before anything else; when all fail there too the whole second run is skipped (they are quarantined as before), else the gate goes on as before. v0.6.37: before a second whole run the ids that failed run once more on the tested commit, together and without the rest of the selection ("alone"); when exactly those ids fail there too the second whole run is skipped (what only a second whole run would show is then not seen), and when one passes alone (or the run names other ids, or none) the whole selection runs again as before."""

from __future__ import annotations

import argparse
import ast
import contextlib
import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path
from xml.etree import ElementTree

import close
from board import board_reds, fnv, in_gate, load, move
from close import MEM_HALVE, TEST_FILE, alive, alone_cmd, born, cleanup, config, failed_ids, git, main_reds, matches, mem_used, merge_card, plain_folder, put, read_json, record, run, scratch, seam_env, stale, state_dir, type_count, write_synced
from guard import repo_roots

MAX_CARDS = 3
ALONE_MAX, RECHECK_S = 20, 3600  # v0.6.12: failing ids rerun alone before a red (R4); at most hourly, the listed main reds rerun on the base (R3)
SECONDS_TOP, XML_GATES, ROOTDIR_S = 40, 40, 120  # test files named in test_seconds; the newest gates that keep their junit-*.xml (a whole run is 3 to 5 MB); the longest wait for pytest to name its rootdir and paths
FULL_GLOBS = ("tests/conftest.py", "pyproject.toml", ".claude/kit/*", "kit/*")  # a diff touching these (or a high_risk glob) runs the full suite even with select_cmd
halve = lambda cmd: re.sub(r"(\s(?:-n|--numprocesses)[=\s]*)(\d+)", lambda m: f"{m[1]}{max(int(m[2]) // 2, 1)}", cmd) if (mem_used() or 0) >= MEM_HALVE else cmd  # noqa: E731  # v0.6.28: half the xdist workers on a full box; v0.6.33: named suites too


def gate_dir(repo: Path, gate: str) -> Path:
    return state_dir(repo) / "gates" / gate


def running(repo: Path) -> dict | None:
    """The gate holding gates/LOCK while its process lives; a dead gate's lock is removed. One gate at a time: two suites on one machine would double the time and could share temp files."""
    lock = state_dir(repo) / "gates" / "LOCK"
    held = read_json(lock, None)
    if stale(lock, config(repo)["suite_timeout_min"] * 60 * 8):  # dead, or older than the longest gate (suite x 8 passes)
        lock.unlink(missing_ok=True)
        return None
    return held


def start(repo: Path, batch: dict) -> dict:
    cards = batch.get("cards") or []
    if not 1 <= len(cards) <= MAX_CARDS:
        raise ValueError(f"a batch holds 1 to {MAX_CARDS} cards, not {len(cards)}")
    if held := running(repo):
        return {"error": f"gate {held.get('gate')} is still running (pid {held.get('pid')}); one gate at a time"}
    lock = state_dir(repo) / "gates" / "LOCK"
    lock.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return {"error": "another gate took the lock first; one gate at a time"}
    gate = time.strftime("g%Y%m%d-%H%M%S-") + os.urandom(2).hex()
    os.write(fd, json.dumps({"gate": gate, "pid": os.getpid()}).encode("utf-8"))  # ours until the run owns it
    os.close(fd)
    folder = gate_dir(repo, gate)
    folder.mkdir(parents=True)
    (folder / "batch.json").write_text(json.dumps(batch, ensure_ascii=False), encoding="utf-8")
    normal = getattr(subprocess, "NORMAL_PRIORITY_CLASS", 0)  # G2-C2: started from a BELOW_NORMAL loop, the gate and its pytest run at NORMAL, ahead of the builders
    pid = close.spawn_detached([sys.executable, str(Path(__file__).resolve()), "--repo", str(repo), "run", gate], repo, folder / "run.log", normal)
    for f in (lock, folder / "pid"):  # pid: lives() reads it, since the lock goes before the result lands
        f.write_text(json.dumps({"gate": gate, "pid": pid}), encoding="utf-8")
    return {"gate": gate, "dir": str(folder)}


def suite(cmd: str, wt: Path, folder: Path, ids=(), timeout=None, tmp: Path | None = None) -> tuple[int, list[str]]:
    """Run the suite (or just ids that exist in wt) with the gate's own basetemp; return failed ids. A run over timeout seconds raises TimeoutError, so the gate ends as error."""
    wanted = [i for i in ids if (wt / i.split("::")[0]).exists()]
    if ids and not wanted:
        return 0, []
    tmp = (t := tmp or folder / "tmp").with_name(f"{t.name}{len([*t.parent.glob(t.name + '*')]) or ''}")  # v0.6.27 (11-26 pf-rules-backing): each run its own basetemp (a rerun's rm_rf of the old one hit a read-only .git pack: exit 3)
    tmp.parent.mkdir(parents=True, exist_ok=True)
    cmd = halve(cmd)
    junit = []
    if any(Path(t).stem == "pytest" or re.fullmatch(r"-\w*mpytest", t) for t in shlex.split(cmd)) and not re.search("junit-?xml", cmd):  # not pytest, or its own JUnit file: nothing is added
        (xml := folder / f"junit-{len([*folder.glob('junit-*.xml')]) + 1:03}.xml").touch()  # a run that dies without writing it still keeps its number
        junit = [f"--junitxml={xml}", "--junitprefix="]  # a prefix full_cmd or addopts sets would make a file's name another's
    code, out = run(cmd, wt, ["-rfE", f"--basetemp={tmp}", *junit, *wanted], timeout)
    out = re.sub(r"(?m)^-+ generated xml file: .*\n?", "", out) if junit else out  # pytest without -q names it: the log reads as before
    with open(folder / "suite.log", "a", encoding="utf-8") as log:
        log.write(out)
    return code, sorted(failed_ids(out))


def file_seconds(xml: Path, wt: Path, cmd: str, picked=()) -> dict:
    """test_seconds and test_seconds_rest from the JUnit file cmd left when it ran picked in wt, or {} when that file is missing, cut short or holds no test, or when one of its tests cannot be laid on one tracked file for sure.
    The XML names a file by its path from pytest's rootdir, but one outside rootdir by its path from the folder pytest was given, which can be another file's name. So the same command is asked once more, collecting nothing: its header names the rootdir, its --debug trace the paths it collects, and one outside rootdir or the repo leaves the seconds out."""
    trace = xml.with_suffix(".trace")
    try:
        cases = [c for c in ElementTree.parse(xml).iter("testcase") if c.get("classname")]  # none: a file that could not be collected, or skipped itself, so no test of it ran
        ask = [*picked, "--collect-only", "--ignore-glob=*", "--verbosity=0", f"--debug={trace}", *["no-such-file"] * bool(picked)]  # a picked file is collected in spite of the glob; a missing one ends the run before that
        (root,) = {Path(r).resolve() for r in re.findall(r"(?m)^rootdir: (.+?)(?:, \w+:.*)?$", run(cmd, wt, ask, ROOTDIR_S)[1])}
        (given,) = re.findall(r"(?m)^ *perform_collect <Session .*> (\[.*\]) \[collection\]$", trace.read_text(encoding="utf-8"))
        wt, named, secs, ran = wt.resolve(), {}, {}, set()
        paths = [(wt / a.split("::")[0]).resolve() for a in ast.literal_eval(given)[: -1 if picked else None]]
        if not all(p.exists() and p.is_relative_to(root) and p.is_relative_to(wt) for p in paths):
            return {}
        tracked = set(git(wt, "ls-files", "-z").split("\0"))
        for f in filter(None, {*tracked, *git(wt, "ls-files", "-z", "--others").split("\0")}):  # untracked ones too: one may be the file that ran
            named.setdefault(re.sub(r"\.py$", "", os.path.relpath(wt / f, root)).replace(os.sep, "."), []).append(f)
        for case in cases:
            parts = case.get("classname").split(".")  # the file's path, then its classes: every file a prefix names may be the one
            (file,) = {f for n in range(1, len(parts) + 1) for f in named.get(".".join(parts[:n]), []) if (wt / f).is_file()}
            if file not in tracked:
                return {}
            secs[file] = secs.get(file, 0) + float(case.get("time") or 0)
            if (skip := case.find("skipped")) is None or skip.get("type") == "pytest.xfail" and not skip.get("message", "").startswith("[NOTRUN]"):  # an xfail ran, unless it says run=False
                ran.add(file)
        ranked = sorted(((f, s) for f, s in secs.items() if f in ran), key=lambda x: (-x[1], x[0]))
        return {"test_seconds": {f: round(s, 3) for f, s in ranked[:SECONDS_TOP]}, "test_seconds_rest": round(sum(s for _, s in ranked[SECONDS_TOP:]), 3)} if ranked else {}
    except Exception:  # a measure, never a gate that errors
        return {}
    finally:
        with contextlib.suppress(OSError):
            trace.unlink(missing_ok=True)


def seam_passed(repo: Path, wt: Path, base: str, res: dict, cfg: dict) -> dict:
    """{seam_cmd: when the check ended}, if the check of the gate's only card passed that very command (the text its record names, and still seam_cmd now) at the first try on the very files under test, from the same base, under the settings forge.toml has now (seam_env); {} when any of it is missing or different, and the suite then runs."""
    card, rec = res["included"][0], record(repo, "checks", res["included"][0]["slug"], True)
    same = [rec.get(k) for k in ("slug", "head_sha", "base_sha", "seam_cmd", "seam_env")] == [card["slug"], card["head_sha"], base, cfg["seam_cmd"], seam_env(repo)] and git(wt, "rev-parse", f"{res['tested_sha']}^{{tree}}") == git(
        wt, "rev-parse", f"{card['head_sha']}^{{tree}}"
    )
    green = rec.get("ok") is True and rec.get("seam_red_on_main") == [] and isinstance(s := rec.get("steps"), dict) and "seam_head" in s and isinstance(r := rec.get("reruns"), dict) and "seam_head" not in r and isinstance(rec.get("ended"), str)
    return {cfg["seam_cmd"]: rec["ended"]} if same and green and len(res["included"]) == 1 and not res["conflicts"] and not res["unchecked"] else {}


def named_suites(wt: Path, base: str, res: dict, cfg: dict, folder: Path | None = None, tmp: Path | None = None, seam=()) -> list[str]:
    """The [suites] commands whose glob the batch's diff touches. One red on head and green on base fails the gate: the cards whose own diff touches the glob are tried alone, and the ones that break it are culprits. One red on base too is pre-existing (res["named_pre_existing"]) and fails nothing. Returns the failing commands. v0.6.12 (R4): output to suite.log; ids passing alone are flaky, red on base too quarantined, the rest named_failed. A suite that is the command in seam (seam_passed) word for word is not run: res["named_skipped"]."""
    limit, tested, bad, folder = cfg["suite_timeout_min"] * 60, res["tested_sha"], [], folder or wt

    def touching(glob: str, rev: str) -> bool:
        names = git(wt, "diff", "--no-renames", "--line-prefix=:", "--name-only", "-z", rev, "--").split("\0")  # the prefix: git() strips, and the first name may begin with U+2028
        return any(matches(p.removeprefix(":"), [glob]) for p in names if p)

    def go(cmd: str, rev: str) -> tuple[int, set[str], str]:
        git(wt, "checkout", "-q", "--detach", "-f", rev)
        code, out = run(halve(cmd), wt, timeout=limit)
        with open(folder / "suite.log", "a", encoding="utf-8") as log:
            log.write(f"\n=== named suite on {rev[:9]} (exit {code}): {cmd}\n{out}")
        return code, failed_ids(out), "\n".join(out.splitlines()[-40:])

    for glob, text in cfg["suites"].items():
        cmd = text.replace("{base}", base).replace("{head}", tested)  # v0.6.4: a suite may pick its tests from the batch's diff (seam_tests.py)
        git(wt, "checkout", "-q", "--detach", "-f", tested)  # every pass starts at the tested commit
        if not touching(glob, f"{base}..HEAD"):
            continue
        if text in seam:
            res.setdefault("named_skipped", []).append({"cmd": cmd, "ended": seam[text]})
            continue
        code, ids, last = go(cmd, tested)
        again = go(cmd, tested)[1] if code and ids else ids  # the whole suite once more, as full() does: a leak fails again, so it is never flaky
        gone = [i for i in sorted(ids - again)[:ALONE_MAX] if (wt / i.split("::")[0]).exists() and suite(alone_cmd(cfg["full_cmd"]), wt, folder, [i], limit, tmp)[0] == 0]  # flaky: passed again and alone (R4)
        res["flaky"] = sorted({*res["flaky"], *gone})
        if not code or ids and not (ids := ids - set(gone)):
            continue
        bcode, bids, _ = go(cmd, base)
        if bcode and (not ids or not bids or ids <= bids):  # red on base too (the same ids, or ids unread on a side): pre-existing
            res.setdefault("named_pre_existing", []).append(cmd)
            res["quarantined"] = sorted({*res["quarantined"], *(ids & bids)})
            continue
        res["named_failed"] = sorted({*res.get("named_failed", []), *(ids - bids if bcode else ids)})
        res["reason"] = res.get("reason") or ("" if ids else f"named suite red, no failing id parsed; its last 40 lines:\n{last}")
        bad.append(f"named suite red: {cmd}")
        for card in res["included"]:
            git(wt, "checkout", "-q", "--detach", "-f", base)
            if not touching(glob, f"{base}...{card['head_sha']}"):
                continue
            if merge_card(wt, card["slug"], card["head_sha"]) != "conflict" and run(cmd, wt, timeout=limit)[0]:
                res["culprits"].append(card["slug"])
    git(wt, "checkout", "-q", "--detach", "-f", tested)
    return bad


def type_step(wt: Path, res: dict, cfg: dict) -> list[str]:
    """Run type_cmd; its error count (the number before "error(s)" on the last line that has one) must not exceed type_baseline."""
    if (n := type_count(cfg["type_cmd"], wt, cfg["suite_timeout_min"] * 60)) is None:
        return ["types: no count in output"]
    res["types"] = {"errors": n, "baseline": (base := cfg["type_baseline"])}
    return [f"types: {n} errors, baseline {base}"] * (n > base)


def pick_scope(repo: Path, wt: Path, base: str, res: dict, cfg: dict, cards: list) -> tuple[list[str], str]:
    """select_cmd: (test files, "") to run only those, or ([], why) for the full suite. Full when the diff touches a high_risk or FULL_GLOBS path, or loses a file under test_globs (deleted, renamed, moved or made a link: what it was picked for would go unrun),
    full_every selected gates passed since the last full run, the selector fails or prints FULL, nothing is selected, a card's check record cannot be read, or a tests-only card's
    batch diff holds a file that is no test_*.py under test_globs. Always adds the cards' done_when test files and the tests the diff changes."""
    raw = git(wt, "diff", "--no-renames", "--raw", "-z", base, res["tested_sha"], "--").split("\0")  # ":<old mode> <new mode> ...", path, ...: a path may hold U+2028 or U+0085
    diff, modes = raw[1::2], [m.split()[1] for m in raw[:-1:2]]
    lost = [p for p, mode in zip(diff, modes, strict=True) if matches(p, cfg["test_globs"]) and not mode.startswith("100")]  # no regular file in the tested tree; git's word, since Windows still finds the old name after a case-only rename
    risky = sorted(p for p in diff if matches(p, [*cfg["high_risk"], *FULL_GLOBS]))
    other = [p for p in diff if not (re.search(r"(^|/)test_[^/]*\.py$", p) and matches(p, cfg["test_globs"]))]  # conftest, helpers, data, product
    if lost:  # the reason must name the lost file: a *_test.py beside it is no reason of its own, and a lost one comes first
        other = sorted((p for p in other if not (TEST_FILE.search(p) and matches(p, cfg["test_globs"]))), key=lambda p: p not in lost)
    for c in cards:  # tests-only card: picked tests when the whole diff is test files (was v0.6.9: always full); an unreadable record is unknown, so full
        if not (rec := record(repo, "checks", c["slug"], True)) or rec.get("tests_only") and other:
            return [], f"{c['slug']} is tests only and the diff holds {other[0]}" if rec else f"{c['slug']} has no readable check record"
    if risky:
        return [], f"diff touches {risky[0]}"
    if lost:
        return [], f"the diff deletes, renames or moves {', '.join(lost)}, a path under test_globs"
    if read_json(state_dir(repo) / "select_state.json", {}, FileNotFoundError).get("selected_passed", 0) >= cfg["full_every"]:
        return [], f"{cfg['full_every']} selected gates passed since the last full run"
    try:
        code, out = run(cfg["select_cmd"].replace("{base}", base).replace("{head}", res["tested_sha"]), wt, timeout=cfg["suite_timeout_min"] * 60)
    except Exception as exc:
        return [], f"selector crashed: {exc!r}"
    lines = [ln.strip(" \t\r").replace("\\", "/") for ln in out.split("\n")]  # not splitlines() or a bare strip(): both take U+2028 and U+0085, which a name may hold
    if code or "FULL" in lines:
        return [], f"selector exit {code}" if code else "selector said FULL"
    chosen = {ln for ln in lines if ln.endswith(".py") and (wt / ln).is_file()}
    chosen |= {p for p in diff if p.endswith(".py") and matches(p, cfg["test_globs"]) and (wt / p).is_file()}  # tests the batch changes
    chosen |= {m for c in cards for m in re.findall(r"[\w./-]+\.py", c.get("done_when") or "") if (wt / m).is_file()}  # and each card's own property
    return (sorted(chosen), "") if chosen else ([], "nothing selected")


def run_gate(repo: Path, gate: str) -> dict:
    folder, began, cfg = gate_dir(repo, gate), time.time(), config(repo)
    cards = json.loads((folder / "batch.json").read_text(encoding="utf-8"))["cards"]
    base = git(repo, "rev-parse", cfg["main"])
    tmp = Path(os.path.expandvars(cfg["tmp_root"])) / gate / "tmp" if cfg["tmp_root"] else None  # outside .claude/
    full = lambda ids=(): suite(cfg["full_cmd"], wt, folder, ids, cfg["suite_timeout_min"] * 60, tmp)  # noqa: E731
    res = {"gate": gate, "status": "error", "base_sha": base, "tested_sha": None, "included": [], "conflicts": [], "unchecked": [], "failed_ids": [], "flaky": [], "quarantined": [], "culprits": []}
    try:
        if tmp and (not tmp.is_absolute() or "$" in str(tmp)):  # an unset $VAR would land it inside the worktree
            raise ValueError(f"tmp_root must expand to an absolute path, got {tmp.parent.parent}")
        with scratch(repo, f"gate-{gate}", base) as wt:
            for card in cards:  # merge the commit close.py check passed, not whatever the branch says now
                if not (sha := checked(repo, card["slug"])):
                    res["unchecked"].append(card["slug"])
                elif (how := merge_card(wt, card["slug"], sha)) != "conflict":
                    res["included"].append({**card, "head_sha": sha, "merge": how})
                else:
                    git(wt, "merge", "--abort", check=False)
                    res["conflicts"].append(card["slug"])
                    cleanup(repo, card, keep_branch=True)  # its rebuild gets a fresh worktree
            res["tested_sha"] = git(wt, "rev-parse", "HEAD")
            if not res["included"]:
                res["status"] = "empty"
                return res
            files, why = pick_scope(repo, wt, base, res, cfg, res["included"]) if cfg["select_cmd"] else ([], "")
            if cfg["select_cmd"]:
                res.update(scope="selected" if files else "full", selected=files, scope_why=why)
            code, failed = full(files)
            res.update(file_seconds(folder / "junit-001.xml", wt, cfg["full_cmd"], files))
            code = 0 if files and code == 5 and not failed else code  # every selected test was deselected by the lane's markers
            on_base = lambda ids: (git(wt, "checkout", "-q", "--detach", "-f", base), set(full(ids)[1]), git(wt, "checkout", "-q", "--detach", "-f", res["tested_sha"]))[1]  # noqa: E731
            ran, pre = (set(failed), on_base(failed)) if code and failed and set(failed) <= set(main_reds(repo)) else (set(), set())  # v0.6.36 (K1): failures all listed red on main run on the base first; all red there = no second whole run
            if code and failed and not (ran and ran <= pre) and set(full(failed)[1]) != set(failed):  # v0.6.37: the failing ids alone first, one run; the whole selection again unless exactly these fail there (one can pass alone and fail in company)
                code, again = full(files)
                res["flaky"], failed = sorted(set(failed) - set(again)), again  # v0.6.12 (R4): a pass alone makes no id flaky: red in both whole runs and green alone is a leak, a card's or main's (test_green_gate_only_blocks_a_leak_and_a_spaced_id)
            if code and not failed:  # v0.6.12 (R4): never an empty red: the log's tail is the reason
                res.update(status="red", failed_ids=[f"suite exit {code}, no failed id parsed; reason: the log's last 40 lines"], reason="\n".join((folder / "suite.log").read_text(encoding="utf-8", errors="replace").splitlines()[-40:]))
                return res
            named_bad = named_suites(wt, base, res, cfg, folder, tmp, seam_passed(repo, wt, base, res, cfg))
            if failed:  # failing on main as well: pre-existing, quarantined
                pre = pre if set(failed) == ran else on_base(failed)  # K1: the base answer is kept only for exactly the ids that ran there together
                res["quarantined"], failed = (sorted({*res["quarantined"], *(set(failed) & pre)}), sorted(set(failed) - pre))
            main_reds(repo, base, add=res["quarantined"], drop=set(failed) & set(main_reds(repo)))  # v0.6.12 (R3): the one list of tests red on main (line.py land reads it); a listed id green on base goes
            for card in res["included"] if failed else []:  # each card alone on main: who breaks it
                git(wt, "checkout", "-q", "--detach", "-f", base)
                if merge_card(wt, card["slug"], card["head_sha"]) != "conflict" and (own := full(failed)[1]):
                    res["culprits"].append(card["slug"])
                    res.setdefault("culprit_failed", {})[card["slug"]] = own  # v0.6.4: the pin round gets this card's own red tests
            if cfg["type_cmd"] and not failed:
                git(wt, "checkout", "-q", "--detach", "-f", res["tested_sha"])
                named_bad += type_step(wt, res, cfg)  # v0.6.4 (K14): red only on tests that pin data (forge.toml pin_tests): the loop gives the culprit a pin round
            res["pin_only"] = bool(failed and res["culprits"]) and not named_bad and all(matches(f.split("::")[0], cfg["pin_tests"]) for f in failed)
            res.update(status="red" if failed or named_bad else "green", failed_ids=[*failed, *res.get("named_failed", []), *named_bad])  # v0.6.12: the named suites' ids before their commands
            recheck_reds(repo, wt, base, cfg, folder, tmp)
            if cfg["select_cmd"] and res["status"] == "green":  # the counter full_every reads
                left = 0 if res["scope"] == "full" else read_json(state_dir(repo) / "select_state.json", {}, FileNotFoundError).get("selected_passed", 0) + 1
                put(repo, "", "select_state", {"selected_passed": left})  # forge/select_state.json
            return res
    except Exception as exc:
        res.update(status="error", error=repr(exc))
        return res
    finally:
        res["duration_s"] = round(time.time() - began, 1)
        with contextlib.suppress(OSError, ValueError):  # release before the result lands: wait() returns on it
            if json.loads((lock := state_dir(repo) / "gates" / "LOCK").read_text(encoding="utf-8")).get("gate") == gate:
                lock.unlink()
        with contextlib.suppress(OSError):
            for old in sorted(folder.parent.glob("g*"), reverse=True)[XML_GATES:]:
                for xml in old.glob("junit-*.xml"):
                    with contextlib.suppress(OSError):  # held open: the next gate removes it
                        xml.unlink()
        tmp = folder / "result.json.tmp"
        write_synced(tmp, json.dumps(res, ensure_ascii=False, indent=1))
        tmp.replace(folder / "result.json")


def recheck_reds(repo: Path, wt: Path, base: str, cfg: dict, folder: Path, tmp: Path | None = None) -> None:
    """v0.6.12 (R3): at most once per RECHECK_S the listed main reds (ALONE_MAX) run together on the base; a pass (exit 0 or 1) or a gone file leaves the list, and what stays red is boarded (board_reds). Never changes the result."""
    with contextlib.suppress(Exception):  # a list kept a little longer, never a gate that errors
        if (reds := sorted(r := main_reds(repo), key=lambda i: r[i].get("last_seen") or "")) and not ((stamp := state_dir(repo) / "main_reds.checked").exists() and time.time() - stamp.stat().st_mtime < RECHECK_S):
            stamp.write_text(base, encoding="utf-8")
            git(wt, "checkout", "-q", "--detach", "-f", base)
            some = [i for i in reds if (wt / i.split("::")[0]).exists()][:ALONE_MAX]
            code, red = suite(alone_cmd(cfg["full_cmd"]), wt, folder, some, cfg["suite_timeout_min"] * 60, tmp) if some else (0, [])
            left = main_reds(repo, base, add=set(red) & set(some), drop={i for i in reds if not (wt / i.split("::")[0]).exists() or i in some and i not in red and code in (0, 1)})
            try:  # v0.6.45: a red that fails alone here gets its own ready card
                board_reds(repo, set(red) & set(some) & set(left), base)
            except Exception as exc:  # the gate's result stands; the failure is kept beside it
                (folder / "board_reds.err").write_text(repr(exc), encoding="utf-8")


def checked(repo: Path, slug: str) -> str | None:
    """The head sha of the card's last close.py check, if that check passed."""
    rec = read_json(state_dir(repo) / "checks" / f"{slug}.json", {}, FileNotFoundError)
    return rec.get("head_sha") if rec.get("ok") else None


def result(repo: Path, gate: str) -> dict | None:
    res = read_json(gate_dir(repo, gate) / "result.json", None, FileNotFoundError)
    return res if isinstance(res, dict) else None


def lives(repo: Path, gate: str) -> bool:
    """Does the gate's own process run? By its pid file, else gates/LOCK (a gate an older kit started). A pid born after the file was written is a reused one."""
    for f in (gate_dir(repo, gate) / "pid", state_dir(repo) / "gates" / "LOCK"):
        with contextlib.suppress(OSError, ValueError, KeyError, TypeError):
            if (held := json.loads(f.read_text(encoding="utf-8")))["gate"] == gate:
                return alive(int(held["pid"])) and (os.name != "nt" or born(int(held["pid"])) <= f.stat().st_mtime)
    return False


def wait(repo: Path, gate: str, max_s: float) -> dict | None:
    """Poll for the result; max_s stays under the 10-minute tool limit. No result and no process is a lost gate: nothing will ever land in its folder."""
    deadline = time.time() + max_s
    while (res := result(repo, gate)) is None and time.time() < deadline:
        dead = not lives(repo, gate)
        time.sleep(1)  # then one more look: a result that landed as the process ended counts
        if dead:
            return result(repo, gate) or {"gate": gate, "status": "lost", "error": "its process ended and left no result"}
    return res


def brief(out: dict, ids: int = 20) -> dict:
    """What start --wait and wait print: every key card-loop.js reads, small enough for the runner agent to return word for word (v0.6.18; 11-26: an 11 KB green pf result, card text and ~170 selected files, failed its structured output and threw the gate stage). Lists are cut, keys kept; the whole result stays in gates/<id>/result.json, which land and the ledger read."""
    res = {k: v for k, v in out.items() if k not in ("selected", "test_seconds", "test_seconds_rest")} | ({"selected_n": len(out["selected"])} if isinstance(out.get("selected"), list) else {})
    if isinstance(out.get("included"), list):
        res["included"] = [{"slug": c.get("slug")} for c in out["included"] if isinstance(c, dict)]
    for k in [k for k in ("failed_ids", "flaky", "quarantined") if isinstance(out.get(k), list) and len(out[k]) > ids]:
        res[k], res[f"{k}_n"] = out[k][:ids], len(out[k])
    if isinstance(out.get("culprit_failed"), dict):
        res["culprit_failed"] = {s: v[:12] if isinstance(v, list) else v for s, v in out["culprit_failed"].items()}
    return res


TEXT_NAME = re.compile(r"[a-z0-9-]+\.[a-z_]+\.[0-9a-f]{8}")  # no slash: a name never leaves gate_text


def whole(name: str, line) -> bool:
    """Is line the run field `<slug>.<key>=<value>` that name was made for? A copy that lost or changed a character is not."""
    return bool(TEXT_NAME.fullmatch(name)) and isinstance(line, str) and line.startswith(name[:-9] + "=") and fnv(line) == name[-8:]


def keep_text(repo: Path, name: str, code: str) -> dict:
    try:
        line = bytes.fromhex(code).decode("utf-8")
    except ValueError:
        line = None
    if not whole(name, line):
        return {"error": f"{name}: the text did not arrive whole; run the command again, character for character"}
    put(repo, "gate_text", name, {"set": line})
    return {"text": name}


def refusal(known, slugs: list[str], sets: list[str]) -> str:
    """Why start cannot gate these slugs with these --set lines, or "". Asked before any card moves: a card moved to gate with no gate is stranded there."""
    if len(slugs) > MAX_CARDS:
        return f"a batch holds 1 to {MAX_CARDS} cards, not {len(slugs)}"
    bad = [f"no card {s} on the board" for s in slugs if s not in known] + [f"{s} is named twice" for s in slugs if slugs.count(s) > 1]
    bad += [f"--set {s[:80]} is not SLUG.KEY=VALUE for a card in --slugs" for s in sets if "." not in s or s.split(".", 1)[0] not in slugs]
    return "; ".join(dict.fromkeys(bad))


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="gate.py")
    p.add_argument("--repo")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("start").add_argument("--slugs", nargs="+", required=True)
    sub.choices["start"].add_argument("--set", action="append", default=[], metavar="SLUG.KEY=VALUE")
    sub.choices["start"].add_argument("--text", action="append", default=[], metavar="NAME", help="a run field `text` kept; one that is missing or damaged is left out, never a reason not to gate")
    sub.choices["start"].add_argument("--wait", action="store_true", help="then wait up to --max seconds, as `wait` does")
    sub.choices["start"].add_argument("--max", type=float, default=540)
    sub.add_parser("wait").add_argument("gate")
    sub.choices["wait"].add_argument("--max", type=float, default=540)
    sub.add_parser("run").add_argument("gate")
    sub.add_parser("text").add_argument("name")
    sub.choices["text"].add_argument("code")
    a = p.parse_args(argv)
    repo = plain_folder(a.repo) or repo_roots(Path(a.repo or ".").resolve(), os.environ)[0]
    if a.cmd == "start" and (why := refusal(was := {c["slug"]: c["status"] for c in load(repo)}, a.slugs, a.set)):
        out = {"error": f"{why}; no card moved and no gate started"}
    elif a.cmd == "start":
        busy = running(repo)  # v0.6.46: another gate runs, so this start is refused: a checked card keeps its fields and stays in checking, its head not used up
        a.text = [n for n in a.text if TEXT_NAME.fullmatch(n) and n.split(".", 1)[0] in a.slugs]  # any other is neither read nor deleted
        a.set += [line for n in a.text if whole(n, line := record(repo, "gate_text", n, True).get("set"))]
        for slug in dict.fromkeys(s.split(".", 1)[0] for s in a.set):  # the cards enter the gate with their run fields
            if not busy or was[slug] == "checking":
                move(repo, slug, "checking" if busy else "gate", "waits: another gate runs" if busy else "in the batch gate", [s.split(".", 1)[1] for s in a.set if s.startswith(slug + ".")])
        for n in a.text:  # on the board now
            with contextlib.suppress(OSError):
                (state_dir(repo) / "gate_text" / f"{n}.json").unlink()
        board = {c["slug"]: {**c, "done": c["goal"]} for c in load(repo)}  # done: the card's DONE line
        out = start(repo, {"cards": [board[s] for s in a.slugs]})
        if a.wait and "gate" in out:  # one call for start and the first wait
            out = wait(repo, out["gate"], a.max) or {"gate": out["gate"], "status": "running"}
    elif a.cmd == "text":
        out = keep_text(repo, a.name, a.code)
    elif a.cmd == "run":
        out = run_gate(repo, a.gate)
    elif gid := a.gate if gate_dir(repo, a.gate).is_dir() else in_gate(repo, next((c for c in load(repo) if c["slug"] == a.gate), {}))[0]:
        out = wait(repo, gid, a.max) or {"gate": gid, "status": "running"}
    else:
        out = {"error": f"no gate {a.gate}, and no card of that name in one"}
    out = out if a.cmd == "run" else brief(out)
    sys.stdout.buffer.write((json.dumps(out, ensure_ascii=False) + "\n").encode("utf-8"))
    return 1 if "error" in out and a.cmd in ("start", "text") else 3 if out.get("status") == "running" else 0


if __name__ == "__main__":
    sys.exit(main())
