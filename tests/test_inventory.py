import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory

from test_orders import TestGateway, draft

from server.orders import OrderError, Orders, StockShortage

FLORIST = "demo-florist"
WHITE = "white-rose-bouquet"
MIXED = "mixed-rose-bouquet"


class InventoryTest(unittest.TestCase):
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

    def open_orders(self, profiles=None, database=None):
        return Orders(
            database or self.database, profiles or self.profiles, lambda _: self.gateway
        )

    def stock(self, material):
        row = next(
            row
            for row in self.orders.get_inventory(FLORIST)["materials"]
            if row["materialId"] == material
        )
        return row["available"], row["held"], row["committed"]

    def create(self, order):
        return self.orders.create_payment(order["orderId"], order["version"])["payment"]

    def verify(self, order, status):
        payment = self.create(order)
        self.gateway.payments[payment["paymentId"]]["status"] = status
        return self.orders.check_payment(order["orderId"], order["version"])["order"]

    def test_two_simultaneous_approvals_and_exact_substitute(self):
        def reserve(idempotency_key):
            try:
                return self.open_orders().approve(
                    FLORIST, draft(WHITE), request_id=idempotency_key
                )
            except StockShortage as error:
                return error.stock

        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(reserve, ("first-client", "second-client")))
        first = next(result for result in results if "orderId" in result)
        second = next(result for result in results if "shortages" in result)
        self.assertEqual(self.stock("white-rose"), (5, 15, 0))
        self.assertEqual(self.gateway.calls, 0)
        self.assertEqual(second["shortages"][0]["available"], 5)
        self.assertEqual(
            second["alternative"]["draft"]["items"],
            [{"catalogId": MIXED, "quantity": 1}],
        )
        self.assertEqual(
            second["alternative"]["quote"]["dueAt"], first["snapshot"]["dueAt"]
        )
        self.assertEqual(second["alternative"]["quote"]["totalKopecks"], 450000)
        self.assertEqual(self.stock("pink-rose"), (20, 0, 0))
        replacement = self.orders.approve(
            FLORIST, second["alternative"]["draft"], request_id="replacement"
        )
        self.assertEqual(self.stock("white-rose"), (0, 20, 0))
        self.assertEqual(self.stock("pink-rose"), (10, 10, 0))
        self.assertEqual(
            replacement,
            self.orders.approve(
                FLORIST, second["alternative"]["draft"], request_id="replacement"
            ),
        )
        with self.orders.transaction() as connection:
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM orders").fetchone()[0], 2
            )

    def test_paid_order_commits_once_and_canceled_order_releases_once(self):
        first = self.orders.approve(FLORIST, draft(WHITE), request_id="white")
        alternative = self.orders.approve(FLORIST, draft(MIXED), request_id="mixed")
        self.assertEqual(self.verify(alternative, "succeeded")["activeVersion"], 1)
        self.assertEqual(self.stock("white-rose"), (0, 15, 5))
        self.assertEqual(self.stock("pink-rose"), (10, 0, 10))
        first_payment = self.create(first)
        self.gateway.payments[first_payment["paymentId"]]["status"] = "canceled"
        self.orders.reconcile_stock_payments()
        self.assertEqual(self.orders.get(first["orderId"])["state"], "canceled")
        self.orders = self.open_orders()
        self.assertEqual(self.verify(first, "canceled")["state"], "canceled")
        self.assertEqual(self.stock("white-rose"), (15, 0, 5))
        self.assertEqual(self.stock("pink-rose"), (10, 0, 10))

    def test_revisions_hold_only_the_delta(self):
        profiles = deepcopy(self.profiles)
        florist = next(item for item in profiles if item["shopId"] == FLORIST)
        florist["catalog"][1]["priceKopecks"] = 500000
        self.orders = self.open_orders(profiles)
        first = self.orders.approve(FLORIST, draft(WHITE))
        self.verify(first, "succeeded")
        order_id = first["orderId"]
        second = self.orders.approve(FLORIST, draft(MIXED), order_id, 1)
        self.assertEqual(second["dueKopecks"], 50000)
        self.assertEqual(self.stock("white-rose"), (5, 0, 15))
        self.assertEqual(self.stock("pink-rose"), (10, 10, 0))
        self.assertEqual(self.verify(second, "canceled")["activeVersion"], 1)
        self.assertEqual(self.stock("white-rose"), (5, 0, 15))
        self.assertEqual(self.stock("pink-rose"), (20, 0, 0))
        third = self.orders.approve(FLORIST, draft(MIXED), order_id, 2)
        self.assertEqual(third["version"], 3)
        self.assertEqual(self.verify(third, "succeeded")["activeVersion"], 3)
        self.assertEqual(self.stock("white-rose"), (15, 0, 5))
        self.assertEqual(self.stock("pink-rose"), (10, 0, 10))

    def test_unknown_payment_keeps_hold_and_insufficient_pink_hides_offer(self):
        order = self.orders.approve(FLORIST, draft(WHITE))
        self.gateway.lost_response = True
        self.assertEqual(self.create(order)["status"], "review")
        self.orders.set_inventory(FLORIST, [{"materialId": "pink-rose", "onHand": 9}])
        self.assertFalse(self.orders.quote(FLORIST, draft(WHITE))["stock"]["available"])
        self.assertIsNone(
            self.orders.quote(FLORIST, draft(WHITE))["stock"]["alternative"]
        )
        with self.assertRaises(OrderError):
            self.orders.set_inventory(
                FLORIST, [{"materialId": "white-rose", "onHand": 14}]
            )
        self.assertEqual(self.stock("white-rose"), (5, 15, 0))

    def test_legacy_paid_order_is_backfilled_without_reseeding_manual_stock(self):
        database = self.database.with_name("legacy.sqlite3")
        legacy = deepcopy(self.profiles)
        next(item for item in legacy if item["shopId"] == FLORIST).pop("inventory")
        self.orders = self.open_orders(legacy, database)
        self.verify(self.orders.approve(FLORIST, draft(WHITE)), "succeeded")
        self.orders = self.open_orders(database=database)
        self.assertEqual(self.stock("white-rose"), (5, 0, 15))
        self.orders.set_inventory(FLORIST, [{"materialId": "white-rose", "onHand": 25}])
        self.orders = self.open_orders(database=database)
        self.assertEqual(self.stock("white-rose"), (10, 0, 15))
