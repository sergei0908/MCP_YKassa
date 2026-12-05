import json
import os
import re
from contextlib import closing
from datetime import date, datetime, time
from http.client import HTTPException, HTTPSConnection

from server.orders import MOSCOW, OrderError

CONFIRMATION_QUESTION = "Подтверждаете заказ?"
AFFIRMATIVE = re.compile(
    r"(?:да(?:,?\s+подтверждаю)?|подтверждаю заказ|подтверждаю изменение|"
    r"подтверждаю|согласен|согласна|подтверждаю доплату)[.!\s]*",
    re.IGNORECASE,
)

SYSTEM_PROMPT = """Ты помогаешь продавцу принять заказ из переписки. Ответь только JSON-объектом:
{"reply":"ответ клиенту на русском","draft":{"items":[{"catalogId":"id","quantity":1}],
"dueDate":"YYYY-MM-DD или null","dueTime":"HH:MM или null","requirements":"пожелания клиента"}}
Используй только позиции из каталога. Сохраняй сведения из текущего черновика,
пока клиент явно не изменит их. Извлекай количество единиц позиции, срок получения
и пожелания. Сохраняй в requirements способ получения, например «Самовывоз»,
и ограничения, например «Без орехов». Число порций или роз в названии изделия
не равно количеству изделий.
Для относительных дат используй текущую дату по Москве из контекста.
Сначала уточняй неизвестную позицию, дату или время. Если предлагаешь позицию,
заноси её в заказ только после того, как клиент примет этот вариант. Когда клиент
принимает предложенный вариант, извлеки его из последнего вопроса продавца.
Если клиент просит букет только из белых роз, используй белый букет. Предложения
замены на другие цвета по наличию формирует приложение. Смешанный букет включай
в черновик, только когда клиент сам назвал смешанный состав или подтвердил его.
Если сведений достаточно, верни заполненный черновик. Цены, оплата, подтверждение
заказа и создание платёжной ссылки находятся на стороне приложения. В ответе
не указывай суммы, не обещай оплату и не утверждай, что заказ согласован."""


def configuration():
    return (
        os.getenv("OPENROUTER_API_KEY", "").strip(),
        os.getenv("OPENROUTER_MODEL", "").strip(),
    )


def chat_status():
    key, model = configuration()
    return {
        "llmConfigured": bool(key and model),
        "model": model if key and model else "",
    }


def parse_value(value, parse):
    if value in ("", None):
        return None
    if not isinstance(value, str):
        raise TypeError("Ожидалась строка")
    return parse(value).isoformat()


def normalize_draft(raw, catalog_ids):
    if not isinstance(raw, dict):
        raise TypeError("Черновик должен быть объектом")
    items = raw.get("items", [])
    requirements = raw.get("requirements") or ""
    if not isinstance(items, list) or not isinstance(requirements, str):
        raise TypeError("Некорректный состав черновика")
    quantities = {}
    for entry in items:
        if not isinstance(entry, dict):
            raise TypeError("Некорректная позиция")
        catalog_id, quantity = entry.get("catalogId"), entry.get("quantity")
        if (
            not isinstance(catalog_id, str)
            or catalog_id not in catalog_ids
            or type(quantity) is not int
            or quantity < 1
        ):
            raise ValueError("Некорректная позиция")
        quantities[catalog_id] = quantities.get(catalog_id, 0) + quantity
    due_date = parse_value(raw.get("dueDate"), date.fromisoformat)
    due_time = parse_value(raw.get("dueTime"), time.fromisoformat)
    if due_time:
        parsed_time = time.fromisoformat(due_time)
        if (
            parsed_time.tzinfo is not None
            or parsed_time.second
            or parsed_time.microsecond
        ):
            raise ValueError("Укажите местное время с точностью до минуты")
        due_time = parsed_time.isoformat(timespec="minutes")
    return {
        "items": [
            {"catalogId": catalog_id, "quantity": quantity}
            for catalog_id, quantity in sorted(quantities.items())
        ],
        "dueDate": due_date,
        "dueTime": due_time,
        "dueAt": f"{due_date}T{due_time}:00+03:00" if due_date and due_time else None,
        "requirements": requirements.strip(),
    }


