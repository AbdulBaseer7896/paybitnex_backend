"""#8 / #12: faster Bank Statement and Closing report must return the same data."""
from datetime import date, datetime, timezone as dt_tz
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import override_settings
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import RefreshToken

from myapp.Models.Auth_models import UserRole
from myapp.Models.Core_models import Currency, PaymentMethod
from myapp.Models.InternalTx_models import InternalTransaction
from myapp.Models.Partner_models import Partner, PartnerLedgerEntry
from myapp.Models.Transaction_models import IncomingPayment, OutgoingPKRTransfer

User = get_user_model()
STATEMENT = "/api/v1/statement/"
CLOSING = "/api/v1/reports/closing/"


@override_settings(
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
    CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}},
)
class StatementClosingTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_user(
            email="perf-admin@example.com", password="Pass12345!",
            role=UserRole.ADMIN, is_active=True, email_verified=True)
        cls.customer = User.objects.create_user(
            email="perf-cust@example.com", password="Pass12345!",
            role=UserRole.CUSTOMER, is_active=True, email_verified=True)
        Currency.objects.get_or_create(code="USD", defaults={"name": "US Dollar", "symbol": "$"})
        cls.zelle, _ = PaymentMethod.objects.get_or_create(code="zelle", defaults={"label": "Zelle"})

    def setUp(self):
        token = RefreshToken.for_user(self.admin).access_token
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

    def pay(self, ref, created_utc, status="completed", amount="100.00", occurred=None):
        p = IncomingPayment.objects.create(
            reference=ref, customer=self.customer, payment_method=self.zelle,
            sender_name="S", external_transaction_id=f"E-{ref}", currency_id="USD",
            amount=Decimal(amount), status=status, occurred_on=occurred,
            screenshot_transaction="p/x.png")
        IncomingPayment.objects.filter(pk=p.pk).update(created_at=created_utc)
        return p

    # ── #12 closing report: day bounds in Asia/Karachi ────────────────
    def test_closing_day_bounds_match_local_dates(self):
        # 2026-11-09 23:59:59 PKT = 18:59:59 UTC → inside the week ending 11-09
        self.pay("IN-LAST", datetime(2026, 11, 9, 18, 59, 59, tzinfo=dt_tz.utc), amount="10.00")
        # 2026-11-10 00:00:00 PKT = 19:00:00 UTC → outside
        self.pay("OUT-NEXT", datetime(2026, 11, 9, 19, 0, 0, tzinfo=dt_tz.utc), amount="20.00")
        # 2026-11-03 00:00:00 PKT = 11-02 19:00 UTC → inside (first moment)
        self.pay("IN-FIRST", datetime(2026, 11, 2, 19, 0, 0, tzinfo=dt_tz.utc), amount="30.00")
        # 2026-11-02 23:59:59 PKT → outside
        self.pay("OUT-PREV", datetime(2026, 11, 2, 18, 59, 59, tzinfo=dt_tz.utc), amount="40.00")
        resp = self.client.get(CLOSING, {"date_from": "2026-11-03", "date_to": "2026-11-09",
                                         "status": "all"})
        self.assertEqual(resp.status_code, 200, resp.content)
        buckets = resp.json()["buckets"]
        self.assertEqual(sum(b["tx_count"] for b in buckets), 2)
        received = sum(Decimal(str(b["total_received_foreign"])) for b in buckets)
        self.assertEqual(received, Decimal("40"))

    # Karachi is UTC+5: (UTC time, inside the 2026-11-03..11-09 window?)
    BOUNDARIES = [
        ("IN-FIRST", datetime(2026, 11, 2, 19, 0, 0, tzinfo=dt_tz.utc), True),     # 11-03 00:00 PKT
        ("OUT-PREV", datetime(2026, 11, 2, 18, 59, 59, tzinfo=dt_tz.utc), False),  # 11-02 23:59:59 PKT
        ("IN-LAST", datetime(2026, 11, 9, 18, 59, 59, tzinfo=dt_tz.utc), True),    # 11-09 23:59:59 PKT
        ("OUT-NEXT", datetime(2026, 11, 9, 19, 0, 0, tzinfo=dt_tz.utc), False),    # 11-10 00:00 PKT
    ]
    WEEK = {"date_from": "2026-11-03", "date_to": "2026-11-09", "status": "all"}

    def test_closing_partner_ledger_day_bounds(self):
        partner = Partner.objects.create(name="P1")
        for i, (ref, when, _inside) in enumerate(self.BOUNDARIES):
            payment = self.pay(ref, when)
            PartnerLedgerEntry.objects.create(
                partner=partner, payment=payment, share_snapshot=Decimal("10"),
                fee_total_foreign=Decimal("1"), fee_total_pkr=Decimal("280"),
                amount_foreign=Decimal("1"), amount_pkr=Decimal(10 ** i),
                currency_code="USD")
        rollup = self.client.get(CLOSING, self.WEEK).json()["partner_rollup"]
        self.assertEqual(len(rollup), 1)
        self.assertEqual(rollup[0]["tx_count"], 2)
        # IN-FIRST (10**0) + IN-LAST (10**2)
        self.assertEqual(Decimal(rollup[0]["total_pkr"]), Decimal("101"))

    def test_statement_day_bounds_for_rows_without_their_own_date(self):
        # Payments with no occurred_on fall back to created_at; payouts with
        # no transfer_date fall back to sent_at. Both use Karachi day bounds.
        from myapp.Models.Banking_models import CustomerBankAccount
        bank_model = CustomerBankAccount._meta.get_field("bank").related_model
        account = CustomerBankAccount.objects.create(
            customer=self.customer, bank=bank_model.objects.create(name="Test Bank"),
            holder_name="Holder", account_number="PK0000000001")
        for ref, when, _inside in self.BOUNDARIES:
            self.pay(f"P-{ref}", when, occurred=None)
            t = OutgoingPKRTransfer.objects.create(
                reference=f"T-{ref}", customer_bank_account=account,
                amount_pkr=Decimal("1000"), bank_transaction_id=f"B-{ref}",
                sent_by=self.admin, transfer_date=None)
            OutgoingPKRTransfer.objects.filter(pk=t.pk).update(sent_at=when)
        body = self.client.get(STATEMENT, {**self.WEEK, "page_size": 50}).json()
        refs = {e["reference"] for e in body["results"]}
        inside = {r for r, _w, ok in self.BOUNDARIES if ok}
        self.assertEqual(refs, {f"{p}-{r}" for r in inside for p in ("P", "T")})

    def test_date_filters_do_not_cast_every_row(self):
        # created_at__date / TruncDate in a WHERE clause cast every row's
        # timestamp to a date, so the index can't be used. The SQLite
        # (django_datetime_cast_date) and Postgres (::date) spellings.
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        for url in (STATEMENT, CLOSING):
            with CaptureQueriesContext(connection) as q:
                self.assertEqual(self.client.get(url, self.WEEK).status_code, 200)
            casts = [x["sql"] for x in q.captured_queries
                     if "cast_date" in x["sql"] or "::date" in x["sql"]]
            self.assertEqual(casts, [], url)

    # ── #8 bank statement: one pass, same chips ───────────────────────
    def test_statement_chips_do_not_depend_on_list_filters(self):
        for i in range(5):
            self.pay(f"ST-{i}", datetime(2026, 11, 5, 10, tzinfo=dt_tz.utc),
                     occurred=date(2026, 11, 5))
        InternalTransaction.objects.create(
            source_type="usa_bank", destination_type="vendor", currency_id="USD",
            amount=Decimal("55.00"), occurred_on=date(2026, 11, 6), created_by=self.admin,
            description="rent")
        window = {"date_from": "2026-11-01", "date_to": "2026-11-30"}
        full = self.client.get(STATEMENT, window).json()
        self.assertEqual(full["count"], 6)
        for narrowing in ({"q": "rent"}, {"direction": "in"}, {"type": "vendor"},
                          {"account": "usa:unassigned"}, {"method": "zelle"}):
            narrowed = self.client.get(STATEMENT, {**window, **narrowing}).json()
            self.assertEqual(narrowed["accounts"], full["accounts"], narrowing)
            self.assertLessEqual(narrowed["count"], full["count"])
        rent = self.client.get(STATEMENT, {**window, "q": "rent"}).json()
        self.assertEqual([e["description"] for e in rent["results"]], ["rent"])

    def test_statement_paging_is_stable(self):
        for i in range(7):
            self.pay(f"PG-{i}", datetime(2026, 11, 1 + i, 10, tzinfo=dt_tz.utc),
                     occurred=date(2026, 11, 1 + i))
        window = {"date_from": "2026-11-01", "date_to": "2026-11-30", "page_size": 3}
        refs = []
        for page in (1, 2, 3):
            body = self.client.get(STATEMENT, {**window, "page": page}).json()
            self.assertEqual(body["count"], 7)
            refs += [e["reference"] for e in body["results"]]
        self.assertEqual(refs, [f"PG-{i}" for i in range(6, -1, -1)])
