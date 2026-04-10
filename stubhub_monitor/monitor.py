#!/usr/bin/env python3
"""
StubHub Price Monitor Bot
Polls StubHub event pages for the lowest ticket price and sends alerts
(email and/or Slack) when a price drops at or below your set threshold.

Usage:
    python monitor.py              # Run continuous monitor loop
    python monitor.py --once       # Check all events once and exit
    python monitor.py --url URL    # Spot-check a single StubHub event URL
"""

import argparse
import json
import logging
import random
import re
import smtplib
import sys
import time
import urllib.request
import urllib.error
from datetime import datetime, timedelta
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

import requests
from bs4 import BeautifulSoup

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

SCRIPT_DIR = Path(__file__).parent
CONFIG_PATH = SCRIPT_DIR / "config.json"
PRICE_LOG_PATH = SCRIPT_DIR / "price_log.json"
LOG_PATH = SCRIPT_DIR / "monitor.log"

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(LOG_PATH),
    ],
)
log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# HTTP headers — mimic a real browser to avoid bot detection
# ---------------------------------------------------------------------------

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/123.0.0.0 Safari/537.36"
    ),
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;"
        "q=0.9,image/avif,image/webp,*/*;q=0.8"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "gzip, deflate, br",
    "DNT": "1",
    "Connection": "keep-alive",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Cache-Control": "max-age=0",
}

# ---------------------------------------------------------------------------
# Config & persistence helpers
# ---------------------------------------------------------------------------


def load_config() -> dict:
    if not CONFIG_PATH.exists():
        log.error("config.json not found at %s", CONFIG_PATH)
        log.error("Copy config.json.example to config.json and fill in your settings.")
        sys.exit(1)
    with open(CONFIG_PATH) as f:
        return json.load(f)


def load_price_log() -> dict:
    if PRICE_LOG_PATH.exists():
        with open(PRICE_LOG_PATH) as f:
            return json.load(f)
    return {}


def save_price_log(data: dict) -> None:
    with open(PRICE_LOG_PATH, "w") as f:
        json.dump(data, f, indent=2)


# ---------------------------------------------------------------------------
# Price extraction — multiple strategies, most specific first
# ---------------------------------------------------------------------------


def _search_dict(obj, keys: set, depth: int = 0, max_depth: int = 12):
    """Recursively search a nested dict/list for any key in `keys`."""
    if depth > max_depth:
        return None
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in keys and isinstance(v, (int, float)) and v > 0:
                return float(v)
            found = _search_dict(v, keys, depth + 1, max_depth)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for item in obj[:30]:
            found = _search_dict(item, keys, depth + 1, max_depth)
            if found is not None:
                return found
    return None


PRICE_KEYS = {
    "minPrice",
    "lowPrice",
    "startingPrice",
    "cheapestListingPrice",
    "minTicketPrice",
    "lowestPrice",
    "currentPrice",
    "minListingPrice",
    "ticketLowPrice",
}

PRICE_PATTERNS = [
    r'"minPrice"\s*:\s*(\d+(?:\.\d+)?)',
    r'"lowPrice"\s*:\s*(\d+(?:\.\d+)?)',
    r'"startingPrice"\s*:\s*(\d+(?:\.\d+)?)',
    r'"cheapestListingPrice"\s*:\s*(\d+(?:\.\d+)?)',
    r'"minListingPrice"\s*:\s*(\d+(?:\.\d+)?)',
    r'[Ff]rom\s+\$\s*(\d+(?:\.\d+)?)',
    r'[Ss]tarting\s+(?:at\s+)?\$\s*(\d+(?:\.\d+)?)',
    r'[Ll]owest\s+[Pp]rice[^\d]*\$\s*(\d+(?:\.\d+)?)',
    # Matches things like "as low as $85"
    r'as\s+low\s+as\s+\$\s*(\d+(?:\.\d+)?)',
]


