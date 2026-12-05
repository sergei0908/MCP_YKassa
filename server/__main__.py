import argparse
import json
import os
import re
import sys
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from server.chat import chat_status, handle_chat
from server.orders import OrderError, Orders, quote
from server.payments import PaymentError, PaymentUnavailable, YooKassa

ROOT = Path(__file__).resolve().parents[1]
ORDER_PATH = re.compile(
    r"/api/orders/([a-f0-9]{32})(?:/versions/([1-9][0-9]{0,8})/(payment|check))?"
)


class ApiHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if urlsplit(self.path).path == "/":
            try:
                page = (ROOT / "web/index.html").read_bytes()
            except FileNotFoundError:
                self.send_error(404, "web/index.html is missing")
            else:
                self.send_payload(200, "text/html; charset=utf-8", page)
            return
        self.respond()

    def do_POST(self):
        self.respond()

    def respond(self):
        try:
            data = self.dispatch()
            status = 200
        except OrderError as error:
            status, data = error.status, {"error": str(error)}
        except PaymentUnavailable as error:
            status, data = 503, {"error": str(error)}
        except PaymentError as error:
            status, data = 502, {"error": str(error)}
        payload = json.dumps(data, ensure_ascii=False).encode()
        self.send_payload(status, "application/json; charset=utf-8", payload)

    def send_payload(self, status, content_type, payload):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def body(self):
        if self.headers.get_content_type() != "application/json":
            raise OrderError("Используйте Content-Type: application/json", 415)
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 65536:
                raise ValueError
            data = json.loads(self.rfile.read(length))
        except ValueError as error:
            raise OrderError("Требуется объект JSON размером до 64 КиБ") from error
        if not isinstance(data, dict):
            raise OrderError("Требуется объект JSON")
        return data

    def dispatch(self):
        orders = self.server.orders
        url = urlsplit(self.path)
        path = url.path
        if self.command == "GET":
            if path == "/health":
                return {"status": "ok"}
            if path == "/api/chat/status":
                return chat_status()
            if path == "/api/profiles":
                return {"profiles": list(orders.profiles.values())}
            if path == "/api/purchases":
                query = parse_qs(url.query)
                shop_id = query.get("shopId", [""])[0]
                due_date = query.get("date", [""])[0]
                try:
                    due_date = date.fromisoformat(due_date).isoformat()
                except ValueError as error:
                    raise OrderError("Укажите дату в формате ГГГГ-ММ-ДД") from error
                return {
                    "shopId": shop_id,
                    "date": due_date,
                    "materials": orders.purchase(shop_id, due_date),
                }
        if self.command == "POST" and path == "/api/chat":
            return handle_chat(orders, self.body())
        if self.command == "POST" and path in {"/api/quote", "/api/orders"}:
            data = self.body()
            draft = data.get("draft")
            if not isinstance(draft, dict):
                raise OrderError("Передайте объект draft")
            shop_id = data.get("shopId")
            if path == "/api/quote":
                return quote(orders.profile(shop_id), draft)
            order_id = data.get("orderId")
            expected_version = data.get("expectedVersion")
            if order_id is not None and (
                not isinstance(order_id, str)
                or not re.fullmatch(r"[a-f0-9]{32}", order_id)
                or type(expected_version) is not int
                or expected_version < 1
            ):
                raise OrderError("Укажите orderId и целый номер expectedVersion")
            return orders.approve(shop_id, draft, order_id, expected_version)
        match = ORDER_PATH.fullmatch(path)
        if match:
            order_id, version, action = match.groups()
            if self.command == "GET" and not action:
                return orders.get(order_id)
            if self.command == "POST" and action:
                operation = (
                    orders.create_payment
                    if action == "payment"
                    else orders.check_payment
                )
                return operation(order_id, int(version))
        raise OrderError("Маршрут не найден", 404)

    def log_request(self, code="-", size="-"):
        pass


def main():
    parser = argparse.ArgumentParser(description="Сервер «Заказ к сроку»")
    parser.add_argument("--port", type=int, default=int(os.getenv("ZKS_PORT", "8000")))
    parser.add_argument("--check-mcp", metavar="SHOP_ID")
    args = parser.parse_args()
    if args.check_mcp:
        try:
            print("\n".join(YooKassa(args.check_mcp).verify_tools()))
        except PaymentError as error:
            print(str(error), file=sys.stderr)
            return 1
        return 0
    profiles_path = Path(os.getenv("ZKS_PROFILES", ROOT / "role-2/profiles.json"))
    profiles = json.loads(profiles_path.read_text(encoding="utf-8-sig"))
    database = Path(os.getenv("ZKS_DB", ROOT / "data/orders.sqlite3"))
    database.parent.mkdir(parents=True, exist_ok=True)
    with ThreadingHTTPServer(("127.0.0.1", args.port), ApiHandler) as server:
        server.orders = Orders(database, profiles)
        print(f"Заказ к сроку: http://127.0.0.1:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
