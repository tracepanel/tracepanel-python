"""Sending traces to tracepanel-agent, which keeps the project's traces, finds their issues and serves the console.

The agent leaves its address in `<store dir>/agent.addr`; the first trace starts one when none answers (see start()).
A process only serializes its traces and sends them in batches. Without an agent (none for this platform, or it
couldn't start) traces aren't kept: the terminal says why once, and the process looks for one again a few seconds
later.

The wire: a hello line, `{"protocol": 1, "max_traces": 2000, "thresholds": {...}, "service": "shop", "capabilities":
[...], "console": [...], "app": {...}}` (what the app offers the console: the one place it says so; the agent alone
answers the console's `api/capabilities` from it; `app` carries the console's App tab: the app's settings,
masked, and the versions it runs on, `{"settings": {"DEBUG": "True", ...}, "versions": [{"name": "Python", "version":
"3.13.1", "kind": "runtime"}, ...]}`, and what its checks found once they ran, `"checks"` and `"migrations"`, see
tracepanel.core.appinfo), answered by `{"ok": true}` (or a refusal with its reason); then frames, a 4-byte big-endian
length and a JSON array of `Trace.to_dict()`, or an object: task events, `{"tasks": [...]}`, or what the checks found
after the hello, `{"app": {"checks": [...], "migrations": {...}}}` (an agent from before ignores either).

The agent's requests come down the same connection, a frame each, to an app whose hello said it answers them (in
`capabilities`: `explain`): `{"id": 7, "explain": {"sql": "EXPLAIN SELECT ...", "params": [...], "alias": ...}}`,
EXPLAIN asked at a console this app doesn't serve (a JavaScript app's in front of it). A thread of the connection's
reads them, each runs in a thread of its own, and its answer goes up as a frame with the same id, `{"answer": 7,
...}`, or `{"answer": 7, "error": "..."}`.
"""

import contextlib
import json
import os
import platform
import select
import socket
import struct
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import BinaryIO, NamedTuple

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

from tracepanel._agent import AGENT, find_agent_bin
from tracepanel._compat import override
from tracepanel.core import appinfo, conf, forks
from tracepanel.core.model import Trace
from tracepanel.storage import transport
from tracepanel.storage.transport import BatchWriter, Event

PROTOCOL = 1
ADDR_FILE = "agent.addr"
# Where the agent serves the console (with --serve): an app's /__tracepanel__/ sends its API calls there.
CONSOLE_FILE = "console.addr"
# The store's token, made by an agent listening beyond this machine: callers from other machines send it.
TOKEN_FILE = "agent.token"  # noqa: S105 (the file's name)
LOG_FILE = "agent.log"
# How an agent exits when another one already serves its store (it holds the store's lock): that one is waited for.
ALREADY_RUNS = 3
# What an app's processes take in turn to start the store's agent: one starts it, the others find it answering.
START_LOCK_FILE = "start.lock"
# An agent an SDK started exits after this long unused; how long the SDK waits for it to answer.
IDLE_EXIT_S = 1800
START_WAIT_S = 1.0
# How long to wait for the agent to answer.
CONNECT_TIMEOUT_S = 0.5
# A stuck agent must not hold the writer thread (and the queue behind it) for long.
SEND_TIMEOUT_S = 2.0
# Without an agent, how often to look for one again.
RETRY_S = 5.0
# The hello's answer is a line this short.
MAX_LINE = 65536
# What the reader takes from the socket at a time: a length it can't trust never sizes a buffer.
CHUNK = 65536
# How often to start an agent again: one that exited (idle, killed) is started anew, one that can't start isn't retried
# on every request.
RESTART_S = 30.0


def store_dir(config: conf.Config) -> Path:
    return conf.project_root() / config.dir


def options(config: conf.Config) -> list[str]:
    """The agent's options the settings ask for: the LLM prices file."""
    return ["--llm-prices", str(conf.project_root() / config.llm_prices)] if config.llm_prices else []


def binary() -> str | None:
    """The tracepanel-agent executable: $TRACEPANEL_AGENT_BIN, the installed one, or a sibling checkout's build."""
    if explicit := os.environ.get("TRACEPANEL_AGENT_BIN"):
        return explicit if Path(explicit).is_file() else None
    if found := find_agent_bin():
        return found
    # tracepanel-python used from its checkout (development): a tracepanel checkout next to it, its newest build.
    target = Path(__file__).resolve().parents[3].parent / "tracepanel" / "target"
    builds = [build for build in (target / "release" / AGENT, target / "debug" / AGENT) if build.is_file()]
    return str(max(builds, key=lambda build: build.stat().st_mtime)) if builds else None


