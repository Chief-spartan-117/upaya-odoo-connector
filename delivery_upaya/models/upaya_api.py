"""Thin client for the Upaya Client API (v1) plus the pure helpers around it.

Nothing in here touches the ORM, so it can be tested without a database.
The API key is only ever placed in the X-API-Key header and is never logged.
"""
import logging
import re
import time
from datetime import datetime, timedelta
from urllib.parse import urlparse

import requests

_logger = logging.getLogger(__name__)

STAGING_URL = "https://staging-api.upaya.com.np/api/v1/client"
PRODUCTION_URL = "https://portal-api.upaya.com.np/api/v1/client"
API_KEY_LENGTH = 32
# Upaya's public tracking page (the same one their website uses): ?tracking=<code>
PUBLIC_TRACKING_URL = "https://upaya.com.np/track/?tracking=<shipmenttrackingnumber>"
MAX_COD = 500000
MAX_BATCH = 100
MAX_ADDRESS = 100
MAX_NAME = 100
MAX_LANDMARK = 250
MAX_NOTE = 250
MAX_DESCRIPTION = 2500
DEFAULT_TIMEOUT = 30

SERVICE_TYPES = [
    ("3", "Door To Door Delivery"),
    ("9", "Door To Branch Delivery"),
    ("5", "Branch To Branch Delivery"),
    ("6", "Activation Delivery"),
    ("7", "Bulk Delivery"),
]

# ---------------------------------------------------------------------------
# Order statuses (webhook / order-list values)
# ---------------------------------------------------------------------------
FINAL_STATUSES = {"delivered", "returned-to-vendor", "cancelled", "loss-and-damage", "dispose"}
EXCEPTION_STATUSES = {"hold", "redirected"}
# Rank = how far along the journey the status is. Statuses that can legitimately
# repeat or swap (failed pickup <-> assigned, failed delivery <-> dispatched) share a rank.
STATUS_RANK = {
    "unassigned-pickup": 10,
    "assigned-pickup": 20,
    "failed-pickup": 20,
    "picked-up-by-rider": 30,
    "inbound-at-warehouse": 40,
    "midmile-sortation": 50,
    "prepared-for-transit": 55,
    "in-transit-to-hub": 60,
    "in-transit": 60,
    "received-at-hub": 65,
    "ready-for-dispatch": 70,
    "dispatched-with-rider": 80,
    "on-field-failed-delivery": 80,
    "followup-for-return": 110,
    "confirmed-for-return": 115,
    "return-processed-from-hub": 120,
    "return-received-at-central-facility": 125,
    "out-for-return": 130,
    "on-field-failed-return": 130,
}


def status_slug(display):
    """'Picked Up By Rider' (track-order) -> 'picked-up-by-rider' (webhook value)."""
    return re.sub(r"\s+", "-", (display or "").strip().lower())


def status_label(slug):
    return (slug or "").replace("-", " ").title()


def evaluate_status(current, progress, new):
    """Decide whether a status update should be applied.

    Webhooks are unordered, can repeat and are never retried, so every update is checked.
    Returns (apply, reason, new_progress).
    """
    progress = progress or 0
    if not new:
        return False, "empty", progress
    if new == current:
        return False, "duplicate", progress
    if current in FINAL_STATUSES:
        return False, "already_final", progress
    if new in FINAL_STATUSES or new in EXCEPTION_STATUSES:
        return True, "applied", progress
    rank = STATUS_RANK.get(new)
    if rank is None:  # a status Upaya added later: show it, treat the order as in progress
        return True, "unknown_status", progress
    if rank < progress:
        return False, "out_of_order", progress
    return True, "applied", max(progress, rank)


# ---------------------------------------------------------------------------
# Field helpers
# ---------------------------------------------------------------------------
def normalize_phone(raw):
    """Return a 10 digit Nepal mobile number, or None when it cannot be made one."""
    digits = re.sub(r"\D", "", raw or "")
    if digits.startswith("00977"):
        digits = digits[5:]
    elif digits.startswith("977") and len(digits) == 13:
        digits = digits[3:]
    if len(digits) == 10 and digits.startswith("9"):
        return digits
    return None


def sanitize_reference(name):
    """order_reference_id accepts only letters, numbers, underscore and space (max 250)."""
    return re.sub(r"[^A-Za-z0-9_ ]", "_", name or "")[:250]


def parse_amount(value):
    """Upaya sends some amounts as text ("150", "Rs. 2450"). Returns a float or None."""
    if value in (None, "", "N/A"):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    match = re.search(r"-?\d[\d,]*(?:\.\d+)?", str(value))   # skips prefixes such as "Rs."
    if not match:
        return None
    return float(match.group().replace(",", ""))


_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}
NEPAL_OFFSET = timedelta(hours=5, minutes=45)


def parse_history_time(text):
    """'06-Oct-2026, 11:20:14' (Nepal time, UTC+05:45) -> naive UTC datetime, or None."""
    match = re.match(r"\s*(\d{1,2})-([A-Za-z]{3})[A-Za-z]*-(\d{4}),?\s+(\d{1,2}):(\d{2}):(\d{2})", text or "")
    if not match or match.group(2).lower() not in _MONTHS:
        return None
    day, mon, year, hh, mm, ss = match.groups()
    try:
        return datetime(int(year), _MONTHS[mon.lower()], int(day), int(hh), int(mm), int(ss)) - NEPAL_OFFSET
    except ValueError:
        return None


