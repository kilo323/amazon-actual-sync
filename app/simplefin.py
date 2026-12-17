"""Read-only SimpleFIN client backing the web UI's SimpleFIN tab.

Protocol reference: https://www.simplefin.org/protocol.html

Flow: base64 token -> claim URL -> POST claim -> Access URL (basic auth
embedded) -> GET /accounts?start-date&end-date.
"""

import base64
import binascii
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from app.config import DATA_DIR

logger = logging.getLogger(__name__)

TOKEN_ENV_VAR = "SIMPLE_FIN_TOKEN"
_REQUEST_TIMEOUT_SECONDS = 30
_CACHE_TTL_SECONDS = 120
_ACCESS_URL_FILENAME = ".simplefin-access.json"


class SimpleFINError(Exception):
    """User-facing SimpleFIN failure (bad config, network, or API error)."""

    def __init__(self, message: str, status: Optional[int] = None) -> None:
        super().__init__(message)
        self.status = status


# ---------------------------------------------------------------------------
# Token / Access URL
# ---------------------------------------------------------------------------

def load_token() -> Optional[str]:
    """Return the SimpleFIN token from the environment or a local .env file."""
    token = os.environ.get(TOKEN_ENV_VAR, "").strip()
    if token:
        return token
    try:
        lines = Path(".env").read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        if key.strip() == TOKEN_ENV_VAR:
            return value.strip().strip('"').strip("'") or None
    return None


def decode_claim_url(token: str) -> str:
    """Decode a base64 SimpleFIN token into its HTTPS claim URL."""
    raw = token.strip()
    if not raw:
        raise SimpleFINError(f"{TOKEN_ENV_VAR} is empty.")
    padded = raw + "=" * (-len(raw) % 4)
    try:
        decoded = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError) as exc:
        raise SimpleFINError(
            f"{TOKEN_ENV_VAR} is not a valid base64 SimpleFIN token."
        ) from exc
    parts = urllib.parse.urlsplit(decoded)
    if parts.scheme != "https":
        raise SimpleFINError("SimpleFIN claim URL must use https.")
    if not parts.netloc:
        raise SimpleFINError(f"{TOKEN_ENV_VAR} did not decode to a valid URL.")
    return decoded


def split_access_url(access_url: str) -> Tuple[str, Optional[str]]:
    """Split an Access URL into (base URL without credentials, auth header)."""
    parts = urllib.parse.urlsplit(access_url)
    if parts.scheme != "https":
        raise SimpleFINError("SimpleFIN access URL must use https.")
    if not parts.hostname:
        raise SimpleFINError("SimpleFIN access URL is missing a host.")
    netloc = parts.hostname + (f":{parts.port}" if parts.port else "")
    base = urllib.parse.urlunsplit((parts.scheme, netloc, parts.path.rstrip("/"), "", ""))
    auth: Optional[str] = None
    if parts.username is not None:
        credentials = urllib.parse.unquote(parts.username)
        if parts.password is not None:
            credentials += ":" + urllib.parse.unquote(parts.password)
        auth = "Basic " + base64.b64encode(credentials.encode("utf-8")).decode("ascii")
    return base, auth


_access_url: Optional[str] = None


def _access_url_file() -> Path:
    return Path(DATA_DIR) / _ACCESS_URL_FILENAME


def _load_access_url() -> Optional[str]:
    global _access_url
    if _access_url:
        return _access_url
    try:
        stored = _access_url_file().read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if stored:
        _access_url = stored
        return stored
    return None


def _save_access_url(access_url: str) -> None:
    global _access_url
    _access_url = access_url
    try:
        path = _access_url_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(access_url, encoding="utf-8")
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except OSError as exc:
        logger.debug("Could not persist SimpleFIN access URL: %s", exc)


def _clear_access_url() -> None:
    global _access_url
    _access_url = None
    try:
        _access_url_file().unlink()
    except OSError:
        pass


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

def _http_error(exc: urllib.error.HTTPError) -> SimpleFINError:
    if exc.code == 403:
        return SimpleFINError(
            "SimpleFIN rejected the request (HTTP 403). The token may have been "
            "claimed elsewhere or compromised - disable it in the SimpleFIN "
            "Bridge and create a new one.",
            status=403,
        )
    if exc.code == 402:
        return SimpleFINError(
            "SimpleFIN returned HTTP 402 (payment required).", status=402
        )
    return SimpleFINError(f"SimpleFIN request failed (HTTP {exc.code}).", status=exc.code)


