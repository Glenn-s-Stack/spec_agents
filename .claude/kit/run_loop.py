"""Headless launcher for the Forge card loop; the scheduled task calls it.

py -3.12 .claude/kit/run_loop.py REPO [--max-cards N]   runs /card-loop in REPO through claude -p (Max plan)
py -3.12 .claude/kit/run_loop.py REPO --no-brake --reason TEXT   one run with the brake released; the reason is logged; py -3.12 .claude/kit/run_loop.py --brake REPO           prints the brake verdict (the loop asks per batch); it may probe
One run at a time per repo (a pid lock). No ready sprint card after board.py sync: one "idle" line, no claude, no probe.
The brake reads the weekly % (planning's meter file, else the newest run log's last meter event if the log was written in the last 10 minutes, else a haiku probe kept in
.claude/forge/meter.jsonl under an hour old): no start at 95%, none after a hold until below 90%. A run is bounded (--max-turns, a wall clock); its end line in runs.jsonl holds its Measured row; its stream stays in runs/."""

from __future__ import annotations

import argparse
import contextlib
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from board import _held, _reaches, honest, ledger, load, park_tired, queue, sync
from close import MEM_HOLD, MEM_RESUME, FenceDown, append_rows, config, fence_env, git, mem_used, read_json, stale, state_dir, write_synced

RUN_MIN = 170  # v0.6.9 (W16): the one run length, in minutes; runner.py's RUN_MIN and --max-hours default derive from it, so a longer run is this one edit
MIN_LEFT, BUILD_S, GATES_SEEN, GRACE_MIN = (
    30 * 60,
    15 * 60,
    5,
    60,
)  # v0.6.20: GRACE_MIN past --timeout-min, cards in flight finish (a caller's --grace-min); v0.6.9 (W16b): under MIN_LEFT seconds left no run starts (runner.py); a new card needs a builder's minimum plus the gate
CHECK_S = 10 * 60  # kit-deadline-fix-round (12-22: five pf cards parked 'past the run deadline'): a card check; one fix round is a builder plus its check
FIX_S = BUILD_S + CHECK_S
LOCK_S = (RUN_MIN + GRACE_MIN + 30) * 60  # a run's own timeout plus slack: a run_loop.pid older than this is not its owner's
IDLE_LINE = re.compile(r"\S+ line idle: ")  # idle_alert's own lines in ALERT.txt; the runner's text is every other line
IDLE_S = 3600  # v0.6.12 (R6): ready cards and no card started for this long, or a run that ended in an error, is an alert (ALERT.txt)
BEAT = datetime.timedelta(hours=1)  # v0.6.10 (C): an unchanged idle row is written again after this long, so the log still shows the loop was alive
HOLD, RESUME, STALE_GO, FRESH = 95.0, 90.0, 80.0, datetime.timedelta(hours=6)
PROBE_FRESH, PROBE_RETRY = datetime.timedelta(hours=1), datetime.timedelta(minutes=15)
MAX_TURNS = 25  # the loop session calls one Workflow and reports; more turns means it is doing the cards itself
KEEP = {"CLAUDE_CODE_GIT_BASH_PATH", "CLAUDE_CODE_SUBAGENT_MODEL", "CLAUDE_CONFIG_DIR"}
UTC = datetime.UTC


def scrub(env) -> dict:
    """Max plan only: no API keys or tokens, and none of a parent Claude session's variables."""
    return {k: v for k, v in env.items() if not (k.upper().startswith("ANTHROPIC_") or k.upper().endswith("_API_KEY") or k.upper().startswith("CLAUDE") and k.upper() not in KEEP)}


def meter_path(env) -> Path:
    """The file planning's hub_meter.py (its status line) appends to: $PLANNING_METER, else under LOCALAPPDATA."""
    base = env.get("LOCALAPPDATA") or str(Path.home() / ".local" / "share")
    return Path(env.get("PLANNING_METER") or Path(base) / "planning-orchestrator" / "meter.jsonl")