def can_start(config: conf.Config) -> bool:
    """Start an agent on demand: with the "auto" setting, and never under a test runner."""
    return config.agent == "auto" and "pytest" not in sys.modules


def start(config: conf.Config) -> subprocess.Popen[bytes] | None:
    """Start the project's agent, serving the console too; its own session, so an app's restarts don't stop it.

    It exits after IDLE_EXIT_S unused. Returns the process once it answers (writes its address); None if it didn't, or
    if another process's agent answers.
    """
    executable = binary()
    if executable is None:
        return None
    directory = store_dir(config)
    directory.mkdir(parents=True, exist_ok=True)
    # An app's workers, forked together, each start one: in turn.
    with _one_at_a_time(directory / START_LOCK_FILE):
        return None if answers(address(config)) else _spawn(executable, directory, config)


def _spawn(executable: str, directory: Path, config: conf.Config) -> subprocess.Popen[bytes] | None:
    # An agent that didn't exit cleanly (killed, a reboot) leaves its addresses behind: the next one removes them, while
    # it holds the store's lock. Not here: they may be another process's agent's, starting this very moment.
    command = [
        executable,
        "--dir",
        str(directory),
        "--serve",
        "127.0.0.1:0",
        "--idle-exit",
        str(IDLE_EXIT_S),
        *options(config),
    ]
    # Its own session (process group on Windows): Ctrl-C and reloads of the app don't reach it.
    windows = sys.platform == "win32"
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    with (directory / LOG_FILE).open("ab") as log:
        process = subprocess.Popen(  # noqa: S603 (tracepanel's own agent)
            command,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=not windows,
            creationflags=flags if windows else 0,
        )
    deadline = time.monotonic() + START_WAIT_S
    while time.monotonic() < deadline:
        exited = process.poll()
        if answers(address(config)):
            if exited is not None:
                # Another process's agent got there first (one agent per store): this process sends to it.
                return None
            sys.stderr.write(f"tracepanel ▸ agent started for {directory}\n")
            return process
        if exited is not None and exited != ALREADY_RUNS:
            break
        # Started, or another process's agent is: until it answers.
        time.sleep(0.02)
    _not_started(directory)
    return None


@contextlib.contextmanager
def _one_at_a_time(path: Path) -> Iterator[None]:
    """An exclusive lock on `path` while inside: the OS lets it go if the process dies holding it.

    Without one (a file system that has none), inside anyway: the agent's own lock keeps one per store.
    """
    with path.open("a+b") as file:
        locked = _lock(file)
        try:
            yield
        finally:
            if locked:
                _unlock(file)


if sys.platform == "win32":

    def _lock(file: BinaryIO) -> bool:
        file.seek(0)
        try:
            # Tries for 10 s.
            msvcrt.locking(file.fileno(), msvcrt.LK_LOCK, 1)
        except OSError:
            return False
        return True

    def _unlock(file: BinaryIO) -> None:
        file.seek(0)
        with contextlib.suppress(OSError):
            msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK, 1)

else:

    def _lock(file: BinaryIO) -> bool:
        try:
            fcntl.flock(file, fcntl.LOCK_EX)
        except OSError:
            return False
        return True

    def _unlock(file: BinaryIO) -> None:
        # Explicitly: a child forked meanwhile holds the same lock through its copy of the file.
        with contextlib.suppress(OSError):
            fcntl.flock(file, fcntl.LOCK_UN)


def _not_started(directory: Path) -> None:
    sys.stderr.write(f"tracepanel ▸ the agent didn't start (see {directory / LOG_FILE}): traces aren't kept\n")


def unavailable(config: conf.Config) -> str:
    """Why there is no agent, and what to do: the terminal's line, the console's page."""
    if config.agent == "off":
        return "the agent is off (the `agent` setting): traces aren't kept and there is no console."
    if binary() is None:
        return (
            f"no tracepanel-agent for this platform ({sys.platform}, {platform.machine()}): traces aren't kept and "
            "there is no console. Use an agent on another machine: TRACEPANEL_AGENT=tcp:HOST:PORT."
        )
    return f"the agent isn't running (see {store_dir(config) / LOG_FILE}): traces aren't kept until it is."


class NoConsole(NamedTuple):
    """Why the console doesn't answer, and what to do: the console's 503 (console.app), in the other SDKs' words."""

    title: str
    detail: str


