"""The network fence: with `fence = true` in forge.toml, close.fence_env puts this folder first on the PYTHONPATH of a check, a gate and the loop's Claude session, and Python runs this file before any test. A connection, datagram or name lookup to another machine then raises PermissionError "forge fence:
refused <host>" before anything leaves; 127.0.0.0/8, ::1 and localhost stay open. An audit hook does most of it: it cannot be taken out again. Two roads raise no event in time and are closed at their module: a name given to socket.connect, sendto or
bind (looked up first) and asyncio on Windows (ConnectEx and friends in _overlapped). Those two modules are kept: a test that drops them from sys.modules gets the same ones back.
The private folders: close.fence_env hands on forge.toml's `fence_private` in FORGE_FENCE_PRIVATE. Opening, truncating, listing, copying, moving, linking or connecting sqlite (ATTACH too) to anything in or under an entry raises "forge fence: refused a path in
<entry>", whatever the spelling; of an entry and an open folder (the run's worktree, the gate's folders) the deepest one that holds the path decides. With a list, a Windows share (it can be this disk) opens only in an open folder. The kit's own scripts (those beside this folder, and those of the same name in a worktree's .claude/kit) open private folders too: they are the guard hook and the board of a fenced session. What they start does not.
Limits: it stops accidents and careless code, not a determined builder. Python only. Not covered: a Python started with -I, -E or -S, on its command line or from a script's first line (py reads its #! switches), and one started with a
cleaned environment (a builder's command can clear PYTHONPATH): they never read this file and run without a fence, and no command is refused for its text. Nor are what a .pth file itself does (Python runs those before this file; a socket module one of them imported is fenced here), programs that are
not Python (Chromium, node, git, curl), ctypes, and Windows shares when no folder is private. For the private folders, nor are: a file SQLite opens by itself (its journal) or another C extension does, a file handle opened elsewhere, a hard link made
before the run, os.stat and deleting (no content is read); os.walk and glob drop the refusal and find nothing. It replaces a sitecustomize.py the environment already has. Keep this folder to this one file: any other would shadow an app's.
"""

import _socket
import os
import sys
from os.path import abspath, isfile, normcase, realpath  # kept here: a test may patch os.path

LOCAL = (bytes(4), bytes(16), bytes(15) + b"\x01")  # 0.0.0.0, :: and ::1
V4_LOOPBACK = (b"\x7f", bytes(10) + b"\xff\xff\x7f")  # 127.0.0.0/8, and the same written as IPv6

KEPT = {}  # the C modules closed below, by name


def check_import(name, file):
    """`import x` raises this event with no file before it looks in sys.modules again, so the kept module can go back; with a file, a new copy is about to be made."""
    if name in KEPT and file is None:
        sys.modules.setdefault(name, KEPT[name])
    elif file is not None and (last := name.rpartition(".")[2]) in KEPT:
        raise PermissionError(f"forge fence: refused a second {last} (it would not be fenced)")


def check_host(host, digits=False, pton=_socket.inet_pton):
    """Raise unless host is this machine. digits: any address in digits passes too (reading one sends nothing)."""
    name = bytes(host).decode("utf-8", "replace") if isinstance(host, (bytes, bytearray)) else str(host or "")
    if name.lower() in ("", "localhost", "localhost."):
        return
    for family in (_socket.AF_INET, _socket.AF_INET6):
        try:
            ip = pton(family, name.partition("%")[0])
        except (OSError, ValueError):
            continue
        if digits or ip in LOCAL or ip.startswith(V4_LOOPBACK[len(ip) == 16]):
            return
    raise PermissionError(f"forge fence: refused {name} (this run may reach only this machine)")


def check_address(address, digits=False):
    if isinstance(address, tuple) and address:  # a unix socket's address is a path
        check_host(address[0], digits)


