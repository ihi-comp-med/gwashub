"""The log copier on the shared host (infra/shared_host/gwashub_logs.py): journal lines in, CloudWatch events out."""
import importlib.util
import json
import time
from pathlib import Path

import boto3
import moto
import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "infra" / "shared_host" / "gwashub_logs.py"
spec = importlib.util.spec_from_file_location("gwashub_logs", SCRIPT)
gl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gl)

GROUP = "/gwashub/example/app"


def entry(n: int, message, unit: str = "gwashub-api.service", **extra) -> str:
    now = int(time.time() * 1e6) + n * 1000
    return json.dumps({"__CURSOR": f"c{n}", "__REALTIME_TIMESTAMP": str(now), "MESSAGE": message, "_SYSTEMD_UNIT": unit} | extra) + "\n"


@pytest.fixture
def logs(monkeypatch):
    for k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        monkeypatch.setenv(k, "test")
    with moto.mock_aws():
        client = boto3.client("logs", region_name="us-east-1")
        client.create_log_group(logGroupName=GROUP)
        yield client


def messages(client, stream: str) -> list[str]:
    return [e["message"] for e in client.get_log_events(logGroupName=GROUP, logStreamName=stream, startFromHead=True)["events"]]


def test_forwards_each_service_to_its_stream_and_remembers_the_place(logs, tmp_path):
    state = str(tmp_path / "cursor")
    journal = [entry(1, "api line"), entry(2, "worker line", "gwashub-worker.service"),
               entry(3, "gwashub-api.service: Failed with result 'oom-kill'.", "init.scope", UNIT="gwashub-api.service"),
               entry(4, "someone else's line", "dr-api-prd.service"), entry(5, "")]
    gl.forward(logs, GROUP, state, iter(journal))
    assert messages(logs, "host-api") == ["api line", "gwashub-api.service: Failed with result 'oom-kill'."]
    assert messages(logs, "host-worker") == ["worker line"]
    assert gl.read_cursor(state) == "c5"  # past the lines there was nothing to send for


def test_journal_command_reads_only_gwashubs_units():
    first, later = gl.journal_command(None), gl.journal_command("s=1;i=2")
    for cmd in (first, later):
        assert [cmd[i + 1] for i, a in enumerate(cmd) if a == "--unit"] == ["gwashub-api.service", "gwashub-worker.service"]
    assert "--lines=100" in first and "--after-cursor=s=1;i=2" in later and "--no-tail" in later


def test_sign_in_codes_are_removed():
    line = '10.0.0.12:0 - "GET /api/auth/callback?code=abc-123&state=xyz HTTP/1.1" 302'
    assert gl.parse(entry(1, line))[2]["message"] == '10.0.0.12:0 - "GET /api/auth/callback?code=[removed]&state=[removed] HTTP/1.1" 302'
    assert gl.parse(entry(1, "GET /api/x?view=details&encode=1"))[2]["message"] == "GET /api/x?view=details&encode=1"


def test_odd_messages():
    assert gl.parse(entry(1, list("café".encode("latin-1"))))[2]["message"] == "caf\ufffd"
    assert gl.parse(entry(1, None))[1:] == (None, None)
    assert len(gl.parse(entry(1, "é" * 300_000))[2]["message"].encode()) <= gl.MAX_MESSAGE


def test_batches_stay_within_cloudwatchs_limits():
    big = [{"timestamp": i, "message": "x" * 150_000} for i in range(20)]
    assert all(sum(len(e["message"]) + 26 for e in b) <= gl.MAX_BYTES for b in gl.batches(big))
    assert sum(len(b) for b in gl.batches(big)) == 20
    day = 24 * 3600 * 1000
    assert [len(b) for b in gl.batches([{"timestamp": t, "message": "m"} for t in (2 * day, 0, 1)])] == [2, 1]  # sorted, then split
    assert [len(b) for b in gl.batches([{"timestamp": 0, "message": "m"}] * (gl.MAX_EVENTS + 1))] == [gl.MAX_EVENTS, 1]


class Flaky:
    """Fails with each of `errors` in turn, then accepts."""
    def __init__(self, *errors):
        self.errors, self.sent = list(errors), []

    def put_log_events(self, **kw):
        if self.errors:
            e = Exception("no")
            e.response = {"Error": {"Code": self.errors.pop(0)}}
            raise e
        self.sent.append(kw)


def test_waits_and_tries_again_when_cloudwatch_refuses(capsys):
    client, waits = Flaky("AccessDeniedException", "ThrottlingException"), []
    gl.send(client, GROUP, "host-api", [{"timestamp": 1, "message": "m"}], sleep=waits.append)
    assert len(client.sent) == 1 and waits == [5, 10]
    assert "AccessDeniedException" in capsys.readouterr().err


def test_gives_up_only_on_an_invalid_batch():
    client = Flaky("InvalidParameterException")
    gl.send(client, GROUP, "host-api", [{"timestamp": 1, "message": "m"}], sleep=lambda s: pytest.fail("should not wait"))
    assert client.sent == []
