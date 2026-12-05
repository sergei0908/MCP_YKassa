import json
import os
from datetime import date, datetime, timedelta, timezone
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

MOSCOW = timezone(timedelta(hours=3))
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
DEFAULT_MODEL = "openai/gpt-4o-mini"


class ChatError(Exception):
    """Ошибка обмена с языковой моделью или некорректный ответ модели."""


class ChatUnavailable(ChatError):
    """Ключ OPENROUTER_API_KEY не задан в окружении сервера."""


def moscow_now() -> datetime:
    """Возвращает текущие дату и время по Москве (UTC+3)."""
    return datetime.now(MOSCOW)


def chat_status() -> dict:
    """Возвращает статус конфигурации LLM для маршрута GET /api/chat/status."""
    model = os.getenv("OPENROUTER_MODEL", DEFAULT_MODEL).strip() or DEFAULT_MODEL
    return {
        "llmConfigured": bool(os.getenv("OPENROUTER_API_KEY", "").strip()),
        "model": model,
    }


def build_system_prompt(profile: dict, draft: dict, order: dict | None) -> str:
    """Формирует системный промпт с каталогом продавца и текущей датой по Москве."""
    now = moscow_now()
    catalog_lines = [
        f'- catalogId="{item["id"]}", name="{item["name"]}", '
        f"priceRub={item['priceKopecks'] / 100:.0f}"
        for item in profile.get("catalog", [])
    ]
    catalog_text = "\n".join(catalog_lines)
    current_draft = json.dumps(draft, ensure_ascii=False)
    order_summary = "нет согласованного заказа"
    if isinstance(order, dict):
        order_summary = (
            f"версия v{order.get('version')}, активна v{order.get('activeVersion')}, "
            f"оплачено {order.get('paidKopecks', 0) / 100:.0f} ₽, "
            f"статус {order.get('state')}"
        )

    return (
        f"Ты вежливый ассистент магазина «{profile.get('name', '')}» "
        f"(предоплата {profile.get('prepaymentPercent', 0)}%).\n"
        f"Текущая дата и время по Москве: {now.strftime('%Y-%m-%d %H:%M')} "
        f"(год {now.year}). Относительные даты вроде «сегодня», «завтра», "
        f"«послезавтра» считай строго от этой московской даты.\n"
        f"Каталог продавца:\n{catalog_text}\n"
        f"Текущий черновик клиента: {current_draft}\n"
        f"Текущий заказ: {order_summary}\n\n"
        "Твоя задача — извлечь из переписки структурированный черновик заказа "
        "и при необходимости задать один короткий уточняющий вопрос.\n"
        "Правила:\n"
        "1. Используй ТОЛЬКО catalogId из каталога выше. Не придумывай новые позиции.\n"
        "2. Если позиция названа неоднозначно (например, «букет из белых роз» без "
        "уточнения варианта из каталога) и её ещё нет в черновике, НЕ добавляй её "
        "сразу — уточни у клиента, подойдёт ли конкретная позиция из каталога.\n"
        "3. Если клиент отвечает согласием («да», «подтверждаю», «да, такой "
        "подойдёт») на предложенную позицию — добавь её в items.\n"
        "4. Если клиент отвечает согласием на уже собранный итог заказа "
        "(все поля заполнены: items, dueDate, dueTime) — верни confirmOrder: true.\n"
        "5. Если клиент просит добавить позицию к существующему заказу "
        "(например, «добавьте ещё один ярус»), сохрани прежние позиции в items "
        "и добавь новую, сохранив срок, если клиент пишет «в то же время».\n"
        "6. Формат dueDate строго YYYY-MM-DD, dueTime строго HH:MM (24ч), "
        "или null, если ещё не указаны.\n"
        "7. Верни СТРОГО валидный JSON-объект без markdown-обёрток со схемой:\n"
        "{\n"
        '  "items": [{"catalogId": "string", "quantity": 1}],\n'
        '  "dueDate": "YYYY-MM-DD" | null,\n'
        '  "dueTime": "HH:MM" | null,\n'
        '  "requirements": "string",\n'
        '  "confirmOrder": boolean,\n'
        '  "reply": "короткий вежливый ответ или уточняющий вопрос клиенту"\n'
        "}"
    )


