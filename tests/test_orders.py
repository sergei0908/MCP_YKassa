import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event

from server.orders import OrderError, Orders
from server.payments import PaymentError, ReceiptRequired

BAKERY = "demo-bakery"
FLORIST = "demo-florist"
DATE = "2026-12-07"


class TestGateway:
    def __init__(self):
        self.payments = {}
        self.calls = 0
        self.started = Event()
        self.release = Event()
        self.release.set()
        self.lost_response = False
        self.require_receipt = False

    def prepare_create(self):
        return self.create

    def create(self, kopecks, description):
        self.calls += 1
        if self.require_receipt:
            raise ReceiptRequired("MCP требует чек")
        payment_id = f"test-{self.calls}"
        rubles, remainder = divmod(kopecks, 100)
        payment = {
            "id": payment_id,
            "status": "pending",
            "amount": {"value": f"{rubles}.{remainder:02d}", "currency": "RUB"},
            "description": description,
            "confirmation_url": f"https://example.test/{payment_id}",
        }
        self.payments[payment_id] = payment
        self.started.set()
        if not self.release.wait(timeout=3) or self.lost_response:
            raise PaymentError("Не получен ответ")
        return payment.copy()

    def get(self, payment_id):
        return self.payments[payment_id].copy()

    def find(self, description, started_at):
        return next(
            (
                payment.copy()
                for payment in self.payments.values()
                if payment["description"] == description
            ),
            None,
        )


def draft(*items):
    return {
        "items": [{"catalogId": catalog_id, "quantity": 1} for catalog_id in items],
        "dueAt": f"{DATE}T14:00:00+03:00",
    }


class OrdersTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "orders.sqlite3"
        self.profiles = json.loads(
            (Path(__file__).resolve().parents[1] / "role-2/profiles.json").read_text(
                encoding="utf-8"
            )
        )
        self.gateway = TestGateway()
        self.orders = self.open_orders()

    def open_orders(self):
        return Orders(self.database, self.profiles, lambda _: self.gateway)

    def materials(self, shop_id):
        return {
            row["name"]: row["quantity"] for row in self.orders.purchase(shop_id, DATE)
        }

    def pay(self, order_id, number):
        payment = self.orders.create_payment(order_id, number)["payment"]
        self.gateway.payments[payment["paymentId"]]["status"] = "succeeded"
        return self.orders.check_payment(order_id, number)["order"]

    def test_prepayment_additional_payment_and_florist(self):
        cake = draft("berry-cake")
        order_id = self.orders.approve(BAKERY, cake)["orderId"]
        self.assertEqual(self.materials(BAKERY), {})
        self.assertEqual(self.pay(order_id, 1)["paidKopecks"], 400000)
        initial = {"Мука": 600, "Сливки": 900, "Ягодная начинка": 500, "Яйца": 8}
        self.assertEqual(self.materials(BAKERY), initial)
        new_order = self.orders.approve(
            BAKERY, draft("berry-cake", "extra-tier"), order_id, 1
        )
        self.assertEqual(new_order["dueKopecks"], 100000)
        self.assertEqual(self.materials(BAKERY), initial)
        self.assertEqual(self.pay(order_id, 2)["paidKopecks"], 500000)
        self.assertEqual(
            self.orders.check_payment(order_id, 2)["order"]["paidKopecks"], 500000
        )
        self.assertEqual(
            self.materials(BAKERY),
            {"Мука": 820, "Сливки": 1200, "Ягодная начинка": 660, "Яйца": 11},
        )
        covered = self.orders.approve(BAKERY, cake, order_id, 2)
        self.assertEqual((covered["activeVersion"], covered["dueKopecks"]), (3, 0))
        self.assertIsNone(self.orders.create_payment(order_id, 3)["payment"])
        bouquet = self.orders.approve(FLORIST, draft("white-rose-bouquet"))
        self.assertEqual(bouquet["dueKopecks"], 450000)
        self.assertEqual(self.materials(FLORIST), {})
        self.pay(bouquet["orderId"], 1)
        self.assertEqual(
            self.materials(FLORIST), {"Белая роза": 15, "Крафтовая упаковка": 1}
        )
        self.assertEqual(self.materials(BAKERY), initial)

    def test_two_requests_and_restart_reuse_payment(self):
        order_id = self.orders.approve(BAKERY, draft("berry-cake"))["orderId"]
        self.gateway.release.clear()
        with ThreadPoolExecutor(max_workers=2) as workers:
            first = workers.submit(self.orders.create_payment, order_id, 1)
            try:
                self.assertTrue(self.gateway.started.wait(timeout=3))
                second = workers.submit(self.open_orders().create_payment, order_id, 1)
                self.assertEqual(
                    second.result(timeout=3)["payment"]["status"], "creating"
                )
            finally:
                self.gateway.release.set()
            payment = first.result(timeout=3)["payment"]
        self.assertEqual(
            self.open_orders().create_payment(order_id, 1)["payment"], payment
        )
        self.assertEqual(self.gateway.calls, 1)

    def test_unknown_create_is_reconciled_without_another_create(self):
        order_id = self.orders.approve(BAKERY, draft("berry-cake"))["orderId"]
        self.gateway.lost_response = True
        self.assertEqual(
            self.orders.create_payment(order_id, 1)["payment"]["status"], "review"
        )
        self.orders = self.open_orders()
        self.assertEqual(
            self.orders.create_payment(order_id, 1)["payment"]["status"], "review"
        )
        self.gateway.payments["test-1"]["status"] = "succeeded"
        self.assertEqual(
            self.orders.check_payment(order_id, 1)["order"]["paidKopecks"], 400000
        )
        self.assertEqual(self.gateway.calls, 1)

    def test_definite_receipt_rejection_allows_retry(self):
        order_id = self.orders.approve(BAKERY, draft("berry-cake"))["orderId"]
        self.gateway.require_receipt = True
        with self.assertRaises(ReceiptRequired):
            self.orders.create_payment(order_id, 1)
        self.assertIsNone(self.orders.get(order_id)["payment"])
        self.gateway.require_receipt = False
        self.assertEqual(self.pay(order_id, 1)["paidKopecks"], 400000)
        self.assertEqual(self.gateway.calls, 2)

    def test_mismatched_payment_does_not_activate_version(self):
        order_id = self.orders.approve(BAKERY, draft("berry-cake"))["orderId"]
        payment = self.orders.create_payment(order_id, 1)["payment"]
        remote = self.gateway.payments[payment["paymentId"]]
        remote["status"] = "succeeded"
        for field, invalid in (
            ("id", "other"),
            ("currency", "USD"),
            ("value", "4001.00"),
        ):
            target = remote if field == "id" else remote["amount"]
            original = target[field]
            with self.subTest(field=field):
                target[field] = invalid
                with self.assertRaises(PaymentError):
                    self.orders.check_payment(order_id, 1)
                self.assertEqual(self.materials(BAKERY), {})
            target[field] = original
        with self.assertRaises(OrderError):
            self.orders.approve(BAKERY, draft("berry-cake", "extra-tier"), order_id, 1)
        self.assertEqual(
            self.orders.check_payment(order_id, 1)["order"]["activeVersion"], 1
        )
