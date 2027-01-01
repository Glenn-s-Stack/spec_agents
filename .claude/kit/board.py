"""Kanban board for Forge v2. .claude/forge/board.toml is the source of truth; only kit scripts move cards.

py -3.12 kit/board.py add --slug S --goal "DONE line" --property P --done-when CMD [--risk-path P ...] [--tier T]
py -3.12 kit/board.py move SLUG COLUMN [--note TEXT] [--set KEY=VALUE ...] [--reason TEXT [--finding TEXT ...]] | list [--status COLUMN]
py -3.12 kit/board.py stats [--since DATE] | sync   (sync starts a run: ledger cards to done, stranded ones to ready; a checked card not yet gated stays for the gate, one a live gate holds, or a finished one names, stays for the loop to adopt) | show SLUG (the text a builder reads) | queue [--max N] [--wait S [--brake]] [--start --token T] (what may be built now; --brake asks the brake before the wait; --start asks the brake and starts it, once per token)
A move from backlog or needs_you to ready first runs the card's done_when on main (with card/<slug>'s tests laid over it, as close.py check does) and refuses when it already passes; --force skips that and notes it.
Each prints one JSON object (all but list and stats under BUDGET characters, see fit). --set keeps run fields on the card (base_sha, rounds, launches, first_pass, review).
Without --tier a card is high if a risk path matches forge.toml's high_risk; low starts in ready, high in needs_you."""

from __future__ import annotations

import argparse
import contextlib
import datetime
import json
import os
import re
import shlex
import sys
import time
import tomllib
from pathlib import Path

from close import _pairs, _path, accepted, advance_pid, advance_stop, alone_cmd, born, cleanup, config, git, main_reds, matches, ok, plain_folder, probe, read_json, record, state_dir, write_synced
from guard import local, portable, repo_roots, scratch_root

COLUMNS = {"backlog": "Backlog", "ready": "Ready", "building": "Building", "checking": "Checking", "gate": "Gate", "done": "Done", "needs_you": "Needs you"}
FIELDS = ("slug", "goal", "property", "done_when", "risk_paths", "tier", "status", "notes", "moved", "claims", "branch", "after", "released", "released_first")
SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}$")
HELD = ("backlog", "needs_you")  # on hold: only a person moves such a card on
SPIN = 300  # tries at 0.1 s for the board lock
BUDGET, SHOWN, WHY = 24_000, 20, 300  # v0.6.11: characters of one answer a runner relays (its Bash tool hands back 30,000 inline; 30,836 stopped pathfinder 11-18), entries of a long list shown, characters of a wait reason
OVER = "byte budget: next queue call"
REGATE = ("slug", "goal", "property", "done_when", "claims", "risk_paths", "tier", "launches", "rounds", "base_sha", "head_sha", "worktree", "review", "findings", "conflicts")  # what the loop gates a regate card with
TEXT = ("slug", "goal", "property", "done_when", "claims", "risk_paths", "digest")  # what a builder reads, and `digest` of it; `show` gives it, one card at a time
# v0.6.46: the run fields alone, about 350 characters: what adopt and the regates past the budget send (the loop asks `show` for the text when a round needs it)
BARE = ("slug", "tier", "launches", "rounds", "base_sha", "head_sha", "worktree", "conflicts", "pinned")
LATER = 10  # regates sent bare in one answer; more stay in checking for the next run


def fnv(text: str) -> str:
    """FNV-1a 32 over the Unicode code points of text (h = 0x811C9DC5; per code point h = (h xor it) * 0x01000193 mod 2^32), written as 8 hex digits: card-loop.js's `fnv`."""
    h = 0x811C9DC5
    for ch in text:
        h = (h ^ ord(ch)) * 0x01000193 & 0xFFFFFFFF
    return f"{h:08x}"


def digest(card: dict) -> str:
    """What card-loop.js checks a relayed card's text against (its `digest`, the same steps; tests/test_relay_digest.py holds the two together): slug, goal, property, done_when and the risk paths (joined with U+001E) are joined with U+001F, and `fnv` runs over that text."""
    return fnv("\x1f".join([*(card.get(k) or "" for k in ("slug", "goal", "property", "done_when")), "\x1e".join(card.get("risk_paths") or [])]))


def _size(cards: list[dict], keys) -> int:
    return len(json.dumps([{k: c[k] for k in keys if k in c} for c in cards], ensure_ascii=False))


def now() -> str:
    return datetime.datetime.now().isoformat(timespec="seconds")


def _retry(fn):
    """Windows refuses an open or replace while another process has board.toml open (PermissionError): try again, 60 x 20 ms."""
    for tries in range(60, 0, -1):
        try:
            return fn()
        except PermissionError:
            if tries == 1:
                raise
            time.sleep(0.02)


def load(repo: Path) -> list[dict]:
    path = state_dir(repo) / "board.toml"
    return tomllib.loads(local(_retry(lambda: path.read_text(encoding="utf-8")))).get("card", []) if path.exists() else []


def _toml(v) -> str:  # JSON strings and lists are valid TOML values
    return "[" + ", ".join(map(_toml, v)) + "]" if isinstance(v, list) else json.dumps(v, ensure_ascii=False)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}-{time.time_ns()}.tmp")  # its own name: no writer or reader shares it
    write_synced(tmp, text)
    try:
        _retry(lambda: tmp.replace(path))
    finally:
        tmp.unlink(missing_ok=True)


@contextlib.contextmanager
def locked(repo: Path):
    """One writer at a time: yield the cards, save them after. A lock older than 30 s is taken over (we create our own); a writer that cannot get the lock raises and writes nothing. A writer deletes only the lock it made."""
    lock, token = state_dir(repo) / "board.lock", f"{os.getpid()}-{time.time_ns()}"
    lock.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(SPIN):
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, token.encode())
            os.close(fd)
            break
        except (FileExistsError, PermissionError):  # Windows: PermissionError while the holder is deleting the lock
            with contextlib.suppress(OSError):
                if time.time() - lock.stat().st_mtime > 30:
                    lock.unlink()
            time.sleep(0.1)
    else:
        raise RuntimeError(f"{lock.name} is held by another writer; nothing was written")
    try:
        cards = load(repo)
        yield cards
        _write(state_dir(repo) / "board.toml", portable("".join("[[card]]\n" + "".join(f"{k} = {_toml(c[k])}\n" for k in [*FIELDS, *sorted(set(c) - set(FIELDS))] if c.get(k) is not None) + "\n" for c in cards)))
    finally:
        with contextlib.suppress(OSError):
            if lock.read_text(encoding="utf-8") == token:
                lock.unlink()


def _release(card: dict) -> None:
    """The card became launchable: the time of this release, and once for its life the first one (the ledger counts from it)."""
    card["released"] = now()
    card.setdefault("released_first", card["released"])


