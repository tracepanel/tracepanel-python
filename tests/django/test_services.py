import socket

import pytest
from dirty_equals import IsInt, IsStr
from django.db import connection, connections
from django.test import Client
from pytest_django.fixtures import Settings

from tests.agentstore import AgentStore, newer
from tracepanel.core import conf
from tracepanel.core.context import start_trace
from tracepanel.core.model import Trace
from tracepanel.django import services

DATABASES = ["default", "analytics"]


def aliases(node: dict[str, object]) -> list[str]:
    value = node["aliases"]
    assert isinstance(value, list)
    return [str(alias) for alias in value]


@pytest.mark.django_db(databases=DATABASES)
def test_calls_carry_their_service(client: Client, traces: list[Trace]) -> None:
    client.get("/multi-backend/")
    client.get("/welcome-email/")
    multi, mail = traces
    sql = next(span for span in multi.spans if span.kind == "sql")
    cache = next(span for span in multi.spans if span.kind == "cache")
    sent = next(span for span in mail.spans if span.kind == "mail")

    assert sql.attrs["db.system"] == connection.vendor
    assert (cache.attrs["cache.system"], sent.attrs["mail.system"]) == ("locmem", "locmem")
    # The default service is the checkout's folder name: whatever this checkout is called.
    assert (multi.attrs["service.name"], multi.attrs["service.role"]) == (conf.get_config().service, "web")


@pytest.fixture
def closed_port() -> int:
    """A local port nothing listens on, so a connection to it is refused at once: one just bound and let go."""
    with socket.socket() as bound:
        bound.bind(("127.0.0.1", 0))
        return bound.getsockname()[1]


@pytest.mark.django_db
def test_smtp_server(traces: list[Trace], settings: Settings, closed_port: int) -> None:
    settings.EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"
    settings.EMAIL_HOST, settings.EMAIL_PORT, settings.EMAIL_TIMEOUT = "127.0.0.1", closed_port, 1

    Client(raise_request_exception=False).get("/welcome-email/")
    (sent,) = [span for span in traces[0].spans if span.kind == "mail"]

    # The server it was sent to, though it refused the connection.
    assert {key: sent.attrs.get(key) for key in ("mail.system", "server.address", "server.port", "mail.sent")} == {
        "mail.system": "smtp",
        "server.address": "127.0.0.1",
        "server.port": closed_port,
        "mail.sent": None,
    }

    assert (sent.status, traces[0].status) == ("error", "error")


@pytest.mark.django_db(databases=DATABASES)
def test_service_map(client: Client, traces: list[Trace], store: AgentStore, settings: Settings) -> None:
    settings.TRACEPANEL = {"service": "shop"}
    client.get("/multi-backend/")
    client.get("/welcome-email/")
    store.write(traces)
    result = store.list_services()
    peers = {node["id"] for node in result["services"]}

    databases = [node for node in result["services"] if node["kind"] == "database"]

    (app,) = result["apps"]

    # An agent newer than the released one adds the app's issues and its time percentiles.
    assert app == newer(
        {
            "service": "shop",
            "role": "web",
            "traces": 2,
            "errors": 0,
            "total": IsInt(ge=0),
            "last_seen": IsInt,
            "runtime": IsStr(regex=r"Python 3\.\d+ · Django \d+\.\d+"),
        },
        app,
        {"issues": IsInt(ge=0), "p50": IsInt(ge=0), "p95": IsInt(ge=0)},
    )
    assert [(node["kind"], node["system"]) for node in result["services"]] == [
        ("cache", "locmem"),
        *[("database", node["system"]) for node in databases],
        ("mail", "locmem"),
    ]
    # Each database node runs the engine of the aliases on it: with Postgres, `analytics` is still SQLite.
    assert {(alias, node["system"]) for node in databases for alias in aliases(node)} == {
        (alias, connections[alias].vendor) for alias in DATABASES
    }
    assert {(edge["service"], edge["role"], edge["peer"], edge["direction"]) for edge in result["edges"]} == {
        ("shop", "web", peer, "out") for peer in peers
    }

    (cache,) = store.list_services("kind:cache")["services"]

    assert cache == newer(
        {
            "id": "cache:locmem/sessions",
            "kind": "cache",
            "system": "locmem",
            "address": None,
            "port": None,
            "namespace": "sessions",
            "aliases": ["sessions"],
            "calls": 1,
            "total": IsInt(ge=0),
            "errors": 0,
            "last_seen": IsInt,
        },
        cache,
        {"cloud": None},
    )


@pytest.mark.django_db(transaction=True)
def test_a_new_connection_to_a_server_is_a_connect_span() -> None:
    connection.close()

    def work() -> None:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")

    with start_trace("http", "GET /") as trace:
        work()

    opened = [(span.name, span.attrs) for span in trace.spans if span.kind == "sql.connect"]
    if connection.vendor == "sqlite":
        # A file opens in no time.
        assert opened == []
        return
    assert opened == [
        (
            f"connect {connection.vendor}",
            {
                "db.client": "django",
                "db.alias": "default",
                "db.vendor": connection.vendor,
                **services.for_connection(connection),
                "code.origin": IsStr(regex=r"tests/django/test_services\.py:\d+ in work"),
            },
        )
    ]
    # Django's own setup statements on it are inside it, the app's after it.
    assert [span.kind for span in trace.spans if span.parent_id == trace.spans[0].id] == ["sql.connect", "sql"]
