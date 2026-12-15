from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import re
from datetime import datetime
from html import escape
from io import BytesIO

from cryptography.fernet import Fernet, InvalidToken
from PIL import Image
from sqlalchemy import select
from sqlalchemy.orm import object_session
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)
from telegram.ext import ContextTypes

from config import BANK_DATA_ENCRYPTION_KEY, BOT_TOKEN, OWNER_ID
from database.db import SessionLocal
from database.models import User, UserVerification, UserBankAccount
from services.game import get_or_create_user

logger = logging.getLogger("worldwar3_bot.verification")

BACK = "🔙 برگشت"
HOME_BUTTON = "🛡️ احراز هویت"
PHONE_BUTTON = "📱 شماره تلفن"
IDENTITY_BUTTON = "👤 اطلاعات هویتی"
BANK_BUTTON = "🏦 اطلاعات بانکی"
EDIT_BUTTON = "✏️ ثبت مجدد اطلاعات"

NAVIGATION_BUTTONS = {
    HOME_BUTTON, PHONE_BUTTON, IDENTITY_BUTTON, BANK_BUTTON, BACK,
    "💰 کیف پول", "🛍️ فروشگاه محصولات", "🎒 کیف محصولات", "🎧 پشتیبانی",
    "تنظیمات بازی", "🎮 تنظیمات بازی", "تنظیمات اکانت", "🪪 تنظیمات اکانت",
    "شروع بازی", "🏁 شروع بازی", "کشور", "بانک مرکزی", "🏦 بانک مرکزی",
    "مرکز فرماندهی", "🏛️ مرکز فرماندهی", "فروشگاه", "🏪 فروشگاه",
    "چت و کانال", "💬 چت و کانال", "زرادخانه", "🏭 زرادخانه",
}


def _reply_button(text: str, style: str = "primary", **kwargs):
    return KeyboardButton(text, style=style, **kwargs)


def _main_keyboard():
    return ReplyKeyboardMarkup(
        [
            [_reply_button(PHONE_BUTTON, "success")],
            [_reply_button(IDENTITY_BUTTON, "primary"), _reply_button(BANK_BUTTON, "success")],
            [_reply_button(BACK, "danger")],
        ],
        resize_keyboard=True,
        is_persistent=False,
        one_time_keyboard=False,
        input_field_placeholder="بخش موردنظر را انتخاب کنید",
    )


def _back_keyboard(*extra_rows):
    rows = []
    for row in extra_rows:
        colored = []
        for button in row:
            label = str(getattr(button, "text", button))
            if label == BACK:
                colored.append(_reply_button(label, "danger"))
            elif any(word in label for word in ("ثبت", "تأیید", "اشتراک")):
                colored.append(_reply_button(label, "success"))
            else:
                colored.append(_reply_button(label, "primary"))
        rows.append(colored)
    rows.append([_reply_button(BACK, "danger")])
    return ReplyKeyboardMarkup(
        rows,
        resize_keyboard=True,
        is_persistent=False,
        one_time_keyboard=False,
        input_field_placeholder="برای برگشت از دکمه زیر استفاده کنید",
    )


def _phone_keyboard():
    return ReplyKeyboardMarkup(
        [
            [_reply_button("📱 اشتراک‌گذاری شماره خودم", "success", request_contact=True)],
            [_reply_button(BACK, "danger")],
        ],
        resize_keyboard=True,
        is_persistent=False,
        one_time_keyboard=False,
        input_field_placeholder="شماره متعلق به حساب خودتان را ارسال کنید",
    )


async def _show_panel(message, context, text: str, reply_markup=None, *, parse_mode="HTML"):
    panel = context.user_data.get("verification_panel")
    if isinstance(panel, dict) and int(panel.get("chat_id", 0) or 0) == int(message.chat_id):
        try:
            await context.bot.edit_message_text(
                chat_id=int(panel["chat_id"]),
                message_id=int(panel["message_id"]),
                text=text,
                parse_mode=parse_mode,
                reply_markup=reply_markup,
            )
            return
        except Exception:
            context.user_data.pop("verification_panel", None)
    sent = await context.bot.send_message(
        chat_id=int(message.chat_id), text=text,
        parse_mode=parse_mode, reply_markup=reply_markup,
    )
    context.user_data["verification_panel"] = {
        "chat_id": int(sent.chat_id),
        "message_id": int(sent.message_id),
    }


