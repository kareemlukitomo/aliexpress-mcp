"""Read-only AliExpress buyer session over MTop.

The catalog client in ``aliexpress_client`` is anonymous. This module adds an
opt-in buyer surface that authenticates with a Firefox-derived Netscape cookie
jar. The jar is a mounted Secret. At startup the session copies it to /tmp,
signs MTop calls with ``_m_h5_tk``, and rotates the ``_m_h5_tk`` /
``_m_h5_tk_enc`` pair atomically when AliExpress expires it.

Boundaries:
  * Read-only calls only. There is no cart, checkout, review or address code.
  * No challenge solving. ``x5sec`` / Baxia / ``FAIL_SYS_USER_VALIDATE`` become
    ``challenge_required`` and stop.
  * No cookie values in logs. Only names and expiries are logged.
  * One writer. A single process owns the jar and serialises every call.
"""

from __future__ import annotations

import hashlib
import http.cookiejar
import json
import logging
import os
import random
import re
import shutil
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

log = logging.getLogger("aliexpress-mcp.buyer")

APP_KEY = "12574478"
MTOP_BASE = "https://acs.aliexpress.com"
LIST_API = "mtop.aliexpress.trade.buyer.order.list"
DETAIL_API = "mtop.aliexpress.trade.buyer.order.detail"
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0"
REFERER = "https://www.aliexpress.com/"

AUTHENTICATED = "authenticated"
REAUTH_REQUIRED = "reauth_required"
CHALLENGE_REQUIRED = "challenge_required"
RATE_LIMITED = "rate_limited"
UPSTREAM_CHANGED = "upstream_changed"
UPSTREAM_ERROR = "upstream_error"
DISABLED = "disabled"

STATUS_ALIASES = {
    "all": "all",
    "to_pay": "unpaid",
    "unpaid": "unpaid",
    "processing": "processing",
    "shipped": "shipped",
    "completed": "completed",
    "deleted": "recycle",
    "recycle": "recycle",
}

_HINTS = {
    REAUTH_REQUIRED: (
        "The buyer session is stale or missing. Re-capture the Firefox cookie "
        "snapshot and update the aliexpress-buyer Secret."
    ),
    CHALLENGE_REQUIRED: (
        "AliExpress requires verification. Complete it in Firefox, then refresh "
        "the snapshot. This server does not solve challenges."
    ),
    RATE_LIMITED: "AliExpress rate-limited the buyer session. Wait and retry.",
    UPSTREAM_CHANGED: (
        "AliExpress changed the buyer response. The buyer tool may need an update."
    ),
    UPSTREAM_ERROR: "AliExpress returned an error for the buyer request. Retry later.",
}


class BuyerError(RuntimeError):
    """A buyer request failure with a stable class and a short human hint."""

    def __init__(self, code: str, hint: str) -> None:
        self.code = code
        self.hint = hint
        super().__init__(f"{code}: {hint}")


def sign(token: str, timestamp: str, data: str) -> str:
    """MTop signature: md5(token&t&appKey&data)."""
    return hashlib.md5(f"{token}&{timestamp}&{APP_KEY}&{data}".encode()).hexdigest()


def parse_h5_expiry(value: str) -> Optional[str]:
    """Read the ISO expiry embedded in ``_m_h5_tk`` (``<hex>_<epoch_ms>``)."""
    if not value:
        return None
    try:
        milliseconds = int(value.rsplit("_", 1)[1])
    except (IndexError, ValueError):
        return None
    return _iso(milliseconds / 1000)


def normalize_status(value: str) -> str:
    """Map a tool status name to the AliExpress ``orderStatus`` code."""
    key = str(value or "all").strip().lower()
    if key not in STATUS_ALIASES:
        raise ValueError(
            "status must be one of: all, to_pay, processing, shipped, completed, deleted"
        )
    return STATUS_ALIASES[key]


