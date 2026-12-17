import base64
import unittest
from datetime import date
from unittest import mock

from app.simplefin import (
    SimpleFINError,
    _get_accounts,
    build_account_query,
    decode_claim_url,
    fetch_account_set,
    filter_transactions,
    parse_account_set,
    split_access_url,
)


class DecodeClaimUrlTests(unittest.TestCase):
    def test_decodes_standard_base64_token(self):
        token = base64.b64encode(
            b"https://bridge.simplefin.org/simplefin/claim/demo"
        ).decode()
        self.assertEqual(
            decode_claim_url(token),
            "https://bridge.simplefin.org/simplefin/claim/demo",
        )

    def test_decodes_unpadded_urlsafe_token(self):
        token = (
            base64.urlsafe_b64encode(
                b"https://beta-bridge.simplefin.org/simplefin/claim/abc123"
            )
            .decode()
            .rstrip("=")
        )
        self.assertEqual(
            decode_claim_url(token),
            "https://beta-bridge.simplefin.org/simplefin/claim/abc123",
        )

    def test_rejects_non_https_claim_url(self):
        token = base64.b64encode(b"http://example.com/claim/x").decode()
        with self.assertRaises(SimpleFINError):
            decode_claim_url(token)

    def test_rejects_invalid_base64(self):
        with self.assertRaises(SimpleFINError):
            decode_claim_url("not a token!!")

    def test_rejects_empty_token(self):
        with self.assertRaises(SimpleFINError):
            decode_claim_url("   ")


class SplitAccessUrlTests(unittest.TestCase):
    def test_extracts_credentials_into_auth_header(self):
        base, auth = split_access_url(
            "https://user123:sekret@bridge.simplefin.org/simplefin"
        )
        self.assertEqual(base, "https://bridge.simplefin.org/simplefin")
        self.assertIsNotNone(auth)
        assert auth is not None
        self.assertTrue(auth.startswith("Basic "))
        self.assertEqual(
            base64.b64decode(auth.split(" ", 1)[1]).decode(), "user123:sekret"
        )

    def test_preserves_port_and_strips_trailing_slash(self):
        base, auth = split_access_url("https://host.example:8443/simplefin/")
        self.assertEqual(base, "https://host.example:8443/simplefin")
        self.assertIsNone(auth)

    def test_rejects_non_https_access_url(self):
        with self.assertRaises(SimpleFINError):
            split_access_url("http://host.example/simplefin")


class AccountQueryTests(unittest.TestCase):
    def test_end_date_is_exclusive(self):
        query = build_account_query(date(2026, 1, 1), date(2026, 1, 31))
        # 2026-01-01T00:00:00Z
        self.assertEqual(query["start-date"], "1767225600")
        # 2026-02-01T00:00:00Z (day after the inclusive end date)
        self.assertEqual(query["end-date"], "1769904000")
        self.assertEqual(query["pending"], "1")
        self.assertEqual(query["version"], "2")


class GetAccountsFallbackTests(unittest.TestCase):
    def test_falls_back_to_v1_when_version2_rejected(self):
        calls = []

        def fake_request(url, method="GET", auth=None):
            calls.append(url)
            if "version=2" in url:
                raise SimpleFINError("unsupported version", status=400)
            return b'{"accounts": []}'

        with mock.patch("app.simplefin._http_request", side_effect=fake_request):
            payload = _get_accounts(
                "https://user:pass@host.example/simplefin",
                date(2026, 1, 1),
                date(2026, 1, 31),
            )

        self.assertEqual(payload, {"accounts": []})
        self.assertEqual(len(calls), 2)
        self.assertIn("version=2", calls[0])
        self.assertNotIn("version=", calls[1])

    def test_does_not_fall_back_on_auth_errors(self):
        def fake_request(url, method="GET", auth=None):
            raise SimpleFINError("rejected", status=403)

        with mock.patch("app.simplefin._http_request", side_effect=fake_request):
            with self.assertRaises(SimpleFINError) as ctx:
                _get_accounts(
                    "https://user:pass@host.example/simplefin",
                    date(2026, 1, 1),
                    date(2026, 1, 31),
                )
        self.assertEqual(ctx.exception.status, 403)