async def _delete_message(message):
    try:
        await message.delete()
    except Exception:
        pass


async def _verification_error(message, context, text: str):
    error_message = await message.reply_text(text)
    chat_id = int(message.chat_id)
    user_message_id = int(message.message_id)
    error_message_id = int(error_message.message_id)

    async def _cleanup():
        await asyncio.sleep(30)
        for message_id in (user_message_id, error_message_id):
            try:
                await context.bot.delete_message(chat_id=chat_id, message_id=message_id)
            except Exception:
                pass

    context.application.create_task(_cleanup())
    return error_message

def _status_label(status: str | None) -> str:
    return {
        "not_submitted": "🔴 تکمیل نشده",
        "pending": "🟡 در انتظار بررسی مالک",
        "approved": "🟢 تأیید شده",
        "rejected": "🔴 رد شده",
        "needs_update": "🟠 نیازمند ثبت مجدد",
    }.get(str(status or "not_submitted"), "🔴 تکمیل نشده")


def _get_verification(session, telegram_id: int) -> UserVerification:
    row = session.scalar(
        select(UserVerification).where(UserVerification.user_id == int(telegram_id))
    )
    if row is None:
        row = UserVerification(user_id=int(telegram_id))
        session.add(row)
        session.flush()
    return row


def _main_text(user: User, verification: UserVerification) -> str:
    phone_status = "🟢 ثبت شده" if user.phone_number else "🔴 ثبت نشده"
    return (
        "🛡️ <b>مرکز احراز هویت</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"📱 شماره تلفن: <b>{phone_status}</b>\n"
        f"👤 اطلاعات هویتی: <b>{_status_label(verification.identity_status)}</b>\n"
        f"🏦 اطلاعات بانکی: <b>{_status_label(verification.bank_status)}</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "بخش موردنظر را انتخاب کنید. اطلاعات هر بخش پس از تکمیل، یکجا برای بررسی مالک ارسال می‌شود."
    )


async def _show_home(message, user: User, verification: UserVerification, context) -> None:
    context.user_data["verification_page"] = "home"
    context.user_data.pop("verification_phone_prompt", None)
    await _show_panel(message, context, _main_text(user, verification), _main_keyboard())