def classify_ret(ret: str) -> Optional[str]:
    """Map an MTop ``ret`` string to a failure class. ``None`` means success."""
    if not ret:
        return UPSTREAM_CHANGED
    if "SUCCESS" in ret:
        return None
    if any(
        marker in ret
        for marker in (
            "TOKEN_EXOIRED",
            "TOKEN_EXPIRED",
            "TOKEN_EMPTY",
            "SESSION_EXPIRED",
            "FAIL_SYS_LOGIN",
        )
    ):
        return REAUTH_REQUIRED
    if any(marker in ret for marker in ("TRAFFIC_LIMIT", "FREQUENCY")):
        return RATE_LIMITED
    if any(
        marker in ret
        for marker in (
            "FAIL_SYS_USER_VALIDATE",
            "RGV587",
            "x5sec",
            "punish",
            "captcha",
            "baxia",
        )
    ):
        return CHALLENGE_REQUIRED
    if any(marker in ret for marker in ("FAIL_SYS_API_NOT_FOUNDED", "PARSE_ERROR")):
        return UPSTREAM_CHANGED
    return UPSTREAM_ERROR


def classify_http(status: int, body: bytes = b"") -> str:
    """Map an HTTP failure to the same five classes."""
    text = body[:4096].decode("utf-8", "ignore").lower()
    if status == 429:
        return RATE_LIMITED
    if status == 401:
        return REAUTH_REQUIRED
    if status == 403:
        if any(
            marker in text
            for marker in ("x5sec", "punish", "rgv587", "user_validate", "captcha", "baxia")
        ):
            return CHALLENGE_REQUIRED
        return UPSTREAM_ERROR
    if status >= 500:
        return UPSTREAM_ERROR
    if any(marker in text for marker in ("login.aliexpress.com", "sign in", "登录")):
        return REAUTH_REQUIRED
    return UPSTREAM_ERROR


def _iso(seconds: Optional[float]) -> Optional[str]:
    if not seconds:
        return None
    try:
        return datetime.fromtimestamp(float(seconds), timezone.utc).isoformat(
            timespec="seconds"
        )
    except (OverflowError, OSError, ValueError):
        return None


def _ret_str(payload: dict[str, Any]) -> str:
    ret = payload.get("ret", [])
    return " ".join(ret) if isinstance(ret, list) else str(ret)


def _components(payload: dict[str, Any]) -> dict[str, Any]:
    data = payload.get("data")
    if not isinstance(data, dict):
        return {}
    inner = data.get("data")
    return inner if isinstance(inner, dict) else {}


def _component_fields(components: dict[str, Any], prefix: str) -> dict[str, Any]:
    for key, component in components.items():
        if key.startswith(prefix) and isinstance(component, dict):
            fields = component.get("fields")
            if isinstance(fields, dict):
                return fields
    return {}


def _text(value: Any) -> Optional[str]:
    return str(value) if value is not None else None


def _position(component: dict[str, Any]) -> float:
    """The live response uses ``"body"`` for some components, not a number."""
    try:
        return float(component.get("position") or 0)
    except (TypeError, ValueError):
        return 0.0


def _drop_none(mapping: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in mapping.items() if value is not None}


def _sku_text(value: Any) -> Optional[str]:
    parts: list[str] = []
    for attribute in value or []:
        if not isinstance(attribute, dict):
            continue
        name = attribute.get("name")
        text = attribute.get("text")
        if name and text:
            parts.append(f"{name}: {text}")
        elif text:
            parts.append(str(text))
    return ", ".join(parts) or None


def _expected_delivery(products: dict[str, Any]) -> Optional[str]:
    for item in products.get("productVOList") or []:
        if not isinstance(item, dict):
            continue
        eta = item.get("etaAndTrack")
        if not isinstance(eta, dict):
            continue
        title = eta.get("expectDeliveryDateTitle")
        if title:
            return title
        change = eta.get("deliveryDateChangeInfo")
        if isinstance(change, dict) and change.get("title"):
            return change["title"]
    return None