def no_console(config: conf.Config) -> NoConsole:
    """What keeps the project's console from answering, as far as this process can tell."""
    if config.agent == "off":
        return NoConsole(
            "Tracepanel's agent is off",
            "Tracepanel's agent is off (the agent setting, TRACEPANEL_AGENT=off): traces aren't kept and there is no "
            "console. Set it to auto to have the app start it.",
        )
    if config.agent != "auto":
        return NoConsole(
            "The console doesn't answer",
            f"No console answers at {config.console_url} (the console_url setting) for the agent at {config.agent}. "
            "Start that agent with --serve, or correct the address.",
        )
    directory = store_dir(config)
    if answers(address(config)):
        # The agent writes its console's address before its own: one that answers without a console was started so.
        return NoConsole(
            "Tracepanel's agent runs without its console",
            "The project's agent runs without its console (it was started without --serve). Stop it: the next "
            f"request starts one with its console. Store: {directory}.",
        )
    explicit = os.environ.get("TRACEPANEL_AGENT_BIN")
    if explicit and not Path(explicit).is_file():
        return NoConsole(
            "No tracepanel-agent to start",
            f"TRACEPANEL_AGENT_BIN names {explicit}, which isn't there. Set it to the tracepanel-agent binary's path.",
        )
    if binary() is None:
        return NoConsole(
            "No tracepanel-agent to start",
            f"No tracepanel-agent binary to start for this platform ({sys.platform}, {platform.machine()}): set "
            "TRACEPANEL_AGENT_BIN to the agent's path, or use an agent on another machine: "
            "TRACEPANEL_AGENT=tcp:HOST:PORT.",
        )
    return NoConsole(
        "Tracepanel's agent didn't start",
        f"Tracepanel's agent didn't start: {directory / LOG_FILE} says why. It is tried again within "
        f"{RESTART_S:.0f} seconds.",
    )


_start_lock = forks.lock()
_start_after = 0.0


def ensure_started(config: conf.Config) -> bool:
    """An agent for this store: one answering already, or one started now (every RESTART_S at most). True if one is."""
    global _start_after  # noqa: PLW0603 (one start at a time per process)
    if answers(address(config)) and console_url(config):
        return True
    if not can_start(config):
        return False
    with _start_lock:
        if time.monotonic() >= _start_after:
            _start_after = time.monotonic() + RESTART_S
            # Another process's agent may win the race (one per store): then its address is there.
            start(config)
    return answers(address(config))


def console_url(config: conf.Config) -> str | None:
    """`http://127.0.0.1:PORT/` of the agent's console, when an agent serves this store's.

    An agent named in the settings (`tcp:host.docker.internal:7701`) serves it at `console_url`.
    """
    if config.agent == "off":
        return None
    if config.agent != "auto":
        return config.console_url
    try:
        return (store_dir(config) / CONSOLE_FILE).read_text().strip() or None
    except OSError:
        return None


def address(config: conf.Config) -> str | None:
    """`unix:/path` of the agent: the `agent` setting, or with "auto" the file the agent writes."""
    if config.agent != "auto":
        return config.agent or None
    try:
        return (store_dir(config) / ADDR_FILE).read_text().strip() or None
    except OSError:
        return None


_token: tuple[conf.Config, str | None] | None = None


def token(config: conf.Config) -> str | None:
    """What an agent that takes callers from other machines asks of them, read once per configuration.

    The agent_token setting (TRACEPANEL_AGENT_TOKEN), else the store's agent.token: a store directory mounted into the
    app's container. None without either: an agent on this machine asks for none.
    """
    global _token  # noqa: PLW0603 (a process-wide cache)
    cached = _token
    if cached is not None and cached[0] is config:
        return cached[1]
    found = config.agent_token.strip() or None
    if found is None:
        try:
            found = (store_dir(config) / TOKEN_FILE).read_text().strip() or None
        except (OSError, ValueError):
            found = None
    _token = (config, found)
    return found


def authorization(config: conf.Config) -> dict[str, str]:
    """The header the agent's console asks of a caller from another machine, when there is a token to send."""
    found = token(config)
    return {"Authorization": f"Bearer {found}"} if found else {}


def answers(addr: str | None) -> bool:
    """Is an agent listening at `addr`? An address file alone may be a stopped agent's."""
    sock = _open(addr) if addr else None
    if sock is None:
        return False
    sock.close()
    return True