PATHS = {"open": 1, "os.listdir": 1, "os.scandir": 1, "sqlite3.connect": 1, "os.rename": 2, "os.link": 2, "_winapi.CopyFile2": 2, "_winapi.CreateFile": 1, "os.truncate": 1}  # event: how many paths it starts with (copy2 raises only CopyFile2)
ROOTS = {}  # a folder or file, as plain() writes it: its fence_private entry, or "" for one that stays open


def plain(path):
    path = normcase(path).rstrip(os.sep)
    if path.startswith(("\\\\?\\", "\\\\.\\")):
        return "\\\\" + path[8:] if path[4:8] == "unc\\" else path[4:] if path[5:6] == ":" else path
    return path


def entry_of(path):
    """What ROOTS says of the deepest folder that holds path; None when none does."""
    while path and path not in ROOTS:
        path = path.rpartition(os.sep)[0]
    return ROOTS.get(path)


def database(name):
    """The file sqlite3.connect(name) opens, a file: URI and /C:/x taken apart as SQLite does; 0 when it opens none."""
    name = os.fsdecode(name)
    if name.startswith("file:"):
        from urllib.parse import unquote

        name = name[5:].partition("?")[0].partition("#")[0]
        name = unquote("/" + name[2:].partition("/")[2] if name.startswith("//") else name)
    name = name.partition("\0")[0]
    name = name[1:] if name.startswith(("/", "\\")) and name[2:3] == ":" else name
    return 0 if name in ("", ":memory:") else name


def check_path(path, error):
    """Any path can lead into a private folder through a junction, so each is resolved; nothing is when the list is empty."""
    if isinstance(path, int) or (path := abspath(os.fsdecode("." if path is None else path))).lower().startswith(("\\\\.\\pipe\\", "\\\\?\\pipe\\")):
        return  # a file handle, or a pipe: resolving its name would connect to it
    real = plain(realpath(path))
    entry = next((e for p in (real, plain(path)) if (e := entry_of(p)) is not None), None)  # as written too: a link in a private folder can lead out of it
    if entry is None and real.startswith("\\\\") and real[2:4] not in ("?\\", ".\\"):
        entry = f"a Windows share, which can lead into {', '.join(filter(None, ROOTS.values()))}"
    if entry:
        raise error(f"forge fence: refused a path in {entry} (fence_private in forge.toml)")


def hook(event, args):
    if ROOTS and event in PATHS:
        for path in args[: PATHS[event]]:  # an open is no PermissionError: tempfile tries another name on that, 2 billion times
            check_path(database(path) if event == "sqlite3.connect" and not isinstance(path, int) else path, OSError if event == "open" else PermissionError)
    if event in ("socket.connect", "socket.sendto", "socket.sendmsg"):
        check_address(args[1])
    elif event in ("socket.getaddrinfo", "socket.gethostbyname"):
        check_host(args[0], digits=True)
    elif event == "socket.gethostbyaddr":
        check_host(args[0])
    elif event == "socket.getnameinfo":
        check_address(args[0])
    elif event == "import":
        check_import(args[0], args[1])


def checked(method, check):
    def call(self, *args):
        check(*args)
        return method(self, *args)

    return call


def fence_names(real):
    class socket(real):
        __slots__ = ()

    for cls in real.__subclasses__():  # the one above, and socket.socket when a .pth file (coverage has one) imported socket before this file ran
        for name in ("connect", "connect_ex", "sendto", "bind"):  # the address is the last argument of all four
            setattr(cls, name, checked(getattr(cls, name), lambda *args, digits=name == "bind": check_address(args[-1] if args else None, digits)))
    _socket.socket = _socket.SocketType = socket
    if early := sys.modules.get("socket"):
        early.SocketType = socket
    KEPT["_socket"] = _socket


