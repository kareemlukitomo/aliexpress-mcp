import http.cookiejar
import json
import os
import time

import pytest

from aliexpress_mcp import buyer


def make_cookie(name, value, expires=None):
    return http.cookiejar.Cookie(
        version=0,
        name=name,
        value=value,
        port=None,
        port_specified=False,
        domain=".aliexpress.com",
        domain_specified=True,
        domain_initial_dot=True,
        path="/",
        path_specified=True,
        secure=True,
        expires=expires,
        discard=False,
        comment=None,
        comment_url=None,
        rest={},
    )


def write_jar(path, *, h5="stale_1000000000000", enc="oldenc", xman_expires=None):
    jar = http.cookiejar.MozillaCookieJar(str(path))
    jar.set_cookie(make_cookie("xman_t", "fake-xman-t", xman_expires or int(time.time()) + 86400))
    jar.set_cookie(make_cookie("_m_h5_tk", h5, 1000000000))
    jar.set_cookie(make_cookie("_m_h5_tk_enc", enc, 1000000000))
    jar.save(ignore_discard=True, ignore_expires=True)


LIST_FIXTURE = {
    "ret": ["SUCCESS::调用成功"],
    "data": {
        "data": {
            "pc_om_list_header_1": {"position": -1, "fields": {"pageTitle": "Orders"}},
            "pc_om_list_order_1": {
                "position": 0,
                "fields": {
                    "orderId": "1000000000000001",
                    "orderDateText": "Oct 1, 2026",
                    "statusText": "Completed",
                    "totalPriceText": "SG$ 12.34",
                    "currencyCode": "SGD",
                    "orderLineSize": 2,
                    "storeName": "Example Store",
                    "orderDetailUrl": "https://www.aliexpress.com/p/order/detail.html?orderId=1000000000000001",
                    "orderLines": [
                        {"itemTitle": "Example item", "productId": "1000000000000002"}
                    ],
                },
            },
            "pc_om_list_order_2": {
                "position": 1,
                "fields": {
                    "orderId": "1000000000000003",
                    "orderDateText": "Oct 2, 2026",
                    "statusText": "Shipped",
                    "totalPriceText": "SG$ 5.00",
                    "currencyCode": "SGD",
                    "orderLineSize": 1,
                    "storeName": "Second Store",
                    "orderLines": [{"itemTitle": "Second item", "productId": "1000000000000004"}],
                },
            },
        }
    },
}

DETAIL_FIXTURE = {
    "ret": ["SUCCESS::调用成功"],
    "data": {
        "data": {
            "detail_simple_order_info_component_1": {
                "fields": {
                    "orderId": "1000000000000001",
                    "tradeOrderId": "1000000000000001",
                    "orderCreatTime": "2026-10-01 10:00",
                    "payTime": "2026-10-01 10:05",
                    "orderShipTime": "2026-10-02 09:00",
                    "orderEndTime": "2026-10-10 12:00",
                    "paymentMethod": "Card",
                    "addressVO": {
                        "contactName": "SECRET NAME",
                        "fullPhoneNo": "SECRET PHONE",
                        "detailAddress": "SECRET ADDRESS",
                    },
                }
            },
            "detail_order_status_block_1": {
                "fields": {"orderId": "1000000000000001", "title": "Completed"}
            },
            "detail_product_block_1": {
                "fields": {
                    "sellerVO": {"sellerName": "Example Store"},
                    "productVOList": [
                        {
                            "itemTitle": "Example item",
                            "productId": "1000000000000002",
                            "quantity": 2,
                            "itemPriceText": "SG$ 6.17",
                            "currencyCode": "SGD",
                            "itemImgUrl": "https://example.invalid/img.jpg",
                            "itemDetailUrl": "https://www.aliexpress.com/item/1000000000000002.html",
                            "skuAttrs": [{"name": "Color", "text": "Black"}],
                            "etaAndTrack": {"expectDeliveryDateTitle": "Expected delivery: Oct 12"},
                        }
                    ],
                }
            },
            "detail_order_price_block_1": {
                "fields": {
                    "totalPrice": {"formatPriceInfo": "SG$ 12.34", "currencyCode": "SGD"},
                    "priceDetails": [{"title": "Subtotal", "value": "SG$ 12.34"}],
                }
            },
            "detail_logistics_block_1": {
                "fields": {
                    "mailNo": "TRACK123",
                    "carrierName": "Example Carrier",
                    "logisticsStatus": "In transit",
                }
            },
        }
    },
}


def test_signature_vector():
    assert buyer.sign("abc123", "1760000000000", '{"page":1}') == "9be7910e3a1eb15cda6659cc98e3bec6"


def test_h5_expiry_is_parsed():
    assert buyer.parse_h5_expiry("deadbeef_1760000000000") == "2025-10-09T08:53:20+00:00"
    assert buyer.parse_h5_expiry("not-a-token") is None


@pytest.mark.parametrize(
    ("ret", "expected"),
    [
        ("SUCCESS::调用成功", None),
        ("FAIL_SYS_TOKEN_EXOIRED::令牌过期", buyer.REAUTH_REQUIRED),
        ("FAIL_SYS_TOKEN_EMPTY::令牌为空", buyer.REAUTH_REQUIRED),
        ("FAIL_SYS_USER_VALIDATE::请验证", buyer.CHALLENGE_REQUIRED),
        ("RGV587_ERROR::失败", buyer.CHALLENGE_REQUIRED),
        ("FAIL_SYS_API_NOT_FOUNDED::请求API不存在", buyer.UPSTREAM_CHANGED),
        ("FAIL_SYS_ILLEGAL_ACCESS::非法请求", buyer.UPSTREAM_ERROR),
        ("FAIL_SYS_TRAFFIC_LIMIT::访问受限", buyer.RATE_LIMITED),
    ],
)
def test_classify_ret(ret, expected):
    assert buyer.classify_ret(ret) == expected


