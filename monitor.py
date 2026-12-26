#!/usr/bin/env python3
"""
Site health monitor -> Discord (free, runs on GitHub Actions).

Checks each URL in sites.txt. Posts to Discord ONLY when a site
goes DOWN or comes back UP (no spam while things are fine).
"""

import json
import os
import time
from datetime import datetime, timezone

import requests

SITES_FILE = "sites.txt"       # one URL per line, optional "Name | URL"
STATE_FILE = "state.json"      # remembers last known status per site
WEBHOOK_URL = os.environ.get("MONITOR_WEBHOOK_URL", "")
TIMEOUT = 20                   # seconds before a site counts as unreachable
SLOW_SECONDS = 5.0             # slower than this is shown as "slow"
RETRY_WAIT = 30                # re-check after this many seconds before alerting

HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; SiteHealthBot/1.0)",
}


def load_sites():
    sites = []
    with open(SITES_FILE) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "|" in line:
                name, url = [p.strip() for p in line.split("|", 1)]
            else:
                url = line
                name = url.replace("https://", "").replace("http://", "").rstrip("/")
            sites.append((name, url))
    return sites


def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE) as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=1, sort_keys=True)


def check_once(url):
    """Return (ok, detail, seconds)."""
    start = time.time()
    try:
        r = requests.get(url, headers=HEADERS, timeout=TIMEOUT, allow_redirects=True)
        elapsed = time.time() - start
        if r.status_code >= 500:
            # Real server problem
            return False, f"HTTP {r.status_code} (server error)", elapsed
        if r.status_code >= 400:
            # The server answered, so it's up. 403/429 usually means the
            # site's bot protection is blocking this checker, not an outage.
            return True, f"HTTP {r.status_code} (answered, but blocked checker)", elapsed
        return True, f"HTTP {r.status_code}", elapsed
    except requests.exceptions.Timeout:
        return False, f"Timed out after {TIMEOUT}s", time.time() - start
    except requests.exceptions.RequestException as e:
        return False, type(e).__name__, time.time() - start


def check(url):
    """Check twice before declaring DOWN, to avoid false alarms from blips."""
    ok, detail, secs = check_once(url)
    if not ok:
        time.sleep(RETRY_WAIT)
        ok, detail, secs = check_once(url)
    return ok, detail, secs


def send(embed):
    if not WEBHOOK_URL:
        print("MONITOR_WEBHOOK_URL not set; would have posted:", embed["title"])
        return
    r = requests.post(WEBHOOK_URL, json={"embeds": [embed]}, timeout=15)
    if r.status_code == 429:
        time.sleep(float(r.json().get("retry_after", 5)) + 0.5)
        r = requests.post(WEBHOOK_URL, json={"embeds": [embed]}, timeout=15)
    r.raise_for_status()


def alert_embed(name, url, went_down, detail, secs):
    now = datetime.now(timezone.utc).isoformat()
    if went_down:
        return {
            "title": f"\U0001F534 {name} is DOWN",
            "url": url,
            "description": f"{url}\n\n**Reason:** {detail}",
            "color": 0xE74C3C,
            "timestamp": now,
            "footer": {"text": "Site Health Monitor"},
        }
    speed = f"{secs:.1f}s" + (" (slow)" if secs > SLOW_SECONDS else "")
    return {
        "title": f"\U0001F7E2 {name} is back UP",
        "url": url,
        "description": f"{url}\n\n**Response time:** {speed}",
        "color": 0x2ECC71,
        "timestamp": now,
        "footer": {"text": "Site Health Monitor"},
    }


def main():
    state = load_state()
    for name, url in load_sites():
        ok, detail, secs = check(url)
        prev = state.get(url, {}).get("ok")  # None = never checked before
        print(f"{name}: {'UP' if ok else 'DOWN'} ({detail}, {secs:.1f}s)")

        # Alert only on a change. First-ever check of a DOWN site is alerted too.
        if prev is None and not ok:
            send(alert_embed(name, url, True, detail, secs))
        elif prev is not None and prev != ok:
            send(alert_embed(name, url, not ok, detail, secs))

        state[url] = {"ok": ok, "checked": datetime.now(timezone.utc).isoformat()}

    save_state(state)


if __name__ == "__main__":
    main()
