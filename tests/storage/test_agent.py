"""Sending traces to tracepanel-agent: over a unix socket or TCP, and what happens without one.

The agent under test is the one uv built from ../tracepanel (or $TRACEPANEL_AGENT_BIN).
"""

import dataclasses
import http.server
import json
import platform
import signal
import socket
import struct
import subprocess
import threading
import time
from collections.abc import Iterator
from importlib import metadata
from pathlib import Path
from typing import Any, ClassVar

import django
import pytest
import yaml
from dirty_equals import IsList, IsPartialDict, IsPositiveInt, IsStr
from django.conf import settings as django_settings
from django.contrib.auth.models import User
from django.test import Client
from pytest_django.fixtures import Settings

from tests.agentstore import AGENT_SCHEMAS, AgentStore, newer
from tests.tasklive import Recorder, use_writer
from tracepanel._compat import override
from tracepanel.console import proxy
from tracepanel.core import appinfo, conf, runtime
from tracepanel.core.context import record_span, start_trace
from tracepanel.core.model import Attrs, Trace
from tracepanel.storage import agent, transport
from tracepanel.storage.transport import set_writer

pytestmark = pytest.mark.django_db


def requests(count: int) -> list[Trace]:
    made = []
    for index in range(count):
        with start_trace("http", f"GET /{index}/") as trace:
            record_span("sql", "SELECT t", start=trace.start, duration=10, attrs={"db.fingerprint": "SELECT 1"})
        made.append(trace)
    return made


@pytest.mark.parametrize("listen", ["unix", "tcp:127.0.0.1:0"])
def test_the_sdk_sends_its_traces_to_the_agent(tmp_path: Path, listen: str) -> None:
    # TCP: Windows has no unix sockets; an app in a container reaches the agent on its host.
    store = AgentStore.start(tmp_path / ".tracepanel", "--listen", listen)
    sent = requests(3)
    writer = agent.AgentWriter(dataclasses.replace(conf.get_config(), agent=store.address))
    for trace in sent:
        writer.submit(trace)
    writer.flush()
    store.wait_for(sent[-1].id)

    assert store.address.startswith("unix:" if listen == "unix" else "tcp:127.0.0.1:")

    assert (writer.sent, writer.dropped) == (3, 0)
    assert sorted(str(row["name"]) for row in store.list_traces()) == ["GET /0/", "GET /1/", "GET /2/"]

    # Stopped, it leaves no address behind: SDKs don't send to a socket nobody listens on.
    store.process.send_signal(signal.SIGTERM)
    store.process.wait(timeout=10)
    assert not (store.directory / agent.ADDR_FILE).exists()