def extract_price(html: str) -> float | None:
    """
    Try multiple strategies to extract the lowest available ticket price
    from a StubHub event page HTML.
    """
    soup = BeautifulSoup(html, "lxml")

    # --- Strategy 1: JSON-LD structured data (schema.org Event / Offer) ---
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string or "")
            if isinstance(data, list):
                data = data[0]
            if not isinstance(data, dict):
                continue
            offers = data.get("offers")
            if isinstance(offers, dict):
                low = offers.get("lowPrice") or offers.get("price")
                if low:
                    return float(low)
            elif isinstance(offers, list):
                prices = [
                    float(o["lowPrice"] or o["price"])
                    for o in offers
                    if isinstance(o, dict) and (o.get("lowPrice") or o.get("price"))
                ]
                if prices:
                    return min(prices)
        except (json.JSONDecodeError, TypeError, ValueError, KeyError):
            continue

    # --- Strategy 2: Next.js __NEXT_DATA__ embedded JSON ---
    next_script = soup.find("script", id="__NEXT_DATA__")
    if next_script:
        try:
            data = json.loads(next_script.string or "")
            price = _search_dict(data, PRICE_KEYS)
            if price:
                return price
        except (json.JSONDecodeError, TypeError):
            pass

    # --- Strategy 3: Any other inline <script> JSON blobs ---
    for script in soup.find_all("script"):
        text = script.string or ""
        if len(text) < 50:
            continue
        # Quick pre-filter: only parse if it looks like it has price data
        if not any(k in text for k in ("minPrice", "lowPrice", "startingPrice")):
            continue
        try:
            # Try to extract JSON objects from the script
            json_blobs = re.findall(r"\{[^{}]{20,}\}", text)
            for blob in json_blobs[:10]:
                try:
                    data = json.loads(blob)
                    price = _search_dict(data, PRICE_KEYS, max_depth=4)
                    if price:
                        return price
                except (json.JSONDecodeError, ValueError):
                    continue
        except Exception:
            continue

    # --- Strategy 4: Regex patterns against the raw HTML ---
    for pattern in PRICE_PATTERNS:
        match = re.search(pattern, html)
        if match:
            try:
                candidate = float(match.group(1))
                # Sanity check: ticket prices are rarely < $1 or > $100,000
                if 1.0 <= candidate <= 100_000:
                    return candidate
            except ValueError:
                continue

    return None


# ---------------------------------------------------------------------------
# Fetching
# ---------------------------------------------------------------------------


def fetch_lowest_price(url: str, session: requests.Session) -> float | None:
    """Fetch a StubHub event page and return the lowest ticket price found."""
    try:
        resp = session.get(url, headers=HEADERS, timeout=20, allow_redirects=True)
        resp.raise_for_status()
        return extract_price(resp.text)
    except requests.exceptions.HTTPError as exc:
        status = exc.response.status_code if exc.response else "?"
        if status == 403:
            log.warning(
                "Received 403 Forbidden for %s — StubHub may be blocking "
                "the request. Try rotating your User-Agent or adding cookies.",
                url,
            )
        else:
            log.error("HTTP %s error fetching %s", status, url)
    except requests.exceptions.ConnectionError:
        log.error("Connection error fetching %s — check your network.", url)
    except requests.exceptions.Timeout:
        log.error("Request timed out for %s", url)
    except requests.exceptions.RequestException as exc:
        log.error("Request failed for %s: %s", url, exc)
    return None


# ---------------------------------------------------------------------------
# Alerts
# ---------------------------------------------------------------------------


def _already_alerted_recently(history: list, cooldown_minutes: int = 60) -> bool:
    """Return True if an alert was already sent within the cooldown window."""
    cutoff = datetime.now() - timedelta(minutes=cooldown_minutes)
    for entry in reversed(history):
        if entry.get("alerted"):
            try:
                ts = datetime.fromisoformat(entry["timestamp"])
                if ts >= cutoff:
                    return True
            except (ValueError, KeyError):
                pass
    return False


def send_email_alert(
    cfg: dict,
    event_name: str,
    price: float,
    threshold: float,
    url: str,
) -> None:
    email_cfg = cfg.get("alerts", {}).get("email", {})
    if not email_cfg.get("enabled"):
        return

    subject = f"[StubHub Alert] {event_name} — tickets now ${price:.2f}!"
    body = (
        f"Price Alert!\n\n"
        f"Event:           {event_name}\n"
        f"Current lowest:  ${price:.2f}\n"
        f"Your threshold:  ${threshold:.2f}\n"
        f"Savings:         ${threshold - price:.2f} under your limit\n\n"
        f"Buy now: {url}\n\n"
        f"---\nChecked at: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
    )

    msg = MIMEMultipart()
    msg["From"] = email_cfg["username"]
    msg["To"] = email_cfg["to"]
    msg["Subject"] = subject
    msg.attach(MIMEText(body, "plain"))

    try:
        with smtplib.SMTP(email_cfg["smtp_host"], email_cfg["smtp_port"]) as server:
            server.ehlo()
            server.starttls()
            server.login(email_cfg["username"], email_cfg["password"])
            server.send_message(msg)
        log.info("Email alert sent for '%s'", event_name)
    except smtplib.SMTPAuthenticationError:
        log.error(
            "Email authentication failed. If using Gmail, make sure you are "
            "using an App Password (not your account password)."
        )
    except Exception as exc:
        log.error("Failed to send email alert: %s", exc)