def add(repo: Path, a) -> dict:
    if not SLUG.fullmatch(a.slug):  # match lets a final newline past the $
        raise ValueError(f"slug {a.slug!r} must be lower-case letters, digits and dashes")
    if bad := [c for c in a.claim if " == " not in c]:
        raise ValueError(f"claims are '<command> == <value>': {bad[0]!r}")
    if bad := [s for s in a.after if not SLUG.fullmatch(s)]:
        raise ValueError(f"--after takes card slugs: {bad[0]!r}")
    a.done_when, a.claim = local(a.done_when), [*map(local, a.claim)]  # the probe runs them here
    tier = a.tier or ("high" if any(matches(p, config(repo)["high_risk"]) for p in a.risk_path) else "low")
    if (a.status or ("ready" if tier == "low" else "")) == "ready":  # ready outright or a low card by default (v0.6.37): the same probe as move
        refuse_moot(repo, a.slug, a.done_when, a.claim)
    card = {
        "slug": a.slug,
        "goal": a.goal,
        "property": a.property,
        "done_when": a.done_when,
        "risk_paths": a.risk_path,
        "tier": tier,
        "status": a.status or ("ready" if tier == "low" else "needs_you"),
        "notes": a.notes or ("" if tier == "low" else APPROVE),
        "moved": now(),
        **({"claims": a.claim} if a.claim else {}),
        **({"after": a.after} if a.after else {}),
    }
    if card["status"] == "ready":
        _release(card)
    with locked(repo) as cards:
        if any(c["slug"] == a.slug for c in cards):
            raise ValueError(f"card {a.slug} is already on the board")
        if bad := [s for s in a.after if s == a.slug or all(c["slug"] != s for c in cards)]:
            raise ValueError(f"--after {bad[0]}: no such card on the board (a card cannot wait on itself)")
        cards.append(card)
    whole, cap = steer(card["notes"], len(card["notes"])), steer.__defaults__[0]  # a cap of the full length cuts nothing: the text as steer measures it
    if steer(whole) == whole:
        return card
    return {**card, "warn": f"notes are {len(whole)} characters: the builder is shown the first {cap} and the last {cap}; put what the builder must not miss in the property"}  # a copy: the board never holds it


RED_CARDS = 3  # v0.6.45: red cards (a card with `reds`: the main reds it repairs) open at once; the rest wait for the next recheck
CLOSED = "closed by sync: its tests pass on main again, nothing merged"
RED_NOTE = "kind: main red. Boarded by the gate: these tests fail alone on main {base}, first seen {seen}. Read the failure first. Repair what broke; change a test only where a merged card meant the new behaviour, and never make a check weaker. A whole-tree guard: change the file it names, not the guard. A fix that is a person's choice: park with the question."


def board_reds(repo: Path, red, base: str) -> list[str]:
    """v0.6.45: the gate's recheck saw `red` fail alone on main at base: one ready card per test file for the ids no card has in hand (a red card not done, or a card past backlog whose done_when names the id), oldest first, RED_CARDS open at most.
    No probe: the recheck just was one. Returns the new slugs. sync() closes a waiting red card whose tests have all left main_reds.json."""
    seen, cfg, new = main_reds(repo), config(repo), []
    with locked(repo) as cards:
        mine = [c for c in cards if c.get("reds") and c["status"] != "done"]
        hand = [c["done_when"] for c in cards if c["status"] not in ("done", "backlog")]

        def in_hand(i: str) -> bool:
            return any(i in c["reds"] for c in mine) or any(re.search(re.escape(i) + r"(?![\w\[])", cmd) for cmd in hand)

        files: dict[str, list[str]] = {}
        for i in sorted((i for i in red if i in seen and not in_hand(i)), key=lambda i: (seen[i].get("first_seen") or "", i)):
            files.setdefault(i.split("::")[0], []).append(i)
        for f, ids in list(files.items())[: max(RED_CARDS - len(mine), 0)]:
            high = matches(f, cfg["high_risk"])
            note = RED_NOTE.format(base=base[:9], seen=seen[ids[0]].get("first_seen")) + f"\n{APPROVE}" * high
            card = {
                "goal": f"{f} passes on {cfg['main']} again",
                "property": f"fails on {cfg['main']} now, passes after: {', '.join(ids)}",
                "done_when": " ".join([alone_cmd(cfg["full_cmd"]), *map(shlex.quote, ids)]),
                "risk_paths": [f],
                "tier": "high",  # its fix may edit the test: close.py merges it only with an accepting review
                "status": "needs_you" if high else "ready",
                "notes": note,
                "moved": now(),
                "reds": ids,
            }
            # passed on main, now red again: the same card, for a person (a test that comes and goes must not launch a builder each time)
            back = next((c for c in cards if c["status"] == "done" and CLOSED in c["notes"] and set(ids) & set(c.get("reds") or ())), None)
            if back:
                for k in ("started", "work_min", "released", "released_first"):  # its first life's
                    back.pop(k, None)
                back.update(card, status="needs_you", notes=f"{note}\nparked: red on main again at {base[:9]} after it passed there: it comes and goes")
                new.append(back["slug"])
                continue
            stem = re.sub(r"[^a-z0-9]+", "-", Path(f).stem.lower().removeprefix("test_")).strip("-")[:30].strip("-") or "tests"
            taken, slug, n = {c["slug"] for c in cards}, f"red-{stem}", 2
            while slug in taken:
                slug, n = f"red-{stem}-{n}", n + 1
            cards.append({"slug": slug, **card})
            if not high:
                _release(cards[-1])
            new.append(slug)
    return new


def _value(text: str):  # true, false and small counts are typed; a sha or a path stays a string
    return {"true": True, "false": False}.get(text, int(text) if text.isdigit() and len(text) < 7 else text)


def refuse_moot(repo: Path, slug: str, done_when: str, claims) -> None:
    """The pre-ready probe (outside the lock: it runs a test). It refuses a failing claim and a done_when that already passes on main (with card/<slug>'s tests laid over it); it cannot know a behaviour exists that no test or claim names."""
    p = probe(repo, slug, done_when, config(repo), claims)
    if p["claims_failed"]:
        raise ValueError(f"{slug}: a claim does not hold on {config(repo)['main']}: {'; '.join(p['claims_failed'])}")
    if p["passes_on_base"] is None:
        raise ValueError(f"{slug}: the probe could not run done_when ({p['error']}); fix it, or use --force")
    if p["passes_on_base"]:
        raise ValueError(f"{slug}: done_when already passes on {config(repo)['main']} {p['base_sha'][:9]}{' with the tests of card/' + slug if p['overlay'] else ''}, so it tests no change; fix the card, or move it with --force")


PARKS = ".claude/forge/parks.jsonl"
FINDING = re.compile(r" ; (?=(?:-?\d+|[? ]) (?:blocker|medium|low) )")  # between two findings of the card's `findings` field; card-loop.js q() makes the `?` of an unscored one a space


def _log_park(repo: Path, card: dict, head: str, reason: str, findings) -> None:
    """One line per park, appended to PARKS. Without findings from the loop, the card's own: a gate an earlier run started parks a card this run never reviewed. The loop's retry of a move that did work is the same park, not a second line."""
    path = repo / PARKS
    row = {"head": head, "reason": reason, "findings": list(findings) or [f.strip() for f in FINDING.split(str(card.get("findings") or "")) if f.strip()]}
    start, rest = json.dumps({"slug": card["slug"]})[:-1] + ", ", json.dumps(row, ensure_ascii=False)[1:]
    text = _retry(lambda: path.read_text(encoding="utf-8", errors="replace")) if path.exists() else ""
    if card["status"] == "needs_you" and next((x for x in reversed(text.split("\n")) if x.startswith(start)), "").endswith(rest):
        return
    line = "\n" * (not text.endswith("\n") and bool(text)) + f'{start}"at": {json.dumps(now())}, {rest}\n'  # a line a crash cut short is not joined
    with _retry(lambda: path.open("ab")) as f:
        f.write(line.encode("utf-8", "replace"))