def probe(env) -> dict:
    """A meter row taken without the status line: one tool-less haiku turn, run outside the repo (no CLAUDE.md, no project hooks); its stream-json carries rate_limit_event.rate_limit_info.unifiedWindows.seven_day, a 0-1 fraction."""
    cmd = [claude_cmd(0)[0], "-p", "--model", "haiku", "--max-turns", "1", "--tools", "", "--strict-mcp-config", "--no-session-persistence", "--output-format", "stream-json", "--verbose", "Reply with the word ok."]
    row = {"ts": datetime.datetime.now(UTC).isoformat(timespec="seconds"), "source": "probe", "weekly_pct": None}
    try:
        r = subprocess.run(cmd, cwd=tempfile.gettempdir(), env=env, stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", errors="replace", timeout=180, check=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired) as exc:
        return row | {"error": type(exc).__name__}
    for line in r.stdout.splitlines():
        with contextlib.suppress(ValueError, TypeError, AttributeError, KeyError):
            event = json.loads(line)
            week = event["rate_limit_info"]["unifiedWindows"]["seven_day"] if event["type"] == "rate_limit_event" else {}
            if isinstance(use := week.get("utilization"), (int, float)) and 0 <= use <= 1:
                return row | {"weekly_pct": round(use * 100, 1), "weekly_resets_at": week.get("resetsAt")}
    return row | {"error": f"exit {r.returncode}, no seven_day utilization", "tail": (r.stdout + r.stderr)[-300:]}


def last_probe(path: Path) -> dict:
    """The newest row of this repo's own meter file, or {}."""
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines() if path.is_file() else []
    with contextlib.suppress(ValueError, IndexError):
        return dict(json.loads(lines[-1]))
    return {}


def reading(path: Path, now: datetime.datetime, fresh: datetime.timedelta = FRESH) -> tuple[float, datetime.timedelta] | None:
    """The newest weekly % and its age, or None without a fresh reading (younger than `fresh` and before its weekly reset)."""
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines() if path.is_file() else []
    for line in reversed(lines):
        with contextlib.suppress(ValueError, TypeError, AttributeError):
            row = json.loads(line)
            pct, reset = row.get("weekly_pct"), row.get("weekly_resets_at")
            if isinstance(pct, (int, float)):
                ts = datetime.datetime.fromisoformat(str(row["ts"]).replace("Z", "+00:00"))
                ts = ts if ts.tzinfo else ts.replace(tzinfo=UTC)
                stale = now - ts > fresh or isinstance(reset, (int, float)) and now.timestamp() >= reset
                return None if stale else (float(pct), now - ts)
    return None


def weekly(path: Path, now: datetime.datetime, fresh: datetime.timedelta = FRESH) -> float | None:
    """The newest weekly %, or None without a fresh reading."""
    return (got := reading(path, now, fresh)) and got[0]


def log(repo: Path, **line) -> dict:
    line = {"date": datetime.datetime.now().isoformat(timespec="seconds"), **line}
    state_dir(repo).mkdir(parents=True, exist_ok=True)
    append_rows(state_dir(repo) / "runs.jsonl", [line])
    return line


def last_row(repo: Path) -> dict:
    """runs.jsonl's newest row, read from its last 8 KB (an idle tick must not re-read a 5 MB file), or {}."""
    with contextlib.suppress(OSError, ValueError, IndexError, TypeError), open(state_dir(repo) / "runs.jsonl", "rb") as f:
        f.seek(max(f.seek(0, 2) - 8192, 0))
        return dict(json.loads(f.read().splitlines()[-1]))
    return {}


def time_stop(repo: Path, now: datetime.datetime) -> str:
    """v0.6.9 (W16b): why no NEW card starts, "" to go. The run in progress (the last start or end row in runs.jsonl is its `start`, younger than its own timeout_min) has `left` seconds; a new
    card needs the longest of the last GATES_SEEN gates (result.json duration_s: the max, since one full-suite gate is what a kill would cut; at most half the run, since one hung gate
    must not refuse every card of every later run: no card, no new gate to push it out) plus BUILD_S, CHECK_S and one fix round (FIX_S), never less than MIN_LEFT (runner.py's floor). No gate
    history: go. kit-deadline-fix-round: a card in flight still gets its fix round while it and the gate after it (the same longest gate) end before the kill (timeout plus grace); when they would not, the note says `a fix round needs`."""
    last = [r for r in ledger(repo, "runs.jsonl") if r.get("event") in ("start", "end")][-1:]  # not the last row: a `busy` row (another run_loop the lock refused) lands mid-run
    if not last or last[0]["event"] != "start" or not last[0].get("timeout_min"):
        return ""
    run_s, local = float(last[0]["timeout_min"]) * 60, now.astimezone().replace(tzinfo=None) if now.tzinfo else now  # the log's dates are local, naive
    left = run_s - (local - datetime.datetime.fromisoformat(last[0]["date"])).total_seconds()
    durs = [d for g in sorted((state_dir(repo) / "gates").glob("g*"))[-GATES_SEEN:] if isinstance(d := read_json(g / "result.json", {}).get("duration_s"), (int, float))]
    kill = left + float(last[0].get("grace_min") or 0) * 60
    if not durs or kill < 0:  # past its grace: a start no end followed (crashed run), not this run
        return ""
    fix_need = min(max(durs), run_s / 2) + FIX_S  # kit-fix-round-time: a fix round counts only once its gate has run
    need = max(fix_need + BUILD_S + CHECK_S, MIN_LEFT)
    if left >= need:
        return ""
    return (
        (f"past the deadline by {-left / 60:.0f} min" if left < 0 else f"time left: {left / 60:.0f} min < {need / 60:.0f} min a new card needs (longest recent gate + builder + check + a fix round)")
        + (f"; {kill / 60:.0f} min to the kill < {fix_need / 60:.0f} min a fix round needs" if kill < fix_need else "")
        + "; cards in flight finish"
    )  # card-loop.js late() starts no fix round when the note says `a fix round needs`


def brake(repo: Path, env, now: datetime.datetime | None = None, timed: bool = False) -> dict:
    now, off = now or datetime.datetime.now(UTC), env.get("FORGE_NO_BRAKE") == "1"
    if (pct := mem_used()) is not None and (
        pct >= MEM_HOLD or pct >= MEM_RESUME and [r["event"] for r in ledger(repo, "runs.jsonl") if r.get("event") in ("memory_hold", "start")][-1:] == ["memory_hold"]
    ):  # v0.6.28: first; --no-brake does not release it. Inside a run past its clock the clock answers: card-loop waits out a hold, not a deadline
        return (
            {"go": False, "weekly_pct": None, "note": why}
            if timed and (why := time_stop(repo, now))
            else log(repo, event="memory_hold", go=False, memory_pct=pct, note=f"memory hold: RAM {pct:g}% used (no new card at {MEM_HOLD:g}%, resumes under {MEM_RESUME:g}%); cards in flight finish")
        )
    if timed and (why := time_stop(repo, now)):  # asked from inside a run (the loop's per-batch ask and plan), never by main before it launches; --no-brake releases the meter, not the clock
        return {"go": False, "weekly_pct": None, "note": why}
    pct, own, why = weekly(meter_path(env), now), state_dir(repo) / "meter.jsonl", ""
    if pct is None and not off:  # no fresh status-line reading: the newest run log's last meter event (log written under 10 minutes ago), else this repo's own probe, under an hour old
        logs = sorted((state_dir(repo) / "runs").glob("*.log"))[-1:]  # its mtime bounds the reading's age (the last event may be older), and the meter is account-wide: a tight window
        week = (read_meter(logs[0].read_text(encoding="utf-8", errors="replace"), now)[0].get("seven_day") or {}) if logs and now.timestamp() - logs[0].stat().st_mtime < 600 else {}
        pct, last = week["last"] if now.timestamp() < (week.get("resets_at") or 0) else weekly(own, now, PROBE_FRESH), last_probe(own)
        with contextlib.suppress(ValueError, TypeError, KeyError):
            tried = now - datetime.datetime.fromisoformat(str(last["ts"]).replace("Z", "+00:00")) < PROBE_RETRY
            if pct is None and tried:
                why = f" (probe: {last.get('error')})"
        if pct is None and not why:
            last = probe(env)
            own.parent.mkdir(parents=True, exist_ok=True)
            with open(own, "a", encoding="utf-8") as f:
                f.write(json.dumps(last, ensure_ascii=False) + "\n")
            pct, why = last["weekly_pct"], f" (probe: {last.get('error')})"
    held = [r["event"] for r in ledger(repo, "runs.jsonl") if r.get("event") in ("braked", "start")][-1:] == ["braked"]
    if (
        pct is None and not off and not held and (got := reading(own, now, FRESH)) and got[0] < STALE_GO
    ):  # row 10: no fresh reading at all; a good one under 80% and 6 h old (and the brake not held: a held brake needs a real reading) is not a reason to stop
        return {"go": True, "weekly_pct": got[0], "note": f"brake: stale reading {got[0]:g}% {got[1].total_seconds() / 3600:.1f}h, go"}
    limit = RESUME if held else HOLD
    if off or pct is None:  # released (inherited by the session), or no reading at all
        return {"go": off, "weekly_pct": pct, "note": "brake released: --no-brake" if off else "braked: no meter" + why * (pct is None)}
    go = pct < limit
    return {"go": go, "weekly_pct": pct, "note": f"brake: weekly {pct:g}% {'<' if go else '>='} {limit:g}%"}


@contextlib.contextmanager
def one_run(repo: Path, name: str = "run_loop.pid", limit_s: float = LOCK_S):
    """Yield None while holding the repo's pid lock, or the pid of the live run that holds it. A lock whose run died or is older than limit_s (the longest a run lives) is taken over."""
    lock = state_dir(repo) / name
    lock.parent.mkdir(parents=True, exist_ok=True)
    if stale(lock, limit_s):
        with contextlib.suppress(OSError):
            lock.unlink()
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        yield int("0" + lock.read_text(encoding="utf-8").strip())
        return
    os.write(fd, str(os.getpid()).encode())
    os.close(fd)
    try:
        yield None
    finally:
        with contextlib.suppress(OSError, ValueError):  # a lock someone took over is theirs, not ours to remove
            if int(lock.read_text(encoding="utf-8")) == os.getpid():
                lock.unlink()


def claude_exe() -> str:
    exe = shutil.which("claude") or "claude"
    if exe.lower().endswith(".cmd"):  # the npm shim: call the exe it wraps, so cmd.exe never parses the prompt
        real = Path(exe).parent / "node_modules" / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe"
        exe = str(real) if real.exists() else exe
    return exe


def claude_version(env) -> str:
    """`claude --version` (the CLI auto-updates and hook behaviour depends on it), or 'unknown'."""
    try:
        r = subprocess.run([claude_exe(), "--version"], env=env, stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", errors="replace", timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"
    return (r.stdout.strip().splitlines() or ["unknown"])[0]


def claude_cmd(max_cards: int, repo: Path | None = None) -> list[str]:
    exe = claude_exe()  # the repo rides in the prompt, so the session's one tool call is the Workflow; stream-json survives a timeout
    flags = ["-p", "--model", "sonnet", "--effort", "medium", "--permission-mode", "auto", "--max-turns"]
    return [exe, *flags, str(MAX_TURNS), *["--output-format", "stream-json", "--verbose", "-n", "card-loop"], f"/card-loop {max_cards} {repo.as_posix() if repo else ''}".strip()]


def read_stream(out: str) -> tuple[dict, dict, dict, set]:
    """claude's stream-json: (the result event or {}, the last usage per assistant message id with its model, the top session's tool_use names by id, the subagent sessions: distinct parent_tool_use_id values of any event). A message streams as one
    event per content block, so ids dedupe them."""
    reply, usage, tools, agents = {}, {}, {}, set()
    for line in out.splitlines():
        with contextlib.suppress(ValueError, TypeError, AttributeError):
            event = json.loads(line)
            if isinstance(parent := event.get("parent_tool_use_id"), str):
                agents.add(parent)
            if event.get("type") == "result":
                reply = event
            elif event.get("type") == "assistant" and isinstance(msg := event.get("message"), dict):
                usage[msg.get("id")] = (msg.get("model"), msg.get("usage") or {})
                tools |= {b.get("id"): b.get("name") for b in msg.get("content") or [] if event.get("parent_tool_use_id") is None and isinstance(b, dict) and b.get("type") == "tool_use"}
    return reply, usage, tools, agents


def read_meter(out: str, began: datetime.datetime, flying=()) -> tuple[dict, float]:
    """claude's stream-json: (each meter window's first and last utilization % with the time it crossed to it, the minutes of the `flying` cards' builder agents). An event comes when a window
    moves a point and carries no clock, so its time is began plus the workflow's elapsed duration_ms so far; an unfinished agent counts to the log's end."""
    t, wins, agents = 0, {}, []
    for line in out.splitlines():
        with contextlib.suppress(ValueError, TypeError, AttributeError, KeyError):
            event = json.loads(line)
            if event.get("subtype") == "task_progress":  # the workflow's own: its elapsed time and every agent so far
                t, agents = max(t, event["usage"]["duration_ms"]), event.get("workflow_progress") or agents
            for name, w in (event["rate_limit_info"]["unifiedWindows"] if event.get("type") == "rate_limit_event" else {}).items():
                at = {"last": round(w["utilization"] * 100, 1), "last_at": (began + datetime.timedelta(milliseconds=t)).isoformat(timespec="seconds"), "resets_at": w.get("resetsAt")}
                row = wins.setdefault(name, {"first": at["last"], "first_at": at["last_at"]})
                row.update(at if row.get("last") != at["last"] else {})
    end = began.timestamp() * 1000 + t
    return wins, round(sum(a.get("durationMs") or end - (a.get("startedAt") or end) for a in agents if a.get("agentType") == "builder" and str(a.get("label")).rpartition(" ")[2] in flying) / 60000, 1)


PROJECTS = Path.home() / ".claude" / "projects"


def agent_count(repo: Path, session) -> int | None:
    """The subagents a run really started: the agent-*.meta.json files Claude Code keeps for its session under projects/<repo path with every non-alphanumeric as '-'>/<session>/subagents/ (workflow agents sit in workflows/wf_*/). None when that
    folder is absent: unknown, not 0 (the stream's parent_tool_use_id events missed workflow subagents: 21 of 21 end lines said 0)."""
    if not session:
        return None
    folder = PROJECTS / re.sub(r"[^A-Za-z0-9]", "-", str(repo)) / str(session) / "subagents"
    return len(list(folder.rglob("agent-*.meta.json"))) if folder.is_dir() else None


def seen_by_model(usage: dict) -> dict:
    """Tokens per model from the assistant events alone (a run killed before its result event): no cost."""
    keys = {"in": "input_tokens", "out": "output_tokens", "cache_read": "cache_read_input_tokens", "cache_create": "cache_creation_input_tokens"}
    by_model: dict = {}
    for model, u in usage.values():
        row = by_model.setdefault(str(model), {**dict.fromkeys(keys, 0), "cost_usd": None})
        for k, name in keys.items():
            if isinstance(v := u.get(name), int):
                row[k] += v
    return by_model


def stopped(result: str) -> str | None:
    """Why the card loop stopped early, from the session's reply (a line `stopped: <reason>`), else None."""
    for line in result.splitlines():
        m = re.match(r"^[\s>*_#-]*stopped(?: early)?[\s*_]*:[\s*_]*(.*?)[\s*_]*$", line, re.I)
        if m and m.group(1).lower().strip(" .") not in ("", "nothing", "none", "n/a", "no", "-", "null", "false"):
            return m.group(1)[:200]
    return None


CEILING = "CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS"  # headless idle wait for background tasks; default 10 min kills the workflow


def launch(repo: Path, max_cards: int, timeout_min: float, env) -> dict:
    began = datetime.datetime.now()
    try:
        wait = {**fence_env(repo, env), CEILING: str(int(timeout_min * 60_000))}  # claude -p stops waiting on a background task after 10 min
        low = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)  # G2-C2: the session and every builder under it yield the CPU to the gate
        r = subprocess.run(claude_cmd(max_cards, repo), cwd=repo, env=wait, stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", errors="replace", timeout=timeout_min * 60, creationflags=low)
        code, out = r.returncode, r.stdout + r.stderr
    except subprocess.TimeoutExpired as exc:  # Windows: run() kills claude and reads what it printed so far
        code, out = ("timeout", "".join(b.decode("utf-8", "replace") if isinstance(b, bytes) else str(b or "") for b in (exc.stdout, exc.stderr)))
    except (OSError, FenceDown) as exc:  # a fence that cannot go up starts no session
        code, out = "no claude", str(exc)
    (state_dir(repo) / "runs").mkdir(parents=True, exist_ok=True)
    (state_dir(repo) / "runs" / began.strftime("%Y%m%d-%H%M%S.log")).write_text(out, encoding="utf-8")
    reply, usage, _, _ = read_stream(out)
    by_model = {
        m: {"in": u.get("inputTokens"), "out": u.get("outputTokens"), "cache_read": u.get("cacheReadInputTokens"), "cache_create": u.get("cacheCreationInputTokens"), "cost_usd": u.get("costUSD")}
        for m, u in (reply.get("modelUsage") or {}).items()
        if isinstance(u, dict)
    } or seen_by_model(usage)
    tokens = sum(v for u in by_model.values() for k, v in u.items() if k != "cost_usd" and isinstance(v, (int, float)))
    denials = [d for d in reply.get("permission_denials") or [] if isinstance(d, dict)]
    windows, lost = read_meter(out, began, {c["slug"] for c in load(repo) if c["status"] in ("building", "checking", "gate")})  # builder minutes lost: those of the cards the run left in flight
    gate_s = sum(read_json(p, {}).get("duration_s") or 0 for p in (state_dir(repo) / "gates").glob("g*/result.json") if p.parent.name >= began.strftime("g%Y%m%d-%H%M%S"))  # the gates this run started
    return {
        "exit": code,
        "minutes": round((datetime.datetime.now() - began).total_seconds() / 60, 1),
        "session": reply.get("session_id"),
        "turns": reply.get("num_turns"),
        "cost_usd": reply.get("total_cost_usd"),
        "agents": agent_count(repo, reply.get("session_id")),
        "tokens": tokens if by_model else None,
        "by_model": by_model,
        "partial": not reply,
        "denials": len(denials),
        "denied": [str(d.get("tool_name")) for d in denials[:5]],
        "stopped": stopped(str(reply.get("result") or "")),
        "result": str(reply.get("result") or out[-800:])[-1500:],
        "measured": {"end": "kill" if code == "timeout" else "clean" if code == 0 else "error", "gate_min": round(gate_s / 60, 1), "builder_min_lost": lost, **windows},
    }


def attribute(repo: Path, first: int, run: dict) -> None:
    """Give each ledger line this run added an equal share of its tokens and cost: a split, not a measurement."""
    rows = ledger(repo)
    new = rows[first:]
    if not new or not isinstance(run.get("tokens"), (int, float)):
        return
    for r in new:
        r.update(run=run.get("session"), run_tokens_share=round(run["tokens"] / len(new)), run_cost_share=round((run.get("cost_usd") or 0) / len(new), 4))
    path = state_dir(repo) / "ledger.jsonl"
    tmp = path.with_name("ledger.jsonl.tmp")
    write_synced(tmp, "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))
    tmp.replace(path)


def marker(repo: Path, text: str) -> None:
    """kit-idle-alert-stays (runner.py's): the runner's text in ALERT.txt is every line but idle_alert's 'line idle:' lines; replace it with text, keep those, and remove the file only when nothing is left."""
    path = state_dir(repo) / "ALERT.txt"
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True) if path.exists() else []  # a write cut inside a character must not end the tick
    new = "".join(x if x.endswith("\n") else x + "\n" for x in lines if IDLE_LINE.match(x)) + text
    if new != "".join(lines) or not new:  # an empty file goes too
        path.write_text(new, encoding="utf-8") if new else path.unlink(missing_ok=True)


def _startable(cards: list[dict]) -> int:
    """kit-idle-alert-skips-held-by-after: the ready cards no unfinished `after` card holds back; an `after` that never comes (no such card, itself, a cycle: board._blocked) holds nothing here, for it needs the driver."""
    by = {c["slug"]: c for c in cards}
    return sum(c["status"] == "ready" and not any(s in by and by[s]["status"] != "done" and not _reaches(by, s, c["slug"]) for s in c.get("after") or []) for c in cards)


def idle_alert(repo: Path, now: datetime.datetime | None = None) -> str:
    """v0.6.12 (R6): why the line needs the driver, else "": the last run ended in an error (claude exited non-zero, or its stopped reason names a failure), or ready cards wait and no run started a card for IDLE_S. Once per cause (the run it dates from): a line in ALERT.txt. No pop-up: the driver handles it, not the operator (Glenn 12-17)."""
    now, rows = now or datetime.datetime.now(), []
    with contextlib.suppress(OSError), open(state_dir(repo) / "runs.jsonl", "rb") as f:
        f.seek(max(f.seek(0, 2) - 262144, 0))  # the tail: an idle tick must not read an 18 MB log; a cut first line is not a whole {"date" ...} row
        for x in (x for x in f.read().decode("utf-8", "replace").splitlines() if x.startswith('{"date"')):
            with contextlib.suppress(ValueError):  # a bad row is skipped, not the whole tail
                rows += [r] if (r := json.loads(x)).get("event") == "end" else []
    last, since = (rows or [{}])[-1], next((r["date"] for r in reversed(rows) if (r.get("measured") or {}).get("started")), rows[0]["date"] if rows else "")
    if (last.get("measured") or {}).get("end") == "error" or re.search(r"fail|threw", str(last.get("stopped") or ""), re.I):
        key, why = last["date"], f"the run that ended {last['date']} stopped: {last.get('stopped') or 'claude exit ' + str(last.get('exit'))}"
    elif since and (ready := _startable(load(repo))) and (now - datetime.datetime.fromisoformat(since)).total_seconds() > IDLE_S:
        key, why = since, f"{ready} ready card(s) and no card started since {since}"
    else:
        key, why = "", ""
    path, mark, flat = state_dir(repo) / "ALERT.txt", state_dir(repo) / "idle_alert.json", " ".join(why.split())
    prev = x if isinstance(x := read_json(mark, {}), dict) else {}
    same = prev.get("key") == key
    mine = lambda x, w: IDLE_LINE.match(x) and x.rstrip("\n").endswith(f" line idle: {w}")  # noqa: E731
    ours = lambda x: mine(x, flat) or same and mine(x, " ".join(str(prev.get("why")).split()))  # noqa: E731  # the same cause's older wording (a ready count) too
    if not why:
        with contextlib.suppress(OSError):  # kit-idle-alert-cleared: the state goes with its cause, whatever ALERT.txt does
            mark.unlink(missing_ok=True)
    with contextlib.suppress(OSError):  # kit-idle-alert-stays: the line stays while its cause does (the runner keeps it), goes with the cause, comes back if the file lost it; a locked file costs the answer nothing
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True) if path.exists() else []
        if not (why and any(mine(x, flat) for x in lines)):
            keep = [x if x.endswith("\n") else x + "\n" for x in lines if not (ours(x) if why else IDLE_LINE.match(x))] + ([f"{now.isoformat(timespec='seconds')} line idle: {flat}\n"] if why else [])
            if keep != lines or not keep:
                path.write_text("".join(keep), encoding="utf-8") if keep else path.unlink(missing_ok=True)
        # raised: when this key's alert was first raised; a file without it (an older kit's, a damaged one) takes the standing line's time
        raised = same and prev.get("raised") or next((x[:19] for x in lines if ours(x) and re.match(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d ", x)), now.isoformat(timespec="seconds"))
        if why and prev != (state := {"key": key, "why": why, "raised": raised}):
            mark.write_text(json.dumps(state), encoding="utf-8")
    return why


def board_now(repo: Path) -> dict:
    """board.py sync before anything is launched (a card a dead run stranded counts as ready), or {"error": ...}."""
    try:
        return sync(repo)
    except (RuntimeError, OSError, ValueError, KeyError) as exc:  # a git error, a broken board.toml: logged
        return {"error": repr(exc)[:300]}


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="run_loop.py")
    p.add_argument("repo")
    for flag, kind, default in (("--max-cards", int, 3), ("--timeout-min", float, RUN_MIN), ("--grace-min", float, 0)):  # v0.6.20: the runner passes GRACE_MIN
        p.add_argument(flag, type=kind, default=default)
    for flag in ("--brake", "--no-brake"):  # --no-brake: the operator releases the brake, logged
        p.add_argument(flag, action="store_true")
    p.add_argument("--reason", help="why the brake is released this once; --no-brake needs it, the run log keeps it")
    a = p.parse_args(argv)
    if a.no_brake and not a.reason:
        p.error("--no-brake needs --reason TEXT")
    repo, env = (Path(a.repo).resolve(), scrub(os.environ) | ({"FORGE_NO_BRAKE": "1"} if a.no_brake else {}))
    if a.brake:
        out = brake(repo, env, timed=True)
    else:
        with one_run(repo) as holder:
            if holder is not None:
                out = log(repo, event="busy", note=f"another run holds the lock (pid {holder})")
            elif "error" in (work := board_now(repo)):
                out = log(repo, event="error", exit="board", note=work["error"])
            elif (
                work.update(needs_you=work["needs_you"] + len(park_tired(repo))),
                live := _held(repo)[0],
                not (picked := queue(repo, a.max_cards))["queue"] and all(x["live"] for x in work.get("adopt", ())) and (not work["regate"] or (not any(c.get("land_gate") for c in work["regate"]) and live)),
            )[
                -1
            ]:  # v0.6.45: a checked card to gate first is work too, and so is a finished gate's outcome nobody applied; ready AND not waiting; parked cards stop only the cards whose `after` reaches them (K9); kit-idle-beside-live-gate: a bare regate beside a live gate cannot gate (start is refused), so it waits
                reason = (
                    f"gate {live or work['adopt'][0]['gate']} still runs; waiting to gate: {', '.join(c['slug'] for c in work['regate']) or 'none'}"
                    if work["regate"] or work.get("adopt")
                    else "; ".join(f"{s} waits: {w}" for s, w in picked["waits"].items())
                    if picked["waits"]
                    else f"no open sprint: {work['sprint_why']}"
                    if work["sprint_why"]
                    else f"ready cards not in the sprint: {', '.join(work['unlisted'])}"
                    if work["unlisted"]
                    else f"the open sprint lists no ready card (listed: {', '.join(work['sprint_cards'][:10]) or 'none'}{f' and {n - 10} more' if (n := len(work['sprint_cards'])) > 10 else ''})"
                )
                line, last = {"event": "idle", "needs_you": work["needs_you"], "note": f"{reason}; claude not launched"}, last_row(repo)  # v0.6.10 (C): one row per change of note, not one a minute
                out = {"date": datetime.datetime.now().isoformat(timespec="seconds"), **line} if {k: last.get(k) for k in line} == line and str(last.get("date")) > (datetime.datetime.now() - BEAT).isoformat() else log(repo, **line)
            elif not (verdict := brake(repo, env))["go"]:
                out = {**verdict, "event": "braked"} if verdict.get("event") == "memory_hold" else log(repo, event="braked", **verdict)  # v0.6.28: the hold logged its own row
            else:
                log(repo, event="start", max_cards=a.max_cards, timeout_min=a.timeout_min, grace_min=a.grace_min, claude=claude_version(env), **verdict, **({"reason": a.reason} if a.no_brake else {}))
                ends = [r["date"] for r in ledger(repo, "runs.jsonl") if r.get("event") == "end"][-1:]  # driver landings: main's merges between the last run's end and this start
                first, had, landed = (len(ledger(repo)), {c["slug"]: c for c in load(repo)}, git(repo, "rev-list", "--count", "--first-parent", "--merges", f"--since={ends[0]}", config(repo)["main"], check=False) if ends else "")
                run = launch(repo, a.max_cards, a.timeout_min + a.grace_min, env)  # v0.6.20: the kill comes after the grace; no new card starts in it (time_stop)
                cards = {c["slug"]: c for c in load(repo)}
                attribute(repo, first, run)
                new, old = ledger(repo)[first:], lambda s, k: had.get(s, {}).get(k) or 0  # noqa: E731
                ours = {r["card"] for r in new if r.get("landed_by") != "driver"}  # the driver's land (planning scripts/line.py) writes landed_by  # v0.6.10 (A): a driver landing inside the run is the driver's merge, not the run's
                h = honest({s: (c.get("launches") or 0) - old(s, "launches") for s, c in cards.items()}, ours, run.get("agents"), {s for s, c in cards.items() if c["status"] in ("backlog", "needs_you")})
                was = {s: sum(x.startswith("parked:") for x in str(old(s, "notes") or "").splitlines()) for s in cards}  # A: the park lines the card had before this run
                parks = {s: p[-1].partition("parked:")[2].strip()[:120] for s, c in cards.items() if (p := [x for x in c["notes"].splitlines() if x.startswith("parked:")][was[s] :])}  # the run's own, whatever the end status
                run["measured"] = run.get("measured", {}) | {"started": len(h["builds_by_card"]), "merged": len(ours), "parks": parks, "driver_landings": int(landed) + len(new) - len(ours) if landed.isdigit() else len(new) - len(ours) or None}
                out = log(repo, event="end", cards=len(ledger(repo)) - first, **run | h)  # cards: the ledger rows this run added, with tokens or not
        out = {**out, "alert": why} if (why := idle_alert(repo)) else out  # v0.6.12 (R6): the printed answer says so too
    sys.stdout.buffer.write((json.dumps(out, ensure_ascii=False) + "\n").encode("utf-8"))
    return 0 if out.get("exit", 0) == 0 else 1  # busy and braked are normal outcomes


if __name__ == "__main__":
    sys.exit(main())