def normalize_messages(raw):
    if not isinstance(raw, list) or not raw:
        raise OrderError("Передайте историю диалога")
    messages = []
    for entry in raw[-16:]:
        if not isinstance(entry, dict):
            raise OrderError("Некорректное сообщение в диалоге")
        role, content = entry.get("role"), entry.get("text")
        if role not in ("user", "assistant") or not isinstance(content, str):
            raise OrderError("Некорректное сообщение в диалоге")
        messages.append({"role": role, "content": content.strip()})
    if messages[-1]["role"] != "user" or not messages[-1]["content"]:
        raise OrderError("Последним должно быть сообщение клиента")
    return messages


def complete(key, model, messages):
    body = json.dumps(
        {
            "model": model,
            "messages": messages,
            "response_format": {"type": "json_object"},
            "max_tokens": 1200,
            "temperature": 0.1,
        },
        ensure_ascii=False,
    ).encode()
    try:
        with closing(HTTPSConnection("openrouter.ai", timeout=25)) as connection:
            connection.request(
                "POST",
                "/api/v1/chat/completions",
                body=body,
                headers={
                    "Authorization": f"Bearer {key}",
                    "Content-Type": "application/json",
                },
            )
            response = connection.getresponse()
            if response.status != 200:
                status = response.status
                raise OrderError(f"OpenRouter отклонил запрос (HTTP {status})", 502)
            result = json.loads(response.read(256 * 1024))
        return json.loads(result["choices"][0]["message"]["content"])
    except (
        OSError,
        HTTPException,
        ValueError,
        KeyError,
        IndexError,
        TypeError,
    ) as error:
        raise OrderError("Не удалось получить ответ от OpenRouter", 502) from error


def handle_chat(orders, body):
    key, model = configuration()
    if not key or not model:
        raise OrderError(
            "Задайте OPENROUTER_API_KEY и OPENROUTER_MODEL на сервере", 503
        )
    raw_profile = body.get("profile")
    if not isinstance(raw_profile, dict):
        raise OrderError("Передайте профиль продавца")
    profile = orders.profile(raw_profile.get("shopId"))
    catalog = [{"id": item["id"], "name": item["name"]} for item in profile["catalog"]]
    catalog_ids = {item["id"] for item in catalog}
    try:
        draft = normalize_draft(body.get("draft"), catalog_ids)
    except (TypeError, ValueError) as error:
        raise OrderError("Некорректный черновик заказа") from error
    messages = normalize_messages(body.get("messages"))

    last_message = messages[-1]["content"]
    if (
        draft["items"]
        and draft["dueAt"]
        and len(messages) > 1
        and messages[-2]["role"] == "assistant"
        and messages[-2]["content"].startswith(CONFIRMATION_QUESTION)
        and AFFIRMATIVE.fullmatch(last_message)
    ):
        return {"draft": draft, "reply": "Заказ согласован.", "confirmOrder": True}

    context = {
        "todayInMoscow": datetime.now(MOSCOW).date().isoformat(),
        "seller": profile["name"],
        "catalog": catalog,
        "currentDraft": draft,
    }
    instructions = (
        f"{SYSTEM_PROMPT}\nКонтекст заказа: {json.dumps(context, ensure_ascii=False)}"
    )
    result = complete(
        key, model, [{"role": "system", "content": instructions}, *messages]
    )
    try:
        next_draft = normalize_draft(result["draft"], catalog_ids)
        reply = result["reply"]
        if not isinstance(reply, str) or not reply.strip():
            raise ValueError("Пустой ответ модели")
    except (ValueError, KeyError, TypeError) as error:
        raise OrderError("OpenRouter вернул некорректный черновик", 502) from error
    if next_draft["items"]:
        if not next_draft["dueDate"]:
            reply = "На какую дату нужен заказ?"
        elif not next_draft["dueTime"]:
            reply = "Во сколько планируете получить заказ?"
        else:
            reply = CONFIRMATION_QUESTION
    return {"draft": next_draft, "reply": reply.strip(), "confirmOrder": False}
