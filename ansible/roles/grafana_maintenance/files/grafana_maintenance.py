#!/usr/bin/env python3
"""Hold the Grafana alerts labelled maintenance=mute while their hosts are being replaced.

- start 75m: open a window of that length
- end 10m: cut the open windows to that long from now
- needs GRAFANA_URL and GRAFANA_MAINTENANCE_TOKEN
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta

SILENCES_PATH = "/api/alertmanager/grafana/api/v2/silences"
MATCHERS = [{"name": "maintenance", "value": "mute", "isRegex": False, "isEqual": True}]
CREATED_BY = "grafana-maintenance"
# identifies this script's own silences when ending a window
COMMENT = "maintenance window (grafana-maintenance)"
REQUEST_TIMEOUT_SECONDS = 10
ATTEMPTS = 7
RETRY_DELAY_SECONDS = 10


class GrafanaError(Exception):
    pass


def is_transient(error: Exception) -> bool:
    if isinstance(error, urllib.error.HTTPError):
        return error.code in (408, 429) or error.code >= 500
    return True


class Grafana:
    def __init__(self, url: str, token: str) -> None:
        self._url = url.rstrip("/") + SILENCES_PATH
        self._headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    def silences(self) -> list[dict]:
        return self._request()

    def save(self, silence: dict) -> None:
        self._request(silence)

    def _request(self, body: dict | None = None):
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(self._url, data=data, headers=self._headers)
        for attempt in range(1, ATTEMPTS + 1):
            try:
                with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
                    return json.load(response)
            # a response cut off midway is an HTTPException, which is not an OSError
            except (OSError, http.client.HTTPException) as error:
                if attempt == ATTEMPTS or not is_transient(error):
                    raise GrafanaError(str(error)) from error
            except ValueError as error:
                raise GrafanaError(f"unexpected response: {error}") from error
            time.sleep(RETRY_DELAY_SECONDS)


def start(grafana: Grafana, now: datetime, length: timedelta) -> None:
    until = now + length
    silence = {
        "matchers": MATCHERS,
        "startsAt": now.isoformat(),
        "endsAt": until.isoformat(),
        "createdBy": CREATED_BY,
        "comment": COMMENT,
    }
    grafana.save(silence)
    print(f"maintenance window open until {until.isoformat()}")


def end(grafana: Grafana, now: datetime, length: timedelta) -> None:
    until = now + length
    for silence in grafana.silences():
        if silence["status"]["state"] != "active" or silence["comment"] != COMMENT:
            continue
        # only ever shorten: a window about to lapse must not be extended
        if datetime.fromisoformat(silence["endsAt"]) <= until:
            continue
        kept = {k: silence[k] for k in ("id", "matchers", "startsAt", "createdBy", "comment")}
        grafana.save(kept | {"endsAt": until.isoformat()})
        print(f"maintenance window ends at {until.isoformat()}")


def minutes(text: str) -> timedelta:
    match = re.fullmatch(r"([1-9][0-9]*)m", text)
    if match is None:
        raise argparse.ArgumentTypeError(f"{text!r} is not a number of minutes such as 75m")
    return timedelta(minutes=int(match[1]))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="grafana-maintenance", description=__doc__.splitlines()[0]
    )
    parser.add_argument("action", choices=["start", "end"])
    parser.add_argument("length", type=minutes, metavar="MINUTESm")
    args = parser.parse_args(argv)

    now = datetime.now(UTC).replace(microsecond=0)
    try:
        url = os.environ.get("GRAFANA_URL")
        token = os.environ.get("GRAFANA_MAINTENANCE_TOKEN")
        if not url or not token:
            raise GrafanaError("GRAFANA_URL or GRAFANA_MAINTENANCE_TOKEN is not set")
        grafana = Grafana(url, token)
        if args.action == "start":
            start(grafana, now, args.length)
        else:
            end(grafana, now, args.length)
    except GrafanaError as error:
        # still 0: monitoring being down must not block the work the window is for
        print(f"warning: {args.action} failed, alerts may fire: {error}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
