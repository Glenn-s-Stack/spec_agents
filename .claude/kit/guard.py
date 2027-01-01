"""PreToolUse guard for Forge v2 (py -3.12): Claude Code sends the tool call as JSON on stdin. Exit 0 lets it run; exit 2 blocks it and the stderr text goes back to the agent. Each check is named as an enforcer in kit/rules.toml."""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from functools import cache
from itertools import pairwise
from pathlib import Path

SECRET_VARS, MAIN_BRANCHES = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_EFFORT_LEVEL"), ("main", "master")
COMMITTING, CLAUDE_HOME = {"commit", "merge", "cherry-pick", "revert", "am", "rebase", "reset", "pull"}, Path.home() / ".claude"  # move the branch
SHELL_TOOLS, WRITE_TOOLS = {"Bash", "PowerShell"}, {"Write", "Edit", "NotebookEdit"}
FILE_TOOLS = {"Read": "file_path", "Write": "file_path", "Edit": "file_path", "NotebookEdit": "notebook_path", "Glob": "path", "Grep": "path"}
READ_ALSO, WRITE_ALSO = (CLAUDE_HOME / "plans",), (CLAUDE_HOME / "projects",)  # plans may be read; settings, credentials and memory may not; the operator's own session keeps its memory here; an agent writes nothing outside the repo


def scratch_root(env=os.environ) -> str:
    """The folder cards call C:/pt, as this machine spells it: $FORGE_SCRATCH, else C:/pt on Windows and ~/pt elsewhere. It goes into commands, so it is absolute and holds plain path characters only.
    The root must be a folder used only for scratch: any text that names the root literally is saved back as C:/pt, so use a folder that holds no repo."""
    root = (env.get("FORGE_SCRATCH") or ("C:/pt" if os.name == "nt" else f"{Path.home()}/pt")).replace("\\", "/").rstrip("/")
    if not re.fullmatch(r"[A-Za-z]:(/[\w.-]+)+" if os.name == "nt" else r"([A-Za-z]:)?(/[\w.-]+)+", root) or ".." in root:  # on Windows a drive: /else/pt is a different folder to the guard, Git Bash and Python
        raise ValueError(f"the scratch root must be a full path of letters, digits, '.', '_' and '-', got {root!r}")
    if root.lower().startswith("c:/pt") and root.lower() != "c:/pt":  # C:/pt/x: local() finds C:/pt again in what it wrote; C:/ptx: a card's own C:/ptx would be saved back as C:/pt
        raise ValueError(f"the scratch root may not begin like C:/pt, got {root!r}")
    if any(
        (n := os.path.normcase(r)) == (q := os.path.normcase(str(h))) or q.startswith(n + os.sep) for r in (root, str(Path(root).resolve())) for h in (Path.home(), CLAUDE_HOME, Path.home().resolve())
    ):  # resolved too: a link to home or above; a drive's top folder never matches the pattern above
        raise ValueError(f"the scratch root may not hold the home folder or {CLAUDE_HOME}, got {root!r}")
    return "C:/pt" if root.lower() == "c:/pt" else root  # c:\pt is C:/pt: not one byte changes


def _swap(text: str, old: str, new: str) -> str:
    return re.sub(rf"(?<![\w./-]){re.escape(old)}(?![\w.-])", lambda _: new, text, flags=re.IGNORECASE if os.name == "nt" or old == "C:/pt" else 0) if old != new else text


def local(text: str) -> str:
    """Text as written for every machine (a card, forge.toml) with C:/pt as this machine's scratch root."""
    return _swap(text, "C:/pt", scratch_root())


def portable(text: str) -> str:
    """The way back, for what is saved: this machine's scratch root as C:/pt."""
    return _swap(text, scratch_root(), "C:/pt")


try:
    SCRATCH = (scratch_root(),)
except (ValueError, OSError):  # main() asks again inside its try, so a bad root blocks every call (exit 2), never crashes the hook (exit 1)
    SCRATCH = ()
DEVICES = {"/dev/null", "nul", "$null", "/dev/stdout", "/dev/stderr"}  # pytest basetemp root: builders run the suite there
WRAP_VALUED = {"-u", "-n", "-s", "-k", "-C", "-S", "-a", "-I", "-P", "-L", "-d", "-E", "--signal", "--kill-after", "--unset", "--adjustment"}  # wrapper options that take the next word
SHELLS, SHELL_C = {"bash", "sh", "cmd", "powershell", "pwsh"}, {"-c", "/c", "-command"}
INTERP = re.compile(r"py(thon[\d.]*w?)?|perl|node|ruby")  # a program name (after _name): py, python3.12, pythonw, py.exe
REDIRECTS, OTHER_REDIRECTS = {">", ">>", "&>", ">|", "&>>"}, {"<", "<<", "<<<", ">&", "<&", "<>"}
PROTECTED = (".git", ".claude", "CLAUDE.md", "AGENTS.md")  # the trust boundary, relative to a repo root: what the kit decides with stays out of its agents' hands; a card changes the product, never what the next session reads or runs
OPEN = (".claude/worktrees",)  # the builders' own folders live under the protected tree; checked against their own root
KIT_SCRIPTS = {"close.py", "gate.py", "run_loop.py", "install.py", "runner.py"}  # the workflow's runner calls these, not builders
KIT_MODULES, KIT_ALL = {s[:-3] for s in KIT_SCRIPTS} | {"board"}, KIT_SCRIPTS | {"board.py"}  # py -m close; run only in the exact form
FILE_WRITERS, DATA_READERS = {"cp", "mv", "rm", "rmdir", "mkdir", "touch", "install", "rsync", "truncate", "ln", "dd"}, {"cat", "tee", "cp"}  # plain file writers: the only readers whose heredoc body is data, not a script
FOLDER_CHANGES = {"cd", "pushd", "popd"}
_copy = {"-t", "--target-directory", "-S", "--suffix"}
WRITE_VALUED = {  # the options of a writer (and of git init) that take a value: it is no operand
    **dict.fromkeys(("cp", "ln", "mv"), _copy),
    "install": _copy | {"-m", "--mode", "-o", "--owner", "-g", "--group"},
    # rsync: its -t is --times; --backup-dir is left out, as it is written
    "rsync": {"-e", "--rsh", "-f", "--filter", "--exclude", "--include", "--exclude-from", "--include-from", "--files-from", "--link-dest", "--compare-dest", "--copy-dest", "-T", "--temp-dir"}
    | {"-B", "--block-size", "-M", "--remote-option", "--rsync-path", "--password-file", "--chmod", "--chown", "--usermap", "--groupmap"}
    | {"--max-size", "--min-size", "--max-delete", "--modify-window", "--bwlimit", "--timeout", "--contimeout", "--port", "--address", "--suffix", "--out-format"},
    "mkdir": {"-m", "--mode"},
    "touch": {"-r", "--reference", "-d", "--date", "-t"},
    "truncate": {"-r", "--reference", "-s", "--size"},
    "init": {"-b", "--initial-branch", "--template", "--separate-git-dir", "--object-format", "--ref-format"},
}
LEAD_VALUED = {  # programs that run the command after them, and their options that take a value
    **dict.fromkeys(("builtin", "command", "nohup", "setsid"), set()),
    "env": {"-u", "--unset", "-C", "--chdir"},
    "exec": {"-a"},
    "nice": {"-n", "--adjustment"},
    "stdbuf": {"-i", "--input", "-o", "--output", "-e", "--error"},
    "sudo": {"-u", "--user", "-g", "--group", "-h", "--host", "-p", "--prompt", "-C", "--close-from", "-D", "--chdir", "-R", "--chroot", "-r", "--role", "-t", "--type", "-T", "--command-timeout", "-U", "--other-user"},
    "time": {"-o", "--output", "-f", "--format"},
    "timeout": {"-s", "--signal", "-k", "--kill-after"},
    "xargs": {"-a", "--arg-file", "-d", "--delimiter", "-E", "-I", "-L", "-n", "--max-args", "-P", "--max-procs", "-s", "--max-chars"},
}
GIT_VALUED, CARD_REFS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path", "--super-prefix"}, "refs/heads/card/"
OUTPUT_VERBS, WRAPPERS = {"diff", "log", "show", "format-patch", "shortlog"}, {"env", "command", "exec", "time", "nohup", "xargs", "timeout", "nice"}  # `--output=FILE` / `-o DIR` write a file the settings' allow rules never see
BOARD_WRITES, PRIVILEGED = {"add", "move", "start", "sync", "plan", "--start", "--brake"}, {"runner"}  # --start, --brake: board.py queue's; agent_type values trusted with the kit scripts; no agent_type is the operator's own session

