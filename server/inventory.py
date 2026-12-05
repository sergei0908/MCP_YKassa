import json
from datetime import UTC, datetime

SCHEMA = """
CREATE TABLE IF NOT EXISTS inventory (
    shop_id TEXT NOT NULL,
    material_id TEXT NOT NULL,
    on_hand INTEGER NOT NULL CHECK (on_hand >= 0),
    PRIMARY KEY (shop_id, material_id)
);
CREATE TABLE IF NOT EXISTS stock_reservations (
    shop_id TEXT NOT NULL,
    order_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    material_id TEXT NOT NULL,
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    status TEXT NOT NULL CHECK (status IN ('held', 'committed', 'released')),
    created_at TEXT NOT NULL,
    PRIMARY KEY (order_id, version, material_id),
    FOREIGN KEY (order_id, version) REFERENCES versions(order_id, number),
    FOREIGN KEY (shop_id, material_id) REFERENCES inventory(shop_id, material_id)
);
CREATE INDEX IF NOT EXISTS stock_reservations_balance
ON stock_reservations (shop_id, material_id, status);
CREATE TABLE IF NOT EXISTS order_approvals (
    shop_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    order_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    request TEXT NOT NULL,
    PRIMARY KEY (shop_id, request_id),
    FOREIGN KEY (order_id, version) REFERENCES versions(order_id, number)
);
"""


def materials(profile):
    return profile.get("inventory", [])


def stock_rows(connection, profile):
    rows = connection.execute(
        """
        SELECT i.material_id, i.on_hand,
               COALESCE(SUM(CASE WHEN r.status = 'held' THEN r.quantity END), 0) AS held,
               COALESCE(SUM(CASE WHEN r.status = 'committed' THEN r.quantity END), 0)
                   AS committed
        FROM inventory AS i
        LEFT JOIN stock_reservations AS r USING (shop_id, material_id)
        WHERE i.shop_id = ?
        GROUP BY i.material_id, i.on_hand
        """,
        (profile["shopId"],),
    )
    balances = {row["material_id"]: row for row in rows}
    return [
        {
            "materialId": material["id"],
            "name": material["name"],
            "unit": material["unit"],
            "onHand": balance["on_hand"],
            "held": balance["held"],
            "committed": balance["committed"],
            "available": max(
                0, balance["on_hand"] - balance["held"] - balance["committed"]
            ),
        }
        for material in materials(profile)
        if (balance := balances.get(material["id"])) is not None
    ]


def required_materials(profile, snapshot):
    tracked = {(item["name"], item["unit"]): item["id"] for item in materials(profile)}
    quantities = {}
    for row in snapshot["materials"]:
        material_id = row.get("materialId") or tracked.get((row["name"], row["unit"]))
        if material_id in tracked.values():
            quantities[material_id] = quantities.get(material_id, 0) + row["quantity"]
    return quantities


def committed_by_order(connection, order_id):
    return {
        row["material_id"]: row["quantity"]
        for row in connection.execute(
            "SELECT material_id, quantity FROM stock_reservations "
            "WHERE order_id = ? AND status = 'committed'",
            (order_id,),
        )
    }


def additional_materials(connection, profile, order_id, snapshot):
    committed = committed_by_order(connection, order_id) if order_id else {}
    return {
        material: extra
        for material, quantity in required_materials(profile, snapshot).items()
        if (extra := quantity - committed.get(material, 0)) > 0
    }


def shortage_rows(connection, profile, order_id, snapshot, *, replaceable_hold=None):
    required = additional_materials(connection, profile, order_id, snapshot)
    if not required:
        return []
    credits = {}
    if replaceable_hold is not None:
        credits = {
            row["material_id"]: row["quantity"]
            for row in connection.execute(
                "SELECT material_id, quantity FROM stock_reservations "
                "WHERE order_id = ? AND version = ? AND status = 'held'",
                (order_id, replaceable_hold),
            )
        }
    return [
        {
            "materialId": row["materialId"],
            "name": row["name"],
            "unit": row["unit"],
            "needed": needed,
            "available": available,
        }
        for row in stock_rows(connection, profile)
        if (needed := required.get(row["materialId"], 0))
        > (
            available := max(
                0,
                row["onHand"]
                - row["held"]
                - row["committed"]
                + credits.get(row["materialId"], 0),
            )
        )
    ]


def write_rows(connection, shop_id, order_id, version, quantities, status):
    now = datetime.now(UTC).isoformat()
    connection.executemany(
        "INSERT INTO stock_reservations VALUES (?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(order_id, version, material_id) DO UPDATE SET "
        "quantity = excluded.quantity, status = excluded.status",
        [
            (shop_id, order_id, version, material_id, quantity, status, now)
            for material_id, quantity in quantities.items()
        ],
    )


def hold(connection, profile, order_id, version, snapshot):
    quantities = additional_materials(connection, profile, order_id, snapshot)
    write_rows(connection, profile["shopId"], order_id, version, quantities, "held")


def release(connection, order_id, version):
    connection.execute(
        "UPDATE stock_reservations SET status = 'released' "
        "WHERE order_id = ? AND version = ? AND status = 'held'",
        (order_id, version),
    )


def commit(connection, profile, order_id, version, snapshot):
    connection.execute(
        "UPDATE stock_reservations SET status = 'released' WHERE order_id = ? "
        "AND (status = 'committed' OR (version = ? AND status = 'held'))",
        (order_id, version),
    )
    write_rows(
        connection,
        profile["shopId"],
        order_id,
        version,
        required_materials(profile, snapshot),
        "committed",
    )


def order_stock(connection, order_id):
    # Keep both the active allocation and any extra hold for the upcoming version visible.
    return [
        {
            "version": row["version"],
            "materialId": row["material_id"],
            "quantity": row["quantity"],
            "status": row["status"],
        }
        for row in connection.execute(
            "SELECT version, material_id, quantity, status FROM stock_reservations "
            "WHERE order_id = ? AND status IN ('held', 'committed') "
            "ORDER BY version, material_id",
            (order_id,),
        )
    ]


def seed(connection, profile):
    configured = materials(profile)
    if not configured:
        return
    shop_id = profile["shopId"]
    existing = connection.execute(
        "SELECT 1 FROM inventory WHERE shop_id = ? LIMIT 1", (shop_id,)
    ).fetchone()
    connection.executemany(
        "INSERT OR IGNORE INTO inventory VALUES (?, ?, ?)",
        [(shop_id, row["id"], row["initialQuantity"]) for row in configured],
    )
    if existing:
        return
    # Preserve pre-stock orders in SQLite databases created by earlier versions.
    orders = connection.execute(
        "SELECT id, active_version FROM orders WHERE shop_id = ?", (shop_id,)
    ).fetchall()
    for order in orders:
        order_id, active = order["id"], order["active_version"]
        versions = connection.execute(
            "SELECT * FROM versions WHERE order_id = ? ORDER BY number", (order_id,)
        ).fetchall()
        if not versions:
            continue
        if active:
            commit(
                connection,
                profile,
                order_id,
                active,
                json.loads(versions[active - 1]["snapshot"]),
            )
        latest = versions[-1]
        if (
            latest["number"] != active
            and not connection.execute(
                "SELECT 1 FROM payments WHERE order_id = ? AND version = ? AND status = 'canceled'",
                (order_id, latest["number"]),
            ).fetchone()
        ):
            hold(
                connection,
                profile,
                order_id,
                latest["number"],
                json.loads(latest["snapshot"]),
            )