def _shift(card: dict, column: str, note: str | None, sets=(), unbuilt: bool = False) -> None:
    """What a move writes on the card. The caller holds the board lock. `unbuilt`: no builder ran since queue --start took the card."""
    if column == "building" and card["status"] == "ready":
        card.pop("findings", None)  # a new launch: the last one's review is not its own
        card.pop("readers", None)
        card.pop("second_pass", None)
    resume, base = card.pop("resume_head", None), card.pop("resume_base", None)  # crash plan row 5: sync's offer holds for the card as sync left it; any move drops it (a parked card may be rewritten), unless `sets` or `unbuilt` gives it back
    offer = [resume, base or ""] if resume else None
    if (kept := card.pop("offer", None) or offer) and unbuilt and column == "ready":  # `or offer`: the same move sent twice
        card.update(resume_head=kept[0], resume_base=kept[1])
    card.pop("batch", None)  # queue --start's token: for that launch only, any move drops it, unless `sets` (start's) gives it
    card.update({k: v if k == "batch" else _value(v) for k, _, v in (s.partition("=") for s in sets) if k and k not in FIELDS})  # a token `true` stays text
    if column == "building":
        card.setdefault("started", now())  # the first build; a fix round keeps the clock running
        card.pop("head_sha", None)  # a builder has it again: the head its check passed (close.py advance) is not its head now
        if resume:  # offered once per tip
            card["resume_tried"] = resume
            if "batch" in card:  # queue --start's: kept until the next move, for a repeat of its token and for `unbuilt`
                card["offer"] = offer
    if (
        (h := card.pop("regate_head", None)) and column == "gate" and card.get("status") in ("checking", "gate")
    ):  # v0.6.42: a gate starts on the head sync kept for it (gate.py start): only now is that head used up; any other move drops it (a driver step via needs_you uses up nothing)
        card["regate_head" if any(s.startswith("land_tried=") for s in sets) else "regated_sha"] = h  # kit-regate-stamp-late: landOld's move lands an old gate and keeps the head; gate.py start's gate -> gate stamps it
    if card.get("status") in ("building", "checking") and column != card["status"] and card.get("moved"):  # K4b-1: time in building (builder) or checking (review) is agent work; the workflow has no clock, so the scripts keep it
        card["work_min"] = round(float(card.get("work_min") or 0) + max((datetime.datetime.fromisoformat(now()) - datetime.datetime.fromisoformat(card["moved"])).total_seconds(), 0) / 60, 1)
    if column not in ("backlog", "needs_you") and card.get("status") in ("backlog", "needs_you"):
        card["launch_base"] = card.get("launches") or 0  # an approval (to ready, or an operator step to checking or gate): the cap of 3 counts launches from here (v0.6.13)
        card["kill_refunds"] = 0  # and the refunds for a run cut off by its cap start again (v0.6.14)
        if column != "done":  # closed by hand, not released
            _release(card)
    card.update(status=column, moved=now(), notes=f"{card['notes']}\n{note or ''}".strip())


def move(repo: Path, slug: str, column: str, note: str | None, sets=(), force: bool = False, reason: str | None = None, findings=(), unless_held: bool = False, unbuilt: bool = False) -> dict:
    h = str(read_json(state_dir(repo) / "checks" / f"{slug}.json", {}).get("head_sha") or "") if column == "needs_you" else ""
    if h and not ok(repo, "merge-base", "--is-ancestor", h, f"card/{slug}") and ok(repo, "tag", "-f", f"parked/{slug}-{h[:9]}", h):
        note = (
            f"{note or ''} (its last checked head {h[:9]} is not on card/{slug}: kept as tag parked/{slug}-{h[:9]})".strip()
        )  # v0.6.25 (11-26 pf-lib2-toolbar): card/<slug> moves only on a green check; the cleanup below removes the builder's worktree
    if column == "needs_you" and len(reason or "") > 240:  # card-loop.js q(): the note holds 240 characters
        note = f"{note or ''} ... whole reason in {PARKS}".strip()
    card = next((c for c in load(repo) if c["slug"] == slug), {}) if column == "ready" and not force else {}
    if card.get("status") in HELD and not unless_held:  # a person's approval, not the loop returning a card
        refuse_moot(repo, slug, card["done_when"], card.get("claims") or ())
    with locked(repo) as cards:
        card = next((c for c in cards if c["slug"] == slug), None)
        if card is None:
            raise KeyError(f"no card {slug} on the board")
        if unless_held and card["status"] in HELD:  # the loop's own return of a card, asked under the lock: the hold wins, and the answer's status says so
            return card
        if column == "needs_you" and reason is not None:
            _log_park(repo, card, h, reason, findings)
        _shift(card, column, note, sets, unbuilt)
    if column in ("needs_you", "ready"):  # off the line: the builder's worktree goes, card/<slug> stays (outside the lock)
        cleanup(repo, card, keep_branch=True)
    return card


def sprint(repo: Path) -> tuple[list[str], str]:
    """The cards of every open sprint file (.claude/sprints/*.toml: readable, goal set, closed empty), newest file name first, each slug once (v0.6.8, J-7: a card listed in an older open file is still launchable). ([], why) when no file is open,
    why naming each file that is not. Fails closed: a file that cannot be read gives ([], why) and launches nothing, as install.py does; a closed or goal-less file adds nothing."""
    files = sorted((repo / ".claude" / "sprints").glob("[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]-*.toml"), reverse=True)
    if not files:
        return [], "no sprint file in .claude/sprints/"
    cards, notes = [], []
    for f in files:
        try:
            s = tomllib.loads(f.read_text(encoding="utf-8"))
            if not isinstance(c := s.get("cards", []), list) or not all(isinstance(x, str) for x in c):
                raise ValueError("cards")
        except (OSError, ValueError):
            return [], f"{f.name} is not readable (TOML with cards = a list of slugs)"
        if s.get("closed") or not str(s.get("goal") or "").strip():
            notes.append(f"{f.name} is closed" if s.get("closed") else f"{f.name} has no goal")
        else:
            cards += [x for x in dict.fromkeys(c) if x not in cards]  # each slug once, inside a file too
            notes.append("")
    return (cards, "") if any(n == "" for n in notes) else ([], "; ".join(notes))


def _tip(repo: Path, slug: str) -> str:
    return git(repo, "rev-parse", "-q", "--verify", f"refs/heads/card/{slug}", check=False)


def _built(repo: Path, slug: str) -> bool:
    return bool(_tip(repo, slug))


def _gated(repo: Path, c: dict, spent: bool = False) -> tuple[str, str]:
    """v0.6.9: (the head of a card a dead run left checked but not gated, a gate to land), else ("", ""): card/<slug> is at the head its passing check measured (a high tier also has an accepting review of it), and no regate's gate started at that head (v0.6.42: stamped by move to gate, not by sync).
    v0.6.43 (kit-b5-live-gate): a gate that finished green on that head after its run ended is offered for landing once per gate (card-loop stamps land_tried), even past the head's regate. spent=True (12-12 review): the head when its regate is used up and there is nothing to land, for sync's park."""
    head, chk = git(repo, "rev-parse", "-q", "--verify", f"refs/heads/card/{c['slug']}", check=False), record(repo, "checks", c["slug"], True)
    ok = chk.get("ok") is True and chk.get("head_sha") == head and (chk.get("tier") != "high" or accepted(record(repo, "reviews", c["slug"], True), head))
    land = g if head and ok and (g := _green(repo, c["slug"], head)) != c.get("land_tried") else ""
    return (head, land) if head and ok and (c.get("regated_sha") != head or bool(land)) != spent else ("", "")