def _http_request(
    url: str,
    method: str = "GET",
    auth: Optional[str] = None,
) -> bytes:
    headers = {
        "Accept": "application/json",
        "User-Agent": "amazon-actual-sync",
    }
    if auth:
        headers["Authorization"] = auth
    request = urllib.request.Request(url, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=_REQUEST_TIMEOUT_SECONDS) as response:
            return response.read()
    except urllib.error.HTTPError as exc:
        raise _http_error(exc) from exc
    except urllib.error.URLError as exc:
        raise SimpleFINError(f"Could not reach SimpleFIN: {exc.reason}") from exc


def claim_access_url(token: str) -> str:
    """POST the token's claim URL and return the Access URL."""
    claim_url = decode_claim_url(token)
    body = _http_request(claim_url, method="POST").decode("utf-8", errors="replace").strip()
    if not body:
        raise SimpleFINError("SimpleFIN claim returned an empty access URL.")
    if body.startswith("{"):
        try:
            body = str(json.loads(body).get("access_url") or "").strip()
        except json.JSONDecodeError:
            pass
        if not body:
            raise SimpleFINError("SimpleFIN claim response did not include an access URL.")
    split_access_url(body)  # validates scheme/host
    return body


# ---------------------------------------------------------------------------
# Date helpers
# ---------------------------------------------------------------------------

def _date_to_epoch(day: date) -> int:
    return int(datetime(day.year, day.month, day.day, tzinfo=timezone.utc).timestamp())


def _to_int(value: Any) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _to_number(value: Any) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _epoch_to_date(value: Any) -> Optional[str]:
    ts = _to_int(value)
    if not ts:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).date().isoformat()


def _epoch_to_iso(value: Any) -> Optional[str]:
    ts = _to_int(value)
    if not ts:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="seconds")


def build_account_query(start_date: date, end_date: date) -> Dict[str, str]:
    """Build GET /accounts query params; end_date is inclusive, API end is exclusive."""
    return {
        "start-date": str(_date_to_epoch(start_date)),
        "end-date": str(_date_to_epoch(end_date + timedelta(days=1))),
        "pending": "1",
        # v2 exposes per-login connection ids (conn_id); some servers report
        # only v1 on /info but still honor an explicit version=2 request.
        "version": "2",
    }


# ---------------------------------------------------------------------------
# Fetch + cache
# ---------------------------------------------------------------------------

_cache_lock = threading.Lock()
_cache: Dict[Tuple[date, date], Tuple[float, Dict[str, Any], str]] = {}


def _get_accounts(access_url: str, start_date: date, end_date: date) -> Dict[str, Any]:
    base, auth = split_access_url(access_url)
    query = build_account_query(start_date, end_date)
    try:
        return _request_accounts(base, auth, query)
    except SimpleFINError as exc:
        if exc.status not in (400, 404, 422, 501):
            raise
        logger.info("SimpleFIN server rejected version=2 - falling back to v1")
        query.pop("version", None)
        return _request_accounts(base, auth, query)


def _request_accounts(
    base: str, auth: Optional[str], query: Dict[str, str]
) -> Dict[str, Any]:
    body = _http_request(f"{base}/accounts?{urllib.parse.urlencode(query)}", auth=auth)
    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        raise SimpleFINError("SimpleFIN returned invalid JSON.") from exc
    if not isinstance(payload, dict):
        raise SimpleFINError("SimpleFIN returned an unexpected response.")
    return payload


def _request_account_set(start_date: date, end_date: date) -> Dict[str, Any]:
    token = load_token()
    if not token:
        raise SimpleFINError(
            f"{TOKEN_ENV_VAR} is not set. Add it to .env (or the environment) "
            "to view SimpleFIN transactions."
        )
    access_url = _load_access_url()
    if access_url:
        try:
            return _get_accounts(access_url, start_date, end_date)
        except SimpleFINError as exc:
            if exc.status not in (401, 403):
                raise
            logger.warning("Cached SimpleFIN access URL rejected - re-claiming token")
            _clear_access_url()
    access_url = claim_access_url(token)
    _save_access_url(access_url)
    return _get_accounts(access_url, start_date, end_date)


def fetch_account_set(
    start_date: date, end_date: date, refresh: bool = False
) -> Tuple[Dict[str, Any], str]:
    """Fetch and parse accounts/transactions for the date range.

    Returns (parsed account set, fetched_at ISO timestamp). Results are cached
    briefly so filter tweaks don't hammer the SimpleFIN API.
    """
    key = (start_date, end_date)
    with _cache_lock:
        entry = _cache.get(key)
    if entry and not refresh and (time.monotonic() - entry[0]) < _CACHE_TTL_SECONDS:
        return entry[1], entry[2]

    payload = _request_account_set(start_date, end_date)
    parsed = parse_account_set(payload)
    fetched_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with _cache_lock:
        _cache[key] = (time.monotonic(), parsed, fetched_at)
    return parsed, fetched_at