def _walk_scalars(value: Any, prefix: str = "") -> Iterable[tuple[str, Any]]:
    if isinstance(value, dict):
        for key, item in value.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            yield from _walk_scalars(item, path)
    elif isinstance(value, list):
        for index, item in enumerate(value[:5]):
            yield from _walk_scalars(item, f"{prefix}[{index}]")
    elif prefix:
        yield prefix.rsplit(".", 1)[-1], value


_TRACKING_KEYS = {
    "trackingnumber": "tracking_number",
    "trackingno": "tracking_number",
    "mailno": "tracking_number",
    "logisticsno": "tracking_number",
    "waybillno": "tracking_number",
    "carrier": "carrier",
    "carriername": "carrier",
    "logisticscompany": "carrier",
    "cpname": "carrier",
}
_LOGISTICS_STATUS_KEYS = {"logisticsstatus", "shippingstatus"}


def _tracking_fields(components: dict[str, Any]) -> dict[str, Any]:
    found: dict[str, Any] = {}
    for key, value in _walk_scalars(components):
        lower = key.lower()
        target = _TRACKING_KEYS.get(lower)
        if target and value not in (None, "") and target not in found:
            found[target] = value
        elif lower in _LOGISTICS_STATUS_KEYS and value and "logistics_status" not in found:
            found["logistics_status"] = value
    return found