# What the app answers at its own console, under its prefix (EXPLAIN, Django's user switching), each with its check;
# the console integrations offer them (tracepanel.console.app), the hello tells the agent which hold.
CONSOLE: dict[str, Callable[[], bool]] = {}


def offer(name: str, check: Callable[[], bool]) -> None:
    """Say in the hello that the app's console answers `name` (`explain`, `users`) while `check()` holds."""
    CONSOLE[name] = check


# What the integrations send the agent beyond traces (`live_tasks`: Celery's task events), as they say on install.
SENDS: set[str] = set()


def sends(name: str) -> None:
    """Say in the hello that this app sends `name` (`live_tasks`)."""
    SENDS.add(name)


# What the app answers when the agent asks down its connection (`explain`), as the integrations say on install: the
# request's body in, the answer's out. Each one runs in a thread of its own, off the writer's and the app's.
Answerer = Callable[[dict[str, object]], dict[str, object]]
ANSWERS: dict[str, Answerer] = {}


def answer(name: str, answerer: Answerer) -> None:
    """Say in the hello that the app answers `name` (`explain`) down its connection, with `answerer`."""
    ANSWERS[name] = answerer


def capabilities(config: conf.Config) -> list[str]:
    """What this app's traces hold beyond the usual, and what it sends besides them.

    A profile when one is asked for, with its memory too (`profile_memory`), and whether the settings profile every
    trace (`profile_all`) with its memory (`profile_memory_all`): the console's Profile button shows them on. The
    request's details; task events (`live_tasks`); what the app answers when the agent asks (`explain`).
    """
    offered = (
        ("profile", config.profile_enabled),
        ("profile_all", config.profile_enabled and config.profile),
        ("profile_memory", config.profile_enabled),
        ("profile_memory_all", config.profile_enabled and config.profile_memory),
        ("request", config.capture_request),
    )
    own = [name for name, on in offered if on]
    return own + sorted(SENDS | ANSWERS.keys())


def console_offers() -> list[str]:
    """What the app answers at its own console now, of what was offered."""
    return [name for name, check in CONSOLE.items() if check()]


def thresholds(config: conf.Config) -> dict[str, object]:
    """The limits the agent finds this project's issues with, as the hello sends them."""
    limits: dict[str, object] = {
        "n_plus_one": config.n_plus_one_threshold,
        "n_plus_one_min_ms": config.n_plus_one_min_ms,
        "slow_sql_ms": config.slow_sql_ms,
        "slow_http_ms": config.slow_http_ms,
        "long_transaction_ms": config.long_transaction_ms,
    }
    # The limits for one database, by its db.system: agents before 0.9.4 ignore them.
    if config.slow_sql_ms_by_db:
        limits["slow_sql_ms_by_db"] = dict(config.slow_sql_ms_by_db)
    if config.long_transaction_ms_by_db:
        limits["long_transaction_ms_by_db"] = dict(config.long_transaction_ms_by_db)
    return limits


def connect(  # noqa: PLR0913 (the hello's fields)
    addr: str,
    max_traces: int,
    thresholds: dict[str, object] | None = None,
    can: list[str] | None = None,
    *,
    console: list[str] | None = None,
    service: str = "",
    app: dict[str, object] | None = None,
    token: str | None = None,
) -> socket.socket | None:
    """A connection the agent accepted, or None; `can` and `console` list what the app offers the console.

    `token`: what an agent listening beyond this machine asks of callers from other machines (an older one ignores it).
    """
    sock = _open(addr)
    if sock is None:
        return None
    try:
        # The agent finds the issues, with this project's limits.
        hello = {
            "protocol": PROTOCOL,
            "max_traces": max_traces,
            **({"thresholds": thresholds} if thresholds else {}),
            **({"service": service} if service else {}),
            **({"capabilities": can} if can else {}),
            **({"console": console} if console else {}),
            **({"app": app} if app else {}),
            **({"token": token} if token else {}),
        }
        sock.sendall(json.dumps(hello).encode() + b"\n")
        accepted = json.loads(_line(sock) or b"{}")
    except (OSError, ValueError):
        sock.close()
        return None
    if not isinstance(accepted, dict) or accepted.get("ok") is not True:
        sock.close()
        if isinstance(accepted, dict) and isinstance(error := accepted.get("error"), str) and error:
            _refused(addr, error)
        return None
    REFUSED.pop(addr, None)
    sock.settimeout(SEND_TIMEOUT_S)
    return sock


