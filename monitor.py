#!/usr/bin/env python3
"""
Site health monitor -> Discord (free, runs on GitHub Actions).

For each site in sites.txt:
  - checks it responds (and optionally that a keyword is on the page)
  - checks the SSL certificate expiry date
Posts to Discord when a site goes DOWN / comes back UP, and warns when
an SSL certificate is close to expiring. Stays quiet otherwise.

sites.txt format:   Name | URL | optional keyword that must be on the page
"""

import json
import os
import socket
import ssl
import time
from datetime import datetime, timezone

import requests

SITES_FILE = "sites.txt"
STATE_FILE = "state.json"
WEBHOOK_URL = os.environ.get("MONITOR_WEBHOOK_URL", "")

TIMEOUT = 20              # seconds before a site counts as unreachable
SLOW_SECONDS = 5.0        # slower than this is marked "slow"
RETRY_WAIT = 30           # re-check after this many seconds before alerting
SSL_WARN_DAYS = 14        # warn when a certificate expires within this many days

HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; SiteHealthBot/1.0)"}


# ---------- config & state ----------

def load_sites():
    sites = []
    with open(SITES_FILE) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = [p.strip() for p in line.split("|")]
            if len(parts) == 1:
                url = parts[0]
                name = url.replace("https://", "").replace("http://", "").rstrip("/")
                keyword = ""
            else:
                name, url = parts[0], parts[1]
                keyword = parts[2] if len(parts) > 2 else ""
            sites.append((name, url, keyword))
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


# ---------- checks ----------

def check_once(url, keyword=""):
    """Return (ok, reason, seconds). ok=False means DOWN."""
    start = time.time()
    try:
        r = requests.get(url, headers=HEADERS, timeout=TIMEOUT, allow_redirects=True)
        elapsed = time.time() - start
    except requests.exceptions.Timeout:
        return False, f"Timed out after {TIMEOUT}s", time.time() - start
    except requests.exceptions.RequestException as e:
        return False, f"Connection failed ({type(e).__name__})", time.time() - start

    if r.status_code >= 500:
        return False, f"HTTP {r.status_code} (server error)", elapsed

    if r.status_code >= 400:
        # Server answered, so it is up. 403/429 usually means bot protection
        # is blocking this checker. Skip the content check in that case.
        return True, f"HTTP {r.status_code} (answered, but blocked checker)", elapsed

    if keyword and keyword.lower() not in r.text.lower():
        return False, (f"Page loaded (HTTP {r.status_code}) but expected text "
                       f"'{keyword}' is missing. Possibly an error or notice page"), elapsed

    return True, f"HTTP {r.status_code}", elapsed


def check(url, keyword=""):
    """Check twice before declaring DOWN, so a brief blip doesn't alarm you."""
    ok, reason, secs = check_once(url, keyword)
    if not ok:
        time.sleep(RETRY_WAIT)
        ok, reason, secs = check_once(url, keyword)
    return ok, reason, secs


def ssl_days_left(url):
    """Days until the HTTPS certificate expires, or None if not HTTPS / unknown."""
    if not url.startswith("https://"):
        return None
    host = url.split("://", 1)[1].split("/", 1)[0].split(":")[0]
    try:
        ctx = ssl.create_default_context()
        with socket.create_connection((host, 443), timeout=10) as sock:
            with ctx.wrap_socket(sock, server_hostname=host) as s:
                cert = s.getpeercert()
        expires = datetime.strptime(cert["notAfter"], "%b %d %H:%M:%S %Y %Z")
        expires = expires.replace(tzinfo=timezone.utc)
        return (expires - datetime.now(timezone.utc)).days
    except Exception:
        return None  # if we can't read the cert, the uptime check covers it


# ---------- Discord ----------

def send(embed):
    if not WEBHOOK_URL:
        print("MONITOR_WEBHOOK_URL not set; would have posted:", embed["title"])
        return
    payload = {"embeds": [embed]}
    r = requests.post(WEBHOOK_URL, json=payload, timeout=15)
    if r.status_code == 429:
        time.sleep(float(r.json().get("retry_after", 5)) + 0.5)
        r = requests.post(WEBHOOK_URL, json=payload, timeout=15)
    r.raise_for_status()


def unix_now():
    return int(datetime.now(timezone.utc).timestamp())


def down_embed(name, url, reason, secs):
    return {
        "title": f"\U0001F534 {name} is DOWN",
        "url": url,
        "description": url,
        "color": 0xE74C3C,
        "fields": [
            {"name": "Reason", "value": reason, "inline": False},
            {"name": "Response time", "value": f"{secs:.1f}s", "inline": True},
            {"name": "Detected", "value": f"<t:{unix_now()}:F>", "inline": True},
        ],
        "footer": {"text": "Site Health Monitor"},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


def up_embed(name, url, detail, secs):
    speed = f"{secs:.1f}s" + (" (slow)" if secs > SLOW_SECONDS else "")
    return {
        "title": f"\U0001F7E2 {name} is back UP",
        "url": url,
        "description": url,
        "color": 0x2ECC71,
        "fields": [
            {"name": "Status", "value": detail, "inline": False},
            {"name": "Response time", "value": speed, "inline": True},
            {"name": "Recovered", "value": f"<t:{unix_now()}:F>", "inline": True},
        ],
        "footer": {"text": "Site Health Monitor"},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


def ssl_embed(name, url, days):
    return {
        "title": f"\u26A0\uFE0F {name} SSL certificate expires in {days} day(s)",
        "url": url,
        "description": "Renew the certificate before it expires to avoid an outage.",
        "color": 0xE67E22,
        "footer": {"text": "Site Health Monitor"},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


# ---------- main ----------

def main():
    state = load_state()

    for name, url, keyword in load_sites():
        entry = state.get(url, {})
        prev_ok = entry.get("ok")  # None = never checked before

        ok, reason, secs = check(url, keyword)
        print(f"{name}: {'UP' if ok else 'DOWN'} ({reason}, {secs:.1f}s)")

        # Uptime alerts: only on a change (or a first-ever DOWN)
        if prev_ok is None and not ok:
            send(down_embed(name, url, reason, secs))
        elif prev_ok is not None and prev_ok != ok:
            if ok:
                send(up_embed(name, url, reason, secs))
            else:
                send(down_embed(name, url, reason, secs))

        # SSL expiry: warn once when it drops under the threshold
        days = ssl_days_left(url)
        print(f"  SSL days left: {days}")
        ssl_warned = entry.get("ssl_warned", False)
        if days is not None:
            if days <= SSL_WARN_DAYS and not ssl_warned:
                send(ssl_embed(name, url, days))
                ssl_warned = True
            elif days > SSL_WARN_DAYS:
                ssl_warned = False  # renewed, so re-arm the warning

        state[url] = {
            "ok": ok,
            "reason": reason,
            "checked": datetime.now(timezone.utc).isoformat(),
            "ssl_days": days,
            "ssl_warned": ssl_warned,
        }

    save_state(state)


if __name__ == "__main__":
    main()