# ---------------------------------------------------------------------------
# Parsing / filtering (pure)
# ---------------------------------------------------------------------------

def _transaction_sort_key(txn: Dict[str, Any]) -> Tuple[int, str, str]:
    # Unknown/pending dates first, then newest posted date, then id.
    if not txn.get("posted"):
        return (1, "", str(txn.get("id") or ""))
    return (0, txn.get("posted") or "", str(txn.get("id") or ""))


def _normalize_transaction(
    txn: Dict[str, Any],
    account: Dict[str, Any],
    institution: str,
    connection_id: Optional[str] = None,
) -> Dict[str, Any]:
    extra = txn.get("extra")
    return {
        "id": str(txn.get("id") or ""),
        "account_id": str(account.get("id") or ""),
        "account_name": str(account.get("name") or ""),
        "institution": institution,
        "connection_id": connection_id,
        "posted": _epoch_to_date(txn.get("posted")),
        "posted_at": _epoch_to_iso(txn.get("posted")),
        "transacted_at": _epoch_to_iso(txn.get("transacted_at")),
        "amount": _to_number(txn.get("amount")),
        "description": str(txn.get("description") or ""),
        "pending": bool(txn.get("pending")),
        "extra": extra if isinstance(extra, dict) else None,
    }


def parse_account_set(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Normalize a SimpleFIN Account Set (protocol v1 or v2)."""
    errors: List[Dict[str, str]] = []
    for item in payload.get("errlist") or []:
        if isinstance(item, dict):
            errors.append(
                {"code": str(item.get("code") or ""), "msg": str(item.get("msg") or "")}
            )
        else:
            errors.append({"code": "", "msg": str(item)})
    for message in payload.get("errors") or []:  # legacy v1 field
        errors.append({"code": "", "msg": str(message)})

    connections = {
        conn.get("conn_id"): conn
        for conn in payload.get("connections") or []
        if isinstance(conn, dict)
    }

    accounts: List[Dict[str, Any]] = []
    for account in payload.get("accounts") or []:
        if not isinstance(account, dict):
            continue
        org = account.get("org") if isinstance(account.get("org"), dict) else {}
        connection = connections.get(account.get("conn_id")) or {}
        institution = str(
            connection.get("org_name")
            or connection.get("name")
            or org.get("name")
            or org.get("domain")
            or ""
        )
        connection_name = str(
            connection.get("name") or org.get("name") or org.get("domain") or ""
        )
        raw_connection_id = connection.get("conn_id") or org.get("id") or org.get("domain")
        connection_id = str(raw_connection_id) if raw_connection_id else None
        transactions = [
            _normalize_transaction(txn, account, institution, connection_id)
            for txn in account.get("transactions") or []
            if isinstance(txn, dict)
        ]
        transactions.sort(key=_transaction_sort_key, reverse=True)
        accounts.append(
            {
                "id": str(account.get("id") or ""),
                "name": str(account.get("name") or ""),
                "institution": institution,
                "connection_name": connection_name,
                "connection_id": connection_id,
                "currency": str(account.get("currency") or ""),
                "balance": _to_number(account.get("balance")),
                "balance_date": _epoch_to_date(account.get("balance-date")),
                "transactions": transactions,
            }
        )
    accounts.sort(key=lambda a: (a["institution"].lower(), a["name"].lower()))
    return {"errors": errors, "accounts": accounts}


def _search_blob(txn: Dict[str, Any]) -> str:
    parts = [
        txn.get("description") or "",
        txn.get("id") or "",
        txn.get("account_name") or "",
        txn.get("institution") or "",
        txn.get("connection_id") or "",
        txn.get("posted") or "",
    ]
    amount = txn.get("amount")
    if amount is not None:
        parts.append(f"{amount:.2f}")
        parts.append(f"{abs(amount):.2f}")
    if txn.get("extra"):
        parts.append(json.dumps(txn["extra"], sort_keys=True, default=str))
    return " ".join(parts).casefold()


def filter_transactions(
    parsed: Dict[str, Any],
    account_id: Optional[str] = None,
    query: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Flatten accounts into one list, filtered by account id and free text."""
    transactions = [
        txn for account in parsed.get("accounts", []) for txn in account["transactions"]
    ]
    if account_id:
        transactions = [t for t in transactions if t["account_id"] == account_id]
    needle = (query or "").strip().casefold()
    if needle:
        transactions = [t for t in transactions if needle in _search_blob(t)]
    transactions.sort(key=_transaction_sort_key, reverse=True)
    return transactions