def _fernet() -> Fernet:
    configured = str(BANK_DATA_ENCRYPTION_KEY or "").strip()
    if configured:
        return Fernet(configured.encode("ascii"))
    # Fallback keeps the database encrypted even before an independent key is configured.
    # For production, set BANK_DATA_ENCRYPTION_KEY in .env to a separately generated key.
    digest = hashlib.sha256((str(BOT_TOKEN) + "::worldwar3-bank-data-v1").encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def _encrypt_iban(iban: str) -> str:
    return _fernet().encrypt(iban.encode("ascii")).decode("ascii")


def _decrypt_iban(value: str | None) -> str:
    if not value:
        return "ثبت نشده"
    try:
        return _fernet().decrypt(value.encode("ascii")).decode("ascii")
    except (InvalidToken, ValueError, UnicodeError):
        return "قابل بازیابی نیست؛ کلید رمزنگاری بررسی شود"


def _encrypt_card_number(card_number: str) -> str:
    return _fernet().encrypt(card_number.encode("ascii")).decode("ascii")


def _decrypt_card_number(value: str | None) -> str:
    if not value:
        return "ثبت نشده"
    try:
        return _fernet().decrypt(value.encode("ascii")).decode("ascii")
    except (InvalidToken, ValueError, UnicodeError):
        return "قابل بازیابی نیست؛ کلید رمزنگاری بررسی شود"


def _normalize_digits(value: str) -> str:
    table = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
    return str(value or "").translate(table)


def _valid_person_name(value: str) -> str | None:
    value = " ".join(str(value or "").strip().split())
    if not 2 <= len(value) <= 60:
        return None
    if not any(char.isalpha() for char in value):
        return None
    if any(not (char.isalpha() or char in " -'’") for char in value):
        return None
    return value


def _valid_bank_name(value: str) -> str | None:
    value = " ".join(str(value or "").strip().split())
    if not 2 <= len(value) <= 80 or not any(char.isalpha() for char in value):
        return None
    if any(ord(char) < 32 for char in value):
        return None
    return value


def _normalize_iran_iban(value: str) -> str | None:
    raw = _normalize_digits(value).upper().replace(" ", "").replace("-", "")
    if not re.fullmatch(r"IR[0-9]{24}", raw):
        return None
    rearranged = raw[4:] + raw[:4]
    numeric = "".join(str(ord(ch) - 55) if ch.isalpha() else ch for ch in rearranged)
    remainder = 0
    for digit in numeric:
        remainder = (remainder * 10 + int(digit)) % 97
    return raw if remainder == 1 else None


async def _is_black_photo(bot, file_id: str) -> bool:
    try:
        telegram_file = await bot.get_file(file_id)
        stream = BytesIO()
        await telegram_file.download_to_memory(out=stream)
        stream.seek(0)
        image = Image.open(stream).convert("L")
        image.thumbnail((64, 64))
        pixels = list(image.getdata())
        if not pixels:
            return False
        mean = sum(pixels) / len(pixels)
        bright_ratio = sum(1 for value in pixels if value > 35) / len(pixels)
        return mean <= 14 and bright_ratio <= 0.02
    except Exception:
        logger.exception("Could not validate a verification placeholder image")
        return False


async def _start_identity_flow(message, context, verification: UserVerification) -> None:
    verification.flow_type = "identity"
    verification.flow_step = "identity_photo"
    verification.identity_draft_image_file_id = None
    verification.identity_draft_first_name = None
    verification.identity_draft_last_name = None
    verification.updated_at = datetime.utcnow()
    attached_session = object_session(verification)
    if attached_session is not None:
        attached_session.commit()
    context.user_data["verification_page"] = "identity_flow"
    await _show_panel(
        message,
        context,
        "👤 <b>ثبت اطلاعات هویتی</b>\n\n"
        "مرحله ۱ از ۳: لطفاً یک تصویر کاملاً مشکی ارسال کنید.",
        _back_keyboard(),
    )


async def _start_bank_flow(message, context, verification: UserVerification) -> None:
    verification.flow_type = "bank"
    verification.flow_step = "bank_photo"
    verification.bank_draft_image_file_id = None
    verification.bank_draft_name = None
    verification.bank_draft_card_last4 = None
    verification.bank_draft_card_number_encrypted = None
    verification.bank_draft_iban_encrypted = None
    verification.updated_at = datetime.utcnow()
    attached_session = object_session(verification)
    if attached_session is not None:
        attached_session.commit()
    context.user_data["verification_page"] = "bank_flow"
    cardholder_name = " ".join(x for x in (verification.real_first_name, verification.real_last_name) if x)
    await _show_panel(
        message,
        context,
        "🏦 <b>ثبت اطلاعات بانکی</b>\n\n"
        f"👤 نام صاحب کارت: <b>{escape(cardholder_name or 'ثبت نشده')}</b>\n\n"
        "مرحله ۱ از ۴: لطفاً یک تصویر کاملاً مشکی ارسال کنید.",
        _back_keyboard(),
    )


async def _notify_owner(context, user: User, verification: UserVerification, section: str) -> bool:
    if section != "identity":
        return False
    if int(OWNER_ID or 0) <= 0:
        logger.error("OWNER_ID is not configured; identity verification request remains pending without owner notification")
        return False
    photo_id = verification.identity_image_file_id
    title = "🪪 <b>درخواست بررسی اطلاعات هویتی</b>"
    details = (
        f"👤 نام واقعی: <b>{escape(verification.real_first_name or '')}</b>\n"
        f"👤 نام خانوادگی واقعی: <b>{escape(verification.real_last_name or '')}</b>\n"
    )
    callback_prefix = "verify:identity"
    username = f"@{user.username}" if user.username else "ثبت نشده"
    caption = (
        f"{title}\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"🆔 آیدی تلگرام: <code>{int(user.telegram_id)}</code>\n"
        f"🔤 نام کاربری: <b>{escape(username)}</b>\n"
        f"📱 شماره تلفن: <b>{escape(user.phone_number or 'ثبت نشده')}</b>\n"
        f"{details}"
        "━━━━━━━━━━━━━━━━━━\n"
        "این درخواست فقط برای بررسی ارسال شده است."
    )
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ تأیید", callback_data=f"{callback_prefix}:approve:{int(user.telegram_id)}", style="success"),
        InlineKeyboardButton("❌ رد", callback_data=f"{callback_prefix}:reject:{int(user.telegram_id)}", style="danger"),
    ]])
    try:
        await context.bot.send_photo(
            chat_id=int(OWNER_ID), photo=photo_id, caption=caption[:1024],
            parse_mode="HTML", reply_markup=keyboard,
        )
        return True
    except Exception:
        logger.exception("Could not send identity verification request to Owner")
        return False


