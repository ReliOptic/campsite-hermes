"""Connect this Hermes to Campsite by a QR: the terminal shows it, the person scans it with their phone and approves.

Nothing is typed or pasted. Campsite answers the approval with a one-time code, traded here for the camp's token.
This module reads and writes no file: inside ``hermes gateway setup`` (adapter.interactive_setup) Hermes saves the
values through its own setup helpers; the standalone installer runs it as a script and saves what it prints.
Standard library only, so it runs before Hermes has loaded the plugin:

    python3 link.py ORIGIN    → the QR on stderr; on approval, one JSON line on stdout for the installer
"""
import json
import socket
import sys
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

ORIGIN = "__CAMPSITE_ORIGIN__"  # the host that served this file; see origin()
LIGHT = "\033[97;40m"  # white on black whatever the terminal's theme: a QR reads dark on light
DIM = "\033[2m"
BOLD = "\033[1m"
GREEN = "\033[32m"
RESET = "\033[0m"


LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")


def is_safe_origin(url):
    """The token may travel only over HTTPS, or plain HTTP to this machine itself (local development)."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    if parts.username or parts.password or parts.query or parts.fragment or not parts.hostname:
        return False
    return parts.scheme == "https" or (parts.scheme == "http" and parts.hostname in LOCAL_HOSTS)


def origin(given=None):
    url = (given or ORIGIN).strip().rstrip("/")
    return url if is_safe_origin(url) else "https://campsite.ing"


def _post(url, data, timeout=30):
    req = urllib.request.Request(url, data=json.dumps(data).encode(), method="POST",
                                 headers={"content-type": "application/json", "user-agent": "campsite-hermes"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {}


def connect(base=None, out=print, host=None, sleep=time.sleep, now=time.monotonic):
    """Shows the QR, waits for the person's answer. Returns {token, camp_id, origin} or None (declined, expired, refused)."""
    base = origin(base)
    status, start = _post(base + "/api/channel/link", {"host": host or socket.gethostname()})
    if status != 201:
        out(f"Campsite did not start a link ({status}). Try again in a minute.")
        return None
    out("")
    for row in start["qr"]:
        out("  " + LIGHT + row + RESET)
    out("")
    out(f"  Scan with your phone. Campsite shows {BOLD}{start['code']}{RESET} and {start['host']}: approve if they match.")
    out(f"  {DIM}No camera here? Open {start['url']}{RESET}")
    out("")
    until = now() + float(start.get("expiresIn", 600))
    step = float(start.get("interval", 2))
    while now() < until:
        sleep(step)
        status, ans = _post(base + "/api/channel/link/poll", {"device": start["device"]})
        if status == 404:
            break
        if status == 429:
            step = min(step * 2, 10)
            continue
        if status != 200 or ans.get("status") == "pending":
            continue
        if ans.get("status") != "approved":
            out("  Not approved in Campsite. Run it again to try once more.")
            return None
        status, pair = _post(base + "/api/channel/pair", {"code": ans["code"]})
        if status != 200 or not str(pair.get("token", "")).startswith("cs_"):
            out(f"  Campsite approved, but the token did not come ({status}). Run it again.")
            return None
        return {"token": pair["token"], "camp_id": pair["camp"]["id"], "camp_title": pair["camp"].get("title", "Hermes"), "origin": base}
    out("  The QR expired (10 minutes). Run it again for a new one.")
    return None


def env_lines(got):
    """The values Hermes keeps for this platform once connected."""
    return {"CAMPSITE_TOKEN": got["token"], "CAMPSITE_URL": got["origin"], "CAMPSITE_HOME_CHANNEL": got["camp_id"],
            "CAMPSITE_ALLOWED_USERS": "owner,ops"}


def main(argv):
    if len(argv) < 2:
        print("usage: link.py ORIGIN", file=sys.stderr)
        return 2
    got = connect(argv[1], out=lambda line: print(line, file=sys.stderr, flush=True))
    if not got:
        return 1
    print(json.dumps(got))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