def fence_asyncio():
    import _overlapped

    real = _overlapped.Overlapped

    class Overlapped:  # the real type takes no subclass
        def __init__(self, *args):
            self._real = real(*args)

        def __getattr__(self, name):
            return getattr(self._real, name)

        def ConnectEx(self, handle, address):
            check_address(address)
            return self._real.ConnectEx(handle, address)

        def WSASendTo(self, handle, buf, flags, address):
            check_address(address)
            return self._real.WSASendTo(handle, buf, flags, address)

    _overlapped.Overlapped, _overlapped.WSAConnect = Overlapped, checked(_overlapped.WSAConnect, check_address)
    KEPT["_overlapped"] = _overlapped


def fence_sqlite():
    """ATTACH and VACUUM INTO raise no event: each is found in the SQL, and a connection of the fence's own works out the file it names (a ?, a || b) before it runs. One it cannot work out raises SQLite's error."""
    import _sqlite3
    import re

    names_file = re.compile(r"(?:[\s;\ufeff]|--[^\n]*\n|/\*(?:[^*]|\*(?!/))*\*/)*(?:attach\b(?:\s*database\b)?|vacuum\b.*?\binto\b)", re.I | re.S)
    statement = re.compile(r"""(?:'[^']*'|"[^"]*"|`[^`]*`|\[[^]]*]|--[^\n]*|/\*.*?(?:\*/|\Z)|[^;])++""", re.S)  # one of a trigger's body can be neither
    connect, own = _sqlite3.connect, _sqlite3.connect(":memory:", check_same_thread=False)

    def check_sql(sql, *args):
        for part in statement.findall(str(sql)) if re.search("attach|vacuum", str(sql), re.I) else ():
            if head := names_file.match(part):
                file = own.execute("select " + re.sub(r"\bas(\s*[?:@$]\w*[\s;]*)$", r",\1", part[head.end() :], flags=re.I), *args).fetchone()[0]  # `select ? as ?` is no SQL, `select ?, ?` is
                check_path(database(file if isinstance(file, (str, bytes)) else str(file or "")), PermissionError)

    Cursor = type("Cursor", (_sqlite3.Cursor,), {name: checked(getattr(_sqlite3.Cursor, name), check_sql) for name in ("execute", "executescript")})

    def cursor(self, factory=Cursor, real=_sqlite3.Connection.cursor):
        return real(self, factory)

    by_cursor = {name: lambda self, *args, name=name: getattr(cursor(self), name)(*args) for name in ("execute", "executemany", "executescript")}  # the real ones make a real cursor
    Connection = type("Connection", (_sqlite3.Connection,), {"cursor": cursor, **by_cursor})
    for module in filter(None, map(sys.modules.get, ("_sqlite3", "sqlite3", "sqlite3.dbapi2"))):
        module.Connection, module.Cursor = Connection, Cursor
        module.connect = lambda *args, **more: connect(*args, **more if len(args) > 5 else {"factory": Connection, **more})  # factory is the sixth
    KEPT["_sqlite3"] = _sqlite3


try:
    (at, _, name), kit = plain(realpath(sys.argv[0])).rpartition(os.sep), plain(realpath(__file__)).rsplit(os.sep, 2)[0]  # sys.argv[0] is "-c" or "-m" for those two
    own = name.endswith(".py") and (at == kit or isfile(kit + os.sep + name) and at.startswith(normcase(kit.rpartition(os.sep)[0] + "/worktrees/")) and at.endswith(normcase("/.claude/kit")))
    for line in filter(None, "" if own else os.environ.get("FORGE_FENCE_PRIVATE", "").split("\n")):
        entry, path = line.split("\t")
        for root in (plain(path), plain(realpath(path))):
            ROOTS[root] = entry and ROOTS.get(root, entry)
    sys.addaudithook(hook)
    fence_names(_socket.socket)
    if sys.platform == "win32":
        fence_asyncio()
    if ROOTS:
        fence_sqlite()
except Exception as exc:  # Python would print this and run on without a fence
    raise SystemExit(f"forge fence: could not start: {exc!r}") from exc
FENCED = True  # the last line: close.fenced looks for it
