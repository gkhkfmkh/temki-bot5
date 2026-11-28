"""\
FunPay Cardinal — Timed Access Manager

Tracks paid FunPay orders, parses the purchased duration from the lot title,
provisions an individual lease through YOUR OWN service API, and revokes that
lease when its timer expires.

This plugin does not log in to, share, or control ChatGPT/OpenAI accounts.
It is intended for a service/resource that you own or are authorized to rent.

Backend contract (JSON over HTTPS):
  POST {base_url}{grant_path}
    {"order_id": "...", "buyer": "...", "minutes": 60,
     "quantity": 1, "description": "..."}
    -> {"lease_id": "unique-id", "access_url": "https://...",
        "access_code": "optional", "message": "optional"}

  POST {base_url}{revoke_path}
    {"lease_id": "unique-id", "order_id": "...", "reason": "expired"}
    -> any 2xx JSON response

Put this file into FunPayCardinal/plugins/ and restart Cardinal.
"""

from __future__ import annotations

import json
import html
import logging
import os
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

import requests
from telebot.types import CallbackQuery, Message, InlineKeyboardMarkup, InlineKeyboardButton

from tg_bot import CBT
from tg_bot.static_keyboards import CLEAR_STATE_BTN

try:
    from cardinal import Cardinal
except Exception:  # only for type checking / IDEs
    Cardinal = Any  # type: ignore


NAME = "Timed Access Manager"
VERSION = "1.0.0"
DESCRIPTION = "Учёт времени по заказам FunPay и автоотключение через API вашего сервиса."
CREDITS = "Custom plugin"
UUID = "8c52a55f-17b6-49b0-8d0e-5d7c34fdbd4a"
SETTINGS_PAGE = True

logger = logging.getLogger("FPC.TimedAccessManager")
CB_PREFIX = f"TAM_{UUID[:8]}"
CFG_PATH = "storage/plugins/fpc_timed_access.json"

DEFAULT_RULES = (
    r"(?i)\b(\d+)\s*(?:час|часа|часов)\b|60" + "\n"
    + r"(?i)\b(\d+)\s*(?:день|дня|дней|сутки|суток)\b|1440" + "\n"
)
DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "base_url": "",
    "api_token": "",
    "grant_path": "/v1/leases/grant",
    "revoke_path": "/v1/leases/revoke",
    "rules": DEFAULT_RULES,
    "check_interval": 15,
    "multiply_by_quantity": True,
    "request_timeout": 15,
}

SETTINGS: dict[str, Any] = dict(DEFAULTS)
STATE: dict[str, Any] = {
    "leases": [],
    "pending_orders": {},
    "processed_order_ids": [],
    "stats": {"granted": 0, "revoked": 0, "errors": 0},
}

_LOCK = threading.RLock()
_STOP = threading.Event()
_WORKER_STARTED = False
_CARDINAL: Cardinal | None = None

INPUT_STATES = {
    "base_url": f"{CB_PREFIX}_input_base_url",
    "api_token": f"{CB_PREFIX}_input_api_token",
    "grant_path": f"{CB_PREFIX}_input_grant_path",
    "revoke_path": f"{CB_PREFIX}_input_revoke_path",
    "rules": f"{CB_PREFIX}_input_rules",
    "check_interval": f"{CB_PREFIX}_input_check_interval",
}


