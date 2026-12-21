"""Copy the API's and worker's logs from the host's journal to CloudWatch, so they can be read without a login on the host.

    python gwashub_logs.py --region us-east-1 --group /gwashub/broad/app --state /opt/gwashub/data/logs.cursor

Runs as the systemd unit gwashub-logs (devtools/shared_host.py). It follows the journal of gwashub-api and gwashub-worker only
(so crashes, restarts and out-of-memory kills are included) and writes the streams host-api and host-worker. The journal keeps its
own copy. The place reached is saved after each batch: a restart carries on from there, and may repeat a batch but not
skip one. If CloudWatch can't be reached it waits and tries again; the API and worker never depend on it.
"""
import argparse
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time

UNITS = {"gwashub-api.service": "host-api", "gwashub-worker.service": "host-worker"}  # unit -> log stream
# CloudWatch's limits for one call: 10,000 events, 1 MiB counting 26 bytes for each event, and 24 hours from first to last.
MAX_EVENTS, MAX_BYTES, EVENT_OVERHEAD, MAX_SPAN_MS = 5_000, 1_000_000, 26, 23 * 3600 * 1000
MAX_MESSAGE = 200_000  # bytes of one line; the rest is cut
WAIT = 2.0  # seconds to gather lines before sending
# One-time sign-in codes and link tokens appear in the web server's request lines.
SECRET_QUERY = re.compile(r"([?&](?:code|state|token)=)[^&\s\"']+")


def journal_command(cursor: str | None) -> list[str]:
    cmd = ["journalctl", "--output=json", "--follow", "--no-pager"]
    for unit in UNITS:
        cmd += ["--unit", unit]
    # The first time, start with the last 100 lines; after that, everything since the place reached.
    return cmd + (["--no-tail", f"--after-cursor={cursor}"] if cursor else ["--lines=100"])


def parse(line: str) -> tuple[str, str | None, dict | None]:
    """A line of `journalctl -o json` -> (cursor, stream, event); stream and event are None if there is nothing to send."""
    entry = json.loads(line)
    # systemd's own messages about a unit (started, killed, failed) name it in UNIT.
    stream = UNITS.get(entry.get("_SYSTEMD_UNIT")) or UNITS.get(entry.get("UNIT"))
    message = entry.get("MESSAGE")
    if isinstance(message, list):  # the journal gives text that isn't plain UTF-8 as a list of bytes
        message = bytes(b for b in message if isinstance(b, int)).decode("utf-8", "replace")
    if not stream or not message or not message.strip():
        return entry["__CURSOR"], None, None
    message = SECRET_QUERY.sub(r"\1[removed]", message)
    message = message.encode("utf-8", "replace")[:MAX_MESSAGE].decode("utf-8", "ignore")
    return entry["__CURSOR"], stream, {"timestamp": int(entry["__REALTIME_TIMESTAMP"]) // 1000, "message": message}


def batches(events: list[dict]):
    """Split one stream's events into calls CloudWatch accepts, in time order."""
    batch, size = [], 0
    for e in sorted(events, key=lambda e: e["timestamp"]):
        n = len(e["message"].encode()) + EVENT_OVERHEAD
        if batch and (len(batch) >= MAX_EVENTS or size + n > MAX_BYTES or e["timestamp"] - batch[0]["timestamp"] > MAX_SPAN_MS):
            yield batch
            batch, size = [], 0
        batch.append(e)
        size += n
    if batch:
        yield batch


def error_code(e: Exception) -> str:
    return getattr(e, "response", {}).get("Error", {}).get("Code", type(e).__name__)


def send(client, group: str, stream: str, batch: list[dict], sleep=time.sleep) -> None:
    """Send one batch, waiting and trying again until it is accepted. Only a batch CloudWatch calls invalid is given up."""
    wait = 5
    while True:
        try:
            client.put_log_events(logGroupName=group, logStreamName=stream, logEvents=batch)
            return
        except Exception as e:  # no network, expired credentials, throttling, a missing stream or permission
            code = error_code(e)
            if code == "InvalidParameterException":
                print(f"CloudWatch refused {len(batch)} lines for {stream}, which stay in the journal only: {e}", file=sys.stderr, flush=True)
                return
            if code == "ResourceNotFoundException":
                try:
                    client.create_log_stream(logGroupName=group, logStreamName=stream)
                    continue
                except Exception as made:
                    e, code = made, error_code(made)
            print(f"Could not send logs to {group}, trying again in {wait} s: {code}: {e}", file=sys.stderr, flush=True)
            sleep(wait)
            wait = min(wait * 2, 300)


def read_cursor(path: str) -> str | None:
    try:
        with open(path) as f:
            return f.read().strip() or None
    except FileNotFoundError:
        return None


def save_cursor(path: str, cursor: str) -> None:
    with open(path + ".new", "w") as f:
        f.write(cursor)
    os.replace(path + ".new", path)


def gather(lines: "queue.Queue[str | None]", wait: float = WAIT) -> tuple[list[str], bool]:
    """The next lines: waits for one, then for `wait` seconds or a full batch. The second value is True at the end."""
    got, deadline = [], None
    while len(got) < MAX_EVENTS:
        try:
            line = lines.get(timeout=None if deadline is None else max(0.0, deadline - time.monotonic()))
        except queue.Empty:
            break
        if line is None:
            return got, True
        got.append(line)
        deadline = deadline or time.monotonic() + wait
    return got, False


def forward(client, group: str, state: str, stdout) -> None:
    """Send everything `stdout` (journalctl's output) gives until it ends."""
    lines: "queue.Queue[str | None]" = queue.Queue(maxsize=MAX_EVENTS)  # a full queue makes journalctl wait

    def read():
        for line in stdout:
            lines.put(line)
        lines.put(None)
    threading.Thread(target=read, daemon=True).start()
    ended = False
    while not ended:
        got, ended = gather(lines)
        events, cursor = {}, None
        for line in got:
            cursor, stream, event = parse(line)
            if stream:
                events.setdefault(stream, []).append(event)
        for stream, found in events.items():
            for batch in batches(found):
                send(client, group, stream, batch)
        if cursor:
            save_cursor(state, cursor)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--region", required=True)
    p.add_argument("--group", required=True, help="the CloudWatch log group (made by the stack)")
    p.add_argument("--state", required=True, help="file that remembers the place reached in the journal")
    a = p.parse_args(argv)
    import boto3
    client = boto3.client("logs", region_name=a.region)
    journal = subprocess.Popen(journal_command(read_cursor(a.state)), stdout=subprocess.PIPE, text=True, errors="replace")
    forward(client, a.group, a.state, journal.stdout)
    print(f"journalctl ended (exit code {journal.wait()})", file=sys.stderr)
    return 1  # it should follow for ever: systemd starts this again


if __name__ == "__main__":
    sys.exit(main())