def parse_order_rows(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract compact order rows from the list response component map."""
    components = _components(payload)
    indexed: list[tuple[float, int, dict[str, Any]]] = []
    for index, (key, component) in enumerate(components.items()):
        if not key.startswith("pc_om_list_order_") or not isinstance(component, dict):
            continue
        fields = component.get("fields")
        if not isinstance(fields, dict):
            continue
        indexed.append((_position(component), index, fields))
    indexed.sort(key=lambda item: (item[0], item[1]))
    rows: list[dict[str, Any]] = []
    for _, _, fields in indexed:
        lines = fields.get("orderLines") or []
        line = lines[0] if lines and isinstance(lines[0], dict) else {}
        rows.append(
            _drop_none(
                {
                    "order_id": _text(fields.get("orderId")),
                    "date": fields.get("orderDateText"),
                    "status": fields.get("statusText"),
                    "total": fields.get("totalPriceText"),
                    "currency": fields.get("currencyCode"),
                    "item_count": fields.get("orderLineSize"),
                    "store": fields.get("storeName"),
                    "first_item_title": line.get("itemTitle"),
                    "product_id": _text(line.get("productId")),
                    "detail_url": fields.get("orderDetailUrl"),
                }
            )
        )
    return rows


def parse_order_detail(payload: dict[str, Any], order_id: str) -> dict[str, Any]:
    """Extract one order header, its line items, and shipping status.

    The buyer address, full phone number, and payment channel are deliberately
    omitted. Tracking and carrier are included only when AliExpress returns
    them under a known key.
    """
    components = _components(payload)
    if not components:
        raise BuyerError(
            UPSTREAM_CHANGED,
            "AliExpress returned no component map for this order.",
        )
    if any(key.startswith("detail_empty_block") for key in components):
        raise BuyerError(
            UPSTREAM_ERROR,
            "AliExpress returned no order for this id and session. Check the id, "
            "or refresh the cookie snapshot.",
        )
    simple = _component_fields(components, "detail_simple_order_info_component")
    status = _component_fields(components, "detail_order_status_block")
    products = _component_fields(components, "detail_product_block")
    prices = _component_fields(components, "detail_order_price_block")

    items: list[dict[str, Any]] = []
    for item in products.get("productVOList") or []:
        if not isinstance(item, dict):
            continue
        items.append(
            _drop_none(
                {
                    "title": item.get("itemTitle"),
                    "product_id": _text(item.get("productId")),
                    "quantity": item.get("quantity"),
                    "price": item.get("itemPriceText"),
                    "currency": item.get("currencyCode"),
                    "sku": _sku_text(item.get("skuAttrs")),
                    "image": item.get("itemImgUrl"),
                    "url": item.get("itemDetailUrl"),
                }
            )
        )

    total = prices.get("totalPrice") if isinstance(prices.get("totalPrice"), dict) else {}
    seller = products.get("sellerVO") if isinstance(products.get("sellerVO"), dict) else {}
    shipping = _drop_none(
        {
            "status": status.get("title"),
            "shipped_at": simple.get("orderShipTime"),
            "expected_delivery": _expected_delivery(products),
            **_tracking_fields(components),
        }
    )
    return _drop_none(
        {
            "ok": True,
            "order_id": _text(status.get("orderId")) or order_id,
            "status": status.get("title"),
            "created_at": simple.get("orderCreatTime"),
            "paid_at": simple.get("payTime"),
            "shipped_at": simple.get("orderShipTime"),
            "ended_at": simple.get("orderEndTime"),
            "payment_method": simple.get("paymentMethod"),
            "store": seller.get("sellerName"),
            "items": items,
            "total": total.get("formatPriceInfo"),
            "currency": total.get("currencyCode"),
            "price_details": [
                _drop_none({"title": row.get("title"), "value": row.get("value")})
                for row in (prices.get("priceDetails") or [])
                if isinstance(row, dict)
            ],
            "shipping": shipping,
            "detail_url": f"https://www.aliexpress.com/p/order/detail.html?orderId={order_id}",
        }
    )


class BuyerSession:
    """One process-wide owner of the cookie jar and the MTop refresh path."""

    def __init__(self, environ: Optional[dict[str, str]] = None) -> None:
        env = os.environ if environ is None else environ
        self.enabled = env.get("AE_BUYER_TOOLS", "disabled").strip().lower() in {
            "1",
            "true",
            "yes",
            "enabled",
            "on",
        }
        source = env.get("AE_COOKIE_JAR", "").strip()
        self.source: Optional[Path] = Path(source) if source else None
        self.copy = Path(
            env.get("AE_COOKIE_JAR_COPY", "/tmp/aliexpress/cookies.txt")
        )
        self.ready_ttl = float(env.get("AE_BUYER_READY_TTL_S", "600"))
        self.budget_limit = int(env.get("AE_BUYER_DAILY_BUDGET", "200"))
        self.min_gap = float(env.get("AE_BUYER_MIN_GAP_S", "0.2"))
        self.max_gap = max(
            self.min_gap, float(env.get("AE_BUYER_MAX_GAP_S", "0.8"))
        )
        self.timeout = float(env.get("AE_BUYER_TIMEOUT_S", "20"))
        self._jar: Optional[http.cookiejar.MozillaCookieJar] = None
        self._lock = threading.RLock()
        self._last_request = 0.0
        self._calls: list[float] = []
        self._last_check = 0.0
        self._state = DISABLED
        self._checked_at: Optional[str] = None
        self._last_success: Optional[str] = None
        self.available = self._prepare()

    # -- setup ---------------------------------------------------------- #

    def _prepare(self) -> bool:
        if not self.enabled:
            self._state = DISABLED
            log.info("buyer tools disabled (AE_BUYER_TOOLS)")
            return False
        if self.source is None or not self.source.is_file():
            self._state = DISABLED
            log.info("buyer tools hidden: cookie jar is not mounted")
            return False
        try:
            self.copy.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(self.copy.parent, 0o700)
            shutil.copyfile(self.source, self.copy)
            os.chmod(self.copy, 0o600)
            self._jar = self._load_jar()
        except OSError as exc:
            self._state = UPSTREAM_ERROR
            log.warning("buyer session unavailable: %s", type(exc).__name__)
            return False
        self._state = AUTHENTICATED if self._cookie("xman_t") else REAUTH_REQUIRED
        log.info(
            "buyer session loaded: cookies=%d xman_t_expiry=%s h5_expiry=%s",
            len(list(self._jar)),
            self._cookie_expiry("xman_t"),
            self._h5_expiry(),
        )
        return True

    def _load_jar(self) -> http.cookiejar.MozillaCookieJar:
        jar = http.cookiejar.MozillaCookieJar(str(self.copy))
        jar.load(ignore_discard=True, ignore_expires=True)
        return jar

    def _save_jar(self) -> None:
        if self._jar is None:
            return
        temporary = self.copy.with_name(self.copy.name + ".tmp")
        self._jar.save(str(temporary), ignore_discard=True, ignore_expires=True)
        os.chmod(temporary, 0o600)
        os.replace(temporary, self.copy)

    # -- cookies -------------------------------------------------------- #

    def _cookie(self, name: str) -> str:
        for cookie in self._jar or []:
            if cookie.name == name:
                return cookie.value
        return ""

    def _cookie_expiry(self, name: str) -> Optional[str]:
        for cookie in self._jar or []:
            if cookie.name == name:
                return _iso(cookie.expires)
        return None

    def _h5_expiry(self) -> Optional[str]:
        return parse_h5_expiry(self._cookie("_m_h5_tk"))

    def _require_login(self) -> None:
        if not self.available or self._jar is None:
            raise BuyerError(DISABLED, "Buyer tools are not enabled.")
        cookies = [cookie for cookie in self._jar if cookie.name == "xman_t"]
        if not cookies:
            self._state = REAUTH_REQUIRED
            raise BuyerError(REAUTH_REQUIRED, _HINTS[REAUTH_REQUIRED])
        expires = cookies[0].expires
        if expires and expires <= time.time():
            self._state = REAUTH_REQUIRED
            raise BuyerError(REAUTH_REQUIRED, _HINTS[REAUTH_REQUIRED])

    # -- pacing and budget --------------------------------------------- #

    def _spend(self) -> None:
        now = time.time()
        self._calls = [stamp for stamp in self._calls if now - stamp < 86400]
        if len(self._calls) >= self.budget_limit:
            self._state = RATE_LIMITED
            raise BuyerError(RATE_LIMITED, _HINTS[RATE_LIMITED])
        self._calls.append(now)

    def _pace(self) -> None:
        gap = random.uniform(self.min_gap, self.max_gap)
        wait = self._last_request + gap - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self._last_request = time.monotonic()

    # -- HTTP ----------------------------------------------------------- #

    def _signed_url(self, api: str, data: dict[str, Any]) -> str:
        token = self._cookie("_m_h5_tk").rsplit("_", 1)[0]
        if not token:
            self._state = REAUTH_REQUIRED
            raise BuyerError(REAUTH_REQUIRED, _HINTS[REAUTH_REQUIRED])
        timestamp = str(int(time.time() * 1000))
        data_str = json.dumps(data, separators=(",", ":"))
        params = {
            "jsv": "2.7.2",
            "appKey": APP_KEY,
            "t": timestamp,
            "sign": sign(token, timestamp, data_str),
            "api": api,
            "v": "1.0",
            "type": "originaljson",
            "dataType": "json",
            "data": data_str,
        }
        return f"{MTOP_BASE}/h5/{api}/1.0/?{urllib.parse.urlencode(params)}"

    def _http_get(self, url: str) -> bytes:
        opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self._jar)
        )
        opener.addheaders = [
            ("User-Agent", USER_AGENT),
            ("Referer", REFERER),
            ("Accept", "application/json, text/plain, */*"),
        ]
        with opener.open(url, timeout=self.timeout) as response:
            return response.read()

    def _call(self, api: str, data: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self._require_login()
            self._spend()
            url = self._signed_url(api, data)
            for attempt in (1, 2):
                self._pace()
                try:
                    body = self._http_get(url)
                except urllib.error.HTTPError as exc:
                    try:
                        detail = exc.read()
                    except Exception:  # noqa: BLE001 - keep the original status
                        detail = b""
                    code = classify_http(exc.code, detail)
                    self._state = code
                    log.warning("buyer http failed api=%s status=%s class=%s", api, exc.code, code)
                    raise BuyerError(code, _HINTS[code]) from None
                except (urllib.error.URLError, TimeoutError, OSError):
                    self._state = UPSTREAM_ERROR
                    log.warning("buyer transport failed api=%s class=%s", api, UPSTREAM_ERROR)
                    raise BuyerError(UPSTREAM_ERROR, _HINTS[UPSTREAM_ERROR]) from None
                try:
                    payload = json.loads(body.decode("utf-8", "ignore"))
                except (json.JSONDecodeError, UnicodeDecodeError):
                    self._state = UPSTREAM_CHANGED
                    log.warning("buyer parse failed api=%s class=%s", api, UPSTREAM_CHANGED)
                    raise BuyerError(UPSTREAM_CHANGED, _HINTS[UPSTREAM_CHANGED]) from None
                ret = _ret_str(payload)
                code = classify_ret(ret)
                if code is None:
                    self._state = AUTHENTICATED
                    self._last_success = _iso(time.time())
                    self._save_jar()
                    log.info("buyer call ok api=%s h5_expiry=%s", api, self._h5_expiry())
                    return payload
                # A stale token normally arrives with fresh _m_h5_tk and
                # _m_h5_tk_enc cookies. Persist the pair, re-sign, retry once.
                self._save_jar()
                if code == REAUTH_REQUIRED and attempt == 1 and self._cookie("_m_h5_tk"):
                    log.info(
                        "buyer token rotated api=%s h5_expiry=%s",
                        api,
                        self._h5_expiry(),
                    )
                    time.sleep(random.uniform(0.8, 1.2))
                    url = self._signed_url(api, data)
                    continue
                self._state = code
                log.warning("buyer call failed api=%s class=%s", api, code)
                raise BuyerError(code, _HINTS[code])
            raise BuyerError(UPSTREAM_ERROR, _HINTS[UPSTREAM_ERROR])

    # -- tools ---------------------------------------------------------- #

    def status(self, force: bool = False) -> dict[str, Any]:
        if not self.available:
            return self._status_payload()
        now = time.monotonic()
        cached = (
            not force
            and self._last_check
            and now - self._last_check < self.ready_ttl
            and self._state != UPSTREAM_ERROR
        )
        if not cached:
            try:
                self._call(LIST_API, {"page": 1, "pageSize": 1, "orderStatus": "all"})
            except BuyerError:
                pass
            self._last_check = time.monotonic()
            self._checked_at = _iso(time.time())
        return self._status_payload()

    def _status_payload(self) -> dict[str, Any]:
        return {
            "state": self._state,
            "available": self.available,
            "xman_t_expiry": self._cookie_expiry("xman_t") if self.available else None,
            "h5_token_expiry": self._h5_expiry() if self.available else None,
            "checked_at": self._checked_at,
            "last_success_at": self._last_success,
            "budget": {
                "used": len(self._calls),
                "limit": self.budget_limit,
                "window_s": 86400,
            },
            "hint": _HINTS.get(self._state),
        }

    def list_orders(
        self, status: str = "all", page: int = 1, page_size: int = 10
    ) -> dict[str, Any]:
        code = normalize_status(status)
        page = int(page)
        page_size = int(page_size)
        if not 1 <= page <= 100:
            raise ValueError("page must be between 1 and 100")
        if not 1 <= page_size <= 50:
            raise ValueError("page_size must be between 1 and 50")
        payload = self._call(
            LIST_API,
            {"page": page, "pageSize": page_size, "orderStatus": code},
        )
        if not _components(payload):
            self._state = UPSTREAM_CHANGED
            raise BuyerError(UPSTREAM_CHANGED, _HINTS[UPSTREAM_CHANGED])
        rows = parse_order_rows(payload)
        return {
            "ok": True,
            "status": status,
            "page": page,
            "page_size": page_size,
            "returned": len(rows),
            "orders": rows,
            "budget": {"used": len(self._calls), "limit": self.budget_limit},
        }

    def get_order(self, order_id: str) -> dict[str, Any]:
        oid = str(order_id or "").strip()
        if not re.fullmatch(r"\d{8,20}", oid):
            raise ValueError("order_id must be a numeric AliExpress order id")
        payload = self._call(
            DETAIL_API, {"orderId": oid, "tradeOrderId": oid}
        )
        return parse_order_detail(payload, oid)