def _atomic_json_write(path: str, data: dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fp:
        json.dump(data, fp, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _load_data() -> None:
    global SETTINGS, STATE
    os.makedirs("storage/plugins", exist_ok=True)
    cfg_file = CFG_PATH
    state_file = "storage/plugins/fpc_timed_access_state.json"
    try:
        if os.path.isfile(cfg_file):
            with open(cfg_file, "r", encoding="utf-8") as fp:
                loaded = json.load(fp)
            if isinstance(loaded, dict):
                SETTINGS = {**DEFAULTS, **loaded}
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Не удалось прочитать конфиг плагина: %s", exc)
        SETTINGS = dict(DEFAULTS)
    try:
        if os.path.isfile(state_file):
            with open(state_file, "r", encoding="utf-8") as fp:
                loaded_state = json.load(fp)
            if isinstance(loaded_state, dict):
                STATE = {**STATE, **loaded_state}
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Не удалось прочитать состояние плагина: %s", exc)
    _save_settings()
    _save_state()


def _save_settings() -> None:
    with _LOCK:
        _atomic_json_write(CFG_PATH, SETTINGS)


def _save_state() -> None:
    with _LOCK:
        _atomic_json_write("storage/plugins/fpc_timed_access_state.json", STATE)


def _is_enabled(c: Cardinal | None = None) -> bool:
    if not SETTINGS.get("enabled", True):
        return False
    if c is not None:
        plugin = getattr(c, "plugins", {}).get(UUID)
        if plugin is not None and not getattr(plugin, "enabled", True):
            return False
    return True


def _notify_admin(c: Cardinal | None, text: str) -> None:
    try:
        if c and getattr(c, "telegram", None):
            c.telegram.send_notification(text)
    except Exception:
        logger.debug("Не удалось отправить уведомление в Telegram", exc_info=True)


def _safe_text(value: Any) -> str:
    return str(value or "").strip()


def _esc(value: Any) -> str:
    return html.escape(_safe_text(value))


def _parse_rules(raw: str) -> list[tuple[re.Pattern[str], int]]:
    compiled: list[tuple[re.Pattern[str], int]] = []
    for line_no, line in enumerate((raw or "").splitlines(), start=1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "|" not in line:
            raise ValueError(f"Строка {line_no}: нужен формат regex|минуты")
        pattern, minutes_text = line.rsplit("|", 1)
        try:
            compiled.append((re.compile(pattern.strip()), int(minutes_text.strip())))
        except (re.error, ValueError) as exc:
            raise ValueError(f"Ошибка в строке {line_no}: {exc}") from exc
        if compiled[-1][1] <= 0:
            raise ValueError(f"Строка {line_no}: минуты должны быть больше нуля")
    if not compiled:
        raise ValueError("Добавь хотя бы одно правило распознавания срока")
    return compiled


def parse_duration_minutes(description: str) -> int | None:
    """Use the first matching duration; text after 'за отзыв' is treated as bonus."""
    text = _safe_text(description)
    if not text:
        return None
    text = re.split(r"(?i)\bза\s+отзыв\b", text, maxsplit=1)[0]
    try:
        rules = _parse_rules(str(SETTINGS.get("rules", DEFAULT_RULES)))
    except ValueError:
        logger.exception("Неверные правила распознавания срока")
        return None
    matches: list[tuple[int, int]] = []
    for pattern, unit_minutes in rules:
        match = pattern.search(text)
        if not match:
            continue
        if match.lastindex:
            try:
                amount = int(match.group(1))
            except (TypeError, ValueError):
                amount = 1
        else:
            amount = 1
        if amount > 0:
            matches.append((match.start(), amount * unit_minutes))
    return min(matches, key=lambda item: item[0])[1] if matches else None


def _api_url(path: str) -> str:
    base = _safe_text(SETTINGS.get("base_url")).rstrip("/")
    if not base:
        raise RuntimeError("Не задан URL API сервиса")
    parsed = urlsplit(base)
    if parsed.scheme != "https" and parsed.hostname not in ("127.0.0.1", "localhost"):
        raise RuntimeError("Для внешнего сервера нужен HTTPS")
    if not path.startswith("/") or ".." in path:
        raise RuntimeError("Путь API должен начинаться с / и не содержать ..")
    return base + path


def _api_headers() -> dict[str, str]:
    token = _safe_text(SETTINGS.get("api_token"))
    if not token:
        raise RuntimeError("Не задан API-токен")
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}


def _api_post(path: str, payload: dict[str, Any]) -> dict[str, Any]:
    response = requests.post(
        _api_url(path),
        json=payload,
        headers=_api_headers(),
        timeout=max(3, int(SETTINGS.get("request_timeout", 15))),
    )
    response.raise_for_status()
    try:
        data = response.json()
    except ValueError as exc:
        raise RuntimeError("API вернул не JSON") from exc
    if not isinstance(data, dict):
        raise RuntimeError("API должен вернуть JSON-объект")
    return data


def _send_buyer_message(c: Cardinal, order: dict[str, Any], text: str) -> None:
    chat_id = order.get("chat_id")
    buyer = _safe_text(order.get("buyer"))
    if not chat_id and buyer:
        chat = c.account.get_chat_by_name(buyer)
        chat_id = getattr(chat, "id", None) if chat else None
    if not chat_id:
        raise RuntimeError("Не удалось определить чат покупателя для выдачи доступа")
    c.send_message(chat_id, text, buyer)


def _format_access_message(result: dict[str, Any], expires_at: int, minutes: int) -> str:
    lines = ["✅ <b>Доступ активирован</b>", f"Срок: <b>{minutes} мин.</b>"]
    access_url = _safe_text(result.get("access_url"))
    access_code = _safe_text(result.get("access_code"))
    message = _safe_text(result.get("message"))
    if access_url:
        lines.append(f"Ссылка: {_esc(access_url)}")
    if access_code:
        lines.append(f"Код доступа: <code>{_esc(access_code)}</code>")
    if message:
        lines.append(_esc(message))
    expires = datetime.fromtimestamp(expires_at, tz=timezone.utc).strftime("%d.%m.%Y %H:%M UTC")
    lines.append(f"Доступ автоматически закончится: <b>{expires}</b>")
    return "\n".join(lines)


def _mark_pending(order: dict[str, Any], reason: str) -> None:
    order_id = str(order.get("order_id", ""))
    if not order_id:
        return
    with _LOCK:
        order_copy = dict(order)
        order_copy["last_error"] = reason[:500]
        order_copy["updated_at"] = int(time.time())
        STATE.setdefault("pending_orders", {})[order_id] = order_copy
        STATE.setdefault("stats", {}).setdefault("errors", 0)
        STATE["stats"]["errors"] += 1
        _save_state()


def _process_order(c: Cardinal, order: dict[str, Any]) -> None:
    order_id = str(order.get("order_id", ""))
    if not order_id:
        return
    with _LOCK:
        if order_id in STATE.get("processed_order_ids", []):
            return

    description = _safe_text(order.get("description"))
    minutes = parse_duration_minutes(description)
    if minutes is None:
        _mark_pending(order, "Не удалось распознать длительность по описанию лота")
        _notify_admin(c, f"⚠️ Заказ #{order_id}: не распознан срок. Проверь правила в Timed Access Manager.")
        return

    quantity = max(1, int(order.get("quantity") or 1))
    if SETTINGS.get("multiply_by_quantity", True):
        minutes *= quantity

    try:
        now = int(time.time())
        expires_at = now + minutes * 60
        grant_data = _api_post(str(SETTINGS.get("grant_path", "/v1/leases/grant")), {
            "order_id": order_id,
            "idempotency_key": f"funpay:{order_id}",
            "buyer": _safe_text(order.get("buyer")),
            "minutes": minutes,
            "expires_at": expires_at,
            "quantity": quantity,
            "description": description,
        })
        lease_id = _safe_text(grant_data.get("lease_id"))
        if not lease_id:
            raise RuntimeError("Ответ API не содержит обязательное поле lease_id")
        # Prefer the backend's persisted expiry on idempotent retries.
        try:
            expires_at = int(grant_data.get("expires_at", expires_at))
        except (TypeError, ValueError):
            pass

        lease = {
            "lease_id": lease_id,
            "order_id": order_id,
            "buyer": _safe_text(order.get("buyer")),
            "description": description,
            "minutes": minutes,
            "created_at": now,
            "expires_at": expires_at,
            "status": "active",
            "last_error": "",
        }
        with _LOCK:
            STATE.setdefault("leases", []).append(lease)
            STATE.setdefault("processed_order_ids", []).append(order_id)
            STATE["processed_order_ids"] = STATE["processed_order_ids"][-2000:]
            STATE.setdefault("pending_orders", {}).pop(order_id, None)
            STATE.setdefault("stats", {}).setdefault("granted", 0)
            STATE["stats"]["granted"] += 1
            _save_state()

        try:
            _send_buyer_message(c, order, _format_access_message(grant_data, expires_at, minutes))
        except Exception as delivery_exc:
            logger.exception("Доступ создан, но сообщение покупателю не отправлено: %s", order_id)
            _notify_admin(c, f"⚠️ Доступ по заказу #{order_id} создан, но сообщение покупателю не отправлено. Проверь чат вручную: {str(delivery_exc)[:200]}")
        _notify_admin(c, f"✅ Заказ #{order_id}: выдан доступ на {minutes} мин. Покупатель: {order.get('buyer', '—')}")
    except Exception as exc:
        logger.exception("Ошибка выдачи доступа для заказа %s", order_id)
        _mark_pending(order, str(exc))
        _notify_admin(c, f"❌ Не удалось выдать доступ по заказу #{order_id}: {str(exc)[:300]}")


def _revoke_lease(c: Cardinal, lease: dict[str, Any], reason: str) -> bool:
    try:
        result = _api_post(str(SETTINGS.get("revoke_path", "/v1/leases/revoke")), {
            "lease_id": lease["lease_id"],
            "order_id": lease.get("order_id"),
            "reason": reason,
        })
        with _LOCK:
            lease["status"] = "revoked"
            lease["revoked_at"] = int(time.time())
            lease["last_error"] = ""
            STATE.setdefault("stats", {}).setdefault("revoked", 0)
            STATE["stats"]["revoked"] += 1
            _save_state()
        _notify_admin(c, f"⏹ Доступ отключён: заказ #{lease.get('order_id')} ({reason}).")
        return True
    except Exception as exc:
        logger.warning("Не удалось отключить lease %s: %s", lease.get("lease_id"), exc)
        with _LOCK:
            lease["last_error"] = str(exc)[:500]
            lease["last_revoke_attempt"] = int(time.time())
            _save_state()
        return False


def _revoke_refunded_order(c: Cardinal, order_id: str) -> None:
    with _LOCK:
        matches = [x for x in STATE.get("leases", []) if str(x.get("order_id")) == order_id and x.get("status") == "active"]
    for lease in matches:
        _revoke_lease(c, lease, "refunded")


def on_new_order(c: Cardinal, e: Any) -> None:
    if not _is_enabled(c):
        return
    obj = getattr(e, "order", None)
    if obj is None:
        return
    order = {
        "order_id": str(getattr(obj, "id", "")),
        "description": _safe_text(getattr(obj, "description", "")),
        "buyer": _safe_text(getattr(obj, "buyer_username", "")),
        "chat_id": getattr(obj, "chat_id", None),
        "quantity": getattr(obj, "amount", 1) or 1,
    }
    threading.Thread(target=_process_order, args=(c, order), daemon=True, name=f"TAM-order-{order['order_id']}").start()


def on_order_status_changed(c: Cardinal, e: Any) -> None:
    obj = getattr(e, "order", None)
    if obj is None:
        return
    status = getattr(getattr(obj, "status", None), "name", str(getattr(obj, "status", ""))).upper()
    if status == "REFUNDED":
        threading.Thread(target=_revoke_refunded_order, args=(c, str(getattr(obj, "id", ""))), daemon=True).start()


def _expiry_worker(c: Cardinal) -> None:
    while not _STOP.wait(max(5, int(SETTINGS.get("check_interval", 15)))):
        try:
            now = int(time.time())
            with _LOCK:
                due = [x for x in STATE.get("leases", []) if x.get("status") == "active" and int(x.get("expires_at", 0)) <= now]
            for lease in due:
                _revoke_lease(c, lease, "expired")
        except Exception:
            logger.exception("Ошибка в цикле проверки истёкших доступов")


def start_worker(c: Cardinal) -> None:
    global _WORKER_STARTED, _CARDINAL
    _CARDINAL = c
    if _WORKER_STARTED:
        return
    _WORKER_STARTED = True
    _STOP.clear()
    threading.Thread(target=_expiry_worker, args=(c,), daemon=True, name="TAM-expiry-worker").start()


def _active_leases_text() -> str:
    with _LOCK:
        active = [x for x in STATE.get("leases", []) if x.get("status") == "active"]
    if not active:
        return "Активных доступов нет."
    rows = ["<b>Активные доступы</b>"]
    for lease in sorted(active, key=lambda x: int(x.get("expires_at", 0)))[:15]:
        left = max(0, int(lease.get("expires_at", 0)) - int(time.time()))
        rows.append(
            f"#{_esc(lease.get('order_id'))} · {_esc(lease.get('buyer', '—'))} · "
            f"{left // 3600}ч {(left % 3600) // 60}м · <code>{_esc(lease.get('lease_id'))}</code>"
        )
    if len(active) > 15:
        rows.append(f"…и ещё {len(active) - 15}")
    return "\n".join(rows)


def _pending_text() -> str:
    with _LOCK:
        pending = list(STATE.get("pending_orders", {}).values())
    if not pending:
        return "Ожидающих заказов нет."
    rows = ["<b>Ожидающие заказы</b>"]
    for order in pending[-15:]:
        rows.append(
            f"#{_esc(order.get('order_id'))} · {_esc(order.get('buyer', '—'))} · "
            f"{_esc(order.get('description', '')[:90])}\nПричина: {_esc(order.get('last_error', '—')[:140])}"
        )
    return "\n\n".join(rows)


def _settings_text() -> str:
    stats = STATE.get("stats", {})
    active_count = sum(1 for x in STATE.get("leases", []) if x.get("status") == "active")
    pending_count = len(STATE.get("pending_orders", {}))
    base = _safe_text(SETTINGS.get("base_url")) or "не задан"
    token_state = "задан" if SETTINGS.get("api_token") else "не задан"
    return (
        "<b>⚙️ Timed Access Manager</b>\n\n"
        f"Приём заказов: {'🟢 включён' if SETTINGS.get('enabled') else '🔴 выключен'}\n"
        f"API: <code>{_esc(base)}</code>\n"
        f"API-токен: {token_state}\n"
        f"Выдача: <code>{_esc(SETTINGS.get('grant_path'))}</code>\n"
        f"Отключение: <code>{_esc(SETTINGS.get('revoke_path'))}</code>\n"
        f"Проверка таймера: {SETTINGS.get('check_interval')} сек.\n"
        f"Умножать на количество: {'да' if SETTINGS.get('multiply_by_quantity') else 'нет'}\n\n"
        f"Активных доступов: <b>{active_count}</b>\n"
        f"Ожидающих заказов: <b>{pending_count}</b>\n"
        f"Выдано: {stats.get('granted', 0)} · Отключено: {stats.get('revoked', 0)} · Ошибок: {stats.get('errors', 0)}\n\n"
        "Срок определяется по первому совпадению в названии лота. Текст после «за отзыв» игнорируется."
    )


def _show_settings(call: CallbackQuery) -> None:
    if not _CARDINAL or not _CARDINAL.telegram:
        return
    bot = _CARDINAL.telegram.bot
    kb = InlineKeyboardMarkup(row_width=2)
    kb.row(InlineKeyboardButton(
        f"Приём заказов: {'🟢' if SETTINGS.get('enabled') else '🔴'}",
        callback_data=f"{CB_PREFIX}:toggle:enabled",
    ))
    kb.row(
        InlineKeyboardButton("API URL", callback_data=f"{CB_PREFIX}:input:base_url"),
        InlineKeyboardButton("API-токен", callback_data=f"{CB_PREFIX}:input:api_token"),
    )
    kb.row(
        InlineKeyboardButton("Путь выдачи", callback_data=f"{CB_PREFIX}:input:grant_path"),
        InlineKeyboardButton("Путь отключения", callback_data=f"{CB_PREFIX}:input:revoke_path"),
    )
    kb.row(InlineKeyboardButton("Правила распознавания сроков", callback_data=f"{CB_PREFIX}:input:rules"))
    kb.row(
        InlineKeyboardButton("Интервал проверки", callback_data=f"{CB_PREFIX}:input:check_interval"),
        InlineKeyboardButton(
            f"Умножать на кол-во: {'да' if SETTINGS.get('multiply_by_quantity') else 'нет'}",
            callback_data=f"{CB_PREFIX}:toggle:multiply_by_quantity",
        ),
    )
    kb.row(
        InlineKeyboardButton("Активные доступы", callback_data=f"{CB_PREFIX}:active"),
        InlineKeyboardButton("Ожидающие заказы", callback_data=f"{CB_PREFIX}:pending"),
    )
    kb.row(InlineKeyboardButton("Повторить ожидающие заказы", callback_data=f"{CB_PREFIX}:retry"))
    kb.row(InlineKeyboardButton("◀️ Назад", callback_data=f"{CBT.EDIT_PLUGIN}:{UUID}:0"))
    try:
        bot.edit_message_text(_settings_text(), call.message.chat.id, call.message.id, reply_markup=kb)
    except Exception:
        bot.send_message(call.message.chat.id, _settings_text(), reply_markup=kb)
    try:
        bot.answer_callback_query(call.id)
    except Exception:
        pass


def _ask_for_value(call: CallbackQuery, key: str) -> None:
    if not _CARDINAL or not _CARDINAL.telegram:
        return
    tg = _CARDINAL.telegram
    bot = tg.bot
    prompts = {
        "base_url": "Введите базовый URL API, например https://your-service.example (для локального теста допустим http://127.0.0.1:8000):",
        "api_token": "Введите API-токен. Сообщение будет обработано как настройка и не будет записано в лог:",
        "grant_path": "Введите путь выдачи, например /v1/leases/grant:",
        "revoke_path": "Введите путь отключения, например /v1/leases/revoke:",
        "rules": (
            "Отправьте правила — по одному на строку в формате regex|минуты.\n"
            "Пример:\n"
            r"(?i)\b(\d+)\s*(?:час|часа|часов)\b|60" "\n"
            r"(?i)\b(\d+)\s*(?:день|дня|дней|сутки|суток)\b|1440" "\n\n"
            "Распознаётся первое совпадение. Строки после «за отзыв» игнорируются."
        ),
        "check_interval": "Введите интервал проверки таймера в секундах (от 5 до 300):",
    }
    msg = bot.send_message(call.message.chat.id, prompts[key], reply_markup=CLEAR_STATE_BTN())
    tg.set_state(msg.chat.id, msg.id, call.from_user.id, INPUT_STATES[key], {"key": key})
    bot.answer_callback_query(call.id)


def _validate_setting(key: str, value: str) -> Any:
    value = value.strip()
    if key == "base_url":
        parsed = urlsplit(value)
        if not parsed.scheme or not parsed.netloc:
            raise ValueError("Нужен полный URL с https://")
        if parsed.scheme != "https" and parsed.hostname not in ("127.0.0.1", "localhost"):
            raise ValueError("Для внешнего сервера допускается только HTTPS")
        return value.rstrip("/")
    if key == "api_token":
        if len(value) < 12:
            raise ValueError("Слишком короткий токен (минимум 12 символов)")
        return value
    if key in ("grant_path", "revoke_path"):
        if not value.startswith("/") or ".." in value or len(value) > 180:
            raise ValueError("Путь должен начинаться с / и не содержать ..")
        return value
    if key == "rules":
        _parse_rules(value)
        return value
    if key == "check_interval":
        number = int(value)
        if not 5 <= number <= 300:
            raise ValueError("Допустимый диапазон: 5–300 секунд")
        return number
    raise ValueError("Неизвестная настройка")


def _on_setting_message(message: Message) -> None:
    if not _CARDINAL or not _CARDINAL.telegram:
        return
    tg = _CARDINAL.telegram
    state = tg.get_state(message.chat.id, message.from_user.id)
    if not state:
        return
    key = (state.get("data") or {}).get("key")
    if key not in INPUT_STATES or state.get("state") != INPUT_STATES[key]:
        return
    tg.clear_state(message.chat.id, message.from_user.id, True)
    try:
        value = _validate_setting(key, message.text or "")
        SETTINGS[key] = value
        _save_settings()
        if key == "api_token":
            reply = "✅ API-токен сохранён. Сам токен в интерфейсе не отображается."
        else:
            reply = "✅ Настройка сохранена."
        tg.bot.send_message(message.chat.id, reply)
    except Exception as exc:
        tg.bot.send_message(message.chat.id, f"❌ Не сохранено: {str(exc)[:500]}")


def _on_callback(call: CallbackQuery) -> None:
    data = call.data or ""
    if data == f"{CB_PREFIX}:toggle:enabled":
        SETTINGS["enabled"] = not SETTINGS.get("enabled", True)
        _save_settings()
        _show_settings(call)
        return
    if data == f"{CB_PREFIX}:toggle:multiply_by_quantity":
        SETTINGS["multiply_by_quantity"] = not SETTINGS.get("multiply_by_quantity", True)
        _save_settings()
        _show_settings(call)
        return
    if data.startswith(f"{CB_PREFIX}:input:"):
        key = data.split(":", 2)[2]
        if key in INPUT_STATES:
            _ask_for_value(call, key)
        return
    if data == f"{CB_PREFIX}:active":
        _CARDINAL.telegram.bot.send_message(call.message.chat.id, _active_leases_text())
        _CARDINAL.telegram.bot.answer_callback_query(call.id)
        return
    if data == f"{CB_PREFIX}:pending":
        _CARDINAL.telegram.bot.send_message(call.message.chat.id, _pending_text())
        _CARDINAL.telegram.bot.answer_callback_query(call.id)
        return
    if data == f"{CB_PREFIX}:retry":
        with _LOCK:
            pending = list(STATE.get("pending_orders", {}).values())
        if not pending:
            _CARDINAL.telegram.bot.answer_callback_query(call.id, "Нет ожидающих заказов")
            return
        for order in pending:
            threading.Thread(target=_process_order, args=(_CARDINAL, order), daemon=True).start()
        _CARDINAL.telegram.bot.answer_callback_query(call.id, f"Запущена обработка: {len(pending)}")
        return
    if data.startswith(f"{CBT.PLUGIN_SETTINGS}:{UUID}"):
        _show_settings(call)


def init_plugin(c: Cardinal) -> None:
    global _CARDINAL
    _CARDINAL = c
    _load_data()
    if not c.telegram:
        logger.info("Telegram-ПУ отключена: обработчик меню Timed Access Manager недоступен")
        return
    tg = c.telegram
    tg.cbq_handler(_on_callback, lambda call: (call.data or "").startswith((f"{CB_PREFIX}:", f"{CBT.PLUGIN_SETTINGS}:{UUID}")))
    tg.msg_handler(_on_setting_message, func=lambda m: any(tg.check_state(m.chat.id, m.from_user.id, s) for s in INPUT_STATES.values()))
    c.add_telegram_commands(UUID, [("timedaccess", "статус временных доступов", True)])

    def status_command(message: Message) -> None:
        tg.bot.send_message(message.chat.id, _settings_text())

    tg.msg_handler(status_command, commands=["timedaccess"])


def on_delete(c: Cardinal, call: CallbackQuery) -> None:
    _STOP.set()
    logger.warning("Плагин удаляется. Активные доступы не будут автоматически отключаться этим экземпляром.")


BIND_TO_PRE_INIT = [init_plugin]
BIND_TO_POST_START = [start_worker]
BIND_TO_NEW_ORDER = [on_new_order]
BIND_TO_ORDER_STATUS_CHANGED = [on_order_status_changed]
BIND_TO_DELETE = on_delete