def _green(repo: Path, slug: str, head: str) -> str:
    """v0.6.43 (kit-b5-live-gate): the newest gate since slug's check whose batch held it, when that gate finished green with this head in it, else "" (it died, ended red, or tested another head)."""
    with contextlib.suppress(OSError, ValueError, TypeError, AttributeError):
        g, res = _newest(repo, slug, time.strftime("g%Y%m%d-%H%M%S", time.localtime((state_dir(repo) / "checks" / f"{slug}.json").stat().st_mtime)))
        return g if res.get("status") == "green" and any(c.get("slug") == slug and c.get("head_sha") == head for c in res.get("included") or []) else ""
    return ""


def _newest(repo: Path, slug: str, since: str) -> tuple[str, dict]:
    """The newest gate from `since` (a gate id's time) on whose batch held slug, with its result ({} while it has none), else ("", {})."""
    gates = state_dir(repo) / "gates"
    for g in sorted((p.name for p in gates.glob("g*") if p.name >= since), reverse=True):
        if slug in [c.get("slug") for c in read_json(gates / g / "batch.json", {}).get("cards") or []]:
            return g, res if isinstance(res := read_json(gates / g / "result.json", {}), dict) else {}  # null or a list is no result
    return "", {}


def in_gate(repo: Path, c: dict) -> tuple[str, dict]:
    """The gate a card in `gate` is there for, with its result: the newest one started since the card moved there (gate.py start moves the card first). A card moved to gate by hand later is in none."""
    with contextlib.suppress(OSError, ValueError, TypeError, AttributeError):
        if c.get("status") == "gate":
            return _newest(repo, c["slug"], "g" + re.sub("[-:]", "", c["moved"]).replace("T", "-"))
    return "", {}


def _adopted(repo: Path, c: dict, live: str, held: set) -> str:
    """The gate whose outcome the loop still owes this card, else "". The live one that holds it (a card in `gate` is there for that very gate; one a line fault left in checking may be held too), or a finished one that names it as a conflict or a culprit: its run ended before it could act on that. A green card has land_gate; one a red gate does not name is gated again.
    Only while the check record is older than the gate: a newer one is of a head that gate never saw."""
    with contextlib.suppress(OSError, TypeError):
        (g, res), slug = in_gate(repo, c), c["slug"]
        holds = slug in held and (c["status"] == "checking" or g == live)
        named = res.get("status") in ("green", "red", "empty") and slug in [*(res.get("conflicts") or []), *(res.get("culprits") or [])] and _tip(repo, slug) == record(repo, "checks", slug, True).get("head_sha")
        if (g := live if holds else g if named else "") and (state_dir(repo) / "checks" / f"{slug}.json").stat().st_mtime <= (state_dir(repo) / "gates" / g / "batch.json").stat().st_mtime:
            return g
    return ""


def _held(repo: Path) -> tuple[str, set]:
    """v0.6.43 (kit-b5-live-gate): the gate that holds gates/LOCK while its own process lives (gate.running; a pid born after the lock was written is a reused one) and its cards, else ("", set()): what cannot be told is returned as before."""
    from gate import gate_dir, running  # gate imports board, so not at the top

    with contextlib.suppress(OSError, ValueError, KeyError, TypeError, AttributeError):
        if (held := running(repo)) and born(int(held["pid"])) <= (state_dir(repo) / "gates" / "LOCK").stat().st_mtime:
            return held["gate"], {c["slug"] for c in read_json(gate_dir(repo, held["gate"]) / "batch.json", {})["cards"]}
    return "", set()


KILL_REFUNDS = 2  # v0.6.14: launches given back per approval when a run's own cap cut the card off


def _killed(repo: Path) -> bool:  # the last run row is an `end` with exit timeout; a `start` after it (run_loop syncs before its own start row) is a run that died some other way
    rows = [r for r in ledger(repo, "runs.jsonl") if r.get("event") in ("start", "end")]
    return bool(rows) and (rows[-1]["event"], rows[-1].get("exit")) == ("end", "timeout")


def _launched(c: dict) -> int:
    """Launches since the card was last approved (backlog or needs_you -> ready); `launches` stays the total."""
    return (c.get("launches") or 0) - (c.get("launch_base") or 0)


def start(repo: Path, slugs: list[str], token: str | None = None) -> dict:
    """A batch's builders are about to launch: each ready card goes to building with its launch counted first, so a builder that never returns still counts. One call for the batch. With a token (queue --start) each card carries it as `batch`.
    The cards move together under one board lock, which looks again that each is ready: of two calls at one moment one starts the batch, the other is refused."""

    def ready(cards: list[dict]) -> dict:
        by = {c["slug"]: c for c in cards}
        if bad := [s for s in slugs if by.get(s, {}).get("status") != "ready"]:
            raise ValueError(f"not ready: {', '.join(bad)}")
        if token and any(c["status"] == "building" and c.get("batch") == token for c in cards):
            raise ValueError(f"batch {token} is already started")
        return by

    slugs = [*dict.fromkeys(slugs)]  # a slug named twice is one launch
    by = ready(load(repo))
    for s in slugs:  # a launch from ready is a rebuild from main: an earlier build's card/<slug> would make advance refuse the new HEAD ("not a descendant") and hand the fix round the old build (11-25: 4 cards parked). Kept as a tag, never lost.
        if tip := git(repo, "rev-parse", "-q", "--verify", f"refs/heads/card/{s}", check=False):
            git(repo, "tag", "-f", f"parked/{s}-build{by[s].get('launches') or 0}", tip, check=False)
            git(repo, "branch", "-D", f"card/{s}", check=False)
    with locked(repo) as cards:
        by = ready(cards)
        for s in slugs:
            _shift(by[s], "building", "builder started", [f"launches={(by[s].get('launches') or 0) + 1}", *([f"batch={token}"] if token else [])])
    return {"started": {s: by[s]["launches"] for s in slugs}}


def _resume(repo: Path, c: dict) -> tuple[str, str]:
    """Crash plan row 5: (tip, merge-base with main) of the newest worktree-wf_* branch or detached HEAD of a .claude/worktrees/wf_* folder (a fix, pin or resolver round; never forge-gate-*, a merge of neighbours) holding a commit not on main whose subject starts with '<slug>:', made no earlier than the card's move to building, and not tried before; else ("", "")."""
    main, since, best = config(repo)["main"], datetime.datetime.fromisoformat(c.get("moved") or "9999-01-01").timestamp(), (0, "")
    wts = [dict(ln.partition(" ")[::2] for ln in b.splitlines()) for b in git(repo, "worktree", "list", "--porcelain", check=False).split("\n\n")]
    heads = [w["HEAD"] for w in wts if "detached" in w and "HEAD" in w and re.search(r"/\.claude/worktrees/wf_[^/]*$", w.get("worktree", "").replace("\\", "/").lower())]
    for b in dict.fromkeys(git(repo, "for-each-ref", "--format=%(objectname)", "refs/heads/worktree-wf_*", check=False).split() + heads):
        rows = [r.split(" ", 2) for r in git(repo, "log", "--format=%H %ct %s", f"{main}..{b}", check=False).splitlines()]
        if rows and rows[0][0] != c.get("resume_tried") and any(len(r) == 3 and r[2].startswith(f"{c['slug']}:") and int(r[1]) >= since for r in rows):
            best = max(best, (int(rows[0][1]), rows[0][0]))
    return (best[1], git(repo, "merge-base", main, best[1], check=False)) if best[1] else ("", "")