# The agents that refused this process's hello, by address: why. Said once for each address and reason.
REFUSED: dict[str, str] = {}
_said: set[tuple[str, str]] = set()


def _refused(addr: str, error: str) -> None:
    REFUSED[addr] = error
    if (addr, error) not in _said:
        _said.add((addr, error))
        sys.stderr.write(f"tracepanel ▸ the agent at {addr} refused the traces: {error}\n")


def _line(sock: socket.socket) -> bytes:
    """The hello's answer, a byte at a time: what comes after it is the agent's first request, the reader's."""
    line = bytearray()
    while not line.endswith(b"\n") and len(line) < MAX_LINE:
        byte = sock.recv(1)
        if not byte:
            break
        line += byte
    return bytes(line)


def _receive(sock: socket.socket, size: int, current: Callable[[], bool]) -> bytes | None:
    """`size` bytes from the agent; None once the connection is closed, or no longer the one in use (`current`)."""
    data = bytearray()
    while len(data) < size:
        try:
            chunk = sock.recv(min(size - len(data), CHUNK))
        except TimeoutError:
            # Nothing asked for a while: the socket's timeout is the writer's.
            if current():
                continue
            return None
        except OSError:
            return None
        if not chunk:
            return None
        data += chunk
    return bytes(data)


def _open(addr: str) -> socket.socket | None:
    """A connection to `unix:/path` or `tcp:host:port` (Windows; an agent outside the app's container)."""
    try:
        if addr.startswith("tcp:"):
            host, _, port = addr.removeprefix("tcp:").rpartition(":")
            sock = socket.create_connection((host.strip("[]"), int(port)), timeout=CONNECT_TIMEOUT_S)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            return sock
        if addr.startswith("unix:") and hasattr(socket, "AF_UNIX"):
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(CONNECT_TIMEOUT_S)
            try:
                sock.connect(addr.removeprefix("unix:"))
            except OSError:
                sock.close()
                raise
            return sock
    except (OSError, ValueError):
        return None
    return None


def _closed(sock: socket.socket) -> bool:
    """Whether the agent closed this connection: it sends nothing unasked, so anything to read is its end.

    Unless the app answers its requests: then the connection's reader reads, and sees the end (AgentWriter._read).
    """
    try:
        nothing: list[socket.socket] = []
        readable, _, _ = select.select([sock], nothing, nothing, 0)
        return bool(readable) and sock.recv(1, socket.MSG_PEEK) == b""
    except (OSError, ValueError):
        return True