async def _notify_bank_owner(context, user: User, verification: UserVerification, bank_account: UserBankAccount) -> bool:
    if int(OWNER_ID or 0) <= 0:
        logger.error("OWNER_ID is not configured; bank verification request remains pending without owner notification")
        return False
    full_name = " ".join(x for x in (verification.real_first_name, verification.real_last_name) if x)
    card_number = _decrypt_card_number(bank_account.card_number_encrypted)
    iban = _decrypt_iban(bank_account.iban_encrypted)
    username = f"@{user.username}" if user.username else "ثبت نشده"
    caption = (
        "🏦 <b>درخواست بررسی اطلاعات بانکی</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"🆔 آیدی تلگرام: <code>{int(user.telegram_id)}</code>\n"
        f"🔤 نام کاربری: <b>{escape(username)}</b>\n"
        f"📱 شماره تلفن: <b>{escape(user.phone_number or 'ثبت نشده')}</b>\n"
        f"👤 نام صاحب کارت: <b>{escape(full_name or 'ثبت نشده')}</b>\n"
        f"🏦 نام بانک: <b>{escape(bank_account.bank_name)}</b>\n"
        f"💳 شماره کارت: <code>{escape(card_number)}</code>\n"
        f"🔢 شماره شبا: <code>{escape(iban)}</code>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "این درخواست فقط برای بررسی ارسال شده است."
    )
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton(
            "✅ تأیید",
            callback_data=f"verify:bank:approve:{int(user.telegram_id)}:{int(bank_account.id)}",
            style="success",
        ),
        InlineKeyboardButton(
            "❌ رد",
            callback_data=f"verify:bank:reject:{int(user.telegram_id)}:{int(bank_account.id)}",
            style="danger",
        ),
    ]])
    try:
        await context.bot.send_photo(
            chat_id=int(OWNER_ID), photo=bank_account.image_file_id,
            caption=caption[:1024], parse_mode="HTML", reply_markup=keyboard,
        )
        return True
    except Exception:
        logger.exception("Could not send bank verification request to Owner")
        return False


async def _show_identity_section(message, context, user: User, verification: UserVerification) -> None:
    context.user_data["verification_page"] = "identity"
    if verification.identity_status != "not_submitted" or verification.real_first_name or verification.real_last_name or verification.identity_image_file_id:
        await _show_panel(message, context, "👤 اطلاعات هویتی شما از قبل ثبت شده است.", _back_keyboard())
        return
    if not user.phone_number:
        await _show_panel(
            message, context,
            "📱 ابتدا شماره تلفن خود را از بخش شماره تلفن ثبت کنید.",
            _back_keyboard(),
        )
        return
    await _start_identity_flow(message, context, verification)


async def _show_bank_section(message, context, user: User, verification: UserVerification) -> None:
    context.user_data["verification_page"] = "bank"
    if verification.identity_status != "approved":
        await _show_panel(
            message, context,
            "🔒 برای ثبت اطلاعات بانکی ابتدا باید اطلاعات هویتی خود را تکمیل کنید.",
            _back_keyboard(),
        )
        return
    await _start_bank_flow(message, context, verification)

def _clear_flow_draft(verification: UserVerification, flow_type: str | None) -> None:
    if flow_type == "identity":
        verification.identity_draft_image_file_id = None
        verification.identity_draft_first_name = None
        verification.identity_draft_last_name = None
    elif flow_type == "bank":
        verification.bank_draft_image_file_id = None
        verification.bank_draft_name = None
        verification.bank_draft_card_last4 = None
        verification.bank_draft_card_number_encrypted = None
        verification.bank_draft_iban_encrypted = None