def send_slack_alert(
    cfg: dict,
    event_name: str,
    price: float,
    threshold: float,
    url: str,
) -> None:
    slack_cfg = cfg.get("alerts", {}).get("slack", {})
    webhook_url = slack_cfg.get("webhook_url", "")
    if not slack_cfg.get("enabled") or not webhook_url:
        return

    text = (
        f":ticket: *Price Alert: {event_name}*\n"
        f">Current lowest price: *${price:.2f}*\n"
        f">Your threshold: ${threshold:.2f}  "
        f"(${threshold - price:.2f} under your limit)\n"
        f"><{url}|View tickets on StubHub>"
    )
    payload = json.dumps({"text": text}).encode()

    try:
        req = urllib.request.Request(
            webhook_url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            if resp.status != 200:
                log.error("Slack webhook returned HTTP %s", resp.status)
            else:
                log.info("Slack alert sent for '%s'", event_name)
    except urllib.error.URLError as exc:
        log.error("Failed to send Slack alert: %s", exc)


def fire_alerts(
    cfg: dict,
    event_name: str,
    price: float,
    threshold: float,
    url: str,
) -> None:
    """Print a console alert, then fire all configured notification channels."""
    bar = "=" * 60
    print(f"\n{bar}")
    print(f"  PRICE ALERT  |  {event_name}")
    print(f"  Lowest price : ${price:.2f}")
    print(f"  Your limit   : ${threshold:.2f}")
    print(f"  URL          : {url}")
    print(f"{bar}\n")

    send_email_alert(cfg, event_name, price, threshold, url)
    send_slack_alert(cfg, event_name, price, threshold, url)


# ---------------------------------------------------------------------------
# Core check loop
# ---------------------------------------------------------------------------


def check_event(
    event: dict,
    cfg: dict,
    price_log: dict,
    session: requests.Session,
) -> None:
    """Fetch price for one event, log it, and alert if threshold is crossed."""
    name = event.get("name", "Unknown Event")
    url = event["url"]
    threshold = float(event["max_price"])
    alert_cooldown = int(cfg.get("alert_cooldown_minutes", 60))

    price = fetch_lowest_price(url, session)

    if price is None:
        log.warning("Could not retrieve price for '%s' — skipping.", name)
        return

    log.info("%-45s  current=$%-8.2f  threshold=$%.2f", name, price, threshold)

    # --- Update price history ---
    entry_key = url
    if entry_key not in price_log:
        price_log[entry_key] = {"name": name, "url": url, "history": []}

    record = {"timestamp": datetime.now().isoformat(), "price": price}
    price_log[entry_key]["history"].append(record)
    # Keep history bounded
    price_log[entry_key]["history"] = price_log[entry_key]["history"][-1000:]

    # --- Alert if at or below threshold ---
    if price <= threshold:
        history = price_log[entry_key]["history"]
        if _already_alerted_recently(history, cooldown_minutes=alert_cooldown):
            log.info(
                "  └─ below threshold but alert already sent within %d min — skipping.",
                alert_cooldown,
            )
        else:
            fire_alerts(cfg, name, price, threshold, url)
            record["alerted"] = True


def run_once(cfg: dict) -> None:
    """Check all configured events exactly once."""
    events = cfg.get("events", [])
    if not events:
        log.warning("No events in config.json — nothing to check.")
        return

    session = requests.Session()
    price_log = load_price_log()

    for i, event in enumerate(events):
        if i > 0:
            # Polite delay between requests
            time.sleep(random.uniform(2.0, 5.0))
        check_event(event, cfg, price_log, session)

    save_price_log(price_log)
    log.info("Done. Price log saved to %s", PRICE_LOG_PATH)


def run_loop(cfg: dict) -> None:
    """Continuously check all events on the configured interval."""
    interval_min = int(cfg.get("check_interval_minutes", 30))
    events = cfg.get("events", [])

    if not events:
        log.warning("No events in config.json — nothing to monitor.")
        return

    log.info(
        "StubHub Price Monitor started — watching %d event(s) every %d min.",
        len(events),
        interval_min,
    )

    session = requests.Session()

    while True:
        log.info("--- Checking prices (%s) ---", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        price_log = load_price_log()

        for i, event in enumerate(events):
            if i > 0:
                time.sleep(random.uniform(2.0, 5.0))
            check_event(event, cfg, price_log, session)

        save_price_log(price_log)
        log.info("Next check in %d minutes.", interval_min)
        time.sleep(interval_min * 60)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main() -> None:
    parser = argparse.ArgumentParser(
        description="StubHub ticket price monitor — alerts you when prices drop.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Check all configured events once and exit (no loop).",
    )
    parser.add_argument(
        "--url",
        metavar="STUBHUB_URL",
        help="Spot-check a single StubHub event URL and print the price.",
    )
    args = parser.parse_args()

    if args.url:
        # Quick spot-check mode — no config needed
        session = requests.Session()
        price = fetch_lowest_price(args.url, session)
        if price is not None:
            print(f"Lowest price found: ${price:.2f}")
        else:
            print("Could not extract a price from that page.")
            sys.exit(1)
        return

    cfg = load_config()

    if args.once:
        run_once(cfg)
    else:
        run_loop(cfg)


if __name__ == "__main__":
    main()