_assign = "|".join(SECRET_VARS)
SECRET_SET = re.compile(
    rf"(^|[\s;&|(])((export|set|setx)\s+)?({_assign})\s*=|\$env:({_assign})\s*="
    rf"|(setx|SetEnvironmentVariable\(\s*['\"])\s*({_assign})\b",
    re.IGNORECASE,
)


def _no_heredocs(command: str) -> str:
    """Drop heredoc bodies (the lines from `<< EOF` to its terminator): they are data, and a `>` in them is not a redirect. The line holding `<< EOF`, with its own redirect, stays. An unquoted EOF expands `$(...)` and backticks in the body, so a
    body holding either is kept and judged as commands."""
    out, ends, body = [], [], []
    for line in command.split("\n"):
        if ends:
            if line.strip() != ends[0][0]:
                body.append(line)
                continue
            quoted, runs, text = *ends.pop(0)[1:], "\n".join(body)
            out += body if runs or not quoted and ("$(" in text or "`" in text) else []
            body = []
            continue
        out.append(line)
        ends = [(m[2], bool(m[1]), _runs_body(line[: m.start()], line[m.end() :])) for m in re.finditer(r"(?<!<)<<(?!<)-?\s*(['\"]?)(\w+)\1", line)][:1]
    return "\n".join(out + body)


def _readers(before: str, after: str) -> list[str]:
    """The programs reading a heredoc: the one holding `<<`, and any piped on from it ("" when there is none)."""
    pieces = re.split(r"[;&|(]+", before)[-1:] + re.split(r"[;&|(]+", after)[1:] if re.match(r"\s*\|", after) else re.split(r"[;&|(]+", before)[-1:]
    names = []
    for piece in pieces:
        try:
            words = _unwrap(shlex.split(piece, posix=True))
        except ValueError:
            words = _unwrap(piece.split())
        names.append(_name(words[0]) if words else "")
    return names


def _runs_body(before: str, after: str) -> bool:
    """True unless every reader of the heredoc is a plain file writer: any other one (a shell, an interpreter, source, xargs ...) may run the body as a script."""
    return any(name not in DATA_READERS for name in _readers(before, after))