def safe_proof_url(url):
    """Keep only https links on upaya.com.np (or its subdomains): never store an arbitrary address."""
    if not isinstance(url, str) or not url or len(url) > 500:
        return None
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not (host == "upaya.com.np" or host.endswith(".upaya.com.np")):
        return None
    return url.strip()


def normalize_reference(ref):
    """Upaya strips spaces and a 'ref-' prefix from references it echoes back."""
    ref = (ref or "").replace(" ", "")
    return ref[4:] if ref.lower().startswith("ref-") else ref


# ---------------------------------------------------------------------------
# HTTP client
# ---------------------------------------------------------------------------
class UpayaApiError(Exception):
    def __init__(self, message, status=None, retry_after=None):
        super().__init__(message)
        self.message = message
        self.status = status
        self.retry_after = retry_after


class UpayaTimeout(UpayaApiError):
    """No usable answer (timeout / connection lost): the request may or may not have been processed."""


def _sleep(seconds):
    time.sleep(seconds)


class UpayaClient:
    def __init__(self, base_url, api_key, timeout=DEFAULT_TIMEOUT, debug=False):
        self.base_url = base_url.rstrip("/")
        self._api_key = api_key
        self.timeout = timeout
        self.debug = debug

    # -- transport ---------------------------------------------------------
    def _http(self, method, url, params=None, payload=None):
        """One HTTP attempt. Returns (status_code, parsed_body, headers). Patched in tests."""
        headers = {"X-API-Key": self._api_key, "Accept": "application/json"}
        if payload is not None:
            headers["Content-Type"] = "application/json"
        try:
            resp = requests.request(method, url, params=params, json=payload,
                                    headers=headers, timeout=self.timeout)
        except (requests.Timeout, requests.ConnectionError) as exc:
            raise UpayaTimeout("Upaya did not answer (%s)." % exc.__class__.__name__) from None
        except requests.RequestException as exc:
            raise UpayaApiError("Could not reach Upaya (%s)." % exc.__class__.__name__) from None
        try:
            body = resp.json()
        except ValueError:
            body = {"_raw": (resp.text or "")[:300]}
        return resp.status_code, body, resp.headers

    @staticmethod
    def _error_message(status, body):
        if isinstance(body, dict):
            errors = body.get("errors")
            if isinstance(errors, list) and errors:
                first = errors[0] if isinstance(errors[0], dict) else {}
                msg = first.get("detail") or first.get("title")
                if msg:
                    return str(msg)
            if body.get("message"):
                return str(body["message"])
        return "Upaya returned HTTP %s." % status

    def call(self, method, path, params=None, payload=None):
        """Call an endpoint. Only GETs are retried (once); writes are never repeated automatically."""
        url = "%s/%s" % (self.base_url, path.lstrip("/"))
        safe_to_retry = method.upper() == "GET"
        attempts = 2 if safe_to_retry else 1
        for attempt in range(attempts):
            status, body, headers = self._http(method.upper(), url, params, payload)
            if self.debug:
                _logger.info("Upaya %s %s -> %s", method.upper(), path, status)
            if status < 300:
                return body
            retry_after = None
            try:
                retry_after = int(headers.get("Retry-After")) if headers.get("Retry-After") else None
            except (TypeError, ValueError):
                retry_after = None
            last = attempt == attempts - 1
            if safe_to_retry and not last and (status == 429 or status >= 500):
                _sleep(min(retry_after or 1, 10))
                continue
            raise UpayaApiError(self._error_message(status, body), status=status, retry_after=retry_after)
        raise UpayaApiError("Upaya request failed.")  # pragma: no cover

    # -- endpoints ---------------------------------------------------------
    def locations(self):
        body = self.call("GET", "/locations")
        return body.get("data") or []

    def ping(self):
        """Cheapest authenticated read, used by 'Test connection'."""
        self.call("GET", "/locations", params={"pagination": "true", "per_page": 1})
        return True

    def product_categories(self):
        body = self.call("GET", "/productCategories")
        cats = ((body.get("data") or {}).get("productCategories")) or {}
        return {int(k): v for k, v in cats.items()}

    def rate(self, initial_weight, location_id, service_type_id, order_type="delivery_order"):
        body = self.call("POST", "/order-rates", payload={
            "initial_weight": initial_weight,
            "location_id": location_id,
            "service_type_id": service_type_id,
            "order_type": order_type,
        })
        return body.get("data") or {}

    def add_orders(self, orders):
        if not 0 < len(orders) <= MAX_BATCH:
            raise UpayaApiError("Send between 1 and %d orders per request." % MAX_BATCH)
        body = self.call("POST", "/add-order", payload={"orders": orders})
        return ((body.get("data") or {}).get("data")) or []

    def track(self, tracking_code):
        body = self.call("GET", "/track-order/%s" % tracking_code)
        return body.get("data") or {}

    def list_orders(self, keyword=None, status=None, page=None):
        params = {k: v for k, v in {"keyword": keyword, "status": status, "page": page}.items() if v}
        body = self.call("GET", "/order-lists", params=params)
        return body.get("data") or []

    def update_cod(self, tracking_code, amount):
        return self.call("PUT", "/update-order/%s" % tracking_code, payload={"cod_amount": amount})

    def add_comment(self, tracking_code, comment):
        return self.call("POST", "/orders/%s/comments" % tracking_code, payload={"comment": comment})

    def set_webhook(self, url):
        return self.call("PUT", "/update-webhook", payload={"webhook_url": url})