class AgentWriter(BatchWriter):
    """Batches to the agent while it answers; without one, the batches are dropped (and counted)."""

    def __init__(self, config: conf.Config) -> None:
        self.config = config
        self.sent = 0
        self._sock: socket.socket | None = None
        # The connection a thread reads the agent's requests from (the app answers some, ANSWERS).
        self._reading: socket.socket | None = None
        self._retry_at = 0.0
        self._warned = False
        # The writer thread sends; a console asking what the app offers connects first (connected()). Free in a forked
        # child even if the parent's writer held it as the process forked (sending, starting the agent).
        self._lock = forks.lock()
        super().__init__()

    @override
    def _start(self) -> None:
        # After a fork the child makes its own connection, with its own hello: the parent's socket is the parent's.
        # The child's copy of it is closed (the parent's connection stays open), so no frame of the child's can go
        # into the parent's stream, between two of its frames. Closed only, not shut down: that would end the parent's.
        # Its reader stays the parent's: a forked child has no thread but the one that forked.
        inherited, self._sock, self._reading = getattr(self, "_sock", None), None, None
        if inherited is not None:
            with contextlib.suppress(OSError):
                inherited.close()
        self._retry_at = 0.0
        super()._start()

    def connected(self) -> bool:
        """Connect now if not yet (so the agent knows what this app offers the console); whether it is connected."""
        with self._lock:
            self._connect()
            return self._sock is not None

    def _connect(self) -> None:
        if self._sock is not None and self._reading is not self._sock and _closed(self._sock):
            # The agent went (a restart, a rebuild): a write would still go into this socket and be lost, unseen.
            self._drop()
            self._retry_at = 0.0
        if self._sock is not None or time.monotonic() < self._retry_at:
            return
        limits = thresholds(self.config)
        can, console = capabilities(self.config), console_offers()
        app = appinfo.describe(self.config)

        def hello(addr: str) -> socket.socket | None:
            return connect(
                addr,
                self.config.max_traces,
                limits,
                can,
                console=console,
                service=self.config.service,
                app=app,
                token=token(self.config),
            )

        addr = address(self.config)
        self._sock = hello(addr) if addr else None
        if self._sock is None and addr not in REFUSED and ensure_started(self.config):
            # No agent yet: one was started (once per process; a second one per store exits by itself). Not after a
            # refusal: an agent answered, and asks the same of the next hello.
            addr = address(self.config)
            self._sock = hello(addr) if addr else None
        if self._sock is None:
            self._retry_at = time.monotonic() + RETRY_S
        elif ANSWERS:
            # The hello said what the app answers: the agent may ask from now on.
            self._reading = self._sock
            threading.Thread(
                target=self._read, args=(self._sock,), name="tracepanel-agent-requests", daemon=True
            ).start()

    def _drop(self) -> None:
        """Close the connection; its reader, waiting for a request, sees the end."""
        if self._sock is None:
            return
        with contextlib.suppress(OSError):
            self._sock.shutdown(socket.SHUT_RDWR)
        self._sock.close()
        self._sock = None

    def _read(self, sock: socket.socket) -> None:
        """The agent's requests down this connection, each answered in a thread of its own, until it closes."""

        def current() -> bool:
            return self._sock is sock

        while (head := _receive(sock, 4, current)) is not None:
            body = _receive(sock, struct.unpack(">I", head)[0], current)
            if body is None:
                break
            try:
                request = json.loads(body)
            except ValueError:
                # A request this SDK can't read: the agent times it out.
                continue
            if isinstance(request, dict):
                threading.Thread(
                    target=self._answer, args=(sock, request), name="tracepanel-agent-answer", daemon=True
                ).start()
        with self._lock:
            if self._sock is sock:
                # The agent went: the next write connects again, to the agent there is then.
                self._drop()
                self._retry_at = 0.0

    def _answer(self, sock: socket.socket, request: dict[str, object]) -> None:
        """A request run by what answers it, and its answer sent up the connection it came down."""
        name = next((name for name in ANSWERS if name in request), None)
        if name is None:
            return
        body = request[name]
        try:
            if not isinstance(body, dict):
                msg = f"The agent's {name} request isn't an object."
                raise TypeError(msg)  # noqa: TRY301 (answered as any other failure)
            reply = ANSWERS[name](body)
        except Exception as exc:  # noqa: BLE001 (the agent hears what went wrong instead of waiting)
            reply = {"error": str(exc) or type(exc).__name__}
        with self._lock:
            # A connection made since (the agent restarted) never heard the request.
            if self._sock is sock:
                self._send_frame({**reply, "answer": request.get("id")})

    @override
    def write(self, batch: list[Trace]) -> None:
        with self._lock:
            self._send(batch)

    @override
    def write_events(self, events: list[Event]) -> None:
        # Not counted with the traces, sent or dropped: without an agent there is nothing to show them anyway.
        with self._lock:
            self._frame({"tasks": events})

    def tell(self, found: dict[str, object]) -> None:
        """What the app's checks found, told to the agent connected now; one connected later hears it in the hello."""
        with self._lock:
            if self._sock is not None:
                self._frame({"app": found})

    def _send(self, batch: list[Trace]) -> None:
        if self._frame([trace.to_dict() for trace in batch]):
            self.sent += len(batch)
            self._warned = False
            return
        self.dropped += len(batch)
        # "off" is the user's choice: nothing to say about it. An agent that refused the hello said why (_refused).
        if not self._warned and self.config.agent != "off":
            self._warned = True
            if address(self.config) not in REFUSED:
                sys.stderr.write(f"tracepanel ▸ {unavailable(self.config)}\n")

    def _frame(self, payload: object) -> bool:
        """One frame to the agent, connecting first if need be; whether it went."""
        self._connect()
        return self._send_frame(payload)

    def _send_frame(self, payload: object) -> bool:
        """One frame on the connection there is; whether it went."""
        if self._sock is None:
            return False
        data = json.dumps(payload, separators=(",", ":")).encode()
        try:
            self._sock.sendall(struct.pack(">I", len(data)) + data)
        except OSError:
            # The agent went away: this frame is lost; the next ones go to it once it is back.
            self._drop()
            self._retry_at = time.monotonic() + RETRY_S
            return False
        return True


def _checked(found: dict[str, object]) -> None:
    tell = getattr(transport.get_writer(), "tell", None)
    if callable(tell):
        tell(found)


appinfo.when_checked(_checked)