def test_classify_http():
    assert buyer.classify_http(429) == buyer.RATE_LIMITED
    assert buyer.classify_http(401) == buyer.REAUTH_REQUIRED
    assert buyer.classify_http(403, b"x5sec challenge") == buyer.CHALLENGE_REQUIRED
    assert buyer.classify_http(403, b"forbidden") == buyer.UPSTREAM_ERROR
    assert buyer.classify_http(503) == buyer.UPSTREAM_ERROR


def test_parse_order_rows():
    rows = buyer.parse_order_rows(LIST_FIXTURE)
    assert [row["order_id"] for row in rows] == ["1000000000000001", "1000000000000003"]
    assert rows[0]["store"] == "Example Store"
    assert rows[0]["first_item_title"] == "Example item"
    assert rows[1]["status"] == "Shipped"


def test_parse_order_rows_accepts_non_numeric_position():
    payload = json.loads(json.dumps(LIST_FIXTURE))
    payload["data"]["data"]["pc_om_list_order_1"]["position"] = "body"
    payload["data"]["data"]["pc_om_list_order_2"]["position"] = "body"
    rows = buyer.parse_order_rows(payload)
    assert [row["order_id"] for row in rows] == ["1000000000000001", "1000000000000003"]


def test_parse_order_detail_excludes_address_and_includes_tracking():
    result = buyer.parse_order_detail(DETAIL_FIXTURE, "1000000000000001")
    assert result["ok"] is True
    assert result["status"] == "Completed"
    assert result["items"][0]["sku"] == "Color: Black"
    assert result["total"] == "SG$ 12.34"
    assert result["shipping"]["tracking_number"] == "TRACK123"
    assert result["shipping"]["carrier"] == "Example Carrier"
    assert result["shipping"]["logistics_status"] == "In transit"
    serialized = json.dumps(result)
    assert "SECRET" not in serialized
    assert "fullPhoneNo" not in serialized
    assert "contactName" not in serialized


def test_empty_detail_is_an_error():
    payload = {"ret": ["SUCCESS::调用成功"], "data": {"data": {"detail_empty_block_1": {"fields": {}}}}}
    with pytest.raises(buyer.BuyerError) as exc:
        buyer.parse_order_detail(payload, "1000000000000001")
    assert exc.value.code == buyer.UPSTREAM_ERROR


def test_missing_component_map_is_an_error():
    with pytest.raises(buyer.BuyerError) as exc:
        buyer.parse_order_detail(
            {"ret": ["SUCCESS::调用成功"], "data": {"data": {}}},
            "1000000000000001",
        )
    assert exc.value.code == buyer.UPSTREAM_CHANGED


def test_disabled_session_hides_tools():
    session = buyer.BuyerSession(environ={"AE_BUYER_TOOLS": "disabled"})
    assert session.available is False
    assert session.status()["state"] == buyer.DISABLED
    with pytest.raises(buyer.BuyerError) as exc:
        session.list_orders()
    assert exc.value.code == buyer.DISABLED


def test_missing_jar_hides_tools(tmp_path):
    session = buyer.BuyerSession(
        environ={
            "AE_BUYER_TOOLS": "enabled",
            "AE_COOKIE_JAR": str(tmp_path / "missing.txt"),
        }
    )
    assert session.available is False
    assert session.status()["state"] == buyer.DISABLED


def test_refresh_persists_both_cookies(tmp_path):
    source = tmp_path / "source.txt"
    copy = tmp_path / "work" / "cookies.txt"
    write_jar(source)
    session = buyer.BuyerSession(
        environ={
            "AE_BUYER_TOOLS": "enabled",
            "AE_COOKIE_JAR": str(source),
            "AE_COOKIE_JAR_COPY": str(copy),
            "AE_BUYER_MIN_GAP_S": "0",
            "AE_BUYER_MAX_GAP_S": "0",
        }
    )
    assert session.available is True
    calls = []

    def fake_get(url):
        calls.append(url)
        if len(calls) == 1:
            session._jar.set_cookie(make_cookie("_m_h5_tk", "fresh_2000000000000", 2000000000))
            session._jar.set_cookie(make_cookie("_m_h5_tk_enc", "newenc", 2000000000))
            return json.dumps(
                {"ret": ["FAIL_SYS_TOKEN_EXOIRED::令牌过期"], "data": {}}
            ).encode()
        return json.dumps(LIST_FIXTURE).encode()

    session._http_get = fake_get
    result = session.list_orders(page_size=1)
    assert len(calls) == 2
    assert result["returned"] == 2

    saved = http.cookiejar.MozillaCookieJar(str(copy))
    saved.load(ignore_discard=True, ignore_expires=True)
    cookies = {cookie.name: cookie for cookie in saved}
    assert cookies["_m_h5_tk"].value == "fresh_2000000000000"
    assert cookies["_m_h5_tk_enc"].value == "newenc"
    assert cookies["_m_h5_tk"].expires == 2000000000
    assert cookies["_m_h5_tk_enc"].expires == 2000000000
    assert os.stat(copy).st_mode & 0o777 == 0o600