def _orphan(repo: Path, pid_file: Path) -> bool:
    """A check with no result whose process is the one that wrote its pid file (born no later than the file); a file swept meanwhile is not one."""
    with contextlib.suppress(OSError):
        return not pid_file.with_suffix(".json").exists() and born(advance_pid(repo, pid_file.stem)) <= pid_file.stat().st_mtime
    return False


def sync(repo: Path) -> dict:
    """Start of a run (run_loop.py's lock keeps it to one): a card in the ledger is done, and a card left in building, checking or gate by a run that died goes back to ready (v0.6.43: one a live gate holds, or a finished one names as a conflict or a culprit, stays in gate and is listed in `adopt`: the loop applies that gate's outcome before it starts a gate; a checked head already regated parks). Returns what the loop needs to plan."""
    rows, (listed, why), back, regate, killed, (live, held), lands, reds, adopt = ledger(repo), sprint(repo), [], [], _killed(repo), _held(repo), {}, set(main_reds(repo)), {}
    orphans = [p.stem for p in (state_dir(repo) / "advances").glob("a*.pid") if re.fullmatch(r"a[\w-]{1,40}", p.stem) and _orphan(repo, p)]  # v0.6.10 (D): a dead run's check, still running
    stopped = [a for a in orphans if advance_stop(repo, a)["stopped"]]  # before any card moves: it must not move the card this run rebuilds
    with locked(repo) as cards:
        for c in (c for c in cards if c.get("reds") and c["status"] in ("ready", "needs_you", "backlog") and not reds & set(c["reds"])):  # v0.6.45
            c.update(status="done", moved=now(), notes=f"{c['notes']}\n{CLOSED}")
        for c in cards:
            to = "done" if c["slug"] in {r.get("card") for r in rows} else c["status"] if c["status"] in ("checking", "gate") and (g := _adopted(repo, c, live, held)) else "ready" if c["status"] in ("building", "checking", "gate") else c["status"]
            if to in ("checking", "gate"):
                adopt.setdefault(g, []).append({k: c[k] for k in BARE if k in c})  # the rest stays on the board
            if (
                to == "ready" and c["status"] in ("checking", "gate") and ((head := _gated(repo, c))[0])
            ):  # v0.6.9: gate first on restart, once per head (v0.6.43: a second fault at that head parks, below); v0.6.46: every one of them, none is rebuilt; how much of each the answer holds is settled below
                head, lands[c["slug"]] = head
                to = "checking"
                c["regate_head"] = head  # v0.6.42: kept, not used up: board_now's sync, a held or braked tick's and plan's all list it until a gate starts on it (12-11: plan's second sync rebuilt it)
                regate.append(c)
            elif (
                to == "ready" and c["status"] in ("checking", "gate") and (h := _gated(repo, c, spent=True)[0])
            ):  # v0.6.43 (12-12 review): a line fault at a head whose regate is spent names nothing to change; a rebuild there looped to the cap on a broken main
                to, c["notes"] = "needs_you", f"{c['notes']}\nparked: line fault twice at head {h[:9]}"
                back.append(c)  # its worktree goes, card/<slug> stays, as a park by move
            if to == "ready" and c["status"] == "building" and (tip := _resume(repo, c))[0]:  # crash plan row 5: the builder's commits are checked, not built again; the branch and its worktree stay
                c.update(resume_head=tip[0], resume_base=tip[1], notes=f"{c['notes']}\nresume from {tip[0][:9]} (kept as tag parked/{c['slug']}-resume-{tip[0][:9]})")
                git(repo, "tag", "-f", f"parked/{c['slug']}-resume-{tip[0][:9]}", tip[0], check=False)
            if to != c["status"]:
                c.update(status=to, moved=now(), notes=f"{c['notes']}\nrecovered to {to} by sync".strip())
                if to == "ready":
                    back.append(c)
                    if not _built(repo, c["slug"]) and not (state_dir(repo) / "checks" / f"{c['slug']}.json").exists():  # the launch left no branch and no check: nothing ran
                        c.update(launches=max((c.get("launches") or 0) - 1, 0), notes=f"{c['notes']} (launch refunded: no card/{c['slug']}, no check record)")
                    elif killed and (c.get("kill_refunds") or 0) < KILL_REFUNDS and _launched(c) > 0:  # v0.6.14: a healthy card cut off by the run's cap must not be parked by it
                        c.update(launches=c["launches"] - 1, kill_refunds=(c.get("kill_refunds") or 0) + 1, notes=f"{c['notes']} (launch refunded: the run ended on its cap; {KILL_REFUNDS - (c.get('kill_refunds') or 0) - 1} refunds left)")
    for c in back:  # worktree removal runs outside the lock
        cleanup(repo, c, keep_branch=True)
    whole = []  # v0.6.11: the regates sent with their text: one always, up to 4 while they stay under half the budget
    for c in regate:
        whole += [c] if len(whole) < 4 and (not whole or _size([*whole, c], REGATE) <= BUDGET // 2) else []
    regate = [*whole, *[c for c in regate if c not in whole][:LATER]]
    return {
        "toplevel": git(Path.cwd(), "rev-parse", "--show-toplevel", check=False),
        "main": config(repo)["main"],
        "regate": [
            {**{k: c[k] for k in (REGATE if c in whole else BARE) if k in c}, **({"digest": digest(c)} if c in whole else {}), **({"land_gate": g, "regated": c.get("regated_sha") == c["regate_head"]} if (g := lands[c["slug"]]) else {})}
            for c in regate
        ],  # the loop gates these first (v0.6.43: lands land_gate first)
        "adopt": [{"gate": g, "live": g == live, "cards": cs} for g, cs in adopt.items()],  # the loop waits for each of these gates and applies its outcome, before any gate of its own
        "sprint_why": why,
        "sprint_cards": listed,
        "unlisted": [c["slug"] for c in cards if c["status"] == "ready" and c["slug"] not in listed and not c.get("reds")],
        "needs_you": sum(c["status"] == "needs_you" and "parked:" in c["notes"] for c in cards),  # parked, not unapproved
        "stopped_checks": stopped,
    }


def plan(repo: Path, limit: int) -> dict:
    """The opening of a loop run in one call: sync, the queue (at most `limit` cards) and the brake verdict, which the first batch needs (the workflow asks the brake again only before a later batch)."""
    from run_loop import brake, scrub  # run_loop imports board, so not at the top

    cfg = config(repo)  # v0.6.12 (R5): lane = the selection a landing runs, for the builder prompt
    r = cfg["review_readers"] if type(cfg["review_readers"]) in (int, float) else 0  # not a boolean
    m = cfg["suite_timeout_min"]
    return {
        **sync(repo),
        **queue(repo, limit),
        "brake": brake(repo, scrub(os.environ), timed=True),
        "readers": 3 if r > 3 else int(r) if r in (1, 2, 3) else 0,
        "second_pass": cfg["second_pass"] is True,  # the literal true only
        "suite_waits": max(15, int(-(-(m + 10) // 9))) if type(m) in (int, float) and 0 < m < float("inf") else 15,  # 540 s waits that cover one suite run and 10 min, rounded up
        "lane": {"select": cfg["select_cmd"], "run": cfg["full_cmd"]} if cfg["select_cmd"] else None,
        "tripwires": (repo / "scripts" / "tripwires.txt").is_file(),
        **({"scratch": s} if (s := scratch_root()) != "C:/pt" else {}),
    }  # v0.6.44: the builder runs bt.py --tripwires last


def overlap(a: dict, b: dict) -> bool:
    """A card with no risk_paths declares nothing, so it overlaps everything; else see `_pairs`."""
    return not a.get("risk_paths") or not b.get("risk_paths") or bool(_pairs(a, b))


def _reaches(by: dict, start: str, goal: str, seen=()) -> bool:
    return any(n == goal or (n not in seen and _reaches(by, n, goal, (*seen, n))) for n in (by.get(start) or {}).get("after") or [])


def _blocked(c: dict, by: dict, done: set) -> str:
    """Why `after` holds a card back: each unfinished slug, with what is wrong with it when something is."""
    parts = []
    for s in (s for s in c.get("after") or [] if s not in done):
        why = "itself" if s == c["slug"] else "no such card" if s not in by else "cycle" if _reaches(by, s, c["slug"]) else "parked" if by[s]["status"] in ("backlog", "needs_you") else ""
        parts.append(f"{s} ({why})" if why else s)
    return f"after {', '.join(parts)}" if parts else ""


STRIKES, ASKS = 3, 2  # v0.6.9 (W17 4): launches since the last approval after which a ready card needs a person; v0.6.10 (G): asks that lead the queue


def park_tired(repo: Path) -> list[str]:
    """Ready cards struck STRIKES times (launches since approval, see _launched) go to needs_you with one line: the count and the last park reason (their last work stays on card/<slug>): not another build.
    Run at each run start, before the queue; mid-run such a card is a wait in queue(), which stays read only."""
    tired = [c for c in load(repo) if c["status"] == "ready" and not _garbled(c) and _launched(c) >= STRIKES]
    for c in tired:
        last = next((x.partition("parked:")[2].strip() for x in reversed(c["notes"].splitlines()) if x.startswith("parked:") and not x.startswith("parked: launched ")), "no park recorded")  # not a strike note of its own
        move(
            repo,
            c["slug"],
            "needs_you",
            f"parked: launched {_launched(c)} times since its approval ({STRIKES} strikes); last park: {last[:100]}; "
            + (f"card/{c['slug']} holds its last work" if _built(repo, c["slug"]) else f"card/{c['slug']} does not exist, so no builder committed anything"),
        )
    return [c["slug"] for c in tired]


def _serial_path(p: str, globs) -> bool:
    """Is this risk path (itself maybe a glob or a folder) on a serial glob? Both sides normalised by `_path`."""
    return matches(p, globs) or any(matches(g, [p]) or g.startswith(p + "/") for g in globs)


def serial(a: dict, b: dict, cfg: dict) -> bool:
    """Must these two cards run one after the other? Only when their risk_paths overlap; then always, unless forge.toml's overlap_low is on, both are low tier, both name risk_paths, and no risk path of either that takes part in the overlap is a
    serial path (forge.toml serial_paths, plus every high_risk path: files whose two edits never merge). Two low-tier cards that overlap elsewhere build side by side (v0.6.4, K14): the gate merges them in turn, and the second is rebased or gets a
    resolver round."""
    if not overlap(a, b):
        return False
    if not a.get("risk_paths") or not b.get("risk_paths") or not cfg.get("overlap_low") or a.get("tier") == "high" or b.get("tier") == "high":
        return True
    globs = [_path(g) for g in [*cfg["high_risk"], *cfg.get("serial_paths", [])]]
    return any(_serial_path(p, globs) for pair in _pairs(a, b) for p in pair)


APPROVE = "high tier: approve with board.py move SLUG ready"  # the default high-tier note: for the driver, never steer


def steer(notes: str, cap: int = 1200) -> str:
    """v0.6.10 (I): the notes reach the builder (11-09: three relaunch notes never did); head and tail when long."""
    notes = "\n".join(line for line in notes.splitlines() if line.strip() != APPROVE).strip()
    return notes if len(notes) <= 2 * cap else f"{notes[:cap]}\n...\n{notes[-cap:]}"


def queue(repo: Path, limit: int, wait: float = 0, skip=(), poll: float = 10) -> dict:
    """The cards this run builds, in board order (v0.6.10, G: Glenn's eligible `ask = true` cards first, at most ASKS of them with those in flight): ready, listed in any open sprint file, launched under STRIKES times since approval, every `after` card done, not in `skip`, no serial risk_paths overlap (see `serial`) with a card already picked (so no batch holds two) or with a card in flight (building, checking or gate: v0.6.1, so the next batch builds while the last one gates), at most `limit`. waits names why each
    other ready card sits this run out. With wait > 0 (v0.6.4, K14) the board is read again every `poll` seconds until a card is picked or `wait` seconds pass: the loop's lookout for a card freed mid-run (parked, landed, or put back to ready by the driver)."""
    deadline = time.monotonic() + wait
    while not (out := _queue_once(repo, limit, skip))["queue"] and time.monotonic() < deadline:
        time.sleep(min(poll, max(deadline - time.monotonic(), 0)))
    return out


def _queue_cmd(repo: Path, a) -> dict:
    if a.start and a.brake:
        raise ValueError("queue takes --start or --brake, not both: --start asks the brake itself, after the wait")
    return queue_start(repo, a.max, a.wait, a.skip, a.token) if a.start else (queue_brake if a.brake else queue)(repo, a.max, a.wait, a.skip)


def queue_brake(repo: Path, limit: int, wait: float, skip=()) -> dict:
    """The brake (asked as plan does), then on its go the queue with its wait, in one call: a no answers at once, with no card and no wait. The ask's own time counts in `wait`: its probe may take 3 minutes and the runner's tool limit is 10."""
    from run_loop import brake, scrub  # run_loop imports board, so not at the top

    deadline = time.monotonic() + wait
    verdict = brake(repo, scrub(os.environ), timed=True)
    out = queue(repo, limit, deadline - time.monotonic(), skip) if verdict.get("go") is True else {"queue": [], "waits": {}}
    return {**out, "brake": verdict}


def _begun(repo: Path, token: str) -> dict | None:
    """The answer to a repeated queue --start: the cards in building that carry the token, with the launches and the resume offer they were picked with; None when there is none."""
    mine = [c for c in load(repo) if c["status"] == "building" and c.get("batch") == token]
    return {"queue": [_sent({**c, **dict(zip(("resume_head", "resume_base"), c.get("offer") or (), strict=False)), "launches": c["launches"] - 1}) for c in mine], "waits": {}, "started": {c["slug"]: c["launches"] for c in mine}} if mine else None


def queue_start(repo: Path, limit: int, wait: float, skip, token: str | None) -> dict:
    """queue, the brake (asked as plan does, only when a card was picked) and, on its go, start for the picked cards that fit the reply: one call, and the same token again starts no second batch."""
    from run_loop import brake, scrub  # run_loop imports board, so not at the top

    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,39}", token or ""):
        raise ValueError("queue --start needs --token: a letter, then at most 39 letters, digits, dashes or underscores")
    if again := _begun(repo, token):
        return again
    out = {**queue(repo, limit, wait, skip), "started": {}}
    if out["queue"]:
        out["brake"] = brake(repo, scrub(os.environ), timed=True)
        if out["brake"].get("go") is not True:
            out["queue"] = []
    out = fit({**out, "started": {c["slug"]: (c.get("launches") or 0) + 1 for c in out["queue"]}})  # before the start, with `started` at its longest: what is started is never cut from the answer
    if not out["queue"]:
        return out
    try:
        return {**out, **start(repo, [c["slug"] for c in out["queue"]], token)}
    except ValueError:  # the wait and the brake's probe take minutes: a call with the same token may have started its batch meanwhile
        if again := _begun(repo, token):
            return again
        raise


def _sent(c: dict) -> dict:
    """What the loop reads of a queued card (K14c); fit keeps the answer under BUDGET."""
    return {
        **{k: c[k] for k in ("slug", "goal", "property", "done_when", "claims", "risk_paths", "tier", "launches", "conflicts", "moved", "resume_head", "resume_base") if k in c},
        "digest": digest(c),
        **({"steer": s} if (s := steer(c.get("notes") or "")) else {}),
    }


def _garbled(c: dict) -> str:
    """Why a hand-edited card cannot be built: each field that is not the text (or, for risk_paths, the list of texts) a builder reads, or not the whole number _launched counts with; "" when there is none."""
    bad, paths = [f"{k} is not a string" for k in ("goal", "property", "done_when", "notes") if not isinstance(c.get(k, ""), str)], c.get("risk_paths", [])
    bad += [f"{k} is not a whole number" for k in ("launches", "launch_base") if type(c.get(k, 0)) is not int]  # `--set launches=-1` stores text; a boolean is no count
    return "; ".join(bad + ["risk_paths is not a list of strings"] * (not isinstance(paths, list) or not all(isinstance(p, str) for p in paths)))


def _queue_once(repo: Path, limit: int, skip=()) -> dict:
    cards, picked, waits, cfg = load(repo), [], {}, config(repo)
    rec = {c["slug"]: r for c in cards if c["status"] in ("checking", "gate") and c.get("head_sha") and isinstance(r := read_json(state_dir(repo) / "checks" / f"{c['slug']}.json", {}), dict) and r.get("head_sha") == c["head_sha"]}
    flying = [{**c, "risk_paths": c["risk_paths"] + rec.get(c["slug"], {}).get("outside_risk_paths", [])} if c.get("risk_paths") else c for c in cards if c["status"] in ("building", "checking", "gate")]  # K15-2: + its checked diff outside them
    by, listed = {c["slug"]: c for c in cards}, sprint(repo)[0]
    at = dict(s.partition("@")[::2] for s in skip)  # v0.6.9: `slug@stamp` skips the card only until the board moves it after that stamp (the driver relaunched it); `slug` always
    held = lambda c: c["slug"] in at and (not at[c["slug"]] or (c.get("moved") or "") <= at[c["slug"]])  # noqa: E731
    done, ready = {s for s, c in by.items() if c["status"] == "done"}, [c for c in cards if c["status"] == "ready" and (c["slug"] in listed or listed and c.get("reds")) and not held(c)]  # v0.6.45: a red card needs an open sprint, not a line in it
    waits.update({c["slug"]: f"board.toml: {why}" for c in ready if (why := _garbled(c))})
    ready = [c for c in ready if c["slug"] not in waits]
    can = lambda c: _launched(c) < STRIKES and not _blocked(c, by, done) and not any(serial(p, c, cfg) for p in flying)  # noqa: E731  # an ask that would wait anyway takes no lead place
    lead = [c["slug"] for c in ready if c.get("ask") is True and can(c)][: max(0, ASKS - sum(c.get("ask") is True for c in flying))]  # v0.6.10 (G, J-4): Glenn's asks first, at most ASKS of the slots
    for c in sorted(ready, key=lambda c: -1 if c.get("reds") else 0 if c["slug"] in lead else 1 + (c.get("ask") is True)):  # v0.6.45: red cards first; an ask past the cap waits behind the rest
        hit = next((p["slug"] for p in picked if serial(p, c, cfg)), None)
        fly = next((p["slug"] for p in flying if serial(p, c, cfg)), None)
        if _launched(c) >= STRIKES:
            waits[c["slug"]] = f"launched {_launched(c)} times since its approval ({STRIKES} strikes): needs_you at the next run start"
        elif why := _blocked(c, by, done):
            waits[c["slug"]] = why
        elif hit:
            waits[c["slug"]] = f"risk_paths overlap with {hit}" + ("" if c.get("risk_paths") else " (no risk_paths: overlaps everything)")
        elif fly:
            waits[c["slug"]] = f"risk_paths overlap with {fly}, in flight" + ("" if c.get("risk_paths") else " (no risk_paths: overlaps everything)")
        elif len(picked) >= limit:
            waits[c["slug"]] = f"max {limit} reached"
        else:
            picked.append(c)
    return {"queue": [_sent(c) for c in picked], "waits": waits}


def fit(out: dict) -> dict:
    """v0.6.11: an answer a runner relays stays under BUDGET characters whatever the cards hold. sprint_cards and unlisted show their first SHOWN (`<key>_total` counts them), a card's notes their tail; waits too, only when the answer is over the
    budget. A queued card that does not fit is never cut: it waits (OVER) and the next queue call, which the loop makes as soon as a slot frees, picks it. One card is always returned, so only a single card larger than the budget can pass it."""
    out = dict(out)
    for k in ("sprint_cards", "unlisted"):
        if isinstance(out.get(k), list) and len(out[k]) > SHOWN:
            out[f"{k}_total"], out[k] = len(out[k]), out[k][:SHOWN]
    if isinstance(out.get("notes"), str) and len(out["notes"]) > BUDGET // 2:
        out["notes"] = "...\n" + out["notes"][-BUDGET // 2 :]
    if "queue" not in out:
        return out
    queue, over, shown = list(out["queue"]), [], None  # None: every wait
    rest = {s: str(w)[:WHY] for s, w in (out.get("waits") or {}).items()}
    while True:
        waits = {**dict.fromkeys(over, OVER), **rest}  # the budget's waits first: they are picked next
        out.update(queue=queue, waits=dict(list(waits.items())[:shown]))
        out.pop("waits_total", None)
        if shown is not None and len(waits) > shown:
            out["waits_total"] = len(waits)
        if len(json.dumps(out, ensure_ascii=False)) <= BUDGET or (len(queue) <= 1 and shown == 0):
            return out
        if shown is None:
            shown = SHOWN  # over: the waits give way before a card does
        elif len(queue) > 1:
            over.insert(0, queue.pop()["slug"])
        else:
            shown = 0  # one card left and still over: its reasons go, the count stays


def _mean(rows: list[dict], key: str) -> float | None:
    vals = [float(r[key]) for r in rows if isinstance(r.get(key), (int, float))]
    return round(sum(vals) / len(vals), 2) if vals else None


def ledger(repo: Path, name: str = "ledger.jsonl") -> list[dict]:
    path, rows = state_dir(repo) / name, []
    for x in path.read_text(encoding="utf-8", errors="replace").split("\n") if path.exists() else []:  # not splitlines(): a row may hold U+2028
        try:
            found = [json.loads(x)]
        except ValueError:  # a row a crash cut short (or left as NUL bytes) is skipped, but the next append went onto its line: a row starts at its writer's first key, text no JSON string can hold unescaped
            found = []
            for part in re.split(r'(?=\{"(?:card|date)": )', x):
                with contextlib.suppress(ValueError):
                    found.append(json.loads(part))
        rows += [r for r in found if isinstance(r, dict)]
    return rows


def honest(builds: dict, done: set, agents: int | None, parked: set | None = None) -> dict:
    """What it cost to merge: every launch counts (built, refused, dropped, parked), per merged card. Dropped: launched, not merged, and now parked (backlog or needs_you); a card still in flight or returned to ready is not."""
    per = lambda n: round(n / len(done), 2) if done and n is not None else None  # noqa: E731
    return {
        "builds": (b := sum(builds.values())),
        "builds_per_merged": per(b),
        "agents": agents,
        "agents_per_merged": per(agents),
        "builds_by_card": {s: n for s, n in builds.items() if n},
        "dropped": sorted(s for s, n in builds.items() if n and s not in done and (parked is None or s in parked)),
    }


def stats(repo: Path, since: str, sprint_file: str = "") -> dict:
    """Sprint numbers. A stall is a card in building, checking or gate that has not moved for an hour. --sprint FILE counts only that sprint's cards, from its `opened` to its `closed` date. Builds are the launches the run end lines recorded in that
    window; agents are those of the runs that built a sprint card."""
    try:
        sp = tomllib.loads(Path(sprint_file).read_text(encoding="utf-8")) if sprint_file else {}
    except (OSError, ValueError) as exc:
        raise ValueError(f"sprint file {sprint_file}: {exc}") from exc
    mine = lambda slug: not sprint_file or slug in (sp.get("cards") or [])  # noqa: E731
    since, until = since or str(sp.get("opened", "")), str(sp.get("closed") or "9999")
    within = lambda r: since <= str(r.get("date", "")) and str(r.get("date", ""))[:10] <= until  # noqa: E731
    rows = [r for r in ledger(repo) if within(r) and mine(r.get("card"))]
    builds, agents = {}, 0
    for r in (r for r in ledger(repo, "runs.jsonl") if r.get("event") == "end" and within(r)):
        built = {s: n for s, n in (r.get("builds_by_card") or {}).items() if mine(s)}
        agents += (r.get("agents") or 0) if built or not sprint_file else 0
        for s, n in built.items():
            builds[s] = builds.get(s, 0) + n
    hour_ago, cards = ((datetime.datetime.now() - datetime.timedelta(hours=1)).isoformat(), load(repo))
    parked = {c["slug"] for c in cards if c["status"] in ("backlog", "needs_you")}
    return {
        "since": since,
        "cards_done": len(rows),
        **honest(builds, {r["card"] for r in rows}, agents, parked),
        "first_pass": _mean(rows, "first_pass"),
        "launches_per_card": _mean(rows, "launches"),
        "minutes_per_card": _mean(rows, "minutes"),
        "stalls": [c["slug"] for c in cards if c["status"] in ("building", "checking", "gate") and c["moved"] < hour_ago],
        "needs_you": {c["slug"]: c["notes"] for c in cards if c["status"] == "needs_you"},
    }


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="board.py")
    p.add_argument("--repo")
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add")
    for flag in ("--slug", "--goal", "--property", "--done-when"):
        a.add_argument(flag, required=True)
    a.add_argument("--risk-path", action="append", default=[])
    a.add_argument("--tier", choices=("low", "high"))
    a.add_argument("--status", choices=COLUMNS)
    a.add_argument("--notes", default="")
    a.add_argument("--claim", action="append", default=[], help='"<command> == <value>", checked on main (repeatable)')
    a.add_argument("--after", action="append", default=[], help="a card slug that must be done first (repeatable)")
    m = sub.add_parser("move")
    m.add_argument("slug")
    m.add_argument("column", choices=COLUMNS)
    m.add_argument("--note")
    m.add_argument("--set", action="append", default=[], metavar="KEY=VALUE")
    m.add_argument("--reason", help=f"a park's whole reason: to needs_you only, appended to {PARKS}")
    m.add_argument("--finding", action="append", default=[], help="with --reason: one finding of the reviewer (repeatable)")
    m.add_argument("--force", action="store_true", help="to ready without the probe (the note says so)")
    m.add_argument("--unless-held", action="store_true", help="leave a card in needs_you or backlog as it is; the answer's status says so")
    m.add_argument("--unbuilt", action="store_true", help="to ready: no builder ran since queue --start, so the card keeps its resume offer")
    sub.add_parser("show").add_argument("slug")
    sub.add_parser("list").add_argument("--status", choices=COLUMNS)
    sub.add_parser("start").add_argument("--slugs", nargs="+", required=True)
    sub.add_parser("sync")
    qu = sub.add_parser("queue", allow_abbrev=False)  # guard.py looks for the whole words --start and --brake
    qu.add_argument("--start", action="store_true", help="ask the brake and, on its go, start the picked cards; needs --token")
    qu.add_argument("--brake", action="store_true", help="ask the brake before the wait; its no answers at once with no card; not with --start, which asks its own")
    qu.add_argument("--token", help="names this batch: the same token again answers with the cards it started, while they are in building")
    qu.add_argument("--max", type=int, default=3)
    qu.add_argument("--wait", type=float, default=0, help="seconds to wait for a card to become eligible (v0.6.4)")
    qu.add_argument("--skip", nargs="*", default=[], help="slugs never picked: the cards this run already took; slug@stamp: until moved after that stamp")
    sub.add_parser("plan").add_argument("--max", type=int, default=3)
    st = sub.add_parser("stats")
    st.add_argument("--since", default="")
    st.add_argument("--sprint", default="")
    a = p.parse_args(argv)
    repo = plain_folder(a.repo) or repo_roots(Path(a.repo or ".").resolve(), os.environ)[0]  # one board, even from a worktree
    try:
        out = {
            "add": lambda: add(repo, a),
            "move": lambda: move(repo, a.slug, a.column, " ".join(filter(None, [a.note, "(--force: no probe)" * a.force])) or None, a.set, a.force, a.reason, a.finding, a.unless_held, a.unbuilt),
            "show": lambda: {**(c := {k: v for k, v in {c["slug"]: c for c in load(repo)}[a.slug].items() if k in TEXT}), "digest": digest(c)},
            "list": lambda: {"cards": [c for c in load(repo) if a.status in (None, c["status"])]},
            "start": lambda: start(repo, a.slugs),
            "stats": lambda: stats(repo, a.since, a.sprint),
            "sync": lambda: sync(repo),
            "queue": lambda: _queue_cmd(repo, a),
            "plan": lambda: plan(repo, a.max),
        }[a.cmd]()
        out = out if a.cmd in ("list", "stats") or a.cmd == "queue" and a.start else fit(out)  # queue --start fits its own answer; v0.6.11: what the loop's runner relays (plan, queue, start, move, sync)
    except (ValueError, KeyError, RuntimeError, OSError) as exc:  # RuntimeError: a git call failed (close.git); OSError: the board stayed locked
        out = {"error": str(exc)[: WHY * 10]}
    sys.stdout.buffer.write((json.dumps(out, ensure_ascii=False) + "\n").encode("utf-8"))
    return 1 if "error" in out else 0


if __name__ == "__main__":
    sys.exit(main())
