import importlib.util
import json
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROLE = Path(__file__).parent.parent / "ansible" / "roles" / "grafana_maintenance"
_spec = importlib.util.spec_from_file_location(
    "grafana_maintenance", ROLE / "files" / "grafana_maintenance.py"
)
assert _spec is not None and _spec.loader is not None
script = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(script)


@pytest.fixture
def grafana(monkeypatch):
    """A stand-in for the silences API: `failures` are status codes to answer with first."""

    class Handler(BaseHTTPRequestHandler):
        def _answer(self, payload):
            server.requests += 1
            server.tokens.add(self.headers["Authorization"])
            status = server.failures.pop(0) if server.failures else 200
            self.send_response(status)
            if server.truncate:
                self.send_header("Content-Length", "1000")
            self.end_headers()
            self.wfile.write(json.dumps(payload).encode())
            return status

        def do_GET(self):
            self._answer(server.silences)

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self._answer({"silenceID": "x"}) == 200:
                server.saved.append(body)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    server.requests, server.tokens, server.truncate = 0, set(), False
    server.failures, server.silences, server.saved = [], [], []
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}).start()
    monkeypatch.setenv("GRAFANA_URL", f"http://127.0.0.1:{server.server_port}/")
    monkeypatch.setenv("GRAFANA_MAINTENANCE_TOKEN", "secret")
    monkeypatch.setattr(script, "RETRY_DELAY_SECONDS", 0)
    yield server
    server.shutdown()
    server.server_close()


def silence(minutes_left: int, **changes) -> dict:
    ends_at = datetime.now(UTC) + timedelta(minutes=minutes_left)
    return {
        "id": "a",
        "matchers": script.MATCHERS,
        "startsAt": "2026-01-01T00:00:00.000Z",
        "endsAt": ends_at.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        "createdBy": script.CREATED_BY,
        "comment": script.COMMENT,
        "status": {"state": "active"},
        "updatedAt": "2026-01-01T00:00:00.000Z",
    } | changes


def length(saved: dict) -> timedelta:
    return datetime.fromisoformat(saved["endsAt"]) - datetime.now(UTC)


def test_start_opens_a_window(grafana):
    assert script.main(["start", "--minutes", "75"]) == 0
    [saved] = grafana.saved
    assert saved["matchers"] == script.MATCHERS
    assert timedelta(minutes=74) < length(saved) <= timedelta(minutes=75)
    assert grafana.tokens == {"Bearer secret"}


def test_end_shortens_the_open_window(grafana):
    grafana.silences = [silence(60)]
    assert script.main(["end", "--minutes", "10"]) == 0
    [saved] = grafana.saved
    assert saved["id"] == "a"
    assert timedelta(minutes=9) < length(saved) <= timedelta(minutes=10)


@pytest.mark.parametrize(
    "other",
    [
        silence(5),
        silence(60, status={"state": "expired"}),
        silence(60, comment="set by hand"),
    ],
    ids=["ends sooner", "expired", "not ours"],
)
def test_end_leaves_other_silences_alone(grafana, other):
    grafana.silences = [other]
    assert script.main(["end", "--minutes", "10"]) == 0
    assert grafana.saved == []


def test_transient_errors_are_retried(grafana):
    grafana.failures = [503, 429]
    assert script.main(["start", "--minutes", "75"]) == 0
    assert len(grafana.saved) == 1


@pytest.mark.parametrize(
    ("failures", "requests"), [([401], 1), ([503] * script.ATTEMPTS, script.ATTEMPTS)]
)
def test_a_failing_grafana_only_warns(grafana, capsys, failures, requests):
    grafana.failures = failures
    assert script.main(["start", "--minutes", "75"]) == 0
    assert grafana.requests == requests
    assert grafana.saved == []
    assert "alerts may fire" in capsys.readouterr().err


def test_a_truncated_response_only_warns(grafana, capsys):
    grafana.truncate = True
    assert script.main(["end", "--minutes", "10"]) == 0
    assert "alerts may fire" in capsys.readouterr().err


def test_a_missing_token_only_warns(grafana, monkeypatch, capsys):
    monkeypatch.delenv("GRAFANA_MAINTENANCE_TOKEN")
    assert script.main(["start", "--minutes", "75"]) == 0
    assert grafana.requests == 0
    assert "is not set" in capsys.readouterr().err


@pytest.mark.parametrize(
    "args",
    [
        ["start"],
        ["start", "75"],
        ["start", "--minutes", "75m"],
        ["start", "--minutes", "0"],
        ["stop", "--minutes", "5"],
    ],
)
def test_bad_usage_fails(args):
    with pytest.raises(SystemExit) as error:
        script.main(args)
    assert error.value.code == 2
