import json
import sqlite3
from collections import defaultdict
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta, timezone
from urllib.parse import urlsplit
from uuid import uuid4

from server.payments import PaymentError, ReceiptRequired, YooKassa

MOSCOW = timezone(timedelta(hours=3))

SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    id TEXT PRIMARY KEY,
    shop_id TEXT NOT NULL,
    active_version INTEGER
);
CREATE TABLE IF NOT EXISTS versions (
    order_id TEXT NOT NULL REFERENCES orders(id),
    number INTEGER NOT NULL,
    snapshot TEXT NOT NULL,
    required_kopecks INTEGER NOT NULL,
    PRIMARY KEY (order_id, number)
);
CREATE TABLE IF NOT EXISTS payments (
    order_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    amount_kopecks INTEGER NOT NULL,
    status TEXT NOT NULL,
    description TEXT NOT NULL UNIQUE,
    started_at TEXT NOT NULL,
    provider_id TEXT,
    url TEXT,
    PRIMARY KEY (order_id, version),
    FOREIGN KEY (order_id, version) REFERENCES versions(order_id, number)
);
"""


class OrderError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def quote(profile, draft):
    items = draft.get("items")
    due_at = draft.get("dueAt")
    requirements = draft.get("requirements", "")
    if not isinstance(items, list) or not items or not isinstance(requirements, str):
        raise OrderError("Укажите позиции и требования к заказу")
    try:
        if not isinstance(due_at, str) or "T" not in due_at:
            raise ValueError
        due = datetime.fromisoformat(due_at)
    except ValueError as error:
        raise OrderError(
            "Укажите срок в формате ISO 8601 с датой и временем"
        ) from error
    due = due.astimezone(MOSCOW) if due.tzinfo else due.replace(tzinfo=MOSCOW)

    catalog = {item["id"]: item for item in profile["catalog"]}
    quantities = defaultdict(int)
    for item in items:
        if not isinstance(item, dict):
            raise OrderError("Каждая позиция должна содержать catalogId и quantity")
        catalog_id = item.get("catalogId")
        quantity = item.get("quantity")
        if not isinstance(catalog_id, str) or catalog_id not in catalog:
            raise OrderError("Позиции должны быть из каталога выбранного продавца")
        if type(quantity) is not int or quantity < 1:
            raise OrderError("Количество должно быть целым положительным числом")
        quantities[catalog_id] += quantity
        if quantities[catalog_id] > 10000:
            raise OrderError("Доступно до 10 000 единиц одной позиции")

    lines = []
    materials = defaultdict(int)
    for catalog_id, quantity in sorted(quantities.items()):
        product = catalog[catalog_id]
        lines.append(
            {
                "catalogId": catalog_id,
                "name": product["name"],
                "quantity": quantity,
                "unitPriceKopecks": product["priceKopecks"],
            }
        )
        for material in product["materials"]:
            materials[material["name"], material["unit"]] += (
                material["quantity"] * quantity
            )
    total = sum(line["unitPriceKopecks"] * line["quantity"] for line in lines)
    return {
        "items": lines,
        "dueAt": due.isoformat(),
        "dueDate": due.date().isoformat(),
        "requirements": requirements.strip(),
        "totalKopecks": total,
        "requiredPrepaymentKopecks": (total * profile["prepaymentPercent"] + 99) // 100,
        "materials": material_rows(materials),
    }


def material_rows(materials):
    return [
        {"name": name, "unit": unit, "quantity": quantity}
        for (name, unit), quantity in sorted(materials.items())
    ]


class Orders:
    def __init__(self, database, profiles, gateway=YooKassa):
        self.database = database
        self.profiles = {profile["shopId"]: profile for profile in profiles}
        self.gateway = gateway
        with self.transaction() as connection:
            connection.executescript(SCHEMA)

    @contextmanager
    def transaction(self, *, write=False):
        connection = sqlite3.connect(self.database)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def profile(self, shop_id):
        if not isinstance(shop_id, str) or shop_id not in self.profiles:
            raise OrderError("Продавец не найден", 404)
        return self.profiles[shop_id]

    @staticmethod
    def load(connection, order_id):
        order = connection.execute(
            "SELECT * FROM orders WHERE id = ?", (order_id,)
        ).fetchone()
        if order is None:
            raise OrderError("Заказ не найден", 404)
        versions = connection.execute(
            "SELECT * FROM versions WHERE order_id = ? ORDER BY number", (order_id,)
        ).fetchall()
        return order, versions

    @staticmethod
    def paid(connection, order_id):
        return connection.execute(
            "SELECT COALESCE(SUM(amount_kopecks), 0) FROM payments "
            "WHERE order_id = ? AND status = 'succeeded'",
            (order_id,),
        ).fetchone()[0]

    @staticmethod
    def payment(connection, order_id, number):
        return connection.execute(
            "SELECT * FROM payments WHERE order_id = ? AND version = ?",
            (order_id, number),
        ).fetchone()

    def view(self, connection, order_id):
        order, versions = self.load(connection, order_id)
        latest = versions[-1]
        payment = self.payment(connection, order_id, latest["number"])
        paid = self.paid(connection, order_id)
        active = order["active_version"]
        due = max(0, latest["required_kopecks"] - paid)
        if active == latest["number"]:
            state = "active"
        elif payment and payment["status"] in {"creating", "review", "canceled"}:
            state = payment["status"]
        else:
            state = (
                "awaiting_prepayment"
                if active is None
                else "awaiting_additional_payment"
            )
        return {
            "orderId": order_id,
            "shopId": order["shop_id"],
            "version": latest["number"],
            "activeVersion": active,
            "snapshot": json.loads(latest["snapshot"]),
            "activeSnapshot": json.loads(versions[active - 1]["snapshot"])
            if active
            else None,
            "paidKopecks": paid,
            "dueKopecks": due,
            "state": state,
            "payment": self.payment_view(payment),
        }

    @staticmethod
    def payment_view(payment):
        if payment is None:
            return None
        return {
            "paymentId": payment["provider_id"],
            "url": payment["url"],
            "amountKopecks": payment["amount_kopecks"],
            "currency": "RUB",
            "status": payment["status"],
        }

    def get(self, order_id):
        with self.transaction() as connection:
            return self.view(connection, order_id)

    def approve(self, shop_id, draft, order_id=None, expected_version=None):
        snapshot = quote(self.profile(shop_id), draft)
        with self.transaction(write=True) as connection:
            if order_id is None:
                order_id = uuid4().hex
                connection.execute(
                    "INSERT INTO orders VALUES (?, ?, NULL)", (order_id, shop_id)
                )
                number = 1
            else:
                order, versions = self.load(connection, order_id)
                latest = versions[-1]
                if order["shop_id"] != shop_id:
                    raise OrderError("Продавец согласованного заказа не меняется", 409)
                if expected_version == latest["number"] and snapshot == json.loads(
                    latest["snapshot"]
                ):
                    return self.view(connection, order_id)
                if expected_version != latest["number"]:
                    raise OrderError(
                        "Заказ уже изменился, обновите версию на экране", 409
                    )
                payment = self.payment(connection, order_id, latest["number"])
                if payment and payment["status"] not in {"succeeded", "canceled"}:
                    raise OrderError(
                        "Сначала проверьте состояние открытого платежа", 409
                    )
                number = latest["number"] + 1
            required = snapshot["requiredPrepaymentKopecks"]
            connection.execute(
                "INSERT INTO versions VALUES (?, ?, ?, ?)",
                (order_id, number, json.dumps(snapshot, ensure_ascii=False), required),
            )
            if self.paid(connection, order_id) >= required:
                connection.execute(
                    "UPDATE orders SET active_version = ? WHERE id = ?",
                    (number, order_id),
                )
            return self.view(connection, order_id)

    def purchase(self, shop_id, due_date):
        self.profile(shop_id)
        totals = defaultdict(int)
        with self.transaction() as connection:
            snapshots = connection.execute(
                "SELECT snapshot FROM orders JOIN versions ON orders.id = versions.order_id "
                "AND orders.active_version = versions.number WHERE orders.shop_id = ?",
                (shop_id,),
            )
            for row in snapshots:
                snapshot = json.loads(row["snapshot"])
                if snapshot["dueDate"] == due_date:
                    for material in snapshot["materials"]:
                        totals[material["name"], material["unit"]] += material[
                            "quantity"
                        ]
        return material_rows(totals)

    def payment_state(self, connection, order_id, number, *, current=False):
        order, versions = self.load(connection, order_id)
        if number < 1 or number > len(versions):
            raise OrderError("Версия заказа не найдена", 404)
        if current and number != len(versions):
            raise OrderError("Ссылка создаётся для актуальной версии", 409)
        return order, versions[number - 1], self.payment(connection, order_id, number)

    def payment_result(self, connection, order_id, number):
        return {
            "order": self.view(connection, order_id),
            "version": number,
            "payment": self.payment_view(self.payment(connection, order_id, number)),
        }

    def create_payment(self, order_id, number):
        with self.transaction() as connection:
            order, version, payment = self.payment_state(connection, order_id, number)
            if payment or order["active_version"] == number:
                return self.payment_result(connection, order_id, number)
            self.payment_state(connection, order_id, number, current=True)
            gateway = self.gateway(order["shop_id"])
        create = gateway.prepare_create()
        with self.transaction(write=True) as connection:
            order, version, payment = self.payment_state(connection, order_id, number)
            if payment or order["active_version"] == number:
                return self.payment_result(connection, order_id, number)
            self.payment_state(connection, order_id, number, current=True)
            remaining = version["required_kopecks"] - self.paid(connection, order_id)
            description = f"ZKS {order_id} v{number}"
            started_at = datetime.now(UTC).isoformat(timespec="milliseconds")
            connection.execute(
                "INSERT INTO payments VALUES (?, ?, ?, 'creating', ?, ?, NULL, NULL)",
                (order_id, number, remaining, description, started_at),
            )
        try:
            result = create(remaining, description)
            return self.record_payment(order_id, number, result)
        except ReceiptRequired:
            with self.transaction(write=True) as connection:
                connection.execute(
                    "DELETE FROM payments WHERE order_id = ? AND version = ? "
                    "AND status IN ('creating', 'review') AND provider_id IS NULL",
                    (order_id, number),
                )
            raise
        except PaymentError:
            with self.transaction(write=True) as connection:
                connection.execute(
                    "UPDATE payments SET status = 'review' "
                    "WHERE order_id = ? AND version = ? AND status = 'creating'",
                    (order_id, number),
                )
                return self.payment_result(connection, order_id, number)

    def check_payment(self, order_id, number):
        with self.transaction() as connection:
            order, _, payment = self.payment_state(connection, order_id, number)
            if payment is None or payment["status"] in {"succeeded", "canceled"}:
                return self.payment_result(connection, order_id, number)
            gateway = self.gateway(order["shop_id"])
        if payment["provider_id"]:
            result = gateway.get(payment["provider_id"])
            return self.record_payment(order_id, number, result, verified=True)
        match = gateway.find(payment["description"], payment["started_at"])
        if match is not None:
            self.record_payment(order_id, number, match)
            result = gateway.get(match["id"])
            return self.record_payment(order_id, number, result, verified=True)
        with self.transaction(write=True) as connection:
            connection.execute(
                "UPDATE payments SET status = 'review' "
                "WHERE order_id = ? AND version = ? AND status = 'creating'",
                (order_id, number),
            )
            return self.payment_result(connection, order_id, number)

    def record_payment(self, order_id, number, result, *, verified=False):
        with self.transaction(write=True) as connection:
            order, version, payment = self.payment_state(connection, order_id, number)
            payment_id = result.get("id")
            amount = result.get("amount")
            status = result.get("status")
            rubles, remainder = divmod(payment["amount_kopecks"], 100)
            if (
                not isinstance(payment_id, str)
                or not payment_id
                or (payment["provider_id"] and payment["provider_id"] != payment_id)
                or not isinstance(amount, dict)
                or amount.get("currency") != "RUB"
                or amount.get("value") != f"{rubles}.{remainder:02d}"
                or status
                not in ("pending", "waiting_for_capture", "succeeded", "canceled")
                or (result.get("description") not in (None, payment["description"]))
            ):
                raise PaymentError("Ответ ЮKassa не совпадает с ожидаемым платежом")
            if payment["status"] in {"succeeded", "canceled"}:
                return self.payment_result(connection, order_id, number)
            used = connection.execute(
                "SELECT 1 FROM payments JOIN orders ON payments.order_id = orders.id "
                "WHERE orders.shop_id = ? AND provider_id = ? "
                "AND (order_id != ? OR version != ?)",
                (order["shop_id"], payment_id, order_id, number),
            ).fetchone()
            if used:
                raise PaymentError("Платёж уже связан с другой версией")
            url = payment["url"] or result.get("confirmation_url")
            if url is not None:
                try:
                    if (
                        not isinstance(url, str)
                        or not url.startswith("https://")
                        or not urlsplit(url).hostname
                    ):
                        raise ValueError
                except ValueError as error:
                    raise PaymentError("ЮKassa вернула некорректную ссылку") from error
            if not verified:
                if payment["provider_id"] and payment["status"] in {
                    "pending",
                    "waiting_for_capture",
                }:
                    status = payment["status"]
                else:
                    status = "pending" if url else "review"
            connection.execute(
                "UPDATE payments SET status = ?, provider_id = ?, url = ? "
                "WHERE order_id = ? AND version = ?",
                (status, payment_id, url, order_id, number),
            )
            if (
                status == "succeeded"
                and self.paid(connection, order_id) >= version["required_kopecks"]
            ):
                connection.execute(
                    "UPDATE orders SET active_version = ? WHERE id = ? "
                    "AND (active_version IS NULL OR active_version < ?)",
                    (number, order_id, number),
                )
            return self.payment_result(connection, order_id, number)