async def handle_verification_message(update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Handle the private verification UI and its sequential form inputs."""
    message = update.effective_message
    telegram_user = update.effective_user
    if not message or not telegram_user or telegram_user.is_bot or message.chat.type != "private":
        return False

    text = (message.text or "").strip()
    with SessionLocal() as session:
        verification = session.scalar(
            select(UserVerification).where(UserVerification.user_id == int(telegram_user.id))
        )
        page = context.user_data.get("verification_page")
        flow_type = verification.flow_type if verification is not None else None
        flow_step = verification.flow_step if verification is not None else None
        recognized = text in {HOME_BUTTON, PHONE_BUTTON, IDENTITY_BUTTON, BANK_BUTTON} or (text == BACK and bool(flow_type or page))
        if not flow_type and not page and not recognized:
            return False
        user = get_or_create_user(session, telegram_user)
        if verification is None:
            verification = _get_verification(session, user.telegram_id)
            session.commit()

        # Back always cancels an unfinished sequence; no partial submission is sent to Owner.
        if text == BACK and flow_type:
            verification.flow_type = None
            verification.flow_step = None
            _clear_flow_draft(verification, flow_type)
            verification.updated_at = datetime.utcnow()
            session.commit()
            context.user_data["verification_page"] = "home"
            await _delete_message(message)
            await _show_home(message, user, verification, context)
            return True

        # Other menu buttons/commands cancel a pending sequence and are handled by their own routers.
        if flow_type and (text.startswith("/") or text in NAVIGATION_BUTTONS):
            verification.flow_type = None
            verification.flow_step = None
            _clear_flow_draft(verification, flow_type)
            verification.updated_at = datetime.utcnow()
            session.commit()
            context.user_data.pop("verification_page", None)
            if text == HOME_BUTTON:
                await _show_home(message, user, verification, context)
                return True
            if text == PHONE_BUTTON:
                context.user_data["verification_page"] = "phone"
                if user.phone_number:
                    context.user_data["verification_phone_prompt"] = False
                    await _show_panel(message, context, "📱 شماره تلفن شما از قبل ثبت شده است.", _back_keyboard())
                else:
                    context.user_data["verification_phone_prompt"] = True
                    await _show_panel(
                        message, context,
                        "📱 <b>شماره تلفن</b>\n\nبرای ثبت شماره، آن را با دکمه زیر به اشتراک بگذارید.",
                        _phone_keyboard(),
                    )
                return True
            if text == IDENTITY_BUTTON:
                await _show_identity_section(message, context, user, verification)
                return True
            if text == BANK_BUTTON:
                await _show_bank_section(message, context, user, verification)
                return True
            return False

        # A valid value is consumed, the user's message is removed, and the same panel advances.
        if flow_type == "identity":
            if flow_step == "identity_photo":
                if not message.photo:
                    await _verification_error(message, context, "❌ لطفاً در این مرحله یک عکس کاملاً مشکی ارسال کنید.")
                    return True
                file_id = message.photo[-1].file_id
                if not await _is_black_photo(context.bot, file_id):
                    await _verification_error(message, context, "❌ تصویر ارسالی کاملاً مشکی تشخیص داده نشد. لطفاً یک عکس کاملاً مشکی ارسال کنید.")
                    return True
                await _delete_message(message)
                verification.identity_draft_image_file_id = file_id
                verification.flow_step = "identity_first_name"
                verification.updated_at = datetime.utcnow()
                session.commit()
                await _show_panel(
                    message, context,
                    "👤 <b>ثبت اطلاعات هویتی</b>\n\nمرحله ۲ از ۳: لطفاً نام واقعی خود را وارد کنید.",
                    _back_keyboard(),
                )
                return True

            if flow_step == "identity_first_name":
                value = _valid_person_name(text)
                if not value:
                    await _verification_error(message, context, "❌ نام معتبر نیست. لطفاً نام واقعی را فقط با حروف وارد کنید.")
                    return True
                await _delete_message(message)
                verification.identity_draft_first_name = value
                verification.flow_step = "identity_last_name"
                verification.updated_at = datetime.utcnow()
                session.commit()
                await _show_panel(
                    message, context,
                    "👤 <b>ثبت اطلاعات هویتی</b>\n\nمرحله ۳ از ۳: لطفاً نام خانوادگی واقعی خود را وارد کنید.",
                    _back_keyboard(),
                )
                return True

            if flow_step == "identity_last_name":
                value = _valid_person_name(text)
                if not value:
                    await _verification_error(message, context, "❌ نام خانوادگی معتبر نیست. لطفاً نام خانوادگی واقعی را فقط با حروف وارد کنید.")
                    return True
                await _delete_message(message)
                verification.identity_draft_last_name = value
                verification.identity_image_file_id = verification.identity_draft_image_file_id
                verification.real_first_name = verification.identity_draft_first_name
                verification.real_last_name = verification.identity_draft_last_name
                verification.identity_draft_image_file_id = None
                verification.identity_draft_first_name = None
                verification.identity_draft_last_name = None
                verification.identity_status = "pending"
                verification.identity_submitted_at = datetime.utcnow()
                verification.identity_reviewed_at = None
                verification.identity_reviewed_by = None
                verification.identity_rejection_reason = None
                verification.flow_type = None
                verification.flow_step = None
                verification.updated_at = datetime.utcnow()
                session.commit()
                await _notify_owner(context, user, verification, "identity")
                context.user_data["verification_page"] = "home"
                await _show_home(message, user, verification, context)
                return True

        if flow_type == "bank":
            if flow_step == "bank_photo":
                if not message.photo:
                    await _verification_error(message, context, "❌ لطفاً در این مرحله یک عکس کاملاً مشکی ارسال کنید.")
                    return True
                file_id = message.photo[-1].file_id
                if not await _is_black_photo(context.bot, file_id):
                    await _verification_error(message, context, "❌ تصویر ارسالی کاملاً مشکی تشخیص داده نشد. لطفاً یک عکس کاملاً مشکی ارسال کنید.")
                    return True
                await _delete_message(message)
                verification.bank_draft_image_file_id = file_id
                verification.flow_step = "bank_name"
                verification.updated_at = datetime.utcnow()
                session.commit()
                await _show_panel(
                    message, context,
                    "🏦 <b>ثبت اطلاعات بانکی</b>\n\nمرحله ۲ از ۴: لطفاً نام بانک را وارد کنید.",
                    _back_keyboard(),
                )
                return True

            if flow_step == "bank_name":
                value = _valid_bank_name(text)
                if not value:
                    await _verification_error(message, context, "❌ نام بانک معتبر نیست. لطفاً نام بانک را وارد کنید.")
                    return True
                await _delete_message(message)
                verification.bank_draft_name = value
                verification.flow_step = "bank_card_number"
                verification.updated_at = datetime.utcnow()
                session.commit()
                await _show_panel(
                    message, context,
                    "🏦 <b>ثبت اطلاعات بانکی</b>\n\nمرحله ۳ از ۴: لطفاً شماره کارت ۱۶ رقمی را وارد کنید.",
                    _back_keyboard(),
                )
                return True

            if flow_step == "bank_card_number":
                value = _normalize_digits(text).replace(" ", "").replace("-", "")
                if not re.fullmatch(r"\d{16}", value):
                    await _verification_error(message, context, "❌ شماره کارت معتبر نیست. شماره کارت باید دقیقاً ۱۶ رقم باشد.")
                    return True
                try:
                    encrypted_card = _encrypt_card_number(value)
                except Exception:
                    logger.exception("Could not encrypt submitted bank card number")
                    await _verification_error(message, context, "❌ ثبت امن شماره کارت ممکن نشد. تنظیم کلید رمزنگاری باید بررسی شود.")
                    return True
                await _delete_message(message)
                verification.bank_draft_card_number_encrypted = encrypted_card
                verification.flow_step = "bank_iban"
                verification.updated_at = datetime.utcnow()
                session.commit()
                await _show_panel(
                    message, context,
                    "🏦 <b>ثبت اطلاعات بانکی</b>\n\nمرحله ۴ از ۴: لطفاً شماره شبای ایران را با IR و ۲۴ رقم وارد کنید.",
                    _back_keyboard(),
                )
                return True

            if flow_step == "bank_iban":
                iban = _normalize_iran_iban(text)
                if not iban:
                    await _verification_error(message, context, "❌ شماره شبا معتبر نیست. قالب صحیح شامل IR و ۲۴ رقم است؛ فاصله‌ها را می‌توانید حذف کنید.")
                    return True
                try:
                    encrypted_iban = _encrypt_iban(iban)
                except Exception:
                    logger.exception("Could not encrypt submitted bank IBAN")
                    await _verification_error(message, context, "❌ ثبت امن اطلاعات بانکی ممکن نشد. تنظیم کلید رمزنگاری باید بررسی شود.")
                    return True
                await _delete_message(message)
                bank_account = UserBankAccount(
                    user_id=int(user.telegram_id),
                    image_file_id=str(verification.bank_draft_image_file_id or ""),
                    bank_name=str(verification.bank_draft_name or ""),
                    card_number_encrypted=str(verification.bank_draft_card_number_encrypted or ""),
                    iban_encrypted=encrypted_iban,
                    status="pending",
                    submitted_at=datetime.utcnow(),
                )
                session.add(bank_account)
                verification.bank_status = "pending"
                verification.bank_submitted_at = datetime.utcnow()
                verification.bank_reviewed_at = None
                verification.bank_reviewed_by = None
                verification.bank_rejection_reason = None
                verification.bank_draft_image_file_id = None
                verification.bank_draft_name = None
                verification.bank_draft_card_last4 = None
                verification.bank_draft_card_number_encrypted = None
                verification.bank_draft_iban_encrypted = None
                verification.flow_type = None
                verification.flow_step = None
                verification.updated_at = datetime.utcnow()
                session.commit()
                await _notify_bank_owner(context, user, verification, bank_account)
                context.user_data["verification_page"] = "home"
                await _show_home(message, user, verification, context)
                return True

        # A phone number can only be registered through Telegram's own-contact button.
        if page == "phone" and context.user_data.get("verification_phone_prompt") and text and text not in NAVIGATION_BUTTONS:
            await _verification_error(
                message, context,
                "❌ برای ثبت شماره تلفن، فقط دکمه «اشتراک‌گذاری شماره خودم» را بزنید.",
            )
            return True

        # Route section buttons when no form is active.
        if text == HOME_BUTTON:
            context.user_data["verification_page"] = "home"
            await _show_home(message, user, verification, context)
            return True

        if text == PHONE_BUTTON:
            context.user_data["verification_page"] = "phone"
            if user.phone_number:
                context.user_data["verification_phone_prompt"] = False
                await _show_panel(message, context, "📱 شماره تلفن شما از قبل ثبت شده است.", _back_keyboard())
            else:
                context.user_data["verification_phone_prompt"] = True
                await _show_panel(
                    message, context,
                    "📱 <b>شماره تلفن</b>\n\nبرای ثبت شماره، آن را با دکمه زیر به اشتراک بگذارید.",
                    _phone_keyboard(),
                )
            return True

        if text == IDENTITY_BUTTON:
            await _show_identity_section(message, context, user, verification)
            return True

        if text == BANK_BUTTON:
            await _show_bank_section(message, context, user, verification)
            return True

        if text == BACK:
            page = context.user_data.get("verification_page")
            if page and page != "home":
                await _delete_message(message)
                await _show_home(message, user, verification, context)
                return True
            if page == "home":
                context.user_data.pop("verification_page", None)
                context.user_data.pop("verification_phone_prompt", None)
                context.user_data.pop("verification_panel", None)
                from handlers.wallet import send_account_settings_view
                await send_account_settings_view(context, session, user, message.chat_id)
                return True

        # A navigation button from another part of the bot must leave verification mode.
        if text in NAVIGATION_BUTTONS:
            context.user_data.pop("verification_page", None)
            context.user_data.pop("verification_phone_prompt", None)
            context.user_data.pop("verification_panel", None)
            return False

    return False


async def verification_command_cleanup(update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Cancel a pending verification draft before a private slash-command is routed elsewhere."""
    telegram_user = update.effective_user
    if not telegram_user or not update.effective_message or update.effective_message.chat.type != "private":
        return
    with SessionLocal() as session:
        verification = session.scalar(
            select(UserVerification).where(UserVerification.user_id == int(telegram_user.id))
        )
        if verification is not None and verification.flow_type:
            _clear_flow_draft(verification, verification.flow_type)
            verification.flow_type = None
            verification.flow_step = None
            verification.updated_at = datetime.utcnow()
            session.commit()
    context.user_data.pop("verification_page", None)
    context.user_data.pop("verification_phone_prompt", None)
    context.user_data.pop("verification_panel", None)


async def on_verification_contact_saved(update, context) -> None:
    """Return to the verification overview after the phone contact is saved."""
    if not context.user_data.pop("verification_phone_prompt", False):
        return
    message = update.effective_message
    telegram_user = update.effective_user
    if not message or not telegram_user:
        return
    await _delete_message(message)
    with SessionLocal() as session:
        user = session.scalar(select(User).where(User.telegram_id == int(telegram_user.id)))
        if user is None:
            return
        verification = _get_verification(session, user.telegram_id)
        session.commit()
        await _show_home(message, user, verification, context)


async def verification_callbacks(update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None:
        return
    if int(query.from_user.id) != int(OWNER_ID or 0):
        await query.answer("فقط مالک ربات اجازه بررسی این درخواست را دارد.", show_alert=True)
        return

    parts = str(query.data or "").split(":")
    if not parts or parts[0] != "verify" or len(parts) < 4:
        await query.answer("درخواست نامعتبر است.", show_alert=True)
        return
    section, decision = parts[1], parts[2]
    if section not in {"identity", "bank"} or decision not in {"approve", "reject"}:
        await query.answer("درخواست نامعتبر است.", show_alert=True)
        return
    if (section == "identity" and len(parts) != 4) or (section == "bank" and len(parts) != 5):
        await query.answer("درخواست نامعتبر است.", show_alert=True)
        return

    try:
        target_id = int(parts[3])
        bank_account_id = int(parts[4]) if section == "bank" else None
    except (TypeError, ValueError):
        await query.answer("شناسه درخواست معتبر نیست.", show_alert=True)
        return

    now = datetime.utcnow()
    section_label = "اطلاعات هویتی" if section == "identity" else "اطلاعات بانکی"
    with SessionLocal() as session:
        user = session.scalar(select(User).where(User.telegram_id == target_id))
        if user is None:
            await query.answer("کاربر موردنظر پیدا نشد.", show_alert=True)
            return
        verification = session.scalar(select(UserVerification).where(UserVerification.user_id == target_id))
        if verification is None:
            await query.answer("درخواست احراز هویت پیدا نشد.", show_alert=True)
            return

        new_status = "approved" if decision == "approve" else "rejected"
        if section == "identity":
            if verification.identity_status != "pending":
                await query.answer("این درخواست قبلاً بررسی شده یا دیگر در انتظار بررسی نیست.", show_alert=True)
                return
            verification.identity_status = new_status
            verification.identity_reviewed_at = now
            verification.identity_reviewed_by = int(OWNER_ID)
            verification.identity_rejection_reason = None if decision == "approve" else "درخواست اطلاعات هویتی رد شد."
        else:
            bank_account = session.get(UserBankAccount, bank_account_id)
            if bank_account is None or int(bank_account.user_id) != target_id:
                await query.answer("اطلاعات بانکی این درخواست پیدا نشد.", show_alert=True)
                return
            if bank_account.status != "pending":
                await query.answer("این درخواست قبلاً بررسی شده یا دیگر در انتظار بررسی نیست.", show_alert=True)
                return
            if verification.identity_status != "approved":
                await query.answer("ابتدا باید اطلاعات هویتی کاربر تأیید شده باشد.", show_alert=True)
                return
            bank_account.status = new_status
            bank_account.reviewed_at = now
            bank_account.reviewed_by = int(OWNER_ID)
            bank_account.rejection_reason = None if decision == "approve" else "درخواست اطلاعات بانکی رد شد."
            latest_bank = session.scalar(
                select(UserBankAccount)
                .where(UserBankAccount.user_id == target_id)
                .order_by(UserBankAccount.id.desc())
                .limit(1)
            )
            if latest_bank and int(latest_bank.id) == int(bank_account.id):
                verification.bank_status = new_status
                verification.bank_reviewed_at = now
                verification.bank_reviewed_by = int(OWNER_ID)
                verification.bank_rejection_reason = bank_account.rejection_reason
        session.commit()

    label = "تأیید شد" if decision == "approve" else "رد شد"
    try:
        old_caption = str(query.message.caption or "")
        await query.edit_message_caption(
            caption=(old_caption + f"\n\n<b>{label}</b>")[:1024],
            parse_mode="HTML",
            reply_markup=None,
        )
    except Exception:
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass

    try:
        if decision == "approve":
            user_text = "✅ تأیید شد."
        elif section == "identity":
            user_text = "🔴 اطلاعات هویتی رد شد."
        else:
            user_text = "🔴 اطلاعات بانکی رد شد. می‌توانید اطلاعات بانکی دیگری ثبت کنید."
        await context.bot.send_message(chat_id=target_id, text=user_text)
    except Exception:
        logger.exception("Could not notify user %s about verification review", target_id)

    await query.answer(label, show_alert=True)