def _split(command: str, rough: bool = True) -> list[str]:
    command = _no_heredocs(command)
    lex = shlex.shlex(command.replace("\n", " ; "), posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    try:
        return list(lex)
    except ValueError:  # unbalanced quotes: fall back to a rough split
        if not rough:
            raise
        return re.findall(r"[;&|()<>]+|[^\s;&|()<>]+", command)


def _name(word: str) -> str:
    return re.sub(r"\.(exe|cmd|bat)$", "", Path(word).name.lower().rstrip(". "))  # Windows ignores a trailing dot


def _unwrap(words: list[str]) -> list[str]:
    """Drop leading VAR=value words and wrappers (env, exec, timeout, nice ...) with their options."""
    while words and (re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", words[0]) or _name(words[0]) in WRAPPERS):
        wrapper, words = _name(words[0]), words[1:]
        while wrapper in WRAPPERS and words and words[0].startswith("-"):
            words = words[1 + (words[0] in WRAP_VALUED) :]
        words = words[1:] if wrapper == "timeout" and words and re.fullmatch(r"[\d.]+[smhd]?", words[0]) else words
    return words


def segments(command: str) -> list[list[str]]:
    """Split a command line into simple commands; also descend into bash -c '...'."""
    result, words = [], []
    for tok in _split(command) + [";"]:
        if not tok or tok in REDIRECTS | OTHER_REDIRECTS or not set(tok) <= set(";&|()<>"):
            words.append(tok)
            continue
        done, words = _unwrap(words), []
        if done:
            result.append(done)
            if _name(done[0]) in SHELLS:
                result += [s for j, w in enumerate(done[:-1]) if w.lower() in SHELL_C or re.fullmatch(r"-[a-z]{1,3}c", w) for s in segments(shlex.join(done[j + 1 :]) if j + 2 < len(done) else done[j + 1])]
    return result


def _base(word: str) -> str:
    return Path(word.replace("\\", "/")).name.lower().rstrip(". ")


def _script_word(words: list[str]) -> str:
    """The script an interpreter runs: its first word that is neither an option nor an option's value (-X, -W take one); -m and -c mean no script file."""
    skip = not INTERP.fullmatch(_name(words[0]))
    for w in words[1:] * (not skip):
        if skip:
            skip = False
        elif re.fullmatch(r"-[A-Za-z]*[mc]", w):
            break
        elif w.startswith("-"):
            skip = w in ("-X", "-W")
        else:
            return w
    return ""


def _kit_file(word: str, here: Path) -> bool:
    """Does this word name a script in a .claude/kit/ folder? (`kit/close.py` in a product repo does not.)"""
    flat, path = word.replace("\\", "/").lower(), to_path(word, here)
    return _base(word) in KIT_ALL and bool(".claude/kit/" in flat or path and [p.name.lower() for p in path.parents][:2] == ["kit", ".claude"])


def to_path(text: str, cwd: Path) -> Path | None:
    """Resolve a shell or tool path; None if it still holds a variable or wildcard."""
    text = re.sub(r"\$env:(\w+)", lambda m: os.environ.get(m[1], m[0]), text, flags=re.IGNORECASE)  # PowerShell $env:NAME
    text = os.path.expanduser(os.path.expandvars(text))
    if any(c in text for c in "$`%"):
        return None
    text = re.split(r"[*?]", text)[0] or "."  # a wildcard: judge the folder it starts in
    if os.name == "nt":
        text = re.sub(r"^/([a-zA-Z])(?=/|$)", r"\1:", text)  # Git Bash /c/Users -> C:/Users
    p = Path(text)
    return (p if p.is_absolute() else cwd / p).resolve()


def walk(command: str, cwd: Path):
    """Yield (folder, words) for each simple command, following cd and pushd."""
    here = cwd
    for words in segments(command):
        if _name(words[0]) in ("cd", "pushd") and len(words) > 1 and words[1] != "-":
            here = to_path(words[1], here) or here
        yield here, words


def git_call(words: list[str], here: Path):
    """Return (folder, subcommand, args) if words run git, else None."""
    if _name(words[0]) != "git":
        return None
    i, folder = 1, here
    while i < len(words) and words[i].startswith("-"):
        if words[i] in ("-C", "--git-dir", "--work-tree") and i + 1 < len(words):
            p = to_path(words[i + 1], folder) or folder
            folder = p.parent if p.name == ".git" else p
        if words[i] in GIT_VALUED:  # a flag whose value is the next word, never the subcommand
            i += 1
        i += 1
    if i >= len(words):
        return None
    return folder, words[i], words[i + 1 :]


def _git(folder: Path, *args: str) -> str | None:
    try:
        r = subprocess.run(["git", "-c", "core.quotepath=off", "-C", str(folder), *args], capture_output=True, encoding="utf-8", errors="replace", timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout.strip() if r.returncode == 0 else None


def repo_roots(cwd: Path, env) -> list[Path]:
    """The main repo folder plus every git worktree of it."""
    start = cwd if cwd.exists() else Path(env.get("CLAUDE_PROJECT_DIR") or cwd)
    common = _git(start, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if common is None:
        project = env.get("CLAUDE_PROJECT_DIR")
        return [Path(project).resolve()] if project else [cwd.resolve()]
    common_path = Path(common)
    roots = [common_path.parent if common_path.name == ".git" else common_path]
    listing = _git(start, "worktree", "list", "--porcelain") or ""
    roots += [Path(line[9:]) for line in listing.splitlines() if line.startswith("worktree ")]
    return [r.resolve() for r in roots]


def inside(path: Path, roots, below=()) -> bool:
    """In a root (or the root itself), or strictly below one of the `below` roots."""
    p, norm = os.path.normcase(str(path)), lambda xs: [os.path.normcase(str(x)).rstrip("\\/") for x in xs]
    return any(p == r or p.startswith(r + os.sep) for r in norm(roots)) or any(p.startswith(r + os.sep) for r in norm(below))


def _command(payload) -> str | None:
    return str((payload.get("tool_input") or {}).get("command") or "") if payload.get("tool_name") in SHELL_TOOLS else None


def check_no_api_key(payload, env) -> str | None:
    if (command := _command(payload)) is None:
        return None
    if var := next((v for v in SECRET_VARS if env.get(v)), None):
        return f"{var} is set in this session's environment; unset it (Max plan only, no API)"
    return "this command sets an API key or CLAUDE_CODE_EFFORT_LEVEL; the kit pins effort per agent" if SECRET_SET.search(command) else None


def check_no_bare(payload, env) -> str | None:
    if (command := _command(payload)) is None:
        return None
    bare = any(_name(w) == "claude" and any(f == "--bare" or f.startswith("--bare=") for f in words[i + 1 :]) for words in segments(command) for i, w in enumerate(words))
    return "'claude --bare' skips the Max login and bills the API; use claude -p instead" if bare else None


def check_stay_in_repo(payload, env) -> str | None:
    tool = payload.get("tool_name")
    inp = payload.get("tool_input") or {}
    cwd = Path(payload.get("cwd") or os.getcwd())
    if tool in FILE_TOOLS:
        if not (raw := inp.get(FILE_TOOLS[tool])):
            return None
        target = to_path(str(raw), cwd) or Path(str(raw))
        extra = (() if payload.get("agent_type") else WRITE_ALSO) if tool in WRITE_TOOLS else READ_ALSO
        if tool not in WRITE_TOOLS and payload.get("transcript_path"):  # Claude Code parks large tool output beside the session's transcript
            extra += (Path(payload["transcript_path"]).with_suffix("") / "tool-results",)
        return None if inside(target, repo_roots(cwd, env) + list(extra)) or tool not in WRITE_TOOLS and _task_output(target) else f"{tool} on {target} is outside this repo and its worktrees"
    if (command := _command(payload)) is None:
        return None
    roots = None
    for here, words in walk(command, cwd):
        for target, read in _shell_targets(words, here):
            roots = roots if roots is not None else repo_roots(cwd, env)
            if isinstance(target, str):
                return f"'{' '.join(words)}' writes to {target}, a path with a variable the guard cannot resolve{_use_scratch()}"
            if not inside(target, roots + list(READ_ALSO) * read, _scratch()):
                return f"'{' '.join(words)}' reaches {target}, outside this repo and its worktrees{_use_scratch()}"
    return None


def _use_scratch() -> str:
    return f"; scratch files go in a folder below {scratch_root()}, with the path written out"


def _task_output(target: Path) -> bool:
    """Claude Code's background-task output: %TEMP%/claude/<project>/<session>/tasks/..., read-only."""
    try:
        parts = target.relative_to(Path(os.environ["TEMP"], "claude").resolve()).parts
    except (KeyError, ValueError):
        return False
    return len(parts) > 2 and parts[2] == "tasks"


def _scratch() -> list[Path]:
    """Folders a command may write besides the repo: the pytest basetemp root and the Claude temp folder."""
    return [Path(p).resolve() for p in (*SCRATCH, os.environ.get("TEMP") and os.path.join(os.environ["TEMP"], "claude")) if p]


def _shell_targets(words: list[str], here: Path):
    """(path, is_read) for the folders and files a command reaches: cd, git -C, redirects, the path arguments of rm, mv, cp and the like, tee, curl -o. A cp or ln source is a read; a mv source is a write (the move deletes it); -t/--target-directory
    names the destination. A path that holds a variable comes back as its text (str): it cannot be judged. A redirect's words are never path arguments: its target is a write (`<` a read), and a lone digit before it (2>x) is judged as a write, never a destination."""
    pairs, ops = list(zip(words, words[1:], strict=False)), REDIRECTS | OTHER_REDIRECTS
    name, writes = _name(words[0]), [n for w, n in pairs if (w in REDIRECTS or w in (">&", "<>") and not re.fullmatch(r"\d*-?", n)) and n.lower() not in DEVICES]
    fds = {j for j, (w, n) in enumerate(pairs) if j and w.isdigit() and n in ops}  # 2>x and `rm 2 >x` lex alike: judged either way
    skip, writer = fds | {j + k for j, w in enumerate(words) if w in ops for k in (0, 1)}, name in FILE_WRITERS or name == "tee"
    writes += [words[j] for j in fds] * writer
    if name in ("cd", "pushd") and len(words) > 1:
        yield here, False
    if call := git_call(words, here):
        yield call[0], False
    quiet = {j + k for j, (w, n) in enumerate(pairs) if w in ops and (n.lower() in DEVICES or w in (">&", "<&") and re.fullmatch(r"\d*-?", n)) for k in (0, 1)}  # writes nothing
    copier, reads = name in ("cp", "mv", "ln"), []
    for gone in (skip, quiet | {j for j in fds if j + 1 in quiet}):  # a quoted '<<' lexes like the operator: the words are judged both ways
        rest, dest, it = [], None, iter(w for j, w in enumerate(words) if j and j not in gone)
        for w in it:
            if copier and (re.fullmatch(r"-[A-Za-z]*t|--target-directory", w) or w.startswith("--target-directory=")):
                dest = w.partition("=")[2] if "=" in w else next(it, "")
            elif not w.startswith("-") and not (name == "dd" and w.startswith("if=")):
                rest.append(re.sub(r"^of=", "", w))
        srcs, dests = (rest, [dest]) if dest is not None else (rest[:-1], rest[-1:])
        reads, writes = (reads + srcs * (name != "mv"), writes + dests + srcs * (name == "mv")) if copier else (reads, writes + rest * writer)
    reads += [n for w, n in pairs if w == "<"] * writer
    writes += [n for w, n in zip(words, words[1:], strict=False) if name in ("curl", "wget") and w in ("-o", "-O", "-P", "--output", "--output-dir", "--directory-prefix")]
    for text, read in [(t, False) for t in writes] + [(t, True) for t in reads]:
        yield to_path(text, here) or text, read


def _relative(text: str) -> bool:
    return not re.match(r"[\\/~$]|[\w.@-]+:", text)  # C:/x, host:x; what `~` and `$` stand for is to_path's to judge


@cache
def _braces(text: str) -> tuple[str, ...]:
    """The words a brace list that opens text stands for, in order: {C:/a,C:/b}/.git is C:/a/.git and C:/b/.git. One later in the word is left: what comes before it says whether the path is relative."""
    depth, cuts = 0, [0]
    for i, c in enumerate(text if text[:1] == "{" else ""):
        depth += (c == "{") - (c == "}")
        if not depth or c == "," and depth == 1:
            cuts.append(i)
        if not depth:
            break
    if depth or len(cuts) < 3:
        return (text,)
    words = [w for a, b in pairwise(cuts) for w in _braces(text[a + 1 : b] + text[cuts[-1] + 1 :])]
    return tuple(dict.fromkeys(reversed(words)))[::-1]


def _join(folder: str, text: str) -> str:
    return f"{folder}/{text}" if folder and _relative(text) else text


def _names_git(text: str) -> bool:
    return any(re.split(r"[*?]", part)[0].lower().rstrip(". ") == ".git" for part in re.split(r"[\\/]", text))


def _options(args: list[str], valued: set[str], stop: bool = False) -> tuple[list[tuple[str, str]], list[str]]:
    """(options with their values, operands), read as getopt does: -t DIR, -tDIR, -at DIR, --target-directory=DIR, --targ DIR, and `--` ends the options. stop: the first operand ends them too."""
    found, rest, it = [], [], iter(args)
    for w in it:
        if w == "--":
            rest += it
        elif w.startswith("--"):
            name, eq, value = w.partition("=")
            name = next((v for v in valued if v.startswith(name)), name) if name not in valued else name
            found.append((name, value if eq or name not in valued else next(it, "")))
        elif w.startswith("-") and len(w) > 1:
            for k, c in enumerate(w[1:], 2):
                takes = f"-{c}" in valued
                found.append((f"-{c}", (w[k:] or next(it, "")) if takes else ""))
                if takes:
                    break
        else:
            rest += [w, *it] if stop else [w]
    return found, rest


def _lead(words: list[str]) -> list[str]:
    """The command itself, without the shell words, assignments and wrappers before it. A GIT_DIR=x among them comes back as git's own --git-dir x."""
    name, git_dir = "", []
    while words:
        name = _name(words[0])
        if m := re.match(r"[A-Za-z_]\w*=", words[0]):
            git_dir, words = ["--git-dir", words[0][m.end() :]] if m[0] == "GIT_DIR=" else git_dir, words[1:]
        elif name in LEAD_VALUED:
            found, words = _options(words[1:], LEAD_VALUED[name], stop=True)
            if name == "command" and {("-v", ""), ("-V", "")} & {*found}:  # only looks a program up
                return []
            words = words[name == "timeout" :]  # its duration
        elif words[0] in LEAD:
            words = words[1:]
        else:
            break
    return [words[0], *git_dir, *words[1:]] if words and name == "git" else words


def _bare(words: list[str]) -> list[str]:
    """The command itself, without its redirects either."""
    ops = REDIRECTS | OTHER_REDIRECTS
    gone = {j + k for j, w in enumerate(words) if w in ops for k in (0, 1)} | {j for j, w in enumerate(words[:-1]) if w.isdigit() and words[j + 1] in ops}
    return _lead([w for j, w in enumerate(words) if j not in gone])


def _written(words: list[str]) -> list[str]:
    """The paths a simple command writes, creates or deletes, as typed. What it only reads (a copy's source, `<`, touch -r) is left out."""
    out, run = [n for w, n in zip(words, words[1:], strict=False) if w in REDIRECTS or w in (">&", "<>")], _bare(words)
    name = _name(run[0]) if run else ""
    if name == "find" or name.startswith("-"):  # `\;` splits find's words: a second -exec begins its own
        for j in (j for j, w in enumerate(run) if w in ("-exec", "-execdir", "-ok", "-okdir")):
            out += _written(run[j + 1 : run.index("+", j) if "+" in run[j:] else None])
    elif name == "git":
        found, rest = _options(run[1:], GIT_VALUED, stop=True)
        if rest[:1] in (["init"], ["init-db"]):
            more, dirs = _options(rest[1:], WRITE_VALUED["init"])
            folder = ""
            for value in (v for o, v in found if o == "-C"):
                folder = _join(folder, value)
            made = _join(folder, (dirs or [""])[0])  # git enters it before it reads --git-dir, but not before --separate-git-dir
            out += [made, *(_join(made, v) for o, v in found if o == "--git-dir"), *(_join(folder, v) for o, v in more if o == "--separate-git-dir")]
    elif name == "dd":
        out += [w[3:] for w in run if w.startswith("of=")]
    elif name == "tee" or name in FILE_WRITERS:
        found, rest = _options(run[1:], WRITE_VALUED.get(name, set()))
        into, flags = [v for o, v in found if v and o in ("-t", "--target-directory")], {o for o, _ in found}
        whole = name not in ("cp", "ln", "install", "rsync") or name == "install" and flags & {"-d", "--directory"} or "--remove-source-files" in flags
        if name != "rsync" or not flags & {"-n", "--dry-run"}:
            out += into + (rest if whole else [_braces(rest[-1])[-1]] if len(rest) > 1 and not into else [])
    return out


HEREDOC_START = re.compile(r"""(?<!<)<<(?!<)(-?)[ \t]*((?:'[^'\n]*'|"[^"\n]*"|\\.|[^\s;&|()<>'"\\`])+)""")  # <<EOF, <<-EOF, <<'EOF-1', <<\EOF
NESTED = r"""\$\((?:[^()"'\\]|\\.|"(?:\\.|[^"\\])*+"|'[^']*')*+\)"""  # "$(grep "x" f)": the inner quotes do not end the outer ones
STRING = rf"""\$'(?:\\.|[^'\\])*'|'[^']*'|"(?:\\.|{NESTED}|[^"\\])*+"|\\."""
TEST = rf"""(?:^|[;&|()\n]|(?<![^\s;&|()])(?:if|elif|while|until|then|else|do|!|\{{|time)\s)\s*\[\[\s(?:{STRING}|[^'"\\$]|\$(?!'))*?\s\]\](?=[\s;&|()<>]|$)"""  # [[ $a > b ]], where a command may start
QUOTED = re.compile(rf"(?P<test>{TEST})|{STRING}|(?<![^\s;&|()])#[^\n]*", re.DOTALL)
IN_TEST = re.compile(rf"{NESTED}|{STRING}|`[^`]*`|[<>&|]", re.DOTALL)


def _tidy(text: str, todo: list[str]) -> str:
    """For relative_git_write alone, so that text which only names a write is no write: heredoc bodies out, $'..' and a "..$(.. ".." ..)" made one plain word (what its $(...) runs goes to todo), a quoted operator (`grep '>' f`) and the operators of [[ ]] made `_`."""
    out, lines, i = [], text.split("\n"), 0
    while i < len(lines):
        line, i, kept, at = lines[i], i + 1, "", 0
        for m in HEREDOC_START.finditer(line):
            end = re.sub(r"['\"]|\\(.)", r"\1", m[2])
            stop = next((j for j in range(i, len(lines)) if (lines[j].lstrip("\t") if m[1] else lines[j]) == end), None) or next((j for j in range(i, len(lines)) if lines[j].strip() == end), None)
            if stop is not None:  # else no heredoc: $((1<<2)), "a << b"
                i, kept, at = stop + 1, kept + line[at : m.start()] + " ", m.end()
        out.append(kept + line[at:])

    def word(m) -> str:
        if m["test"]:  # `>` compares there; what a $(...) in it runs is still read
            return IN_TEST.sub(lambda n: "_" if len(n[0]) == 1 else QUOTED.sub(word, n[0]), m[0])
        if re.fullmatch(r"""\$?(['"])[<>&|]+\1|\\[<>&|]""", m[0]):
            return "_"
        if m[0][0] == "$":  # $'it\'s'
            return shlex.quote(re.sub(r"\\([\\'\"])", r"\1", m[0][2:-1]))
        if m[0][0] == '"' and re.search(r'(?<!\\)"', m[0][1:-1]):
            todo.extend(a or b for a, b in SUBST.findall(m[0]))
            return shlex.quote(m[0][1:-1])
        return m[0]

    return QUOTED.sub(word, "\n".join(out))


def relative_git_write(command: str) -> str | None:
    """12-27 12:42: a cd failed and the `||` fallback wrote a fake sha into the real repo's refs/heads/main. Whether a cd ran is known only at run time, so a command that holds one writes into .git by an absolute path only."""
    if ".git" not in command.lower():
        return None
    text = command.replace("{}", "$_")  # {} is a name find or xargs fills in, as a variable is
    runs = [words for words, _ in _programs(re.sub(r"([;()|]|&&)(?=&?>)", r"\1 ", text), _lead, _tidy)]  # `(echo s)>x` lexes as one operator
    if not any(_name(w) in FOLDER_CHANGES for words in runs for w in _bare(words)[:1]):
        return None
    if hit := next((f"'{' '.join(words)}' writes to {t}".replace("$_", "{}") for words in runs for w in _written(words) for t in _braces(w) if _relative(t) and _names_git(t)), None):
        return f"{hit}, in .git by a relative path, in a command that changes folder: if the cd fails or is skipped it lands in another repo; write the absolute path out, or use git -C <path>"
    return None


def _flag(args: list[str], letters: str, longs: tuple[str, ...]) -> bool:
    """A short cluster holding one of letters (-fq), or a long option git would accept abbreviated (--forc)."""
    return any(a.startswith("--") and len(a) > 3 and any(o.startswith(a.split("=")[0]) for o in longs) or a.startswith("-") and not a.startswith("--") and set(a[1:]) & set(letters) for a in args)


def _main(name: str) -> bool:
    """Is this ref main? Case-folded: on a case-insensitive filesystem `MAIN` is the same branch."""
    return name.removeprefix("refs/heads/").lstrip("+").lower() in MAIN_BRANCHES


def _moves_main(sub: str, args: list[str]) -> bool:
    names = [a for a in args if not a.startswith("-")]
    if sub == "update-ref":
        return any(map(_main, args))
    if sub == "branch" and names and _flag(args, "mMdD", ("--move", "--delete")):
        return any(map(_main, names))  # every name: `branch -m main gone` renames main away
    if sub == "branch" and names and _flag(args, "cC", ("--copy",)):
        return _main(names[-1])  # a copy only changes its destination
    if sub == "branch" and names and _flag(args, "f", ("--force",)):
        return _main(names[0])
    if sub in ("push", "fetch"):  # a refspec whose destination is main
        return any(_main(r.split(":")[-1]) for r in names[1:] if sub == "push" or ":" in r)
    return False


def check_no_commit_on_main(payload, env) -> str | None:
    if (command := _command(payload)) is None:
        return None
    assumed: dict[str, str] = {}  # folder -> branch after a checkout in this same command
    for here, words in walk(command, Path(payload.get("cwd") or os.getcwd())):
        call = git_call(words, here)
        if call is None:
            continue
        folder, sub, args = call
        key = os.path.normcase(str(folder))
        if sub in ("checkout", "switch") and "--" not in args:
            names = [a for a in args if not a.startswith("-")]
            new = [args[j + 1] for j, a in enumerate(args[:-1]) if a in ("-b", "-B", "-c", "-C")]
            if new and _main(new[-1]) and any(a in ("-B", "-C") for a in args):
                return f"'git {sub} -B {new[-1]}' moves {new[-1]}; only kit/close.py merges into main"
            if new or names:
                assumed[key] = (new or names)[-1]
            continue
        if sub == "symbolic-ref" and (names := [a for a in args if not a.startswith("-")])[:1] == ["HEAD"] and len(names) > 1:
            assumed[key] = names[1].removeprefix("refs/heads/")  # HEAD now names that branch: a commit later in this command lands on it
            continue
        if _moves_main(sub, args):
            return f"'git {sub}' moves main; only kit/close.py merges into main"
        renames = sub == "branch" and _flag(args, "mM", ("--move",)) and len([a for a in args if not a.startswith("-")]) == 1  # one name renames the branch HEAD is on
        if sub in COMMITTING or renames or sub == "update-ref" and [a for a in args if not a.startswith("-")][:1] == ["HEAD"]:
            branch = assumed.get(key) or _git(folder, "symbolic-ref", "--short", "-q", "HEAD")
            if branch is None and _git(folder, "rev-parse", "--git-dir") is None:  # git failed or timed out (a detached HEAD still answers rev-parse)
                return f"'git {sub}': could not read this repo's branch; blocked to be safe"
            if branch and _main(branch):
                return f"'git {sub}' on {branch}; work on a card/<slug> branch, close.py merges"
    return None


def protected(path: Path, roots) -> str | None:
    """The PROTECTED prefix a path falls under, relative to any repo root or worktree that holds it."""
    low = str.lower if os.name == "nt" else str
    p = os.path.normcase(str(path))
    for root in roots:
        r = os.path.normcase(str(root)).rstrip("\\/") + os.sep
        rel = p[len(r) :].replace("\\", "/") if p.startswith(r) else ""
        if any(rel == low(o) or rel.startswith(low(o) + "/") for o in OPEN):
            continue  # a builder's worktree: judged against its own root, which is also in roots
        if hit := next((pre for pre in PROTECTED if rel == low(pre) or rel.startswith(low(pre) + "/")), None):
            return hit
    return None


def _kit_scripts(words: list[str], here: Path) -> list[str]:
    """The basenames of the kit scripts this command runs: its program, the script word, an interpreter's first -m, and any word of an interpreter command that names one."""
    interp = bool(INTERP.fullmatch(_name(words[0])))
    scripts = [_base(w) for w in (words[0], _script_word(words))]  # what this command runs, wherever an interpreter option puts it
    mod = next(((r[1] or (words[j + 2 : j + 3] or [""])[0]) for j, w in enumerate(words[1:]) if (r := re.fullmatch(r"-[A-Za-z]*m(\w*)", w))), "") if interp else ""
    scripts += [mod + ".py"] * (mod in KIT_MODULES)  # an interpreter's first -m only (-m close, -mclose, -Im close); git commit -m close and pytest -m gate are not
    return scripts + [_base(w) for w in words[1:] * interp if _kit_file(w, here) or "/" not in w and _base(w) in KIT_ALL]  # a kit script named anywhere, bare or by path


def check_trust_boundary(payload, env) -> str | None:
    """Agents never write the kit, its records, the settings or .git; only the runner (or the operator's own session) runs the kit scripts; update-ref touches card branches only. A hook sees tool calls, not what a program an agent writes then does:
    the gate's own measurement and the review are the defence behind this."""
    tool, inp = payload.get("tool_name"), payload.get("tool_input") or {}
    cwd, agent = Path(payload.get("cwd") or os.getcwd()), str(payload.get("agent_type") or "")
    if tool in WRITE_TOOLS:
        if not (raw := inp.get(FILE_TOOLS[tool])):
            return None
        target = to_path(str(raw), cwd) or Path(str(raw))
        if pre := protected(target, repo_roots(cwd, env)):
            return f"{tool} on {target} is under {pre}: .claude, CLAUDE.md and .git are read by the next session, not written by this one"
        return None
    if (command := _command(payload)) is None:
        return None
    if reason := relative_git_write(command):
        return reason
    roots = None
    if agent and agent not in PRIVILEGED:  # an unquoted C:\x\.claude\kit\close.py loses its backslashes in a posix split
        for here, words in walk(command.replace("\\", "/"), cwd):
            if hit := next((s for s in _kit_scripts(words, here) if s in KIT_SCRIPTS), None):
                return f"a {agent} agent may not run {hit}; the workflow's runner does, from the records"
    for here, words in walk(command, cwd):
        name = _name(words[0])
        writer = name in FILE_WRITERS or name == "sed" and any(w.startswith("-i") for w in words)
        for j, w in enumerate(words):
            nxt = words[j + 1] if j + 1 < len(words) else ""
            if w in REDIRECTS or w in (">&", "<>") or name == "tee" and nxt and not nxt.startswith("-"):
                target = to_path(nxt, here)
            elif writer and j and not w.startswith("-"):
                target = to_path(w, here)
            else:
                continue
            roots = roots if roots is not None else repo_roots(cwd, env)
            if target and (pre := protected(target, roots)):
                return f"'{' '.join(words)}' writes under {pre}, which only the kit scripts write"
        if call := git_call(words, here):
            names = [a for a in call[2] if not a.startswith("-")]
            if call[1] == "update-ref" and names and not names[0].startswith(CARD_REFS):
                return f"'git update-ref {names[0]}': agents move only {CARD_REFS}<slug>"
            if agent and (call[1] in ("push", "clean") or call[1] == "reset" and "--hard" in call[2]):  # the settings deny these as text prefixes; `git -C . push` is not one
                return f"'git {call[1]}' is denied to agents, whatever global options precede it"
            if call[1] in OUTPUT_VERBS and any(len(a) > 3 and "--output".startswith(a.split("=")[0]) or a[:2] == "-o" for a in call[2] if a.startswith("-")):
                return f"'git {call[1]}' with --output or -o writes a file; read the diff from stdout"
        if agent and agent not in PRIVILEGED:
            scripts = _kit_scripts(words, here)
            if hit := next((s for s in scripts if s in KIT_SCRIPTS), None):
                return f"a {agent} agent may not run {hit}; the workflow's runner does, from the records"
            if "board.py" in scripts and BOARD_WRITES & {w.lower() for w in words[1:]}:
                return f"a {agent} agent may not move cards or ask the brake; board.py add, move, start, queue --start, queue --brake and sync are the runner's"
            code = " ".join(words[j + 1] for j, w in enumerate(words[:-1]) if w == "-c" and INTERP.fullmatch(name))
            if re.search(r"\.claude[/\\]|\.git[/\\]|CLAUDE\.md", code):
                return f"a {agent} agent may not run inline code that names .claude/, .git/ or CLAUDE.md"
    return kit_reshaped(command, cwd)


def kit_reshaped(command: str, cwd: Path) -> str | None:
    """A kit script runs only as `py -3.12 .claude/kit/<script> ...`, a command of its own: the settings allow that literal form, and a reshaped one (cd before it, a chain, a pipe, a redirect, another path) goes to the auto-mode classifier, which
    refused a green merge on 2026-10-13. Prompts asked for the exact form; this makes it a wall."""
    for here, words in walk(command.replace("\\", "/"), cwd):  # a posix split would eat .claude\kit\'s backslashes
        script = _script_word(words)
        if not _kit_file(script, here):
            continue
        name = _base(script)
        form, rest = f"py -3.12 .claude/kit/{name}", words[words.index(script) + 1 :]
        cut = next((j for j, w in enumerate(rest) if w in REDIRECTS | OTHER_REDIRECTS), len(rest))
        cut -= bool(cut < len(rest) and cut and rest[cut - 1].isdigit() and rest[cut - 1] + rest[cut] in command)  # 2>&1
        rest = rest[:cut]
        if len(segments(command)) > 1 or words[:3] != form.split() or len(rest) < len(words) - 3 or not command.strip().startswith(form):
            return f"run kit scripts word for word as the settings allow them, a command of its own (the shell starts in the repo: no cd, &&, ;, |, redirect or other path): {' '.join([form, *map(shlex.quote, rest)])}"
    return None


PYTEST_MAX_FILES = 5  # the most test files one builder pytest call may name


def _pytest_runs(command: str) -> list[list[str]]:  # the simple commands that run pytest (the program, or an interpreter's -m pytest), each cut before its first redirect
    runs = [w for w in segments(command) if _name(w[0]) == "pytest" or INTERP.fullmatch(_name(w[0])) and ("-mpytest" in w or ("-m", "pytest") in zip(w, w[1:], strict=False))]
    return [w[: next((j - w[j - 1].isdigit() for j, x in enumerate(w) if x in REDIRECTS | OTHER_REDIRECTS), len(w))] for w in runs]


def check_narrow_pytest(payload, env) -> str | None:  # v0.6.30 (11-27: a builder's pytest -n 3 over 131 files held 6 GB at 90% RAM used, a hand-typed -n 6 took it to 75.6%)
    workers = (
        [m[1] or nxt for words in segments(command) if any("pytest" in w for w in words) and _name(words[0]) not in ("grep", "rg") for w, nxt in zip(words, [*words[1:], ""], strict=True) if (m := re.fullmatch(r"(?:-n|--numprocesses)=?(\S*)", w))]
        if (command := _command(payload))
        else []
    )
    if any(not w.isdigit() or int(w) > 1 for w in workers):
        return "at most 1 pytest worker (-n 1) in your own runs: the box runs many builders at once and RAM must stay under 75%; the gate runs the full suite"
    for words in _pytest_runs(command) if command and payload.get("agent_type") == "builder" else []:  # v0.6.38: since 12-01, 916 builder runs named six or more test files or none (3,574 minutes)
        from board import load  # lazy: close, which board imports, imports guard at its top

        n = len({f for prev, w in zip(words, words[1:], strict=False) if prev not in ("--ignore", "--deselect") and not w.startswith("-") and not set(f := w.split("::")[0]) & set("*?") and f.endswith(".py")})
        root = repo_roots(Path(payload.get("cwd") or os.getcwd()), env)[0]
        building = [c for c in load(root) if c.get("status") == "building"]
        if not (
            0 < n <= PYTEST_MAX_FILES or {"--collect-only", "--co", "--version", "--help"} & set(words) or any({w for w in words if w[:1] != "-"} == {w for w in d if w[:1] != "-"} for c in building for d in _pytest_runs(c.get("done_when") or ""))
        ):
            wrapper, cards = "; run them through `py -3.12 scripts/bt.py <test files>`" * (root / "scripts" / "bt.py").exists(), "".join(f"; a building card's done_when, allowed word for word: {c['slug']}: {c.get('done_when')}" for c in building[:4])
            unread = "; a list from xargs or a variable counts as none: write the names out" * (n == 0)
            return f"this pytest command names {n} test files; a builder's names 1 to {PYTEST_MAX_FILES}{unread}{wrapper}{cards}"
    return None


HEREDOC = re.compile(r"^(?P<before>.*)(?<!<)<<(?!<)-?[ \t]*(?P<q>['\"]?)(?P<end>\w+)(?P=q)(?P<after>.*)\n(?P<body>(?:.*\n)*?)[ \t]*(?P=end)[ \t]*$", re.MULTILINE)
SUBST = re.compile(r"(?<!\\)(?:\$\(([^()]*)\)|`([^`]*)`)")  # $(...) and `...`: run even inside double quotes or an unquoted heredoc
LEXEME = re.compile(r"""'[^']*'|"(?:\\.|[^"\\])*"|[\\`]\r?\n|\\.|`|(?<![^\s;&|()])#[^\n]*|#""", re.DOTALL)
LEAD = {"if", "then", "else", "elif", "do", "while", "until", "!", "sudo"}  # shell words a command may follow
START_VALUED, START_SWITCH = {"d", "affinity", "node"}, re.compile(r"-(f\w*|wait|nonewwindow|passthru|loaduserprofile|usenewenvironment)")  # options of start and Start-Process: with a value, without one


def _plain(words: list[str]) -> list[str]:
    while words and words[0] in LEAD:
        words = words[1:]
    return [] if words[:1] == ["command"] and words[1:2] in (["-v"], ["-V"]) else _unwrap(words)  # command -v only looks a program up


def _programs(command: str, strip=_plain, tidy=None):
    """Yield (words, fed) for each program a command runs, fed being the words of the programs piped into it. Unlike segments() a comment ends with its line, only a shell's heredoc body is commands (a commit message is text), and the text run by
    `bash -c`, `cmd /c`, `powershell -Command`, `"$(...)"` is judged the same way. strip takes a program's lead words (sudo, env ...) off. tidy(text, todo) rewrites each text first; with it, text whose quotes do not balance is left out, not split roughly."""
    todo = [command]

    def heredoc(m) -> str:
        if {"source", *SHELLS} & set(_readers(m["before"], m["after"])):
            return f"{m['before']} {m['after']}\n{m['body']}"
        todo.extend(a or b for a, b in SUBST.findall(m["body"]) if not m["q"])
        return f"{m['before']} {m['after']}"

    def lexeme(m) -> str:
        text = m[0]
        if text[0] in "'\"":
            todo.extend(a or b for a, b in SUBST.findall(text) if text[0] == '"')
            return text.replace("\n", "\v")  # _split makes a newline a `;`: one inside quotes is kept for the text's own turn
        if text[0] == "#":
            return "_" if len(text) == 1 else ""
        if text[-1] == "\n":  # a continued line
            return " "
        return " ; " if text == "`" else "/" + text[1] if text[1].isalnum() else text  # C:\x\taskkill, \pkill

    for text in todo:  # grows as it is read
        words, fed = [], []
        text = tidy(text.replace("\v", "\n"), todo) if tidy else text.replace("\v", "\n")
        try:
            toks = _split(LEXEME.sub(lexeme, HEREDOC.sub(heredoc, text)), rough=not tidy)
        except ValueError:
            continue
        for tok in [*toks, ";"]:
            if not tok or tok in REDIRECTS | OTHER_REDIRECTS or not set(tok) <= set(";&|()<>{}"):
                words.append(tok)
                continue
            if tok in ("(", ")") and words and _name(words[0]) == "wmic":  # where (name='x') delete
                continue
            if words := strip(words):
                yield words, fed
                fed = [*fed, words]
                for j, w in enumerate(words[:-1] if _name(words[0]) in SHELLS else []):
                    if re.fullmatch(r"//?[ck]|-[a-z]{0,3}c|-com\w*", w.lower()):
                        todo += [t for t in (words[j + 1], shlex.join(words[j + 1 :])) if t not in todo]
            words, fed = [], [] if set(tok) & set(";&") or "||" in tok else fed


def _starts_edge(words: list[str]) -> bool:
    """Is Edge the program these words run, or what `start` or Start-Process opens (the first word that is no option; for `start` also the second, as the first may be the window's title)?"""
    name, targets, skip = _name(words[0]), [], False
    for w in map(str.lower, words[1:] if name in ("start", "start-process", "saps") else []):
        if skip:
            skip = False
        elif re.fullmatch(r"//?[a-z]+", w):
            skip = w.lstrip("/") in START_VALUED
        elif w.startswith("-"):
            skip = not START_SWITCH.fullmatch(w)
        else:
            targets.append(w)
    return name == "msedge" or any(_name(t.replace("\\", "/")) == "msedge" or t.startswith("microsoft-edge:") for t in targets[: 1 + (name == "start")])


def _kills_by_name(words: list[str], fed: list[list[str]]) -> bool:
    name, line = _name(words[0]), " ".join(words[1:]).lower()
    if name == "taskkill":
        return bool(re.search(r"(?<!\S)[/-]+(\w+/)*(im\b|fi\b(?!\W*pid\s+eq\b))", line))
    if name == "wmic":
        return bool(re.search(r"\b(win32_)?process\b.*\b(delete|terminate)\b", line)) and not (re.search(r"\bprocessid\s*=", line) and not re.search(r"\b(name|commandline|caption|description|executablepath)\b", line))
    if name in ("stop-process", "spps", "kill"):  # PowerShell takes any prefix of -Name; bash's kill -n is a signal
        flags = [w.split(":")[0] for w in line.split() if w[0] == "-" and (name != "kill" or len(w) > 4)]
        listed = any(_name(f[0]) in ("get-process", "gps", "ps", "pgrep") and not any(re.fullmatch(r"-(id?|p|-?p?pid)([:=].*)?", w.lower()) for w in f[1:]) for f in fed)
        return listed or any(len(f) > 1 and ("-name".startswith(f) or "-processname".startswith(f)) for f in flags)
    return name in ("pkill", "killall")


def check_no_kill_by_name(payload, env) -> str | None:
    for words, fed in _programs(_command(payload) or ""):
        if _starts_edge(words):
            return f"'{' '.join(words)}' starts Microsoft Edge, the browser the person at this machine may be using; use the test browser the repo's own tests start"
        if _kills_by_name(words, fed):
            return f"'{' '.join(words)}' stops processes by name or pattern, other sessions' too; stop only what you started, by its number (kill <pid>, taskkill /PID <pid>, Stop-Process -Id <pid>)"
    return None


CHECKS = {
    "no-api-key": check_no_api_key,
    "no-bare": check_no_bare,
    "stay-in-repo": check_stay_in_repo,
    "no-commit-on-main": check_no_commit_on_main,
    "trust-boundary": check_trust_boundary,
    "narrow-pytest": check_narrow_pytest,
    "no-kill-by-name": check_no_kill_by_name,
}


def decide(payload, env) -> str | None:
    return next((f"[forge guard: {rule_id}] {reason}" for rule_id, check in CHECKS.items() if (reason := check(payload, env))), None)


def main() -> int:
    try:
        payload = json.loads(sys.stdin.buffer.read().decode("utf-8"))
        reason = scratch_root() and decide(payload, os.environ)
    except Exception as exc:  # a guard that crashes must not let the call through
        reason = f"[forge guard] could not check this call ({exc!r}); blocked to be safe"
    if reason:
        sys.stderr.buffer.write((reason + "\n").encode("utf-8"))
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
