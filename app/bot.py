from __future__ import annotations

import asyncio
import logging
import time

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

from .config import settings
from .db import create_lease, list_active_leases, revoke_lease, stats

log = logging.getLogger("ai_access_hub.telegram")


def _is_admin(update: Update) -> bool:
    user = update.effective_user
    return bool(user and user.id in settings.admin_tg_ids)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_admin(update):
        await update.effective_message.reply_text("Бот предназначен только для администратора.")
        return
    await update.effective_message.reply_text(
        "AI Access Hub — панель администратора\n\n"
        "/stats — статистика\n"
        "/active — активные доступы\n"
        "/grant МИНУТЫ — тестовый доступ\n"
        "/revoke LEASE_ID — отключить доступ"
    )


async def stats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_admin(update):
        return
    s = stats()
    await update.effective_message.reply_text(
        f"Всего: {s['total']}\nАктивных: {s['active']}\nИстекло: {s['expired']}\nОтозвано: {s['revoked']}"
    )


async def active_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_admin(update):
        return
    rows = list_active_leases(20)
    if not rows:
        await update.effective_message.reply_text("Активных доступов нет.")
        return
    now = int(time.time())
    lines = ["Активные доступы:"]
    for row in rows:
        left = max(0, row["expires_at"] - now)
        lines.append(f"{row['id']} · заказ {row['order_id']} · {row['buyer'] or '—'} · {left // 60} мин.")
    await update.effective_message.reply_text("\n".join(lines)[:3900])


async def grant_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_admin(update):
        return
    if not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text("Формат: /grant 60")
        return
    minutes = int(context.args[0])
    if not 1 <= minutes <= 10080:
        await update.effective_message.reply_text("Укажи от 1 до 10080 минут.")
        return
    buyer = " ".join(context.args[1:])[:160] if len(context.args) > 1 else "manual-test"
    order_id = f"manual-{int(time.time())}-{update.effective_user.id}"
    result = create_lease(order_id=order_id, buyer=buyer, minutes=minutes, description="Manual admin test")
    await update.effective_message.reply_text(
        f"Создан тестовый доступ\nСсылка: {settings.site_url}\nКод: {result['access_code']}\n"
        f"ID: {result['lease_id']}\nСрок: {minutes} мин."
    )


async def revoke_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_admin(update):
        return
    if not context.args:
        await update.effective_message.reply_text("Формат: /revoke LEASE_ID")
        return
    ok = revoke_lease(context.args[0], "admin")
    await update.effective_message.reply_text("Доступ отключён." if ok else "Не найден такой доступ.")


async def run_admin_bot() -> None:
    if not settings.tg_bot_token:
        return
    if not settings.admin_tg_ids:
        log.error("TG_BOT_TOKEN задан, но ADMIN_TG_IDS пуст: Telegram-команды заблокированы")
        return

    app = Application.builder().token(settings.tg_bot_token).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("stats", stats_cmd))
    app.add_handler(CommandHandler("active", active_cmd))
    app.add_handler(CommandHandler("grant", grant_cmd))
    app.add_handler(CommandHandler("revoke", revoke_cmd))

    await app.initialize()
    await app.start()
    if app.updater is None:
        raise RuntimeError("Telegram updater is not available")
    await app.updater.start_polling(drop_pending_updates=True)
    log.info("Telegram admin bot started")
    try:
        await asyncio.Event().wait()
    finally:
        await app.updater.stop()
        await app.stop()
        await app.shutdown()