def extract_json_object(text: str) -> dict:
    """Извлекает JSON-объект из текстового ответа модели."""
    cleaned = text.strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1 and end > start:
        cleaned = cleaned[start : end + 1]
    try:
        data = json.loads(cleaned)
    except ValueError as err:
        raise ChatError("Модель вернула некорректный JSON") from err
    if not isinstance(data, dict):
        raise ChatError("Ответ модели не является JSON-объектом")
    return data


def _parse_iso_date(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value.strip()).isoformat()
    except ValueError:
        return None


def _parse_time_hhmm(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    parts = value.strip().split(":")
    if len(parts) != 2 or not all(p.isdigit() for p in parts):
        return None
    hours, minutes = int(parts[0]), int(parts[1])
    if not (0 <= hours <= 23 and 0 <= minutes <= 59):
        return None
    return f"{hours:02d}:{minutes:02d}"


def chat_reply(
    profile: dict,
    draft: dict | None,
    order: dict | None,
    messages: list[dict],
) -> dict:
    """Отправляет историю диалога в OpenRouter и возвращает структурированный черновик."""
    api_key = os.getenv("OPENROUTER_API_KEY", "").strip()
    if not api_key:
        raise ChatUnavailable("Задайте OPENROUTER_API_KEY в окружении сервера")

    model = os.getenv("OPENROUTER_MODEL", DEFAULT_MODEL).strip() or DEFAULT_MODEL
    safe_draft = draft if isinstance(draft, dict) else {}
    llm_messages = [
        {"role": "system", "content": build_system_prompt(profile, safe_draft, order)}
    ]
    for msg in messages[-12:]:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        content = msg.get("text")
        if role in {"user", "assistant"} and isinstance(content, str) and content:
            llm_messages.append({"role": role, "content": content})

    payload = {
        "model": model,
        "temperature": 0.1,
        "response_format": {"type": "json_object"},
        "messages": llm_messages,
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "HTTP-Referer": "http://127.0.0.1:8000",
        "X-Title": "Zakaz k sroku",
    }
    request = Request(
        OPENROUTER_URL,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urlopen(request, timeout=25) as response:
            body = json.loads(response.read().decode("utf-8"))
    except HTTPError as err:
        raise ChatError(f"OpenRouter вернул HTTP {err.code}") from err
    except (URLError, OSError, HTTPException, ValueError) as err:
        raise ChatError("Не удалось получить ответ от OpenRouter") from err

    choices = body.get("choices") or []
    if not choices:
        raise ChatError("OpenRouter вернул пустой ответ")
    content = choices[0].get("message", {}).get("content", "")
    parsed = extract_json_object(content)

    valid_ids = {item["id"] for item in profile.get("catalog", [])}
    raw_items = parsed.get("items")
    clean_items = []
    if isinstance(raw_items, list):
        for entry in raw_items:
            if not isinstance(entry, dict):
                continue
            cid = entry.get("catalogId")
            qty = entry.get("quantity", 1)
            if cid in valid_ids and type(qty) is int and 1 <= qty <= 10000:
                clean_items.append({"catalogId": cid, "quantity": qty})

    due_date = _parse_iso_date(parsed.get("dueDate"))
    due_time = _parse_time_hhmm(parsed.get("dueTime"))
    due_at = f"{due_date}T{due_time}:00+03:00" if due_date and due_time else None

    requirements = parsed.get("requirements")
    if not isinstance(requirements, str):
        requirements = ""

    reply = parsed.get("reply")
    if not isinstance(reply, str) or not reply.strip():
        reply = "Уточните, пожалуйста, детали заказа."

    return {
        "draft": {
            "items": clean_items,
            "dueDate": due_date,
            "dueTime": due_time,
            "dueAt": due_at,
            "requirements": requirements.strip(),
        },
        "confirmOrder": bool(parsed.get("confirmOrder")),
        "reply": reply.strip(),
        "model": model,
    }