def test_without_an_agent_traces_are_dropped_and_the_terminal_says_why_once(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    writer = agent.AgentWriter(dataclasses.replace(conf.get_config(), agent=f"unix:{tmp_path}/nobody.sock"))
    for trace in requests(2):
        writer.submit(trace)
        writer.flush()

    assert (writer.sent, writer.dropped) == (0, 2)

    assert capsys.readouterr().err == IsStr(regex=r"tracepanel ▸ the agent isn't running \(see .*agent\.log\).*\n")


def test_the_agent_refuses_another_protocol(store: AgentStore, monkeypatch: pytest.MonkeyPatch) -> None:
    assert agent.connect(store.address, 100) is not None

    monkeypatch.setattr(agent, "PROTOCOL", 0)
    assert agent.connect(store.address, 100) is None


def test_a_second_agent_on_a_store_is_refused(store: AgentStore) -> None:
    with pytest.raises(RuntimeError, match="an agent already runs for"):
        AgentStore.start(store.directory)


def test_the_apps_console_is_the_agents(store: AgentStore, client: Client, users: list[User]) -> None:
    (trace,) = requests(1)
    store.write([trace])

    page = client.get("/__tracepanel__/")
    widget = client.get("/__tracepanel__/widget.min.js")
    api = client.get(f"/__tracepanel__/api/traces/{trace.id}")

    assert (page.status_code, b"<html" in page.content.lower()) == (200, True)
    assert (widget.status_code, widget["Cache-Control"]) == (200, "no-cache")
    assert (api.status_code, api.json()["name"]) == (200, "GET /0/")

    # What only the app can do stays in the app.
    assert client.get("/__tracepanel__/api/users/me").status_code == 200

    # The agent gone: the console says why instead of an empty page.
    store.stop()
    assert client.get(f"/__tracepanel__/api/traces/{trace.id}").status_code == 503


def test_a_writer_set_while_the_first_one_is_made_is_the_one_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    # A worker's heartbeat thread makes the process's writer while a test sets its own: the test's stays.
    monkeypatch.setattr(transport, "_writer", None)
    making, made = threading.Event(), threading.Event()
    settings = conf.get_config()

    def slow_config() -> conf.Config:
        making.set()
        made.wait(5)
        return settings

    monkeypatch.setattr(conf, "get_config", slow_config)
    first = threading.Thread(target=transport.get_writer)
    first.start()
    making.wait(5)
    collector = Recorder()
    setting = threading.Thread(target=set_writer, args=(collector,))
    setting.start()
    made.set()
    first.join(5)
    setting.join(5)

    assert transport.get_writer() is collector


def test_a_trace_still_on_its_way_is_waited_for(store: AgentStore, client: Client) -> None:
    # The widget asks for its page's issues as soon as the page loads: the trace may still be in this process's queue.
    writer = agent.AgentWriter(store.config())
    set_writer(writer)
    try:
        first, second = requests(2)
        writer.submit(first)
        writer.submit(second)
        rows = client.get("/__tracepanel__/api/traces", {"ids": f"{first.id},{second.id}"}).json()["traces"]
        single = client.get(f"/__tracepanel__/api/traces/{second.id}")
    finally:
        set_writer(None)

    assert sorted(row["id"] for row in rows) == sorted([first.id, second.id])
    assert (single.status_code, single.json()["id"]) == (200, second.id)

    # Not a trace on its way: an empty group's summary answers at once.
    started = time.monotonic()
    assert client.get("/__tracepanel__/api/traces/summary", {"q": "route:/nowhere/"}).status_code == 404
    assert time.monotonic() - started < proxy.TRACE_WAIT_S


def test_an_agent_that_died_is_started_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Killed, it left its addresses behind: nobody answers there, so the app starts a new agent.
    directory = tmp_path / ".tracepanel"
    directory.mkdir()
    (directory / agent.ADDR_FILE).write_text(f"unix:{tmp_path}/gone.sock\n")
    (directory / agent.CONSOLE_FILE).write_text("http://127.0.0.1:9/\n")
    config = dataclasses.replace(conf.get_config(), agent="auto", dir=str(directory))
    started: list[subprocess.Popen[bytes]] = []
    start = agent.start

    def recorded(config: conf.Config) -> subprocess.Popen[bytes] | None:
        if (process := start(config)) is not None:
            started.append(process)
        return process

    monkeypatch.setattr(agent, "can_start", lambda _config: True)  # pyrefly: ignore[implicit-any-lambda]
    monkeypatch.setattr(agent, "_start_after", 0.0)
    monkeypatch.setattr(agent, "start", recorded)

    assert agent.ensure_started(config) is True

    try:
        assert (agent.answers(agent.address(config)), agent.console_url(config)) == (
            True,
            IsStr(regex=r"http://127\.0\.0\.1:\d+/"),
        )
        assert agent.console_url(config) != "http://127.0.0.1:9/"

        assert capsys.readouterr().err == f"tracepanel ▸ agent started for {directory}\n"
    finally:
        for process in started:
            process.terminate()
            process.wait(timeout=10)


def test_processes_starting_the_agent_together_start_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # An app's workers, forked together, each start the store's agent: one does, the others find it answering.
    directory = tmp_path / ".tracepanel"
    config = dataclasses.replace(conf.get_config(), agent="auto", dir=str(directory))
    spawned: list[subprocess.Popen[bytes] | None] = []
    spawn = agent._spawn  # noqa: SLF001 (what start() does once no agent answers)

    def recorded(executable: str, directory: Path, config: conf.Config) -> subprocess.Popen[bytes] | None:
        spawned.append(process := spawn(executable, directory, config))
        return process

    monkeypatch.setattr(agent, "_spawn", recorded)
    workers = 8
    barrier = threading.Barrier(workers)
    started: list[subprocess.Popen[bytes] | None] = []

    def worker() -> None:
        barrier.wait()
        started.append(agent.start(config))

    threads = [threading.Thread(target=worker) for _ in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    try:
        (process,) = spawned
        assert [process for process in started if process is not None] == [process]
        assert process is not None
        assert process.poll() is None

        assert (agent.answers(agent.address(config)), agent.console_url(config)) == (
            True,
            IsStr(regex=r"http://127\.0\.0\.1:\d+/"),
        )

        assert capsys.readouterr().err == f"tracepanel ▸ agent started for {directory}\n"
    finally:
        for process in spawned:
            if process is not None:
                process.terminate()
                process.wait(timeout=10)


def test_the_agent_started_estimates_llm_costs_with_the_prices_file_of_the_settings(tmp_path: Path) -> None:
    directory = tmp_path / ".tracepanel"
    prices = tmp_path / "prices.json"
    prices.write_text(json.dumps({"models": {"house-model": {"input": 1.0, "output": 2.0}}}))
    config = dataclasses.replace(conf.get_config(), agent="auto", dir=str(directory), llm_prices=str(prices))
    process = agent.start(config)
    assert process is not None
    try:
        store = AgentStore(directory, process, str(agent.address(config)), str(agent.console_url(config)))
        with start_trace("http", "POST /ask") as trace:
            attrs: Attrs = {
                "gen_ai.provider.name": "openai",
                "gen_ai.operation.name": "chat",
                "gen_ai.request.model": "house-model",
                "gen_ai.usage.input_tokens": 1000,
                "gen_ai.usage.output_tokens": 500,
            }
            record_span("llm", "chat house-model", start=trace.start, duration=10, attrs=attrs)
        store.write([trace])

        [call] = store.list_calls("llm")
        # A million input tokens cost a dollar, a million output tokens two: a thousandth each. Of how many, with the
        # Slower than filter on: an agent after 0.9.4.
        assert call == newer(
            {
                "key": IsStr(),
                "system": "llm",
                "family": "llm",
                "target": "openai",
                "op": "chat",
                "template": "house-model",
                "name": "chat house-model",
                "calls": 1,
                "traces": 1,
                "errors": 0,
                "total": 10,
                "slowest": 10,
                "p95": 10,
                "last_seen": IsPositiveInt,
                "most_per_trace": 1,
                "origin": None,
                "sample_trace": trace.id,
                "sample_span": trace.spans[-1].id,
                "statement": None,
                "vendor": None,
                "hits": None,
                "misses": None,
                "via": None,
                "tokens_in": 1000,
                "tokens_out": 500,
                "cost": 0.002,
            },
            call,
            {"all_calls": None},
        )
    finally:
        process.terminate()
        process.wait(timeout=10)


def test_the_first_trace_after_the_agent_restarted_reaches_the_new_one(tmp_path: Path) -> None:
    directory = tmp_path / ".tracepanel"
    first = AgentStore.start(directory)
    config = dataclasses.replace(conf.get_config(), agent="auto", dir=str(directory))
    writer = agent.AgentWriter(config)
    before, after = requests(2)
    writer.submit(before)
    writer.flush()
    first.wait_for(before.id)
    # The agent goes (a rebuild, a restart): the writer's connection to it is still open on this side.
    first.stop()
    second = AgentStore.start(directory)
    try:
        writer.submit(after)
        writer.flush()

        second.wait_for(after.id)
    finally:
        second.stop()


def _hello(tmp_path: Path, config: conf.Config) -> dict[str, object]:
    """The hello an app's writer sends, as an agent listening at a socket of the test's reads it."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    heard: list[bytes] = []

    def answer() -> None:
        connection, _ = listener.accept()
        with connection:
            heard.append(connection.makefile("rb").readline())
            connection.sendall(b'{"ok": true}\n')

    thread = threading.Thread(target=answer)
    thread.start()
    host, port = listener.getsockname()
    writer = agent.AgentWriter(dataclasses.replace(config, agent=f"tcp:{host}:{port}", dir=str(tmp_path)))
    writer.submit(requests(1)[0])
    writer.flush()
    thread.join(5)
    listener.close()
    return json.loads(heard[0])


def test_the_hello_says_what_the_app_offers_the_console(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # EXPLAIN answered at the app's console; switching users offered, but off here.
    monkeypatch.setattr(agent, "CONSOLE", {"explain": lambda: True, "users": lambda: False})
    # Celery's task events.
    monkeypatch.setattr(agent, "SENDS", {"live_tasks"})
    # EXPLAIN answered down the connection too, when the agent asks for a console the app doesn't serve.
    answers: dict[str, agent.Answerer] = {"explain": lambda _request: {}}
    monkeypatch.setattr(agent, "ANSWERS", answers)
    config = dataclasses.replace(conf.get_config(), capture_request=True, profile_enabled=True, service="shop")

    hello = _hello(tmp_path, config)

    assert hello == IsPartialDict(
        {
            "protocol": agent.PROTOCOL,
            "service": "shop",
            "capabilities": ["profile", "profile_memory", "request", "explain", "live_tasks"],
            "console": ["explain"],
        }
    )


def test_the_hello_carries_the_limits_per_database(tmp_path: Path) -> None:
    config = dataclasses.replace(
        conf.get_config(),
        slow_sql_ms=50,
        slow_sql_ms_by_db={"snowflake": 3000, "postgresql": 20},
        long_transaction_ms_by_db={"snowflake": 20000},
    )

    hello = _hello(tmp_path, config)

    assert hello["thresholds"] == {
        "n_plus_one": config.n_plus_one_threshold,
        "n_plus_one_min_ms": config.n_plus_one_min_ms,
        "slow_sql_ms": 50,
        "slow_http_ms": config.slow_http_ms,
        "long_transaction_ms": config.long_transaction_ms,
        "slow_sql_ms_by_db": {"snowflake": 3000, "postgresql": 20},
        "long_transaction_ms_by_db": {"snowflake": 20000},
    }


def test_without_limits_per_database_the_hello_has_none(tmp_path: Path) -> None:
    config = dataclasses.replace(conf.get_config(), slow_sql_ms_by_db={}, long_transaction_ms_by_db={})

    hello = _hello(tmp_path, config)

    assert hello["thresholds"] == {
        "n_plus_one": config.n_plus_one_threshold,
        "n_plus_one_min_ms": config.n_plus_one_min_ms,
        "slow_sql_ms": config.slow_sql_ms,
        "slow_http_ms": config.slow_http_ms,
        "long_transaction_ms": config.long_transaction_ms,
    }


def test_an_app_that_offers_nothing_says_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent, "CONSOLE", {})
    monkeypatch.setattr(agent, "SENDS", set())
    monkeypatch.setattr(agent, "ANSWERS", {})
    config = dataclasses.replace(conf.get_config(), capture_request=False, profile_enabled=False)

    hello = _hello(tmp_path, config)

    assert "capabilities" not in hello
    assert "console" not in hello


def test_the_hello_carries_the_token_of_the_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # An app in a container, the agent on the host listening beyond it: the store's token, handed in by compose.
    monkeypatch.setenv("TRACEPANEL_AGENT_TOKEN", " from-the-environment\n")
    (tmp_path / agent.TOKEN_FILE).write_text("from-the-file\n")

    hello = _hello(tmp_path, conf.get_config())

    assert hello == IsPartialDict({"protocol": agent.PROTOCOL, "token": "from-the-environment"})


def test_the_hello_carries_the_token_of_the_store(tmp_path: Path) -> None:
    # The store's directory mounted into the app's container: the agent made its token there.
    (tmp_path / agent.TOKEN_FILE).write_text("from-the-file\n")

    hello = _hello(tmp_path, conf.get_config())

    assert hello == IsPartialDict({"protocol": agent.PROTOCOL, "token": "from-the-file"})


def test_without_a_token_the_hello_has_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRACEPANEL_AGENT_TOKEN", "  ")

    hello = _hello(tmp_path, conf.get_config())

    assert "token" not in hello


def test_an_agent_that_refuses_the_hello_is_named_with_its_reason_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    reason = "a caller from another machine sends the store's token: set TRACEPANEL_AGENT_TOKEN"
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(8)
    hellos: list[dict[str, object]] = []

    def refuse() -> None:
        while True:
            try:
                connection, _ = listener.accept()
            except OSError:
                return
            with connection:
                line = connection.makefile("rb").readline()
                if line:
                    hellos.append(json.loads(line))
                    connection.sendall(json.dumps({"ok": False, "error": reason}).encode() + b"\n")

    thread = threading.Thread(target=refuse, daemon=True)
    thread.start()
    host, port = listener.getsockname()
    monkeypatch.setattr(agent, "REFUSED", {})
    monkeypatch.setattr(agent, "_said", set())
    # Each write tries again at once, as it would after RETRY_S.
    monkeypatch.setattr(agent, "RETRY_S", 0.0)
    writer = agent.AgentWriter(dataclasses.replace(conf.get_config(), agent=f"tcp:{host}:{port}", dir=str(tmp_path)))
    for trace in requests(3):
        writer.submit(trace)
        writer.flush()
    listener.close()
    thread.join(5)

    assert (writer.sent, writer.dropped) == (0, 3)
    assert len(hellos) == 3
    assert "token" not in hellos[0]

    # Not "the agent isn't running": it runs, and said why it took nothing.
    assert capsys.readouterr().err == f"tracepanel ▸ the agent at tcp:{host}:{port} refused the traces: {reason}\n"


class _Console(http.server.BaseHTTPRequestHandler):
    """An agent's console that answers every GET, keeping the headers it was asked with."""

    asked: ClassVar[list[dict[str, str]]] = []

    def do_GET(self) -> None:
        self.asked.append(dict(self.headers.items()))
        body = b'{"traces": 0}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    @override
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002, ANN401 (http.server's signature)
        pass


@pytest.fixture
def agent_elsewhere(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[dict[str, str]]]:
    """An agent named in the settings, with its console at console_url: the headers the console was asked with."""
    asked: list[dict[str, str]] = []
    monkeypatch.setattr(_Console, "asked", asked)
    intake = socket.create_server(("127.0.0.1", 0))
    console = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Console)
    serving = threading.Thread(target=console.serve_forever, daemon=True)
    serving.start()
    monkeypatch.setenv("TRACEPANEL_AGENT", f"tcp:127.0.0.1:{intake.getsockname()[1]}")
    monkeypatch.setenv("TRACEPANEL_CONSOLE_URL", f"http://127.0.0.1:{console.server_address[1]}/")
    conf.reset()
    yield asked
    console.shutdown()
    console.server_close()
    intake.close()


def test_the_apps_console_sends_the_agents_token_never_the_browsers(
    agent_elsewhere: list[dict[str, str]], monkeypatch: pytest.MonkeyPatch, client: Client
) -> None:
    monkeypatch.setenv("TRACEPANEL_AGENT_TOKEN", "the-stores-token")
    conf.reset()

    response = client.get(
        "/__tracepanel__/api/counts", headers={"Authorization": "Basic YnJvd3Nlcg==", "Cookie": "sessionid=browser"}
    )

    assert (response.status_code, response.json()) == (200, {"traces": 0})
    assert agent_elsewhere == [
        IsPartialDict({"Authorization": "Bearer the-stores-token", "Tracepanel-Console": conf.get_config().service})
    ]
    assert "Cookie" not in agent_elsewhere[0]


def test_without_a_token_the_apps_console_sends_none(agent_elsewhere: list[dict[str, str]], client: Client) -> None:
    response = client.get("/__tracepanel__/api/counts", headers={"Authorization": "Basic YnJvd3Nlcg=="})

    assert response.status_code == 200
    assert agent_elsewhere == [IsPartialDict({"Tracepanel-Console": conf.get_config().service})]
    assert "Authorization" not in agent_elsewhere[0]


@pytest.fixture
def django_app(monkeypatch: pytest.MonkeyPatch) -> None:
    """This process as a Django app: another framework's tests may have set up theirs."""
    monkeypatch.setattr(runtime, "_framework", None)
    monkeypatch.setattr(runtime, "_named", None)
    runtime.set_framework("Django")


def test_the_hello_reads_the_settings_without_djangos_cache(
    tmp_path: Path, django_app: None, settings: Settings
) -> None:
    # The writer's thread says hello. A value django.conf.settings kept from there, read as a test's override began,
    # would be the value from before it, in the test's own thread too.
    settings.EMAIL_HOST = "mail.example.com"
    hello = _hello(tmp_path, conf.get_config())
    app = hello["app"]
    assert isinstance(app, dict)

    assert app["settings"]["EMAIL_HOST"] == '"mail.example.com"'
    assert vars(django_settings).keys() & {"EMAIL_HOST", "SECRET_KEY", "PASSWORD_HASHERS"} == set()


def test_the_hello_carries_the_apps_settings_masked_and_its_versions(tmp_path: Path, django_app: None) -> None:
    hello = _hello(tmp_path, conf.get_config())
    app = hello["app"]
    assert isinstance(app, dict)

    assert app["settings"] == IsPartialDict(
        {
            "DEBUG": "True",
            "SECRET_KEY": "********",
            "ROOT_URLCONF": '"tests.project.urls"',
            "INSTALLED_APPS": IsStr(regex=r'\["django.contrib.auth", .*"tracepanel.django".*\]'),
            "DATABASES": IsStr(regex=r'\{"analytics": \{.*"default": \{.*\}\}'),
            "PASSWORD_HASHERS": IsStr(regex=r'\["django.contrib.auth.hashers.PBKDF2PasswordHasher", .*\]'),
        }
    )
    assert all(name.isupper() for name in app["settings"])
    assert list(app["settings"]) == sorted(app["settings"])

    assert app["versions"] == IsList(
        {"name": "Python", "version": platform.python_version(), "kind": "runtime"},
        {"name": "Django", "version": django.get_version(), "kind": "framework"},
        {"name": "tracepanel", "version": metadata.version("tracepanel"), "kind": "package"},
        check_order=False,
        length=...,
    )
    assert app["versions"][:2] == [
        {"name": "Python", "version": platform.python_version(), "kind": "runtime"},
        {"name": "Django", "version": django.get_version(), "kind": "framework"},
    ]
    packages = app["versions"][2:]
    assert [package["name"].lower() for package in packages] == sorted(package["name"].lower() for package in packages)
    assert {package["kind"] for package in packages} == {"package"}
    assert "django" not in {package["name"].lower() for package in packages}


def test_with_capture_settings_off_the_hello_carries_the_versions_only(tmp_path: Path, django_app: None) -> None:
    config = dataclasses.replace(conf.get_config(), capture_settings=False)

    hello = _hello(tmp_path, config)

    assert hello["app"] == {"versions": IsList(IsPartialDict({"kind": "runtime"}), length=...)}


def test_the_agent_serves_what_the_hello_said_of_the_app(store: AgentStore, django_app: None) -> None:
    if "/app" not in yaml.safe_load((AGENT_SCHEMAS / "openapi.yaml").read_text())["paths"]:
        pytest.skip("the released agent doesn't serve api/app: a newer one does")
    config = dataclasses.replace(store.config(), service="shop")
    writer = agent.AgentWriter(config)

    assert writer.connected()

    answer = store.get("app", service="shop")

    # No checks here (the tests add them where they test them): an agent that serves them has nulls.
    assert answer == newer(
        {
            "service": "shop",
            "agent": IsStr(),
            "connected": True,
            "received": IsPositiveInt,
            "settings": IsPartialDict({"DEBUG": "True", "SECRET_KEY": "********"}),
            "versions": appinfo.describe(config)["versions"],
        },
        answer,
        {"checks": None, "migrations": None, "migrate": None},
    )


FOUND: dict[str, object] = {
    "checks": [
        {
            "id": "models.W042",
            "level": "warning",
            "message": "Auto-created primary key used",
            "hint": None,
            "object": "shop.Order",
        }
    ],
    "migrations": {"unapplied": [{"app": "shop", "names": ["0002_order_note"]}], "changes": []},
}


def test_the_checks_run_off_the_connection_and_the_agent_connected_then_is_told(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    # Slow checks (a database that takes its time): the hello doesn't wait for them.
    release = threading.Event()

    def slow() -> dict[str, object]:
        release.wait(5)
        return FOUND

    appinfo.add_checks(slow)
    appinfo.add_checks(lambda: {"checks": 1 / 0})  # a check that fails says nothing
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    heard: list[object] = []

    def agent_side() -> None:
        connection, _ = listener.accept()
        with connection:
            reader = connection.makefile("rb")
            heard.append(json.loads(reader.readline()))
            connection.sendall(b'{"ok": true}\n')
            release.set()
            length = struct.unpack(">I", reader.read(4))[0]
            heard.append(json.loads(reader.read(length)))

    thread = threading.Thread(target=agent_side)
    thread.start()
    host, port = listener.getsockname()
    writer = agent.AgentWriter(dataclasses.replace(conf.get_config(), agent=f"tcp:{host}:{port}", dir=str(tmp_path)))
    use_writer(request, writer)

    assert writer.connected()

    thread.join(5)
    listener.close()
    hello, frame = heard

    assert isinstance(hello, dict)
    assert set(hello["app"]) == {"settings", "versions"}

    assert frame == {"app": FOUND}

    # A connection after it says them in its hello.
    assert appinfo.describe(conf.get_config()) == IsPartialDict(FOUND)


def test_the_agent_serves_what_the_checks_found(
    store: AgentStore, django_app: None, request: pytest.FixtureRequest
) -> None:
    schema = yaml.safe_load((AGENT_SCHEMAS / "openapi.yaml").read_text())["components"]["schemas"]["App"]
    if "checks" not in schema["properties"]:
        pytest.skip("the released agent doesn't keep an app's checks: a newer one does")
    release = threading.Event()

    def slow() -> dict[str, object]:
        release.wait(5)
        return FOUND

    appinfo.add_checks(slow)
    writer = agent.AgentWriter(dataclasses.replace(store.config(), service="shop"))
    use_writer(request, writer)

    assert writer.connected()

    before = store.get("app", service="shop")
    release.set()
    deadline = time.monotonic() + 5
    while (after := store.get("app", service="shop"))["checks"] is None and time.monotonic() < deadline:
        time.sleep(0.02)

    assert before == IsPartialDict({"checks": None, "migrations": None})
    assert after == IsPartialDict({"connected": True, **FOUND})


def test_a_tests_writer_waits_for_what_was_submitted_not_only_written(
    store: AgentStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A loaded machine: the writer thread hasn't sent the batch when BatchWriter's flush() stops waiting for its
    # queue. The test's writer still returns only once the agent has the trace.
    write = agent.AgentWriter.write

    def slow(self: agent.AgentWriter, batch: list[Trace]) -> None:
        time.sleep(0.5)
        write(self, batch)

    monkeypatch.setattr(agent.AgentWriter, "write", slow)
    writer = store.writer()
    (trace,) = requests(1)

    writer.submit(trace)
    writer.flush(timeout=0.01)

    assert [found["id"] for found in store.list_traces(ids=[trace.id])] == [trace.id]