class ParseAccountSetTests(unittest.TestCase):
    def test_parses_protocol_v1_payload(self):
        payload = {
            "errors": ["You must reauthenticate."],
            "accounts": [
                {
                    "org": {
                        "domain": "mybank.com",
                        "id": "www.mybank.com",
                        "name": "My Bank",
                        "sfin-url": "https://sfin.mybank.com",
                    },
                    "id": "2930002",
                    "name": "Savings",
                    "currency": "USD",
                    "balance": "100.23",
                    "balance-date": 1767225600,
                    "transactions": [
                        {
                            "id": "t1",
                            "posted": 1769904000,
                            "amount": "-33293.43",
                            "description": "Uncle Frank's Bait Shop",
                        },
                        {
                            "id": "t2",
                            "posted": 0,
                            "amount": "5.00",
                            "description": "Pending deposit",
                            "pending": True,
                            "extra": {"category": "food"},
                        },
                    ],
                }
            ],
        }

        parsed = parse_account_set(payload)

        self.assertEqual(
            parsed["errors"], [{"code": "", "msg": "You must reauthenticate."}]
        )
        self.assertEqual(len(parsed["accounts"]), 1)
        account = parsed["accounts"][0]
        self.assertEqual(account["institution"], "My Bank")
        self.assertEqual(account["connection_name"], "My Bank")
        self.assertEqual(account["connection_id"], "www.mybank.com")
        self.assertEqual(account["balance"], 100.23)
        self.assertEqual(account["balance_date"], "2026-01-01")

        # Pending (undated) transaction sorts first.
        first, second = account["transactions"]
        self.assertEqual(first["id"], "t2")
        self.assertEqual(first["connection_id"], "www.mybank.com")
        self.assertIsNone(first["posted"])
        self.assertTrue(first["pending"])
        self.assertEqual(first["amount"], 5.0)
        self.assertEqual(first["extra"], {"category": "food"})
        self.assertEqual(second["id"], "t1")
        self.assertEqual(second["posted"], "2026-02-01")
        self.assertEqual(second["amount"], -33293.43)

    def test_parses_protocol_v2_payload_with_connections(self):
        payload = {
            "errlist": [
                {
                    "code": "con.auth",
                    "msg": "Authentication failed for My Bank",
                    "conn_id": "CON-1",
                }
            ],
            "connections": [
                {
                    "conn_id": "CON-1",
                    "name": "My Bank - Jeff",
                    "org_id": "ORG-1",
                    "org_name": "My Bank",
                    "sfin_url": "https://sfin.mybank.com",
                }
            ],
            "accounts": [
                {
                    "id": "a1",
                    "name": "Checking",
                    "conn_id": "CON-1",
                    "currency": "USD",
                    "balance": "50.00",
                    "balance-date": 1767225600,
                    "transactions": [],
                }
            ],
        }

        parsed = parse_account_set(payload)

        self.assertEqual(parsed["errors"][0]["code"], "con.auth")
        account = parsed["accounts"][0]
        self.assertEqual(account["institution"], "My Bank")
        self.assertEqual(account["connection_name"], "My Bank - Jeff")
        self.assertEqual(account["connection_id"], "CON-1")
        self.assertEqual(account["transactions"], [])

    def test_unknown_connection_does_not_break_accounts(self):
        parsed = parse_account_set(
            {
                "accounts": [
                    {
                        "id": "a1",
                        "name": "Checking",
                        "conn_id": "missing",
                        "currency": "USD",
                        "balance": "1.00",
                    }
                ]
            }
        )
        self.assertEqual(parsed["accounts"][0]["institution"], "")
        self.assertIsNone(parsed["accounts"][0]["connection_id"])
        self.assertEqual(parsed["accounts"][0]["transactions"], [])


class FilterTransactionsTests(unittest.TestCase):
    def setUp(self):
        self.parsed = parse_account_set(
            {
                "accounts": [
                    {
                        "id": "a1",
                        "name": "Checking",
                        "org": {"id": "www.mybank.com", "name": "My Bank"},
                        "currency": "USD",
                        "balance": "0",
                        "transactions": [
                            {
                                "id": "t1",
                                "posted": 1769904000,
                                "amount": "-12.50",
                                "description": "Coffee Shop",
                            },
                            {
                                "id": "t2",
                                "posted": 1767225600,
                                "amount": "1000.00",
                                "description": "Payroll",
                                "extra": {"memo": "gift for mom"},
                            },
                        ],
                    },
                    {
                        "id": "a2",
                        "name": "Savings",
                        "currency": "USD",
                        "balance": "0",
                        "transactions": [
                            {
                                "id": "t3",
                                "posted": 1769904000,
                                "amount": "-5.00",
                                "description": "Coffee beans",
                            }
                        ],
                    },
                ]
            }
        )

    def test_filters_by_account_id(self):
        rows = filter_transactions(self.parsed, account_id="a1")
        self.assertEqual({r["id"] for r in rows}, {"t1", "t2"})

    def test_search_is_case_insensitive_over_description(self):
        rows = filter_transactions(self.parsed, query="COFFEE")
        self.assertEqual({r["id"] for r in rows}, {"t1", "t3"})

    def test_search_matches_extra_and_amount(self):
        self.assertEqual(
            [r["id"] for r in filter_transactions(self.parsed, query="gift")], ["t2"]
        )
        self.assertEqual(
            [r["id"] for r in filter_transactions(self.parsed, query="-12.50")], ["t1"]
        )
        self.assertEqual(
            [r["id"] for r in filter_transactions(self.parsed, query="12.50")], ["t1"]
        )

    def test_search_no_match_returns_empty(self):
        self.assertEqual(filter_transactions(self.parsed, query="does-not-exist"), [])

    def test_search_matches_connection_id(self):
        rows = filter_transactions(self.parsed, query="mybank.com")
        self.assertEqual({r["id"] for r in rows}, {"t1", "t2"})

    def test_flattened_rows_are_sorted_newest_first(self):
        rows = filter_transactions(self.parsed)
        self.assertEqual(
            [r["posted"] for r in rows], ["2026-02-01", "2026-02-01", "2026-01-01"]
        )
        self.assertEqual({r["id"] for r in rows[:2]}, {"t1", "t3"})


class FetchAccountSetTests(unittest.TestCase):
    def test_missing_token_raises_user_facing_error(self):
        with mock.patch("app.simplefin.load_token", return_value=None):
            with self.assertRaises(SimpleFINError) as ctx:
                fetch_account_set(date(2026, 3, 1), date(2026, 3, 2))
        self.assertIn("SIMPLE_FIN_TOKEN", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
