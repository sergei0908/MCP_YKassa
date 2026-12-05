import json
import os
from datetime import datetime, timedelta
from http.client import HTTPException
from urllib.error import URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

ENDPOINT = "https://mcp.yookassa.ru/hackathon"
REQUIRED_TOOLS = {"create_payment", "get_payment"}


class PaymentError(Exception):
    pass


class PaymentUnavailable(PaymentError):
    pass


class ReceiptRequired(PaymentError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class McpSession:
    def __init__(self, token):
        self.headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        self.opener = build_opener(NoRedirect())
        self.request_id = 0
        result = self.request(
            "initialize",
            {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "zakaz-k-sroku", "version": "0.1.0"},
            },
        )
        protocol = result.get("protocolVersion")
        if not isinstance(protocol, str) or not protocol:
            raise PaymentError("MCP не вернул версию протокола")
        self.headers["MCP-Protocol-Version"] = protocol
        self.request("notifications/initialized", notification=True)

    def request(self, method, params=None, *, notification=False):
        self.request_id += 1
        message = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        if not notification:
            message["id"] = self.request_id
        request = Request(ENDPOINT, json.dumps(message).encode(), self.headers)
        try:
            with self.opener.open(request, timeout=12) as response:
                session_id = response.headers.get("Mcp-Session-Id")
                if session_id:
                    self.headers["Mcp-Session-Id"] = session_id
                if notification:
                    return None
                if response.headers.get_content_type() == "text/event-stream":
                    reply = self.read_event(response, message["id"])
                else:
                    reply = json.load(response)
        except (URLError, OSError, HTTPException, ValueError) as error:
            raise PaymentError("Ошибка обмена с MCP ЮKassa") from error
        if not isinstance(reply, dict) or reply.get("id") != message["id"]:
            raise PaymentError("MCP вернул ответ без ожидаемого идентификатора")
        if "error" in reply or not isinstance(reply.get("result"), dict):
            raise PaymentError("MCP не подтвердил выполнение запроса")
        return reply["result"]

    @staticmethod
    def read_event(response, request_id):
        lines = []
        for raw_line in response:
            line = raw_line.decode().rstrip("\r\n")
            if line.startswith("data:"):
                lines.append(line[5:].lstrip(" "))
            elif not line and lines:
                event = json.loads("\n".join(lines))
                lines.clear()
                if isinstance(event, dict) and event.get("id") == request_id:
                    return event
        return None

    def tool(self, name, arguments):
        result = self.request("tools/call", {"name": name, "arguments": arguments})
        if result.get("isError"):
            detail = json.dumps(result, ensure_ascii=False).lower()
            if (
                name == "create_payment"
                and "invalid_request" in detail
                and "receipt" in detail
            ):
                raise ReceiptRequired(
                    "ЮKassa требует данные чека. Проверьте режим чеков магазина"
                )
            raise PaymentError(f"MCP вернул ошибку инструмента {name}")
        data = result.get("structuredContent")
        if isinstance(data, dict):
            return data
        for item in result.get("content", []):
            if item.get("type") == "text":
                try:
                    data = json.loads(item.get("text", ""))
                except ValueError:
                    continue
                if isinstance(data, dict):
                    return data
        raise PaymentError(f"MCP не вернул данные инструмента {name}")

    def tool_names(self):
        names = set()
        params = {}
        while True:
            result = self.request("tools/list", params)
            names.update(tool["name"] for tool in result["tools"])
            cursor = result.get("nextCursor")
            if not cursor:
                return names
            params = {"cursor": cursor}


class YooKassa:
    def __init__(self, shop_id):
        suffix = "".join(char.upper() if char.isalnum() else "_" for char in shop_id)
        self.variable = f"YOOKASSA_MCP_TOKEN_{suffix}"
        self.token = os.getenv(self.variable)
        if shop_id == "demo-bakery" and not self.token:
            self.variable = "YOOKASSA_MCP_TOKEN"
            self.token = os.getenv(self.variable)

    def ensure_configured(self):
        if not self.token:
            raise PaymentUnavailable(f"Задайте {self.variable} для тестового магазина")

    def session(self):
        self.ensure_configured()
        return McpSession(self.token)

    def verify_tools(self):
        names = self.session().tool_names()
        if missing := REQUIRED_TOOLS - names:
            raise PaymentError(
                f"В MCP отсутствуют инструменты: {', '.join(sorted(missing))}"
            )
        return sorted(names)

    def prepare_create(self):
        session = self.session()

        def create(kopecks, description):
            rubles, remainder = divmod(kopecks, 100)
            return session.tool(
                "create_payment",
                {
                    "amount": {"value": f"{rubles}.{remainder:02d}", "currency": "RUB"},
                    "description": description,
                },
            )

        return create

    def get(self, payment_id):
        return self.session().tool("get_payment", {"id": payment_id})

    def find(self, description, started_at):
        session = self.session()
        names = session.tool_names()
        if "get_payments" in names:
            tool, cursor_param = "get_payments", "cursor"
        elif "get_payments_list" in names:
            tool, cursor_param = "get_payments_list", "next_cursor"
        else:
            raise PaymentError("MCP не предоставляет поиск платежей для сверки")
        lower_bound = datetime.fromisoformat(started_at) - timedelta(minutes=1)
        params = {
            "created_at_gte": lower_bound.isoformat(timespec="milliseconds"),
            "limit": 100,
        }
        matches = []
        while True:
            page = session.tool(tool, params)
            items = page.get("items")
            if not isinstance(items, list):
                raise PaymentError("MCP не вернул список платежей")
            matches.extend(
                item for item in items if item.get("description") == description
            )
            cursor = page.get("next_cursor")
            if not cursor:
                return matches[0] if len(matches) == 1 else None
            params[cursor_param] = cursor
