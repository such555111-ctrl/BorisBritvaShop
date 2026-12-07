import os
import json
import uuid
import logging
import threading
import functools
import re
import io
import math
from datetime import datetime, timezone

from flask import Flask, request, send_from_directory, abort, jsonify, Response
import telebot
from telebot import types

from sqlalchemy import (create_engine, Column, Integer, BigInteger, String, Text,
                        Boolean, DateTime, CheckConstraint, LargeBinary, Float, JSON, func)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import declarative_base, sessionmaker, scoped_session

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("boris_britva_shop")

BOT_TOKEN = os.environ.get("BOT_TOKEN")
if not BOT_TOKEN:
    raise RuntimeError("Переменная окружения BOT_TOKEN не задана")

# Render автоматически прокидывает RENDER_EXTERNAL_URL для web-сервисов.
# Можно переопределить вручную через WEBHOOK_URL, если нужно.
BASE_URL = (os.environ.get("WEBHOOK_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").rstrip("/")

# Telegram-аккаунт менеджера (без @) — на него ведёт кнопка «Написать менеджеру».
SHOP_CONTACT = (os.environ.get("SHOP_CONTACT") or "britvaboris1").lstrip("@").strip()

# Пароль для входа в админ-панель (/admin). Задаётся в переменных окружения.
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD")

# Telegram ID администратора(ов). Только этим пользователям бот присылает
# ссылку на админ-панель по команде /start. Можно указать несколько ID
# через запятую: "111111,222222".
ADMIN_CHAT_IDS = {
    int(x.strip())
    for x in os.environ.get("ADMIN_CHAT_ID", "").split(",")
    if x.strip().lstrip("-").isdigit()
}

APP_DIR = os.path.dirname(os.path.abspath(__file__))
PRODUCTS_FILE = os.path.join(APP_DIR, "products.json")
ORDERS_FILE = os.path.join(APP_DIR, "orders.json")
QUESTIONS_FILE = os.path.join(APP_DIR, "questions.json")
PROMOS_FILE = os.path.join(APP_DIR, "promos.json")
UPLOAD_DIR = os.path.join(APP_DIR, "uploads")   # только для разового переноса старых фото в базу

# Доставка и самовывоз
try:
    DELIVERY_FEE = int(os.environ.get("DELIVERY_FEE", "59"))
except ValueError:
    DELIVERY_FEE = 59
# Бесплатная доставка от этой суммы товаров (после промокода, до списания баллов). 0 — отключить.
try:
    FREE_DELIVERY_FROM = int(os.environ.get("FREE_DELIVERY_FROM", "990"))
except ValueError:
    FREE_DELIVERY_FROM = 990


def delivery_fee_for(goods_total):
    """Стоимость доставки: 0 ₽ от FREE_DELIVERY_FROM, иначе DELIVERY_FEE."""
    if FREE_DELIVERY_FROM > 0 and goods_total >= FREE_DELIVERY_FROM:
        return 0
    return DELIVERY_FEE


# Личная доставка доступна от этой суммы товаров (после промокода, до списания баллов).
try:
    PERSONAL_DELIVERY_MIN = int(os.environ.get("PERSONAL_DELIVERY_MIN", "3000"))
except ValueError:
    PERSONAL_DELIVERY_MIN = 3000

SHIPPING_MODES = {"fivepost": "5Post", "cdek": "СДЭК"}   # отправка по России, стоимость считает менеджер

# Отзывы покупателей ведутся в Telegram-канале (в приложении отзывы не собираются).
REVIEWS_URL = os.environ.get("REVIEWS_URL", "https://t.me/+VG4k8-hxZ5wxNGUy")

PICKUP_POINTS = [
    p.strip() for p in (os.environ.get("PICKUP_POINTS") or "Казань (личная доставка)").split(",") if p.strip()
]

# Программа лояльности: 1 балл = 1 рубль
def _env_float(name, default):
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return float(default)

POINT_VALUE = _env_float("POINT_VALUE_RUB", 0.5)             # 1 балл = 0,5 ₽
CASHBACK_PERCENT = _env_float("CASHBACK_PERCENT", 5)        # % кешбэка от суммы, оплаченной рублями
MAX_POINTS_PERCENT = _env_float("MAX_POINTS_PERCENT", 30)   # макс. доля суммы заказа, которую можно оплатить баллами

ALLOWED_IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
ALLOWED_BADGES = {"hit", "trend", "sale", "instock"}
ALLOWED_PROMO_TYPES = {"percent", "fixed"}

bot = telebot.TeleBot(BOT_TOKEN, threaded=False)
app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 * 1024  # 8 МБ на файл


# =====================================================================
#  ОТЗЫВЫ: база данных, API и модерация в Telegram
# =====================================================================

DATABASE_URL = os.environ.get("DATABASE_URL") or "sqlite:///" + os.path.join(APP_DIR, "shop.db")
if DATABASE_URL.startswith("postgres://"):          # старый формат ссылки
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)

engine = create_engine(
    DATABASE_URL, pool_pre_ping=True, pool_recycle=300,
    json_serializer=lambda o: json.dumps(o, ensure_ascii=False),
)
SessionLocal = scoped_session(sessionmaker(bind=engine, expire_on_commit=False))
Base = declarative_base()


class Review(Base):
    __tablename__ = "reviews"
    __table_args__ = (CheckConstraint("rating BETWEEN 1 AND 5", name="ck_reviews_rating"),)

    id          = Column(Integer, primary_key=True)
    telegram_id = Column(BigInteger, nullable=False, index=True)
    author_name = Column(String(64), nullable=False)
    rating      = Column(Integer, nullable=False)
    text        = Column(Text, nullable=False)
    is_approved = Column(Boolean, nullable=False, default=False, index=True)
    created_at  = Column(DateTime(timezone=True), nullable=False,
                         default=lambda: datetime.now(timezone.utc), index=True)

    def to_public(self):
        """Публичный вид: telegram_id наружу не отдаём."""
        created = self.created_at
        if created is not None and created.tzinfo is None:     # SQLite отдаёт без tz
            created = created.replace(tzinfo=timezone.utc)
        return {
            "id": self.id,
            "author_name": self.author_name,
            "rating": self.rating,
            "text": self.text,
            "created_at": created.isoformat() if created else None,
        }

    def to_admin(self):
        """Вид для админ-панели: с ID автора и статусом модерации."""
        d = self.to_public()
        d["telegram_id"] = self.telegram_id
        d["is_approved"] = bool(self.is_approved)
        return d


# ---------------------------------------------------------------------
#  ВСЕ ДАННЫЕ МАГАЗИНА — В БАЗЕ (Neon): товары, заказы, вопросы, промокоды, фото
# ---------------------------------------------------------------------
EXT_MIME = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
            ".webp": "image/webp", ".gif": "image/gif"}
JSONType = JSON().with_variant(JSONB(), "postgresql")


class _DocMixin:
    """Документ с числовым id и JSON-телом — та же структура, что раньше лежала в *.json."""
    id   = Column(Integer, primary_key=True, autoincrement=False)
    data = Column(JSONType, nullable=False)


class Product(_DocMixin, Base):
    __tablename__ = "products"


class Order(_DocMixin, Base):
    __tablename__ = "orders"


class Question(_DocMixin, Base):
    __tablename__ = "questions"


class Promo(_DocMixin, Base):
    __tablename__ = "promos"


class Category(_DocMixin, Base):
    """Дерево категорий: {id, name, parent_id}. Вложенность любой глубины."""
    __tablename__ = "categories"


class PickupPoint(_DocMixin, Base):
    """Пункты выдачи для карты: {id, service: fivepost|cdek, name, address, lat, lng}."""
    __tablename__ = "pickup_points"


class StoredImage(Base):
    """Фото товаров хранятся прямо в базе (bytea) и отдаются по /uploads/<имя>."""
    __tablename__ = "images"
    filename     = Column(String(80), primary_key=True)
    content_type = Column(String(64), nullable=False)
    data         = Column(LargeBinary, nullable=False)
    created_at   = Column(DateTime(timezone=True), nullable=False,
                          default=lambda: datetime.now(timezone.utc))


class Meta(Base):
    __tablename__ = "meta"
    key   = Column(String(64), primary_key=True)
    value = Column(Text)


class LoyaltyUser(Base):
    """Баланс баллов покупателя. 1 балл = 1 рубль."""
    __tablename__ = "loyalty_users"
    id             = Column(Integer, primary_key=True)
    telegram_id    = Column(BigInteger, nullable=False, unique=True, index=True)
    points_balance = Column(Integer, nullable=False, default=0)
    total_spent    = Column(Float, nullable=False, default=0)
    created_at     = Column(DateTime(timezone=True), nullable=False,
                            default=lambda: datetime.now(timezone.utc))


class LoyaltyLog(Base):
    """Журнал движения баллов: заказы (авто) и ручные корректировки из админки."""
    __tablename__ = "loyalty_log"
    id            = Column(Integer, primary_key=True)
    telegram_id   = Column(BigInteger, nullable=False, index=True)
    delta         = Column(Integer, nullable=False)           # + начислено / − списано
    balance_after = Column(Integer, nullable=False)
    kind          = Column(String(16), nullable=False, default="order")   # order | admin
    note          = Column(String(255))
    created_at    = Column(DateTime(timezone=True), nullable=False,
                           default=lambda: datetime.now(timezone.utc))


class BotUser(Base):
    """Все, кто хоть раз писал боту / нажимал кнопки — для рассылки."""
    __tablename__ = "bot_users"
    id          = Column(Integer, primary_key=True)
    telegram_id = Column(BigInteger, nullable=False, unique=True, index=True)
    created_at  = Column(DateTime(timezone=True), nullable=False,
                         default=lambda: datetime.now(timezone.utc))


# Отдельная фабрика сессий для данных магазина (не мешает сессиям отзывов).
DocSession = sessionmaker(bind=engine, expire_on_commit=False)

try:
    Base.metadata.create_all(engine)       # создаст все таблицы, если их ещё нет
except Exception:
    log.exception("Не удалось подключиться к базе — проверьте DATABASE_URL")


def _get_or_create_loyalty(db, tg_id, lock=False):
    q = db.query(LoyaltyUser).filter(LoyaltyUser.telegram_id == tg_id)
    if lock:
        q = q.with_for_update()          # блокировка строки в PostgreSQL (в SQLite игнорируется)
    user = q.first()
    if user is None:
        user = LoyaltyUser(telegram_id=tg_id, points_balance=0, total_spent=0)
        db.add(user)
        try:
            db.flush()
        except IntegrityError:           # параллельный запрос успел создать запись
            db.rollback()
            user = q.first()
    return user


def loyalty_get(tg_id):
    """Баланс покупателя; если записи нет — создаёт с нулевым балансом."""
    with DocSession() as db:
        try:
            user = _get_or_create_loyalty(db, tg_id)
            db.commit()
            return {"telegram_id": user.telegram_id, "points_balance": user.points_balance}
        except Exception:
            db.rollback()
            raise


def _log_loyalty(db, tg_id, delta, balance_after, kind, note):
    if delta:
        db.add(LoyaltyLog(telegram_id=tg_id, delta=int(delta), balance_after=int(balance_after),
                          kind=kind, note=(note or "")[:255]))


def loyalty_apply(tg_id, spend, earn, paid, note=""):
    """Списывает spend баллов, начисляет earn баллов, добавляет paid к total_spent — одной транзакцией.
    Бросает ValueError, если на балансе не хватает баллов. Возвращает новый баланс."""
    with DocSession() as db:
        try:
            user = _get_or_create_loyalty(db, tg_id, lock=True)
            if spend > user.points_balance:
                raise ValueError("not enough points")
            after_spend = user.points_balance - spend
            user.points_balance = after_spend + earn
            user.total_spent = float(user.total_spent or 0) + paid
            _log_loyalty(db, tg_id, -spend, after_spend, "order", note)
            _log_loyalty(db, tg_id, earn, user.points_balance, "order", note)
            db.commit()
            return user.points_balance
        except Exception:
            db.rollback()
            raise


def loyalty_revert(tg_id, spend, earn, paid, note=""):
    """Обратная операция при отмене заказа: возвращает списанные баллы, забирает начисленный кешбэк."""
    with DocSession() as db:
        try:
            user = _get_or_create_loyalty(db, tg_id, lock=True)
            old = user.points_balance
            user.points_balance = max(0, old + spend - earn)
            user.total_spent = max(0.0, float(user.total_spent or 0) - paid)
            _log_loyalty(db, tg_id, user.points_balance - old, user.points_balance, "order", note)
            db.commit()
            return user.points_balance
        except Exception:
            db.rollback()
            raise


MAX_ADMIN_POINTS = 1_000_000


def loyalty_admin_adjust(tg_id, action, amount, note):
    """Ручная корректировка баланса из админки. action: add | subtract | set | reset.
    Баланс не уходит ниже нуля. Возвращает (старый_баланс, новый_баланс)."""
    with DocSession() as db:
        try:
            user = _get_or_create_loyalty(db, tg_id, lock=True)
            old = user.points_balance
            if action == "add":
                new = old + amount
            elif action == "subtract":
                new = max(0, old - amount)
            elif action == "set":
                new = amount
            else:  # reset
                new = 0
            user.points_balance = new
            _log_loyalty(db, tg_id, new - old, new, "admin", note)
            db.commit()
            return old, new
        except Exception:
            db.rollback()
            raise


def _load_docs(model):
    with DocSession() as db:
        rows = db.query(model).order_by(model.id).all()
        return [dict(r.data) for r in rows]


def _save_docs(model, items):
    """Синхронизирует таблицу со списком items: новые добавляет, изменённые обновляет,
    пропавшие удаляет. Неизменённые строки не трогаются."""
    new = {int(it["id"]): it for it in items}
    with DocSession() as db:
        try:
            existing = {r.id: r for r in db.query(model).all()}
            for rid, row in existing.items():
                if rid not in new:
                    db.delete(row)
            for rid, it in new.items():
                row = existing.get(rid)
                if row is None:
                    db.add(model(id=rid, data=it))
                elif row.data != it:
                    row.data = it
            db.commit()
        except Exception:
            db.rollback()
            raise


try:
    from PIL import Image, ImageOps
except Exception:          # Pillow не установлен — фото сохраним как есть
    Image = None


def prepare_image(raw, ext):
    """Сжимает фото (до 1600 px, WebP), чтобы база не пухла. Возвращает (bytes, content_type, ext)."""
    fallback_type = EXT_MIME.get(ext, "application/octet-stream")
    if Image is None:
        return raw, fallback_type, ext
    try:
        img = Image.open(io.BytesIO(raw))
        if getattr(img, "n_frames", 1) > 1:          # анимированный gif/webp — не трогаем
            return raw, fallback_type, ext
        img = ImageOps.exif_transpose(img)
        img.thumbnail((1600, 1600))
        if img.mode not in ("RGB", "RGBA"):
            img = img.convert("RGBA" if "transparency" in img.info or img.mode in ("P", "LA") else "RGB")
        buf = io.BytesIO()
        img.save(buf, "WEBP", quality=85, method=4)
        return buf.getvalue(), "image/webp", ".webp"
    except Exception:
        abort(400, description="Не удалось прочитать изображение")


def purge_unused_images(candidate_urls):
    """Удаляет из базы фото, на которые больше не ссылается ни один товар."""
    names = {u.rsplit("/", 1)[-1] for u in candidate_urls if isinstance(u, str) and u.startswith("/uploads/")}
    if not names:
        return
    still_used = set()
    for p in _load_docs(Product):
        for u in (p.get("images") or []) + [p.get("image")]:
            if isinstance(u, str):
                still_used.add(u.rsplit("/", 1)[-1])
    unused = names - still_used
    if not unused:
        return
    with DocSession() as db:
        try:
            db.query(StoredImage).filter(StoredImage.filename.in_(unused)).delete(synchronize_session=False)
            db.commit()
        except Exception:
            db.rollback()
            log.exception("Не удалось удалить неиспользуемые фото")


def seed_from_files_once():
    """Разовый перенос: если в базе ещё пусто, берём products/orders/questions/promos из *.json
    и фото из папки uploads/. Повторно не запускается (флаг в таблице meta)."""
    try:
        with DocSession() as db:
            if db.get(Meta, "seeded_v1"):
                return
        for model, path in ((Product, PRODUCTS_FILE), (Order, ORDERS_FILE),
                            (Question, QUESTIONS_FILE), (Promo, PROMOS_FILE)):
            if os.path.exists(path) and not _load_docs(model):
                with open(path, "r", encoding="utf-8") as f:
                    items = json.load(f)
                if items:
                    _save_docs(model, items)
                    log.info("Перенесено в базу: %s (%d)", model.__tablename__, len(items))
        if os.path.isdir(UPLOAD_DIR):
            with DocSession() as db:
                for fn in os.listdir(UPLOAD_DIR):
                    ext = os.path.splitext(fn)[1].lower()
                    if ext in ALLOWED_IMAGE_EXT and not db.get(StoredImage, fn):
                        with open(os.path.join(UPLOAD_DIR, fn), "rb") as f:
                            db.add(StoredImage(filename=fn, data=f.read(),
                                               content_type=EXT_MIME.get(ext, "application/octet-stream")))
                db.commit()
        with DocSession() as db:
            db.add(Meta(key="seeded_v1", value=datetime.now(timezone.utc).isoformat()))
            db.commit()
    except Exception:
        log.exception("Не удалось выполнить первичный перенос данных в базу")


@app.teardown_appcontext
def _close_db_session(exc=None):
    SessionLocal.remove()


REVIEW_MAX_TEXT = 2000
REVIEW_MAX_NAME = 64
REVIEW_MAX_PENDING = 3      # максимум неодобренных отзывов от одного пользователя


def review_keyboard(review_id):
    kb = types.InlineKeyboardMarkup()
    kb.row(
        types.InlineKeyboardButton("✅ Одобрить", callback_data=f"rv:ok:{review_id}"),
        types.InlineKeyboardButton("❌ Отклонить", callback_data=f"rv:no:{review_id}"),
    )
    return kb


def notify_admins_new_review(review_id, author_name, username, telegram_id, rating, text):
    who = f"{author_name} (@{username})" if username else f"{author_name} (ID {telegram_id})"
    shown = text if len(text) <= 3000 else text[:3000] + "…"
    admin_text = (
        "💬 Новый отзыв на модерацию!\n"
        f"Автор: {who}\n"
        f"Оценка: {'⭐' * rating} ({rating}/5)\n"
        f"Текст: \"{shown}\""
    )
    kb = review_keyboard(review_id)
    for admin_id in ADMIN_CHAT_IDS:
        try:
            bot.send_message(admin_id, admin_text, reply_markup=kb)
        except Exception as e:
            log.warning("Не удалось уведомить администратора %s: %s", admin_id, e)


# --- API отзывов ------------------------------------------------------

@app.route("/api/reviews", methods=["GET"])
def get_reviews():
    db = SessionLocal()
    try:
        items = (
            db.query(Review)
            .filter(Review.is_approved.is_(True))
            .order_by(Review.created_at.desc(), Review.id.desc())
            .all()
        )
        count = len(items)
        average = round(sum(r.rating for r in items) / count, 1) if count else 0
        return jsonify({
            "reviews": [r.to_public() for r in items],
            "average": average,       # напр. 4.8 (из 5)
            "count": count,
        })
    except Exception:
        log.exception("Не удалось загрузить отзывы")
        return jsonify({"error": "Не удалось загрузить отзывы"}), 500


@app.route("/api/reviews", methods=["POST"])
def create_review():
    # Приём отзывов отключён: отзывы теперь в Telegram-канале.
    return jsonify({"error": "Отзывы принимаются в Telegram-канале", "url": REVIEWS_URL}), 410


@app.route("/api/admin/reviews", methods=["GET"])
def admin_get_reviews():
    require_admin()
    db = SessionLocal()
    try:
        items = db.query(Review).order_by(Review.created_at.desc(), Review.id.desc()).all()
        return jsonify([r.to_admin() for r in items])
    except Exception:
        log.exception("Не удалось загрузить отзывы для админ-панели")
        return jsonify({"error": "Не удалось загрузить отзывы"}), 500


@app.route("/api/admin/reviews/<int:rid>", methods=["DELETE"])
def admin_delete_review(rid):
    require_admin()
    db = SessionLocal()
    try:
        review = db.get(Review, rid)
        if review is None:
            abort(404, description="Отзыв не найден")
        db.delete(review)
        db.commit()
    except Exception as e:
        db.rollback()
        if getattr(e, "code", None) == 404:
            raise
        log.exception("Не удалось удалить отзыв %s", rid)
        return jsonify({"error": "Не удалось удалить отзыв"}), 500
    return "", 204


# --- Модерация кнопками в Telegram -------------------------------------

REVIEW_APPROVED_TEXT = "✅ Отзыв одобрен и опубликован в магазине"
REVIEW_REJECTED_TEXT = "❌ Отзыв отклонен"
REVIEW_DONE_TEXT = "ℹ️ Этот отзыв уже обработан"


def _finish_moderation_message(call, new_text):
    """Заменяем текст сообщения админа (кнопки при этом исчезают)."""
    try:
        bot.edit_message_text(new_text, call.message.chat.id, call.message.message_id)
    except Exception as e:
        log.warning("Не удалось обновить сообщение модерации: %s", e)


@bot.callback_query_handler(func=lambda c: bool(c.data) and c.data.startswith("rv:"))
def on_review_moderation(call: types.CallbackQuery):
    # кнопки доступны только администраторам
    if not call.from_user or call.from_user.id not in ADMIN_CHAT_IDS:
        bot.answer_callback_query(call.id, "Нет доступа", show_alert=True)
        return

    try:
        _, action, raw_id = call.data.split(":")
        review_id = int(raw_id)
        if action not in ("ok", "no"):
            raise ValueError
    except ValueError:
        bot.answer_callback_query(call.id, "Некорректные данные кнопки", show_alert=True)
        return

    db = SessionLocal()
    try:
        review = db.get(Review, review_id)

        # удалён или уже одобрен другим админом
        if review is None or review.is_approved:
            bot.answer_callback_query(call.id, "Этот отзыв уже обработан")
            _finish_moderation_message(call, REVIEW_DONE_TEXT)
            return

        if action == "ok":
            review.is_approved = True
            db.commit()
            result_text = REVIEW_APPROVED_TEXT
        else:
            db.delete(review)
            db.commit()
            result_text = REVIEW_REJECTED_TEXT
    except Exception:
        db.rollback()
        log.exception("Ошибка модерации отзыва %s", review_id)
        bot.answer_callback_query(call.id, "Ошибка базы данных, попробуйте ещё раз", show_alert=True)
        return
    finally:
        SessionLocal.remove()

    bot.answer_callback_query(call.id, "Готово")
    _finish_moderation_message(call, result_text)


# --- Вспомогательные функции для товаров и авторизации админа -----------

# Данные лежат в json-файлах, а gunicorn работает в нескольких потоках —
# блокировка не даёт двум запросам одновременно списать/перезаписать остатки.
DATA_LOCK = threading.RLock()


def locked(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with DATA_LOCK:
            return fn(*args, **kwargs)
    return wrapper


def require_admin():
    if not ADMIN_PASSWORD:
        abort(403, description="ADMIN_PASSWORD не задан на сервере")
    supplied = request.headers.get("X-Admin-Password", "")
    if supplied != ADMIN_PASSWORD:
        abort(401, description="Неверный пароль")


def load_products():
    return _load_docs(Product)


def save_products(items):
    _save_docs(Product, items)


def load_orders():
    return _load_docs(Order)


def save_orders(items):
    _save_docs(Order, items)


def load_questions():
    return _load_docs(Question)


def save_questions(items):
    _save_docs(Question, items)


def load_promos():
    return _load_docs(Promo)


def save_promos(items):
    _save_docs(Promo, items)


# --- Дерево категорий ----------------------------------------------------
MAX_CAT_DEPTH = 6
MAX_CAT_NAME = 60


def load_categories():
    return _load_docs(Category)


def save_categories(items):
    _save_docs(Category, items)


def load_pickup_points():
    return _load_docs(PickupPoint)


def save_pickup_points(items):
    _save_docs(PickupPoint, items)


def product_path(p):
    """Полный путь товара по категориям: [категория, бренд, модель, ...]."""
    path = p.get("path")
    if isinstance(path, list):
        path = [str(x).strip() for x in path if str(x).strip()]
        if path:
            return path
    return [x for x in (p.get("category"), p.get("subcategory")) if x]


def apply_path(p, path):
    """Записывает путь в товар. category/subcategory остаются первыми двумя уровнями —
    на них завязаны меню, поиск и заказы."""
    path = [str(x).strip() for x in (path or []) if str(x).strip()]
    p["path"] = path
    p["category"] = path[0] if path else ""
    p["subcategory"] = path[1] if len(path) > 1 else ""


def cat_sort_key(c):
    """Порядок среди «соседей»: сначала по ручной позиции pos, затем по id."""
    pos = c.get("pos")
    return (pos if isinstance(pos, int) else 10 ** 9, c["id"])


def cat_order_paths(cats):
    """Все пути категорий в порядке, заданном в админке (обход дерева в глубину)."""
    by_parent = {}
    for c in cats:
        by_parent.setdefault(c.get("parent_id"), []).append(c)
    out = []

    def walk(pid, prefix):
        for c in sorted(by_parent.get(pid, []), key=cat_sort_key):
            path = prefix + [c["name"]]
            out.append(path)
            walk(c["id"], path)
    walk(None, [])
    return out


def cat_names_path(cats_by_id, cid):
    names, seen = [], set()
    while cid is not None and cid in cats_by_id and cid not in seen:
        seen.add(cid)
        names.append(cats_by_id[cid]["name"])
        cid = cats_by_id[cid].get("parent_id")
    return list(reversed(names))


def cat_descendants(cats, cid):
    out, stack = set(), [cid]
    while stack:
        cur = stack.pop()
        for c in cats:
            if c.get("parent_id") == cur and c["id"] not in out:
                out.add(c["id"])
                stack.append(c["id"])
    return out


def sync_categories_with_products():
    """Гарантирует, что каждый путь товара есть в дереве (первый запуск и старые данные)."""
    cats = load_categories()
    prods = load_products()
    changed = False
    next_id = max([c["id"] for c in cats], default=0) + 1
    for p in prods:
        parent = None
        for name in product_path(p):
            found = next((c for c in cats if c.get("parent_id") == parent
                          and c["name"].casefold() == name.casefold()), None)
            if not found:
                found = {"id": next_id, "name": name, "parent_id": parent}
                next_id += 1
                cats.append(found)
                changed = True
            parent = found["id"]
    if changed:
        save_categories(cats)
    return cats


# --- Настраиваемое боковое меню -------------------------------------------
MENU_KEY = "menu_v1"
MENU_TYPES = {"category", "sale", "link"}
MAX_MENU_ITEMS = 30


def _clean_text(raw, limit):
    return re.sub(r"\s+", " ", str(raw or "")).strip()[:limit]


def _default_menu(cats):
    """Меню по умолчанию — то, что раньше было зашито в index.html."""
    root = {c["name"].casefold(): c["id"] for c in cats if c.get("parent_id") is None}

    def ids(*names):
        return [root[n.casefold()] for n in names if n.casefold() in root]

    return {
        "title": "Каталог товаров", "all_label": "Все товары", "show_points": True,
        "items": [
            {"id": 1, "type": "category", "label": "Всё для вейпа", "visible": True,
             "cat_ids": ids("Одноразки", "Жидкость", "Поды", "Расходники", "Ватки")},
            {"id": 2, "type": "category", "label": "Жевательный табак", "visible": True, "cat_ids": ids("Шайбы")},
            {"id": 3, "type": "category", "label": "Импортные сигареты / сигариллы", "visible": True,
             "cat_ids": ids("Сигареты")},
            {"id": 4, "type": "sale", "label": "РАСПРОДАЖА", "visible": True},
            {"id": 5, "type": "link", "label": "Отзывы", "visible": True, "url": REVIEWS_URL, "icon": "⭐"},
        ],
    }


def save_menu(cfg):
    with DocSession() as db:
        val = json.dumps(cfg, ensure_ascii=False)
        row = db.get(Meta, MENU_KEY)
        if row:
            row.value = val
        else:
            db.add(Meta(key=MENU_KEY, value=val))
        db.commit()


def load_menu():
    with DocSession() as db:
        row = db.get(Meta, MENU_KEY)
        raw = row.value if row else None
    if raw:
        try:
            cfg = json.loads(raw)
            if isinstance(cfg, dict) and isinstance(cfg.get("items"), list):
                return cfg
        except ValueError:
            pass
    cfg = _default_menu(sync_categories_with_products())
    save_menu(cfg)
    return cfg


def sanitize_menu(raw, cats):
    """Проверяет присланное меню. Возвращает (cfg, error)."""
    if not isinstance(raw, dict) or not isinstance(raw.get("items"), list):
        return None, "Некорректные данные меню"
    if len(raw["items"]) > MAX_MENU_ITEMS:
        return None, f"Не больше {MAX_MENU_ITEMS} пунктов меню"
    valid = {c["id"] for c in cats}
    given = [i.get("id") for i in raw["items"] if isinstance(i, dict) and isinstance(i.get("id"), int)]
    next_id = max(given + [0]) + 1
    used, items = set(), []
    for it in raw["items"]:
        if not isinstance(it, dict):
            continue
        typ = it.get("type")
        if typ not in MENU_TYPES:
            return None, "Неизвестный тип пункта меню"
        label = _clean_text(it.get("label"), 60)
        if not label:
            return None, "У каждого пункта должно быть название"
        iid = it.get("id")
        if not isinstance(iid, int) or iid in used:
            iid, next_id = next_id, next_id + 1
        used.add(iid)
        out = {"id": iid, "type": typ, "label": label, "visible": bool(it.get("visible", True))}
        if typ == "category":
            ids = []
            for x in it.get("cat_ids") or []:
                try:
                    x = int(x)
                except (TypeError, ValueError):
                    continue
                if x in valid and x not in ids:
                    ids.append(x)
            out["cat_ids"] = ids
        elif typ == "link":
            url = str(it.get("url") or "").strip()
            if not re.match(r"^(https?://|tg://)\S+$", url, re.I):
                return None, f"Некорректная ссылка у пункта «{label}» (нужен адрес вида https://t.me/…)"
            out["url"] = url[:300]
            out["icon"] = _clean_text(it.get("icon"), 8)
        items.append(out)
    return {
        "title": _clean_text(raw.get("title"), 40) or "Каталог товаров",
        "all_label": _clean_text(raw.get("all_label"), 40) or "Все товары",
        "show_points": bool(raw.get("show_points", True)),
        "items": items,
    }, None


def _is_sale(p):
    try:
        return p.get("badge") == "sale" or (p.get("old_price") or 0) > (p.get("price") or 0)
    except TypeError:
        return p.get("badge") == "sale"


def products_with_path(items):
    for p in items:
        if not (isinstance(p.get("path"), list) and p["path"]):
            p["path"] = product_path(p)
    return items


def _path_startswith(path, prefix):
    return len(path) >= len(prefix) and path[:len(prefix)] == prefix


def _clean_cat_name(raw):
    return re.sub(r"\s+", " ", str(raw or "")).strip()[:MAX_CAT_NAME]


seed_from_files_once()


def replace_catalog_once(flag="catalog_v2"):
    """Разовая замена каталога: все прежние товары удаляются, вместо них — товары из products.json.
    Заказы, баллы и промокоды не затрагиваются. Выполняется один раз (флаг в таблице meta)."""
    try:
        with DocSession() as db:
            if db.get(Meta, flag):
                return
        with open(PRODUCTS_FILE, "r", encoding="utf-8") as f:
            items = json.load(f)
        if not items:
            return
        old_urls = [u for p in _load_docs(Product) for u in (p.get("images") or []) + [p.get("image")]]
        _save_docs(Product, items)                      # лишние (старые) удаляются, новые добавляются
        purge_unused_images(old_urls)                   # фото старых товаров тоже чистим
        with DocSession() as db:
            db.add(Meta(key=flag, value=datetime.now(timezone.utc).isoformat()))
            db.commit()
        log.info("Каталог заменён: %d товаров", len(items))
    except Exception:
        log.exception("Не удалось заменить каталог")


replace_catalog_once()


def fmt_price(n):
    n = float(n)
    if n.is_integer():
        return f"{int(n):,}".replace(",", " ") + " ₽"
    return f"{n:,.2f}".replace(",", " ").replace(".", ",") + " ₽"


def sanitize_images(raw):
    if isinstance(raw, list):
        return [str(u).strip() for u in raw if isinstance(u, (str,)) and str(u).strip()]
    if isinstance(raw, str) and raw.strip():
        return [raw.strip()]
    return []


def sanitize_badge(raw):
    b = str(raw or "").strip().lower()
    return b if b in ALLOWED_BADGES else None


def sanitize_stock(raw):
    """Остаток на складе: целое >= 0 либо None (None = учёт не ведётся, товар без ограничений)."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    try:
        v = int(float(raw))
    except (TypeError, ValueError):
        return None
    return max(0, min(v, 1_000_000))


def sanitize_flavor_stock(raw, sizes):
    """Остатки по вкусам: {вкус: целое >= 0} только для вкусов из списка sizes.
    None / пусто — учёт по вкусам не ведётся."""
    if not isinstance(raw, dict) or not raw:
        return None
    out = {}
    for sz in sizes:
        v = sanitize_stock(raw.get(sz))
        out[sz] = v if v is not None else 0
    return out or None


def apply_flavor_stock(p):
    """Если ведётся учёт по вкусам — общий остаток товара равен сумме остатков вкусов."""
    fs = p.get("flavor_stock")
    if fs:
        p["flavor_stock"] = {sz: int(fs.get(sz) or 0) for sz in (p.get("sizes") or [])}
        p["stock"] = sum(p["flavor_stock"].values())
    else:
        p.pop("flavor_stock", None)


def qty_by_variant(items):
    """Суммарное количество по паре (id товара, вкус)."""
    totals = {}
    for i in items:
        try:
            pid = int(i.get("id"))
            qty = int(i.get("qty") or 1)
        except (TypeError, ValueError, AttributeError):
            continue
        key = (pid, str(i.get("size") or ""))
        totals[key] = totals.get(key, 0) + qty
    return totals


def qty_by_product(items):
    """Суммарное количество по id товара (один товар может быть в корзине с разными вкусами)."""
    totals = {}
    for (pid, _size), qty in qty_by_variant(items).items():
        totals[pid] = totals.get(pid, 0) + qty
    return totals


def check_stock(items, products_list=None, by_id=None):
    """Только проверяет, хватает ли остатков (ничего не списывает). Возвращает текст ошибки либо None."""
    if by_id is None:
        by_id = {p.get("id"): p for p in (products_list or load_products())}
    for (pid, size), qty in qty_by_variant(items).items():
        p = by_id.get(pid)
        if not p:
            continue
        if p.get("flavor_stock"):
            have = int(p["flavor_stock"].get(size) or 0)
            if have <= 0:
                return f"«{p.get('name')}» ({size}) — нет в наличии"
            if qty > have:
                return f"«{p.get('name')}» ({size}) — доступно только {have} шт."
    for pid, qty in qty_by_product(items).items():
        p = by_id.get(pid)
        if not p or p.get("flavor_stock") or p.get("stock") is None:
            continue
        have = int(p["stock"])
        if have <= 0:
            return f"«{p.get('name')}» — нет в наличии"
        if qty > have:
            return f"«{p.get('name')}» — доступно только {have} шт."
    return None


def _shift_product_stock(p, variants, sign):
    """variants: {размер/вкус: количество}. Меняет остатки (sign=-1 списать, +1 вернуть)."""
    if p.get("flavor_stock"):
        for size, qty in variants.items():
            if size in p["flavor_stock"]:
                p["flavor_stock"][size] = max(0, int(p["flavor_stock"][size]) + sign * qty)
        apply_flavor_stock(p)
        return True
    if p.get("stock") is not None:
        p["stock"] = max(0, int(p["stock"]) + sign * sum(variants.values()))
        return True
    return False


def _variants_by_product(items):
    out = {}
    for (pid, size), qty in qty_by_variant(items).items():
        out.setdefault(pid, {})[size] = qty
    return out


def reserve_stock(items):
    """Проверяет остатки и списывает их. Возвращает текст ошибки либо None. Вызывать под DATA_LOCK."""
    products_list = load_products()
    by_id = {p.get("id"): p for p in products_list}
    err = check_stock(items, by_id=by_id)
    if err:
        return err
    changed = False
    for pid, variants in _variants_by_product(items).items():
        p = by_id.get(pid)
        if p and _shift_product_stock(p, variants, -1):
            changed = True
    if changed:
        save_products(products_list)
    return None


def shift_stock(items, sign):
    """Возвращает (sign=+1) или снова списывает (sign=-1, не ниже нуля) остатки по позициям заказа."""
    variants = _variants_by_product(items)
    products_list = load_products()
    changed = False
    for p in products_list:
        v = variants.get(p.get("id"))
        if v and _shift_product_stock(p, v, sign):
            changed = True
    if changed:
        save_products(products_list)


def sanitize_old_price(raw):
    if raw in (None, ""):
        return None
    try:
        v = int(float(raw))
    except (TypeError, ValueError):
        return None
    return v if v > 0 else None


# --- Промокоды -----------------------------------------------------------

def sanitize_positive_int(raw):
    """Возвращает положительное целое либо None, если значение не задано/некорректно."""
    if raw in (None, ""):
        return None
    try:
        v = int(float(raw))
    except (TypeError, ValueError):
        return None
    return v if v > 0 else None


def find_promo_by_code(code):
    code_norm = (code or "").strip().upper()
    if not code_norm:
        return None
    promos = load_promos()
    return next((p for p in promos if p.get("code") == code_norm), None)


def validate_promo_for_use(promo, subtotal, customer_chat_id=None):
    """Проверяет, что промокод можно применить к заказу на сумму subtotal.
    Возвращает текст ошибки либо None, если всё в порядке."""
    if not promo:
        return "Промокод не найден"
    if not promo.get("active", True):
        return "Промокод больше не активен"
    max_uses = promo.get("max_uses")
    if max_uses is not None and int(promo.get("used_count") or 0) >= int(max_uses):
        return "Лимит использований промокода исчерпан"
    min_total = promo.get("min_total")
    if min_total is not None and subtotal < int(min_total):
        return f"Промокод действует от суммы заказа {fmt_price(min_total)}"
    if customer_chat_id and has_customer_used_promo(promo.get("code"), customer_chat_id):
        return "Вы уже использовали этот промокод"
    return None


def has_customer_used_promo(promo_code, customer_chat_id):
    """Проверяет, применял ли этот покупатель данный промокод ранее
    (отменённые заказы не считаются использованием)."""
    if not promo_code or not customer_chat_id:
        return False
    orders = load_orders()
    return any(
        o.get("promo_code") == promo_code
        and o.get("customer_chat_id") == customer_chat_id
        and o.get("status") not in CANCEL_STATUSES
        for o in orders
    )


def compute_promo_discount(promo, subtotal):
    if promo.get("type") == "percent":
        discount = subtotal * float(promo.get("value") or 0) / 100.0
    else:
        discount = float(promo.get("value") or 0)
    discount = max(0.0, min(discount, subtotal))
    return int(round(discount))


# --- Статусы заказа и их связь со складом/баллами ------------------------
# new / contacted  — «в обработке»: остатки НЕ списаны, кешбэк не начислен (баллы к оплате зарезервированы)
# accepted / done  — «принят»: остатки списаны, кешбэк начислен
# rejected / cancelled — «отклонён» / «отменён»: остатки не списаны, баллы возвращены
PENDING_STATUSES = {"new", "contacted"}
ACCEPTED_STATUSES = {"accepted", "done"}
CANCEL_STATUSES = {"rejected", "cancelled"}
ALL_STATUSES = PENDING_STATUSES | ACCEPTED_STATUSES | CANCEL_STATUSES


def _cb_credited(o):
    """Начислен ли кешбэк. У старых заказов флага нет: там кешбэк начислялся сразу вместе со списанием баллов."""
    return bool(o.get("cashback_credited", o.get("loyalty_applied")))


def apply_order_status(o, target):
    """Переводит заказ в статус target и приводит склад и баллы в соответствие.
    Возвращает текст ошибки (заказ при этом не меняется) либо None. Вызывать под DATA_LOCK;
    после успеха вызывающий сохраняет список заказов."""
    tg = o.get("customer_chat_id")
    items = o.get("items") or []
    spend = int(o.get("points_spent") or 0)
    cb = int(o.get("cashback") or 0)
    total = o.get("total") or 0

    have_cb = _cb_credited(o)
    o["cashback_credited"] = have_cb                       # зафиксировать для старых заказов
    have_spend = bool(o.get("loyalty_applied"))
    have_stock = bool(o.get("stock_deducted"))

    want_spend = target not in CANCEL_STATUSES
    want_hold = target in ACCEPTED_STATUSES

    # 1) сначала то, что может не получиться
    spend_acquired = False
    if want_spend and not have_spend and tg:
        try:
            loyalty_apply(tg, spend, 0, 0, f"Оплата баллами, заказ BB-{o.get('id')}")
        except ValueError:
            return "У клиента не хватает баллов, чтобы возобновить заказ"
        spend_acquired = True
        o["loyalty_applied"] = True
    if want_hold and not have_stock:
        err = reserve_stock(items)
        if err:
            if spend_acquired:
                loyalty_revert(tg, spend, 0, 0, f"Возврат баллов, заказ BB-{o.get('id')}")
                o["loyalty_applied"] = False
            return err
        o["stock_deducted"] = True

    # 2) затем освобождение
    if not want_hold and have_stock:
        shift_stock(items, +1)
        o["stock_deducted"] = False
    if tg:
        if want_hold and not have_cb:
            loyalty_apply(tg, 0, cb, total, f"Кешбэк за заказ BB-{o.get('id')}")
            o["cashback_credited"] = True
        elif not want_hold and have_cb:
            loyalty_revert(tg, 0, cb, total, f"Отмена кешбэка, заказ BB-{o.get('id')}")
            o["cashback_credited"] = False
        if not want_spend and o.get("loyalty_applied"):
            loyalty_revert(tg, spend, 0, 0, f"Возврат баллов, заказ BB-{o.get('id')}")
            o["loyalty_applied"] = False
    o["status"] = target
    return None


ORDER_STATUS_TEXT = {
    "new": "в обработке", "contacted": "в обработке", "accepted": "принят", "done": "выполнен",
    "rejected": "отклонён", "cancelled": "отменён",
}


def order_keyboard(order_id):
    kb = types.InlineKeyboardMarkup()
    kb.row(
        types.InlineKeyboardButton("✅ Принять", callback_data=f"ord:ok:{order_id}"),
        types.InlineKeyboardButton("❌ Отклонить", callback_data=f"ord:no:{order_id}"),
    )
    return kb


@bot.callback_query_handler(func=lambda c: bool(c.data) and c.data.startswith("ord:"))
def on_order_moderation(call: types.CallbackQuery):
    if not call.from_user or call.from_user.id not in ADMIN_CHAT_IDS:
        bot.answer_callback_query(call.id, "Нет доступа", show_alert=True)
        return
    try:
        _, action, raw_id = call.data.split(":")
        oid = int(raw_id)
        if action not in ("ok", "no"):
            raise ValueError
    except ValueError:
        bot.answer_callback_query(call.id, "Некорректные данные кнопки", show_alert=True)
        return

    def finish(note):
        try:
            base = call.message.text or ""
            bot.edit_message_text(f"{base}\n\n{note}", call.message.chat.id, call.message.message_id)
        except Exception as e:
            log.warning("Не удалось обновить сообщение заказа: %s", e)

    with DATA_LOCK:
        orders = load_orders()
        order = next((o for o in orders if o.get("id") == oid), None)
        if order is None:
            bot.answer_callback_query(call.id, "Заказ не найден", show_alert=True)
            finish("ℹ️ Заказ не найден")
            return
        if order.get("status") not in PENDING_STATUSES:
            bot.answer_callback_query(call.id, "Этот заказ уже обработан")
            finish(f"ℹ️ Уже обработан: {ORDER_STATUS_TEXT.get(order.get('status'), order.get('status'))}")
            return
        try:
            err = apply_order_status(order, "accepted" if action == "ok" else "rejected")
            if not err:
                save_orders(orders)
        except Exception:
            log.exception("Ошибка обработки заказа %s", oid)
            bot.answer_callback_query(call.id, "Ошибка базы данных, попробуйте ещё раз", show_alert=True)
            return
        if err:
            bot.answer_callback_query(call.id, err, show_alert=True)   # напр. не хватает остатка — кнопки остаются
            return
        accepted = action == "ok"

    bot.answer_callback_query(call.id, "Готово")
    finish("✅ Заказ принят" if accepted else "❌ Заказ отклонён")
    # Покупателю после «Принять» / «Отклонить» ничего не отправляем — менеджер пишет сам.


# --- Telegram handlers -------------------------------------------------

# --- Меню бота: сценарий /start (текст — «круглые» блоки схемы, кнопки — «квадратные») ----------
# Ссылка на «Подробно о методах доставки» (Telegraph). Пока не задана — в тексте остаётся обычная строка.
DELIVERY_INFO_URL = (os.environ.get("DELIVERY_INFO_URL") or "https://telegra.ph/Podrobno-o-dostavke-11-26").strip()


def _nav_texts():
    contact = f"@{SHOP_CONTACT}" if SHOP_CONTACT else "менеджеру"
    more = "ПОДРОБНО обо всех методах доставки"
    if DELIVERY_INFO_URL:
        more = f'<a href="{DELIVERY_INFO_URL}">{more}</a>'
    return {
        "start": (
            "Привет, это Борис Бритва Шоп. Интернет магазин никотиновой продукции "
            "с самым классным сервисом и ценами😉 (для работы магазина нужен VPN)\n\n"
            "Магазин является витриной, поэтому на сайте ничего оплачивать не надо. "
            f"Добавьте товары в корзину и оставьте заказ, с вами свяжется {contact}"
        ),
        "new": "Добро пожаловать! Есть несколько вариантов покупки🧐 Выберите метод ⬇️",
        "old": "Спасибо что остаетесь с нами!😇 Есть несколько методов покупки⬇️",
        "pickup": (
            "Самовывозом заказ можно забрать в г. Казань в ТЦ Горки Парк или у метро Горки. "
            "О времени обязательно договариваться заранее!!!🤓"
        ),
        "delivery": (
            "Заказывать доставку можно по-разному!🤓\n\n"
            "Доставка в пункты выдачи (по предоплате со скидкой 10%, при оплате при получении скидки нет😢) "
            "Товар за 2000 превращается в 1800! 🤩\n\n"
            "Только по предоплате:\n\n"
            "Яндекс доставка:\n"
            "Доставка курьером в течение нескольких часов (стоимость доставки зависит от времени, места)\n\n"
            "Оплата при получении/предоплате:\n\n"
            "1) Сдэк - доставка по городу +-100 рублей (срок 1-2 дня. В т.ч по России 2-3 дня)\n\n"
            "2) 5post - самая дешевая и удобная доставка, а получение в ЛЮБОЙ пятерочке "
            "(по городу бесплатно! Срок 1-3 дня)\n\n"
            "Важно! Получить посылку во всех вариантах может <b><i>любой человек!</i></b>😏\n\n"
            "При заказе от 3тыс. руб можно заказать личную бесплатную доставку по городу "
            "в популярных местах (тц, станции метро)🤓\n\n" + more
        ),
        "ask": f"По всем дополнительным вопросам обращаться в лс {contact}",
    }


def _shop_btn(text):
    return types.InlineKeyboardButton(text=text, web_app=types.WebAppInfo(url=BASE_URL + "/"))


def _nav_screen(screen, user_id=None):
    """Возвращает (текст, клавиатура) для экрана сценария."""
    texts = _nav_texts()
    kb = types.InlineKeyboardMarkup()
    B = types.InlineKeyboardButton
    if screen == "start":
        kb.row(B("я новый клиент🥳", callback_data="nav:new"), B("я уже смешарик!", callback_data="nav:old"))
        kb.add(B("⭐ Отзывы", url=REVIEWS_URL))
        if user_id in ADMIN_CHAT_IDS:
            kb.add(types.InlineKeyboardButton(text="Панель администратора",
                                              web_app=types.WebAppInfo(url=BASE_URL + "/admin")))
            kb.add(B("💎 Управление баллами", callback_data="pt:menu"))
            kb.add(B("📣 Рассылка всем", callback_data="bc:start"))
    elif screen in ("new", "old"):
        kb.row(B("самовывоз", callback_data="nav:pickup"), B("доставка", callback_data="nav:delivery"))
        kb.add(B("назад", callback_data="nav:start"))
    elif screen == "pickup":
        kb.add(B("А доставка?🤔", callback_data="nav:delivery"))
        kb.add(B("В начало", callback_data="nav:start"))
        kb.add(_shop_btn("Открыть прайс"))
    elif screen == "delivery":
        kb.row(_shop_btn("Я все понял(а)! Открыть прайс"), B("Остались вопросы...😢", callback_data="nav:ask"))
        kb.add(B("Назад", callback_data="nav:new"))
    elif screen == "ask":
        kb.add(_shop_btn("Открыть прайс"))
        kb.row(B("Назад", callback_data="nav:delivery"), B("В начало", callback_data="nav:start"))
    return texts[screen], kb


def track_user(user):
    """Запоминаем пользователя бота (для рассылки). Ошибки не должны ломать бота."""
    if not user or getattr(user, "is_bot", False):
        return
    try:
        with DocSession() as db:
            if db.query(BotUser).filter(BotUser.telegram_id == user.id).first() is None:
                db.add(BotUser(telegram_id=user.id))
                db.commit()
    except Exception:
        log.warning("Не удалось сохранить пользователя бота", exc_info=True)


@bot.message_handler(commands=["start"])
def cmd_start(message: types.Message):
    track_user(message.from_user)
    BC_STATE.pop(message.chat.id, None)
    if not BASE_URL:
        bot.send_message(
            message.chat.id,
            "Борис Бритва Шоп: мини-апп ещё не сконфигурирован (не задан WEBHOOK_URL)."
        )
        return
    uid = message.from_user.id if message.from_user else None
    text, kb = _nav_screen("start", uid)
    bot.send_message(message.chat.id, text, reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True)


@bot.callback_query_handler(func=lambda c: bool(c.data) and c.data.startswith("nav:"))
def on_nav(call: types.CallbackQuery):
    track_user(call.from_user)
    screen = call.data.split(":", 1)[1]
    if screen not in ("start", "new", "old", "pickup", "delivery", "ask") or not BASE_URL:
        bot.answer_callback_query(call.id)
        return
    text, kb = _nav_screen(screen, call.from_user.id if call.from_user else None)
    try:
        bot.edit_message_text(text, call.message.chat.id, call.message.message_id,
                              reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True)
    except Exception as e:
        # «message is not modified» и подобное — не критично; если сообщение недоступно, шлём новое
        if "not modified" not in str(e):
            log.warning("nav edit failed: %s", e)
            bot.send_message(call.message.chat.id, text, reply_markup=kb, parse_mode="HTML",
                             disable_web_page_preview=True)
    bot.answer_callback_query(call.id)


# --- Управление баллами прямо в боте (только для администраторов) ------------
# Состояние диалога хранится в памяти (воркер один). После перезапуска сервера
# незавершённое действие просто нужно начать заново.
PT_STATE = {}          # admin_id -> {"step": "find"|"amount", "act": ..., "tg": ..., "pending": {...}}
PT_ACT_TITLE = {"add": "➕ Начислить", "subtract": "➖ Списать", "set": "🎯 Установить баланс", "reset": "♻️ Обнулить"}


def _is_admin(user):
    return bool(user) and user.id in ADMIN_CHAT_IDS


def _pt_customer(tg_id):
    """Карточка покупателя (баланс, имя, заказы). Если записи нет — баланс 0."""
    for c in _loyalty_customers():
        if c["telegram_id"] == tg_id:
            return c
    return {"telegram_id": tg_id, "points_balance": loyalty_get(tg_id)["points_balance"], "total_spent": 0,
            "name": "", "username": "", "phone": "", "orders": 0, "reserved": 0, "last_order": None}


def _pt_title(c):
    who = c.get("name") or "Без имени"
    if c.get("username"):
        who += f" (@{c['username']})"
    return who


def _pt_card_text(c):
    rub = fmt_price(c["points_balance"] * POINT_VALUE)
    lines = [f"👤 {_pt_title(c)}", f"ID: {c['telegram_id']}"]
    if c.get("phone"):
        lines.append(f"Телефон: {c['phone']}")
    lines.append(f"\n💎 Баланс: {c['points_balance']} б. ({rub})")
    if c.get("reserved"):
        lines.append(f"⏳ В резерве по заказам: {c['reserved']} б.")
    lines.append(f"🛒 Заказов: {c.get('orders', 0)} · Потрачено: {fmt_price(c.get('total_spent', 0))}")
    return "\n".join(lines)


def _pt_card_kb(tg_id):
    kb = types.InlineKeyboardMarkup()
    kb.row(types.InlineKeyboardButton("➕ Начислить", callback_data=f"pt:a:add:{tg_id}"),
           types.InlineKeyboardButton("➖ Списать", callback_data=f"pt:a:subtract:{tg_id}"))
    kb.row(types.InlineKeyboardButton("🎯 Установить", callback_data=f"pt:a:set:{tg_id}"),
           types.InlineKeyboardButton("♻️ Обнулить", callback_data=f"pt:a:reset:{tg_id}"))
    kb.row(types.InlineKeyboardButton("📜 История", callback_data=f"pt:h:{tg_id}"),
           types.InlineKeyboardButton("⬅️ К списку", callback_data="pt:menu"))
    return kb


def pt_show_menu(chat_id):
    BC_STATE.pop(chat_id, None)
    PT_STATE.pop(chat_id, None)
    customers = _loyalty_customers()
    total = sum(c["points_balance"] for c in customers)
    with_pts = sum(1 for c in customers if c["points_balance"] > 0)
    text = (f"💎 Баллы покупателей\n\nУ клиентов: {total} б. ({fmt_price(total * POINT_VALUE)})\n"
            f"Клиентов с баллами: {with_pts}\n\nВыберите клиента или найдите по ID, @username, имени или телефону.")
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton("🔎 Найти клиента", callback_data="pt:find"))
    for c in customers[:10]:
        label = f"{_pt_title(c)} — {c['points_balance']} б."
        kb.add(types.InlineKeyboardButton(label[:60], callback_data=f"pt:c:{c['telegram_id']}"))
    bot.send_message(chat_id, text, reply_markup=kb)


def pt_show_customer(chat_id, tg_id):
    PT_STATE.pop(chat_id, None)
    bot.send_message(chat_id, _pt_card_text(_pt_customer(tg_id)), reply_markup=_pt_card_kb(tg_id))


def _pt_find(query):
    q = query.strip().lstrip("@").lower()
    if not q:
        return []
    digits = re.sub(r"\D", "", q)
    found = []
    for c in _loyalty_customers():
        phone = re.sub(r"\D", "", c.get("phone") or "")
        if (str(c["telegram_id"]) == q
                or (c.get("username") or "").lower() == q
                or q in (c.get("name") or "").lower()
                or (digits and len(digits) >= 4 and digits in phone)):
            found.append(c)
    return found


@bot.message_handler(commands=["points", "balls"], func=lambda m: _is_admin(m.from_user))
def cmd_points(message: types.Message):
    arg = (message.text or "").split(maxsplit=1)
    if len(arg) > 1:
        _pt_handle_search(message.chat.id, arg[1])
    else:
        pt_show_menu(message.chat.id)


def _pt_handle_search(chat_id, query):
    found = _pt_find(query)
    q = query.strip().lstrip("@")
    if not found and q.isdigit() and int(q) > 0:
        pt_show_customer(chat_id, int(q))       # клиента нет в списке, но ID задан — откроем (баланс 0)
        return
    if not found:
        bot.send_message(chat_id, "Никого не нашли. Отправьте ещё раз ID, @username, имя или телефон — или /points для списка.")
        PT_STATE[chat_id] = {"step": "find"}
        return
    if len(found) == 1:
        pt_show_customer(chat_id, found[0]["telegram_id"])
        return
    PT_STATE.pop(chat_id, None)
    kb = types.InlineKeyboardMarkup()
    for c in found[:15]:
        kb.add(types.InlineKeyboardButton(f"{_pt_title(c)} — {c['points_balance']} б."[:60],
                                          callback_data=f"pt:c:{c['telegram_id']}"))
    bot.send_message(chat_id, f"Найдено: {len(found)}. Выберите клиента:", reply_markup=kb)


def _pt_parse_amount(text):
    """'100' или '100 за отзыв' -> (100, 'за отзыв'). Ошибка -> (None, текст ошибки)."""
    parts = (text or "").strip().split(maxsplit=1)
    if not parts or not parts[0].isdigit():
        return None, "Введите количество баллов целым числом, например: 100 или «100 за отзыв»"
    amount = int(parts[0])
    if amount > MAX_ADMIN_POINTS:
        return None, "Слишком большое значение"
    return amount, (parts[1].strip()[:200] if len(parts) > 1 else "")


def _pt_confirm_kb():
    kb = types.InlineKeyboardMarkup()
    kb.row(types.InlineKeyboardButton("✅ Применить + уведомить клиента", callback_data="pt:ok:1"))
    kb.row(types.InlineKeyboardButton("✅ Применить без уведомления", callback_data="pt:ok:0"))
    kb.row(types.InlineKeyboardButton("❌ Отмена", callback_data="pt:no"))
    return kb


def _pt_preview(c, act, amount):
    old = c["points_balance"]
    new = {"add": old + amount, "subtract": max(0, old - amount), "set": amount, "reset": 0}[act]
    return new, f"{old} → {new} б. ({new - old:+d})"


@bot.message_handler(content_types=["text"],
                     func=lambda m: _is_admin(m.from_user) and m.chat.id in PT_STATE and not (m.text or "").startswith("/"))
def on_points_text(message: types.Message):
    chat_id = message.chat.id
    st = PT_STATE.get(chat_id) or {}
    if st.get("step") == "find":
        _pt_handle_search(chat_id, message.text or "")
        return
    if st.get("step") == "amount":
        amount, note_or_err = _pt_parse_amount(message.text)
        if amount is None:
            bot.send_message(chat_id, note_or_err)
            return
        if amount == 0 and st["act"] in ("add", "subtract"):
            bot.send_message(chat_id, "Количество должно быть больше нуля")
            return
        c = _pt_customer(st["tg"])
        new, diff = _pt_preview(c, st["act"], amount)
        st.update(step="confirm", amount=amount, note=note_or_err)
        bot.send_message(chat_id,
                         f"{PT_ACT_TITLE[st['act']]}: {amount} б.\nКлиент: {_pt_title(c)}\nБаланс: {diff}"
                         + (f"\nКомментарий: {note_or_err}" if note_or_err else "")
                         + "\n\nПрименить?", reply_markup=_pt_confirm_kb())


def _pt_apply(chat_id, notify):
    st = PT_STATE.get(chat_id)
    if not st or st.get("step") != "confirm":
        bot.send_message(chat_id, "Действие устарело. Откройте /points заново.")
        return
    act, tg_id, amount = st["act"], st["tg"], st.get("amount", 0)
    note = st.get("note") or "Корректировка администратором"
    try:
        old, new = loyalty_admin_adjust(tg_id, act, amount, note)
    except Exception:
        log.exception("Не удалось изменить баланс баллов из бота")
        bot.send_message(chat_id, "❌ Не удалось изменить баланс, попробуйте ещё раз.")
        return
    PT_STATE.pop(chat_id, None)
    delta = new - old
    sent = ""
    if delta and notify:
        text = (f"🎁 Вам начислено {delta} б. Баланс: {new} б." if delta > 0
                else f"ℹ️ С вашего баланса списано {-delta} б. Баланс: {new} б.")
        if st.get("note"):
            text += f"\nПричина: {st['note']}"
        try:
            bot.send_message(tg_id, text)
            sent = "\n🔔 Клиент уведомлён."
        except Exception as e:
            log.warning("Не удалось уведомить покупателя %s: %s", tg_id, e)
            sent = "\n⚠️ Клиента уведомить не удалось (он не писал боту)."
    bot.send_message(chat_id, f"✅ Готово: {old} → {new} б. ({delta:+d}){sent}")
    pt_show_customer(chat_id, tg_id)


@bot.callback_query_handler(func=lambda c: bool(c.data) and c.data.startswith("pt:"))
def on_points_callback(call: types.CallbackQuery):
    if not _is_admin(call.from_user):
        bot.answer_callback_query(call.id, "Нет доступа", show_alert=True)
        return
    chat_id = call.message.chat.id
    parts = call.data.split(":")
    action = parts[1] if len(parts) > 1 else ""
    try:
        if action == "menu":
            bot.answer_callback_query(call.id)
            pt_show_menu(chat_id)
        elif action == "find":
            bot.answer_callback_query(call.id)
            PT_STATE[chat_id] = {"step": "find"}
            bot.send_message(chat_id, "Отправьте ID, @username, имя или телефон клиента.")
        elif action == "c":
            bot.answer_callback_query(call.id)
            pt_show_customer(chat_id, int(parts[2]))
        elif action == "a":
            act, tg_id = parts[2], int(parts[3])
            if act not in PT_ACT_TITLE:
                raise ValueError
            bot.answer_callback_query(call.id)
            c = _pt_customer(tg_id)
            if act == "reset":
                PT_STATE[chat_id] = {"step": "confirm", "act": "reset", "tg": tg_id, "amount": 0, "note": "Обнуление баланса"}
                _, diff = _pt_preview(c, "reset", 0)
                bot.send_message(chat_id, f"♻️ Обнулить баллы?\nКлиент: {_pt_title(c)}\nБаланс: {diff}",
                                 reply_markup=_pt_confirm_kb())
            else:
                PT_STATE[chat_id] = {"step": "amount", "act": act, "tg": tg_id}
                hint = "новый баланс" if act == "set" else "количество баллов"
                bot.send_message(chat_id, f"{PT_ACT_TITLE[act]} — {_pt_title(c)}\nСейчас: {c['points_balance']} б.\n\n"
                                          f"Введите {hint}. Можно с комментарием: «100 за отзыв».\n/points — отмена.")
        elif action == "h":
            tg_id = int(parts[2])
            bot.answer_callback_query(call.id)
            with DocSession() as db:
                rows = (db.query(LoyaltyLog).filter(LoyaltyLog.telegram_id == tg_id)
                        .order_by(LoyaltyLog.id.desc()).limit(15).all())
                lines = [f"{r.created_at.astimezone(timezone.utc).strftime('%d.%m %H:%M') if r.created_at else ''} "
                         f"{r.delta:+d} → {r.balance_after} б. {r.note or ''}".strip() for r in rows]
            kb = types.InlineKeyboardMarkup()
            kb.add(types.InlineKeyboardButton("⬅️ К клиенту", callback_data=f"pt:c:{tg_id}"))
            bot.send_message(chat_id, "📜 История баллов (последние 15):\n\n" + ("\n".join(lines) or "Пока пусто"),
                             reply_markup=kb)
        elif action == "ok":
            bot.answer_callback_query(call.id, "Применяю…")
            _pt_apply(chat_id, notify=parts[2] == "1")
        elif action == "no":
            bot.answer_callback_query(call.id, "Отменено")
            st = PT_STATE.pop(chat_id, None)
            if st and st.get("tg"):
                pt_show_customer(chat_id, st["tg"])
            else:
                pt_show_menu(chat_id)
        else:
            bot.answer_callback_query(call.id)
    except (ValueError, IndexError):
        bot.answer_callback_query(call.id, "Некорректные данные кнопки", show_alert=True)
    except Exception:
        log.exception("Ошибка в разделе баллов")
        bot.answer_callback_query(call.id, "Ошибка, попробуйте ещё раз", show_alert=True)


# --- Рассылка всем пользователям бота (только для администраторов) ----------------------
# Админ отправляет боту любое сообщение (текст, фото, видео...) — оно копируется всем.
BC_STATE = {}          # admin chat_id -> {"step": "wait"|"confirm", "msg_id": int}


def broadcast_recipients(exclude=()):
    ids = set()
    try:
        with DocSession() as db:
            ids.update(int(u.telegram_id) for u in db.query(BotUser).all())
            ids.update(int(u.telegram_id) for u in db.query(LoyaltyUser).all())
    except Exception:
        log.exception("Не удалось получить получателей рассылки")
    for o in load_orders():
        try:
            if o.get("customer_chat_id"):
                ids.add(int(o["customer_chat_id"]))
        except (TypeError, ValueError):
            pass
    ids.discard(0)
    return sorted(i for i in ids if i not in set(exclude))


def _bc_run(admin_chat, from_chat, msg_id, recipients):
    import time as _time
    sent = failed = 0
    for rid in recipients:
        try:
            bot.copy_message(rid, from_chat, msg_id)
            sent += 1
        except Exception as e:
            failed += 1
            log.info("Рассылка: не доставлено %s: %s", rid, e)
        _time.sleep(0.05)          # ~20 сообщений/сек — в пределах лимитов Telegram
    try:
        bot.send_message(admin_chat, f"📣 Рассылка завершена.\n✅ Доставлено: {sent}\n🚫 Не доставлено: {failed} (заблокировали бота или удалили чат)")
    except Exception:
        log.warning("Не удалось отправить итог рассылки", exc_info=True)


def bc_ask(chat_id):
    PT_STATE.pop(chat_id, None)
    BC_STATE[chat_id] = {"step": "wait"}
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton("Отмена", callback_data="bc:cancel"))
    bot.send_message(chat_id, "📣 Рассылка всем пользователям бота.\n\nОтправьте сообщение, которое нужно разослать "
                              "(текст, фото, видео — как есть). Перед отправкой я покажу предпросмотр.", reply_markup=kb)


@bot.message_handler(commands=["broadcast", "send_all"], func=lambda m: _is_admin(m.from_user))
def cmd_broadcast(message: types.Message):
    bc_ask(message.chat.id)


@bot.message_handler(content_types=["text", "photo", "video", "document", "animation", "audio", "voice"],
                     func=lambda m: _is_admin(m.from_user) and (BC_STATE.get(m.chat.id) or {}).get("step") == "wait"
                     and not (m.text or "").startswith("/"))
def on_broadcast_message(message: types.Message):
    chat_id = message.chat.id
    n = len(broadcast_recipients(exclude=(chat_id,)))
    BC_STATE[chat_id] = {"step": "confirm", "msg_id": message.message_id}
    kb = types.InlineKeyboardMarkup()
    kb.row(types.InlineKeyboardButton(f"✅ Отправить ({n})", callback_data="bc:go"),
           types.InlineKeyboardButton("✖️ Отмена", callback_data="bc:cancel"))
    bot.send_message(chat_id, f"Так сообщение увидят пользователи (выше). Получателей: {n}.\nОтправляем?",
                     reply_to_message_id=message.message_id, reply_markup=kb)


@bot.callback_query_handler(func=lambda c: bool(c.data) and c.data.startswith("bc:"))
def on_broadcast_callback(call: types.CallbackQuery):
    if not _is_admin(call.from_user):
        bot.answer_callback_query(call.id, "Нет доступа", show_alert=True)
        return
    chat_id = call.message.chat.id
    action = call.data.split(":", 1)[1]
    if action == "start":
        bot.answer_callback_query(call.id)
        bc_ask(chat_id)
    elif action == "cancel":
        BC_STATE.pop(chat_id, None)
        bot.answer_callback_query(call.id, "Отменено")
    elif action == "go":
        st = BC_STATE.pop(chat_id, None)
        if not st or st.get("step") != "confirm":
            bot.answer_callback_query(call.id, "Действие устарело. Начните заново: /broadcast", show_alert=True)
            return
        recipients = broadcast_recipients(exclude=(chat_id,))
        bot.answer_callback_query(call.id, "Отправляю…")
        try:
            bot.edit_message_reply_markup(chat_id, call.message.message_id, reply_markup=None)
        except Exception:
            pass
        bot.send_message(chat_id, f"⏳ Рассылка запущена: {len(recipients)} получателей.")
        threading.Thread(target=_bc_run, args=(chat_id, chat_id, st["msg_id"], recipients), daemon=True).start()
    else:
        bot.answer_callback_query(call.id)


@bot.message_handler(func=lambda m: True, content_types=["text"])
def fallback(message: types.Message):
    # На произвольный текст бот не отвечает (стартовое сообщение только по /start),
    # но пользователя запоминаем для рассылки.
    track_user(message.from_user)


# --- Flask routes --------------------------------------------------------

@app.route("/", methods=["GET"])
def index():
    return send_from_directory(APP_DIR, "index.html")


@app.route("/api/config", methods=["GET"])
def public_config():
    return jsonify({"contact": SHOP_CONTACT, "delivery_fee": DELIVERY_FEE,
                    "free_delivery_from": FREE_DELIVERY_FROM, "personal_delivery_min": PERSONAL_DELIVERY_MIN, "pickup_points": PICKUP_POINTS,
                    "cashback_percent": CASHBACK_PERCENT, "max_points_percent": MAX_POINTS_PERCENT,
                    "point_value": POINT_VALUE,
                    "prepay_discount_percent": PREPAY_DISCOUNT_PERCENT, "ship_discount": SHIP_DISCOUNT})


@app.route("/api/loyalty/balance", methods=["GET"])
def loyalty_balance():
    """Баланс баллов покупателя. Нет записи — создаём с балансом 0."""
    try:
        tg_id = int(request.args.get("telegram_id", ""))
        if tg_id <= 0:
            raise ValueError
    except (TypeError, ValueError):
        abort(400, description="Некорректный telegram_id")
    try:
        return jsonify(loyalty_get(tg_id))
    except Exception:
        log.exception("Не удалось получить баланс баллов")
        return jsonify({"error": "Не удалось получить баланс"}), 500


def parse_points(raw):
    """points_to_spend → целое число >= 0 (баллы списываются только целыми)."""
    if raw in (None, ""):
        return 0
    if isinstance(raw, bool):
        abort(400, description="Некорректное количество баллов")
    try:
        v = float(raw)
        if v < 0 or v != int(v):
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        abort(400, description="Укажите количество баллов целым числом")
    return int(v)


def max_points_for(goods_total):
    """Максимум баллов к списанию: скидка в рублях (points * POINT_VALUE) не больше MAX_POINTS_PERCENT от суммы заказа."""
    return max(0, int(goods_total * MAX_POINTS_PERCENT / 100 / POINT_VALUE + 1e-9))


def cashback_points(paid_rub):
    """Кешбэк: CASHBACK_PERCENT % от суммы заказа, выраженные в БАЛЛАХ (2649 ₽ -> 132 балла), округление «half up»."""
    return int(math.floor(paid_rub * CASHBACK_PERCENT / 100 + 0.5 + 1e-9))


def order_loyalty_args(o):
    return (o.get("customer_chat_id"), int(o.get("points_spent") or 0),
            int(o.get("cashback") or 0), o.get("total") or 0)


@app.route("/products.json", methods=["GET"])
def products():
    # каталог берётся из базы; короткий кэш, чтобы не дёргать Neon на каждое открытие
    resp = jsonify(products_with_path(load_products()))
    resp.headers["Cache-Control"] = "public, max-age=30"
    return resp


def parse_delivery(raw):
    """Проверяет блок доставки из заказа и возвращает (delivery, error)."""
    raw = raw if isinstance(raw, dict) else {}
    mode = raw.get("mode")
    if mode not in ("pickup", "delivery", "fivepost", "cdek"):
        return None, "Выберите вид доставки"

    d = {"mode": mode, "point": None, "address": None, "asap": True, "date": None, "time": None, "fee": 0}
    if mode == "pickup":
        point = (raw.get("point") or "").strip()
        if point not in PICKUP_POINTS:
            return None, "Выберите пункт самовывоза"
        d["point"] = point
    elif mode in SHIPPING_MODES:
        address = (raw.get("address") or "").strip()
        if len(address) < 5:
            return None, "Укажите город и адрес пункта выдачи"
        d["address"] = address[:300]
        ppid = str(raw.get("pickup_point_id") or "").strip()
        if mode == "fivepost" and re.fullmatch(r"[0-9A-Fa-f-]{8,64}", ppid):    # id пункта из API 5Post
            d["pickup_point_id"] = ppid
        elif mode == "cdek" and re.fullmatch(r"[A-Za-z0-9_-]{2,30}", ppid):    # код пункта из API СДЭК
            d["pickup_point_id"] = ppid
        if mode == "cdek":
            d["cdek_type"] = "courier" if raw.get("cdek_type") == "courier" else "pvz"
            if d["cdek_type"] == "courier":
                d.pop("pickup_point_id", None)
        pay = str(raw.get("payment") or "").strip()
        if pay not in ("prepay", "cod"):
            return None, "Выберите: предоплата или оплата при получении"
        d["payment"] = pay
        return d, None          # отправка: время не выбирается
    else:
        address = (raw.get("address") or "").strip()
        if len(address) < 5:
            return None, "Укажите адрес доставки"
        d["address"] = address[:300]
        d["fee"] = DELIVERY_FEE

    if not raw.get("asap", True):
        date_s = (raw.get("date") or "").strip()
        time_s = ""
        try:
            datetime.strptime(date_s, "%Y-%m-%d")
        except ValueError:
            return None, "Укажите дату"
        d["asap"] = False
        d["date"] = date_s
        d["time"] = time_s
    return d, None


def delivery_text(d):
    if not isinstance(d, dict) or not d:
        return ""
    if d.get("mode") in SHIPPING_MODES:
        pp = f"\n🆔 ID пункта: {d['pickup_point_id']}" if d.get("pickup_point_id") else ""
        if d.get("shipping_price") is not None:
            cost = f"💰 Доставка (расчёт сайта): {fmt_price(d['shipping_price']) if d['shipping_price'] else 'бесплатно'}"
            if d.get("fee") is not None and d["fee"] != d["shipping_price"]:
                cost += f", клиент платит {fmt_price(d['fee']) if d['fee'] else '0 ₽'}"
        else:
            cost = "💬 Стоимость доставки рассчитать и сообщить клиенту"
        pay = ("\n💳 Предоплата (скидка на товар " + f"{PREPAY_DISCOUNT_PERCENT:g}%)") if d.get("payment") == "prepay" \
            else ("\n💵 Оплата при получении (без скидки)" if d.get("payment") == "cod" else "")
        label = SHIPPING_MODES[d["mode"]] + (" (курьером до двери)" if d.get("cdek_type") == "courier" else "")
        return f"📦 {label}: {d.get('address') or '—'}{pp}\n{cost}{pay}"
    if d.get("mode") == "delivery":
        fee_txt = fmt_price(d["fee"]) if d.get("fee") else "бесплатно"
        line = f"🚚 Личная доставка ({fee_txt}): {d.get('address') or '—'}"
    else:
        line = f"📍 Самовывоз: {d.get('point') or '—'}"
    if d.get("asap", True):
        when = "⚡ Как можно скорее"
    else:
        try:
            day = datetime.strptime(d.get("date", ""), "%Y-%m-%d").strftime("%d.%m")
        except ValueError:
            day = d.get("date") or ""
        when = f"🕒 {day}" + (f" в {d['time']}" if d.get("time") else "")
    return line + "\n" + when


@app.route("/api/order", methods=["POST"])
@app.route("/api/orders", methods=["POST"])
@locked
def create_order():
    data = request.get_json(force=True, silent=True) or {}

    name = (data.get("name") or "").strip()
    phone = (data.get("phone") or "").strip()
    comment = (data.get("comment") or "").strip()
    items = data.get("items") or []

    name = name.lstrip("@").strip()
    if not re.fullmatch(r"[A-Za-z0-9_]{5,32}", name) or not phone:
        abort(400, description="Укажите Telegram-юзернейм и телефон")
    name = "@" + name
    if not isinstance(items, list) or not items:
        abort(400, description="Корзина пуста")
    for it in items:
        try:
            if not isinstance(it, dict) or int(it.get("qty") or 1) < 1:
                raise ValueError
        except (TypeError, ValueError):
            abort(400, description="Некорректное количество товара")

    delivery, delivery_err = parse_delivery(data.get("delivery"))
    if delivery_err:
        abort(400, description=delivery_err)

    subtotal = sum(int(i.get("price") or 0) * int(i.get("qty") or 1) for i in items)

    tg_user = data.get("tg_user") or {}
    try:
        customer_chat_id = int(tg_user.get("id")) if tg_user.get("id") else None
    except (TypeError, ValueError):
        customer_chat_id = None
    customer_username = (tg_user.get("username") or "").strip() or None

    promo_code_raw = (data.get("promo_code") or "").strip()
    promo = None
    discount = 0
    if promo_code_raw:
        promo = find_promo_by_code(promo_code_raw)
        promo_err = validate_promo_for_use(promo, subtotal, customer_chat_id)
        if promo_err:
            abort(400, description=promo_err)
        discount = compute_promo_discount(promo, subtotal)

    # --- баллы: проверяем до любых списаний ---
    goods_total = subtotal - discount                       # сумма корзины с учётом промокода
    if delivery["mode"] in SHIPPING_MODES:                  # цена зависит от стоимости товара после промокода
        q = ship_quote(delivery["mode"], delivery.get("pickup_point_id"), goods_total, delivery.get("payment"),
                       delivery.get("cdek_type"), delivery.get("address"))
        if q.get("known"):
            delivery["shipping_price"] = q["price"]
            delivery["cdek_markup"] = q.get("markup", 0)
            delivery["fee"] = q["fee"]
    if delivery["mode"] == "delivery":
        if goods_total < PERSONAL_DELIVERY_MIN:
            abort(400, description=f"Личная доставка доступна от {fmt_price(PERSONAL_DELIVERY_MIN)}")
        delivery["fee"] = delivery_fee_for(goods_total)     # бесплатно от FREE_DELIVERY_FROM
    points_to_spend = parse_points(data.get("points_to_spend"))
    if points_to_spend:
        if not customer_chat_id:
            abort(400, description="Оплата баллами доступна только при заказе из Telegram")
        try:
            balance = loyalty_get(customer_chat_id)["points_balance"]
        except Exception:
            log.exception("Не удалось прочитать баланс баллов")
            return jsonify({"error": "Не удалось проверить баланс баллов"}), 500
        if points_to_spend > balance:
            abort(400, description=f"Недостаточно баллов: на балансе {balance}")
        max_points = max_points_for(goods_total)
        if points_to_spend > max_points:
            abort(400, description=f"Баллами можно оплатить не больше {MAX_POINTS_PERCENT:g}% суммы заказа "
                                   f"(до {max_points} баллов)")

    points_discount = round(points_to_spend * POINT_VALUE, 2)      # скидка в рублях = баллы * 0,5
    prepay_discount = 0
    if delivery["mode"] in SHIPPING_MODES and delivery.get("payment") == "prepay":
        prepay_discount = round(goods_total * PREPAY_DISCOUNT_PERCENT / 100.0, 2)    # скидка на товар за предоплату
    total = round(goods_total - prepay_discount - points_discount + delivery["fee"], 2)   # к оплате рублями
    cashback = cashback_points(total) if customer_chat_id else 0       # баллы за оплаченные рубли

    # остатки только проверяем: списание — после того, как админ нажмёт «Принять»
    stock_err = check_stock(items)
    if stock_err:
        abort(400, description=stock_err)

    new_balance = None
    if customer_chat_id:
        try:
            # баллы к оплате резервируем сразу, кешбэк начислится при принятии заказа
            new_balance = loyalty_apply(customer_chat_id, points_to_spend, 0, 0, "Оплата баллами нового заказа")
        except ValueError:
            abort(400, description="Недостаточно баллов на балансе")
        except Exception:
            log.exception("Не удалось обновить баланс баллов")
            return jsonify({"error": "Не удалось списать баллы, попробуйте ещё раз"}), 500

    orders = load_orders()
    new_id = (max([o.get("id", 0) for o in orders], default=0) + 1)
    order = {
        "id": new_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "name": name,
        "phone": phone,
        "comment": comment,
        "items": items,
        "subtotal": subtotal,
        "discount": discount,
        "promo_code": promo.get("code") if promo else None,
        "delivery": delivery,
        "total": total,
        "customer_chat_id": customer_chat_id,
        "customer_username": customer_username,
        "status": "new",
        "stock_deducted": False,
        "cashback_credited": False,
        "goods_total": goods_total,
        "points_spent": points_to_spend,
        "points_discount": points_discount,
        "prepay_discount": prepay_discount,
        "cashback": cashback,
        "loyalty_applied": bool(customer_chat_id),
        "messages": [],
    }
    orders.append(order)
    save_orders(orders)

    if promo:
        promos = load_promos()
        for p in promos:
            if p.get("id") == promo.get("id"):
                p["used_count"] = int(p.get("used_count") or 0) + 1
        save_promos(promos)

    items_lines = "\n".join(
        f"· {i.get('name','—')} ({i.get('size') or '—'}) × {i.get('qty', 1)}"
        for i in items
    )
    # для менеджера — с категорией и серией, т.к. названия вкусов повторяются в разных линейках
    _by_id = {p.get("id"): p for p in load_products()}
    def _where(i):
        try:
            p = _by_id.get(int(i.get("id")))
        except (TypeError, ValueError):
            p = None
        return " → ".join(product_path(p)) if p else ""      # полный путь: Поды → Geek Vape → Aegis hero 5
    admin_items_lines = "\n".join(
        f"· {i.get('name','—')} ({i.get('size') or '—'}) × {i.get('qty', 1)}"
        + (f"\n   📁 {_where(i)}" if _where(i) else "")
        for i in items
    )

    delivery_block = delivery_text(delivery)
    if delivery["mode"] == "delivery":
        fee_line = f"Доставка: {fmt_price(delivery['fee']) if delivery['fee'] else 'бесплатно'}\n"
    elif delivery["mode"] in SHIPPING_MODES:
        fee_line = (f"Скидка за предоплату: −{fmt_price(prepay_discount)}\n" if prepay_discount else "")
        if delivery.get("shipping_price") is not None:
            fee_line += f"Доставка (клиенту): {fmt_price(delivery['fee']) if delivery['fee'] else 'бесплатно'}\n"
    else:
        fee_line = ""
    loyalty_line = (f"Оплачено баллами: {points_to_spend} б. ({fmt_price(points_discount)}) | "
                    f"Кешбэк после подтверждения: {cashback} б. ({fmt_price(cashback * POINT_VALUE)})\n")

    discount_line = ""
    if discount > 0:
        discount_line = (
            f"Сумма товаров: {fmt_price(subtotal)}\n"
            f"Промокод: {promo.get('code')} (−{fmt_price(discount)})\n"
        )

    if customer_chat_id:
        try:
            bot.send_message(
                customer_chat_id,
                "✅ Заказ оформлен!\n\n"
                f"Номер заказа: BB-{new_id}\n"
                f"{items_lines}\n\n"
                f"{delivery_block}\n\n"
                f"{discount_line}"
                f"{fee_line}"
                f"{loyalty_line}"
                f"Итого: {fmt_price(total)}\n\n"
                "Заказ в обработке. Менеджер свяжется с вами."
            )
        except Exception as e:
            log.warning("Не удалось отправить подтверждение покупателю: %s", e)

    admin_text = (
        f"🛒 Новый заказ BB-{new_id}\n\n"
        f"Клиент: {name}\n"
        f"Телефон: {phone}\n"
        + (f"Telegram-аккаунт: @{customer_username}\n" if customer_username and ("@" + customer_username).lower() != name.lower() else "")
        + f"\n{admin_items_lines}\n\n"
        f"{delivery_block}\n\n"
        f"{discount_line}"
        f"{fee_line}"
        f"{loyalty_line}"
        f"Итого: {fmt_price(total)}\n"
        + (f"\nКомментарий: {comment}\n" if comment else "")
        + "\nТовар спишется со склада после нажатия «Принять»."
    )
    kb = order_keyboard(new_id)
    for admin_id in ADMIN_CHAT_IDS:
        try:
            bot.send_message(admin_id, admin_text, reply_markup=kb)
        except Exception as e:
            log.warning("Не удалось уведомить администратора %s: %s", admin_id, e)

    return jsonify({"ok": True, "order_id": new_id, "total": total, "points_spent": points_to_spend,
                    "points_discount": points_discount, "cashback": cashback, "points_balance": new_balance}), 201


@app.route("/api/promo/check", methods=["POST"])
def check_promo():
    """Проверка промокода из корзины (до оформления заказа)."""
    data = request.get_json(force=True, silent=True) or {}
    code = (data.get("code") or "").strip()
    try:
        subtotal = int(float(data.get("subtotal") or 0))
    except (TypeError, ValueError):
        subtotal = 0
    tg_user = data.get("tg_user") or {}
    try:
        customer_chat_id = int(tg_user.get("id")) if tg_user.get("id") else None
    except (TypeError, ValueError):
        customer_chat_id = None
    if not code:
        abort(400, description="Введите промокод")

    promo = find_promo_by_code(code)
    err = validate_promo_for_use(promo, subtotal, customer_chat_id)
    if err:
        abort(400, description=err)

    discount = compute_promo_discount(promo, subtotal)
    return jsonify({
        "ok": True,
        "code": promo.get("code"),
        "type": promo.get("type"),
        "value": promo.get("value"),
        "discount": discount,
        "new_total": subtotal - discount,
    })


@app.route("/api/orders", methods=["GET"])
def customer_orders():
    """История заказов покупателя (по его Telegram ID)."""
    try:
        tg_id = int(request.args.get("tg_id", ""))
    except (TypeError, ValueError):
        abort(400, description="Некорректный tg_id")
    orders = load_orders()
    mine = [o for o in orders if o.get("customer_chat_id") == tg_id]
    mine.sort(key=lambda o: o.get("id", 0), reverse=True)
    return jsonify(mine)


@app.route("/api/orders/<int:oid>/cancel", methods=["POST"])
@locked
def customer_cancel_order(oid):
    """Покупатель отменяет свой заказ, если он ещё не взят в обработку."""
    data = request.get_json(force=True, silent=True) or {}
    try:
        tg_id = int(data.get("tg_id"))
    except (TypeError, ValueError):
        abort(400, description="Некорректный tg_id")

    orders = load_orders()
    order = next((o for o in orders if o.get("id") == oid), None)
    if not order:
        abort(404, description="Заказ не найден")
    if order.get("customer_chat_id") != tg_id:
        abort(403, description="Это не ваш заказ")
    if order.get("status") != "new":
        abort(400, description="Заказ уже обработан — отмена недоступна")

    err = apply_order_status(order, "cancelled")   # вернёт баллы, товар на склад (если был списан)
    if err:
        abort(400, description=err)
    save_orders(orders)

    for admin_id in ADMIN_CHAT_IDS:
        try:
            bot.send_message(admin_id, f"❌ Клиент отменил заказ BB-{oid}")
        except Exception as e:
            log.warning("Не удалось уведомить администратора %s: %s", admin_id, e)

    return jsonify(order)


@app.route("/api/question", methods=["POST"])
@locked
def create_question():
    data = request.get_json(force=True, silent=True) or {}

    question = (data.get("question") or "").strip()
    product_name = (data.get("product_name") or "").strip()
    try:
        product_id = int(data.get("product_id"))
    except (TypeError, ValueError):
        product_id = None

    if not question:
        abort(400, description="Введите вопрос")

    tg_user = data.get("tg_user") or {}
    try:
        customer_chat_id = int(tg_user.get("id")) if tg_user.get("id") else None
    except (TypeError, ValueError):
        customer_chat_id = None
    customer_username = (tg_user.get("username") or "").strip() or None

    questions = load_questions()
    new_id = (max([q.get("id", 0) for q in questions], default=0) + 1)
    entry = {
        "id": new_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "product_id": product_id,
        "product_name": product_name,
        "question": question,
        "customer_chat_id": customer_chat_id,
        "customer_username": customer_username,
        "status": "new",
        "messages": [],
    }
    questions.append(entry)
    save_questions(questions)

    if customer_chat_id:
        try:
            bot.send_message(
                customer_chat_id,
                "✅ Ваш вопрос отправлен администратору.\n\n"
                f"Товар: {product_name}\n"
                f"Вопрос: {question}\n\n"
                "Мы ответим вам в этом чате."
            )
        except Exception as e:
            log.warning("Не удалось отправить подтверждение по вопросу: %s", e)

    admin_text = (
        f"❓ Новый вопрос по товару «{product_name}»\n\n"
        + (f"От: @{customer_username}\n\n" if customer_username else "\n")
        + f"{question}\n\n"
        "Откройте панель администратора (вкладка «Вопросы»), чтобы ответить клиенту."
    )
    for admin_id in ADMIN_CHAT_IDS:
        try:
            bot.send_message(admin_id, admin_text)
        except Exception as e:
            log.warning("Не удалось уведомить администратора %s: %s", admin_id, e)

    return jsonify({"ok": True, "question_id": new_id}), 201


@app.route("/uploads/<path:filename>", methods=["GET"])
def uploaded_file(filename):
    # фото лежат в базе; имена — uuid, содержимое не меняется, кэшируем надолго
    with DocSession() as db:
        img = db.get(StoredImage, filename)
        if img is None:
            abort(404)
        resp = Response(img.data, mimetype=img.content_type)
    resp.headers["Cache-Control"] = "public, max-age=2592000, immutable"
    resp.set_etag(filename)
    return resp.make_conditional(request)


@app.route("/admin", methods=["GET"])
def admin_page():
    return send_from_directory(APP_DIR, "admin.html")


@app.route("/healthz", methods=["GET"])
def healthz():
    return {"status": "ok"}


# --- Admin API -------------------------------------------------------

@app.route("/api/admin/login", methods=["POST"])
def admin_login():
    require_admin()
    return jsonify({"ok": True})


@app.route("/api/admin/products", methods=["GET"])
def admin_get_products():
    require_admin()
    return jsonify(products_with_path(load_products()))


@app.route("/api/admin/products", methods=["POST"])
@locked
def admin_create_product():
    require_admin()
    data = request.get_json(force=True, silent=True) or {}
    items = load_products()
    new_id = (max([p.get("id", 0) for p in items], default=0) + 1)
    sizes_raw = data.get("sizes", "")
    sizes = [s.strip() for s in sizes_raw.split(",") if s.strip()] if isinstance(sizes_raw, str) else (sizes_raw or [])
    try:
        price = int(float(data.get("price") or 0))
    except (TypeError, ValueError):
        price = 0
    images = sanitize_images(data.get("images") if "images" in data else data.get("image"))
    product = {
        "id": new_id,
        "name": (data.get("name") or "").strip(),
        "category": "",
        "subcategory": "",
        "price": price,
        "old_price": sanitize_old_price(data.get("old_price")),
        "badge": sanitize_badge(data.get("badge")),
        "sizes": sizes or ["Стандарт"],
        "swatch": int(data.get("swatch") or 0) % 6,
        "desc": (data.get("desc") or "").strip(),
        "images": images,
        "image": images[0] if images else None,
        "stock": sanitize_stock(data.get("stock")),
    }
    fs = sanitize_flavor_stock(data.get("flavor_stock"), product["sizes"])
    if fs:
        product["flavor_stock"] = fs
        apply_flavor_stock(product)
    raw_path = data.get("path")
    if not isinstance(raw_path, list):
        raw_path = [data.get("category") or "", data.get("subcategory") or ""]
    apply_path(product, raw_path)
    items.append(product)
    save_products(items)
    sync_categories_with_products()
    return jsonify(product), 201


@app.route("/api/admin/products/<int:pid>", methods=["PUT"])
@locked
def admin_update_product(pid):
    require_admin()
    data = request.get_json(force=True, silent=True) or {}
    items = load_products()
    for p in items:
        if p.get("id") == pid:
            if "name" in data:
                p["name"] = (data.get("name") or "").strip()
            if isinstance(data.get("path"), list):
                apply_path(p, data["path"])
            elif "category" in data or "subcategory" in data:
                apply_path(p, [data.get("category", p.get("category")) or "",
                               data.get("subcategory", p.get("subcategory")) or ""])
            if "price" in data:
                try:
                    p["price"] = int(float(data.get("price") or 0))
                except (TypeError, ValueError):
                    pass
            if "old_price" in data:
                p["old_price"] = sanitize_old_price(data.get("old_price"))
            if "badge" in data:
                p["badge"] = sanitize_badge(data.get("badge"))
            if "sizes" in data:
                sizes_raw = data.get("sizes", "")
                p["sizes"] = [s.strip() for s in sizes_raw.split(",") if s.strip()] if isinstance(sizes_raw, str) else (sizes_raw or p["sizes"])
            if "stock" in data:
                p["stock"] = sanitize_stock(data.get("stock"))
            if "flavor_stock" in data:
                fs = sanitize_flavor_stock(data.get("flavor_stock"), p.get("sizes") or [])
                if fs:
                    p["flavor_stock"] = fs
                else:
                    p.pop("flavor_stock", None)
            apply_flavor_stock(p)      # сумма по вкусам -> общий остаток; убрали вкус — убрали и его остаток
            if "desc" in data:
                p["desc"] = (data.get("desc") or "").strip()
            if "swatch" in data:
                p["swatch"] = int(data.get("swatch") or 0) % 6
            old_imgs = list(p.get("images") or [])
            if "images" in data:
                images = sanitize_images(data.get("images"))
                p["images"] = images
                p["image"] = images[0] if images else None
            elif "image" in data:
                images = sanitize_images(data.get("image"))
                p["images"] = images
                p["image"] = images[0] if images else None
            save_products(items)
            sync_categories_with_products()
            purge_unused_images(set(old_imgs) - set(p.get("images") or []))
            return jsonify(p)
    abort(404, description="Товар не найден")


@app.route("/api/admin/products/<int:pid>", methods=["DELETE"])
@locked
def admin_delete_product(pid):
    require_admin()
    items = load_products()
    new_items = [p for p in items if p.get("id") != pid]
    if len(new_items) == len(items):
        abort(404, description="Товар не найден")
    removed = next((p for p in items if p.get("id") == pid), {})
    save_products(new_items)
    purge_unused_images(removed.get("images") or [])
    return jsonify({"ok": True})


@app.route("/api/menu", methods=["GET"])
def public_menu():
    cfg = load_menu()
    by_id = {c["id"]: c for c in load_categories()}
    items = []
    for it in cfg["items"]:
        if not it.get("visible", True):
            continue
        o = dict(it)
        if it["type"] == "category":
            o["paths"] = [cat_names_path(by_id, i) for i in o.pop("cat_ids", []) if i in by_id]
        items.append(o)
    resp = jsonify({"title": cfg.get("title"), "all_label": cfg.get("all_label"),
                    "show_points": cfg.get("show_points", True), "items": items,
                    "cat_order": cat_order_paths(load_categories())})
    resp.headers["Cache-Control"] = "public, max-age=30"
    return resp


@app.route("/api/admin/menu", methods=["GET"])
@locked
def admin_get_menu():
    require_admin()
    cfg = load_menu()
    cats = load_categories()
    by_id = {c["id"]: c for c in cats}
    prods = products_with_path(load_products())
    for it in cfg["items"]:
        if it["type"] == "category":
            paths = [cat_names_path(by_id, i) for i in it.get("cat_ids", []) if i in by_id]
            it["count"] = sum(1 for p in prods if any(_path_startswith(p["path"], pp) for pp in paths))
        elif it["type"] == "sale":
            it["count"] = sum(1 for p in prods if _is_sale(p))
    return jsonify(cfg)


@app.route("/api/admin/menu", methods=["PUT"])
@locked
def admin_save_menu():
    require_admin()
    data = request.get_json(force=True, silent=True) or {}
    cfg, err = sanitize_menu(data, sync_categories_with_products())
    if err:
        return jsonify({"error": err}), 400
    save_menu(cfg)
    return admin_get_menu()


# --- Пункты выдачи на карте ---------------------------------------------------
PP_SERVICES = ("fivepost", "cdek")


def _pp_clean(data, existing=None):
    """Проверяет данные пункта. Возвращает (пункт, ошибка)."""
    data = data if isinstance(data, dict) else {}
    src = dict(existing or {})
    src.update({k: data[k] for k in ("service", "name", "address", "lat", "lng") if k in data})
    service = str(src.get("service") or "").strip()
    name = str(src.get("name") or "").strip()[:120]
    address = str(src.get("address") or "").strip()[:250]
    if service not in PP_SERVICES:
        return None, "Выберите службу доставки"
    if not name:
        return None, "Введите название пункта"
    if len(address) < 5:
        return None, "Введите адрес пункта"
    try:
        lat, lng = float(src.get("lat")), float(src.get("lng"))
    except (TypeError, ValueError):
        return None, "Укажите координаты (нажмите «Найти на карте»)"
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        return None, "Некорректные координаты"
    return {"service": service, "name": name, "address": address,
            "lat": round(lat, 6), "lng": round(lng, 6)}, None


# --- 5Post: пункты выдачи из API ------------------------------------------------
# Ключ лежит ТОЛЬКО в переменных окружения сервера (Render → Environment), в код и в чат его не вставляем.
import time
import urllib.request
import urllib.parse
import urllib.error

FIVEPOST_API_KEY = (os.environ.get("FIVEPOST_API_KEY") or "").strip()
FIVEPOST_API_URL = (os.environ.get("FIVEPOST_API_URL") or "https://api-omni.x5.ru").strip().rstrip("/")
FP_META_KEY = "fivepost_points_v1"
FP_STATE = {"state": "idle", "error": None}           # idle | running | error
FP_CACHE = {"loaded": False, "points": [], "fetched_at": None, "idx": None}   # points: [id, name, address, lat, lng]
FP_LOCK = threading.Lock()
_FP_JWT = {"token": None, "exp": 0.0}


def _fp_http(method, url, data=None, headers=None, timeout=40):
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def fp_get_jwt(force=False):
    """JWT по api-key (живёт 1 час, держим в памяти ~50 минут)."""
    if not force and _FP_JWT["token"] and time.time() < _FP_JWT["exp"]:
        return _FP_JWT["token"]
    url = f"{FIVEPOST_API_URL}/jwt-generate-claims/rs256/1?apikey={urllib.parse.quote(FIVEPOST_API_KEY)}"
    body = urllib.parse.urlencode({"subject": "OpenAPI", "audience": "A122019!"}).encode()
    status, raw = _fp_http("POST", url, body, {"Content-Type": "application/x-www-form-urlencoded"})
    token = None
    try:
        token = (json.loads(raw.decode("utf-8", "replace")) or {}).get("jwt")
    except ValueError:
        pass
    if status != 200 or not token:
        snippet = raw.decode("utf-8", "replace")[:200].replace(FIVEPOST_API_KEY, "***")
        raise RuntimeError(f"Не удалось получить токен 5Post (HTTP {status}): {snippet}")
    _FP_JWT["token"], _FP_JWT["exp"] = token, time.time() + 50 * 60
    return token


def fp_parse_point(it):
    if not isinstance(it, dict) or it.get("extStatus") not in (None, "ACTIVE"):
        return None
    a = it.get("address") or {}
    try:
        lat, lng = float(a.get("lat")), float(a.get("lng"))
    except (TypeError, ValueError):
        return None
    if not lat or not lng or not it.get("id"):
        return None
    addr = str(it.get("fullAddress") or "").strip()
    if not addr:
        addr = ", ".join(x for x in (a.get("city"), a.get("street"), a.get("house")) if x)
    kind = "Постамат 5Post" if it.get("type") == "POSTAMAT" else "Пункт выдачи 5Post"
    m = re.search(r"«([^»]+)»", str(it.get("additional") or ""))
    store = m.group(1) if m else ""
    name = f"{kind} ({store})" if store else kind
    zone = None
    for r in (it.get("rate") or []):                     # тарифная зона пункта
        if isinstance(r, dict) and r.get("zone") is not None:
            zone = str(r["zone"])
            break
    city = str(a.get("city") or "").strip()
    return [str(it["id"]), name[:120], addr[:200], round(lat, 6), round(lng, 6), zone, city[:60]]


def fp_fetch_all():
    token = fp_get_jwt()
    out, page, total_pages, retried = [], 0, 1, False
    while page < total_pages and page < 200:
        body = json.dumps({"pageSize": 1000, "pageNumber": page}).encode()
        status, raw = _fp_http("POST", f"{FIVEPOST_API_URL}/api/v1/pickuppoints/query", body,
                               {"Content-Type": "application/json", "Authorization": f"Bearer {token}"}, timeout=60)
        if status == 401 and not retried:           # токен мог устареть
            token, retried = fp_get_jwt(force=True), True
            continue
        if status != 200:
            raise RuntimeError(f"5Post вернул HTTP {status}: {raw.decode('utf-8', 'replace')[:200]}")
        j = json.loads(raw.decode("utf-8"))
        total_pages = int(j.get("totalPages") or 1)
        for it in j.get("content") or []:
            p = fp_parse_point(it)
            if p:
                out.append(p)
        page += 1
    return out


def fp_load_cache():
    if FP_CACHE["loaded"]:
        return
    try:
        with DocSession() as db:
            row = db.get(Meta, FP_META_KEY)
            raw = row.value if row else None
        if raw:
            j = json.loads(raw)
            FP_CACHE["points"] = j.get("points") or []
            FP_CACHE["fetched_at"] = j.get("fetched_at")
    except Exception:
        log.exception("Не удалось прочитать пункты 5Post из базы")
    FP_CACHE["loaded"] = True


def fp_sync_worker():
    try:
        pts = fp_fetch_all()
        if not pts:
            raise RuntimeError("5Post вернул пустой список пунктов")
        stamp = datetime.now(timezone.utc).isoformat()
        with DocSession() as db:
            val = json.dumps({"fetched_at": stamp, "points": pts}, ensure_ascii=False, separators=(",", ":"))
            row = db.get(Meta, FP_META_KEY)
            if row:
                row.value = val
            else:
                db.add(Meta(key=FP_META_KEY, value=val))
            db.commit()
        FP_CACHE.update(points=pts, fetched_at=stamp, loaded=True, idx=None)
        FP_STATE.update(state="idle", error=None)
    except Exception as e:
        log.exception("Синхронизация пунктов 5Post не удалась")
        FP_STATE.update(state="error", error=str(e)[:300])


def fp_status():
    fp_load_cache()
    return {"configured": bool(FIVEPOST_API_KEY), "state": FP_STATE["state"], "error": FP_STATE["error"],
            "count": len(FP_CACHE["points"]), "fetched_at": FP_CACHE["fetched_at"]}


@app.route("/api/admin/fivepost/status", methods=["GET"])
def admin_fivepost_status():
    require_admin()
    return jsonify(fp_status())


@app.route("/api/admin/fivepost/sync", methods=["POST"])
def admin_fivepost_sync():
    """Запускает загрузку пунктов 5Post в фоне (их десятки тысяч — за один запрос не уложиться)."""
    require_admin()
    if not FIVEPOST_API_KEY:
        return jsonify({"error": "На сервере не задан FIVEPOST_API_KEY (Render → Environment)"}), 400
    with FP_LOCK:
        if FP_STATE["state"] != "running":
            FP_STATE.update(state="running", error=None)
            threading.Thread(target=fp_sync_worker, daemon=True).start()
    return jsonify(fp_status())


# --- Стоимость доставки 5Post (отправка физлицом, предоплата, посылка XS) ---------------
SHIP_CFG_KEY = "ship_cfg_v1"
SHIP_CFG_DEFAULT = {
    "free_below": 100,       # если итоговая цена доставки меньше этой суммы — считаем доставку бесплатной
    "free_value": 2000,      # заявленная стоимость до этой суммы на цену не влияет (страховка входит в тариф)
    "step_value": 1000,      # дальше за каждую (начатую) тысячу...
    "step_price": 10,        # ...добавляем столько рублей
    "default_price": None,   # цена для зон, которых нет в таблице (None — «рассчитает менеджер»)
    "zones": {},             # {"номер зоны": цена XS в рублях}
}


def load_ship_cfg():
    cfg = dict(SHIP_CFG_DEFAULT)
    try:
        with DocSession() as db:
            row = db.get(Meta, SHIP_CFG_KEY)
            raw = row.value if row else None
        if raw:
            j = json.loads(raw)
            if isinstance(j, dict):
                cfg.update({k: j[k] for k in SHIP_CFG_DEFAULT if k in j})
    except Exception:
        log.exception("Не удалось прочитать настройки доставки")
    return cfg


def _num(v, default=None, minimum=0.0):
    try:
        x = float(str(v).replace(",", ".").strip())
    except (TypeError, ValueError):
        return default
    return x if x >= minimum else default


def sanitize_ship_cfg(raw):
    raw = raw if isinstance(raw, dict) else {}
    cfg = dict(SHIP_CFG_DEFAULT)
    cfg["free_below"] = _num(raw.get("free_below"), SHIP_CFG_DEFAULT["free_below"])
    cfg["free_value"] = _num(raw.get("free_value"), SHIP_CFG_DEFAULT["free_value"])
    cfg["step_value"] = _num(raw.get("step_value"), SHIP_CFG_DEFAULT["step_value"], minimum=1.0)
    cfg["step_price"] = _num(raw.get("step_price"), SHIP_CFG_DEFAULT["step_price"])
    cfg["default_price"] = _num(raw.get("default_price"), None)
    zones = {}
    for k, v in (raw.get("zones") or {}).items():
        price = _num(v, None)
        if price is not None and re.fullmatch(r"[\w.-]{1,20}", str(k)):
            zones[str(k)] = price
    cfg["zones"] = zones
    return cfg


def fp_point_by_id(pid):
    fp_load_cache()
    if FP_CACHE.get("idx") is None:
        FP_CACHE["idx"] = {p[0]: p for p in FP_CACHE["points"]}
    return FP_CACHE["idx"].get(str(pid))


FP_COD_BASE = _env_float("FP_COD_BASE", 177)             # 5Post, оплата при получении (отправка юрлицом): база, ₽
FP_COD_PCT = _env_float("FP_COD_PCT", 2.65)               # …плюс % от стоимости заказа (0,5 страховка + 0,15 приём оплаты + 2 вывод средств)
FP_PACK = _env_float("FP_PACK", 10)                       # упаковка, ₽
FP_SMALL_ORDER = _env_float("FP_SMALL_ORDER", 449)        # заказ до этой суммы включительно…
FP_SMALL_DISCOUNT = _env_float("FP_SMALL_DISCOUNT", 50)   # …получает скидку на доставку не 100, а столько ₽


def fp_quote(point_id, value, pay=None):
    """5Post. Предоплата (отправка физлицом): тариф зоны (по умолчанию 94 ₽) + страховка: до free_value 0,
    дальше +step_price за каждую начатую тысячу. Оплата при получении (юрлицо): 177 ₽ + 2,65% от заказа.
    Затем скидка на доставку (100 ₽, для заказа до 449 ₽ — 50 ₽), не ниже 0, и упаковка."""
    p = fp_point_by_id(point_id)
    if not p:
        return {"known": False}                       # пункт без id (ручной) — цену назовёт менеджер
    cfg = load_ship_cfg()
    value = max(0.0, float(value or 0))
    if pay == "cod":
        raw = FP_COD_BASE + value * FP_COD_PCT / 100.0
    else:
        zone = str(p[5]) if len(p) > 5 and p[5] is not None else None
        base = cfg["zones"].get(zone) if zone is not None else None
        if base is None:
            base = cfg["default_price"] if cfg["default_price"] is not None else 94
        extra = 0.0
        if value > cfg["free_value"]:
            extra = math.ceil((value - cfg["free_value"]) / cfg["step_value"]) * cfg["step_price"]
        raw = base + extra
    discount = FP_SMALL_DISCOUNT if value <= FP_SMALL_ORDER else SHIP_DISCOUNT
    fee = int(math.ceil(max(0.0, raw - discount) + FP_PACK))
    return {"known": True, "free": fee == 0, "price": int(math.ceil(raw)), "discount": int(discount), "fee": fee,
            "kazan": "казан" in str(p[2] or "").lower()}


@app.route("/api/shipping_quote", methods=["GET"])
def public_shipping_quote():
    value = _num(request.args.get("value"), 0.0)
    mode = "cdek" if request.args.get("mode") == "cdek" else "fivepost"
    q = ship_quote(mode, request.args.get("point_id", ""), value, request.args.get("pay"),
                   request.args.get("kind", "pvz"), request.args.get("address", "")[:300])
    if q.get("known"):
        q.setdefault("fee", ship_client_fee(mode, q["price"]))
    return jsonify(q)


@app.route("/api/admin/shipping_config", methods=["GET"])
def admin_get_shipping_config():
    require_admin()
    fp_load_cache()
    seen = {}
    for p in FP_CACHE["points"]:
        if len(p) > 5 and p[5] is not None:
            z = seen.setdefault(p[5], {"zone": p[5], "count": 0, "cities": {}})
            z["count"] += 1
            if p[6:7] and p[6]:
                z["cities"][p[6]] = z["cities"].get(p[6], 0) + 1
    zones = []
    for z in seen.values():
        top = sorted(z["cities"].items(), key=lambda kv: -kv[1])[:6]
        zones.append({"zone": z["zone"], "count": z["count"], "cities": [c for c, _ in top]})
    zones.sort(key=lambda z: (len(z["zone"]), z["zone"]))
    return jsonify({"config": load_ship_cfg(), "zones_seen": zones})


@app.route("/api/admin/shipping_config", methods=["PUT"])
def admin_put_shipping_config():
    require_admin()
    cfg = sanitize_ship_cfg(request.get_json(force=True, silent=True) or {})
    with DocSession() as db:
        val = json.dumps(cfg, ensure_ascii=False)
        row = db.get(Meta, SHIP_CFG_KEY)
        if row:
            row.value = val
        else:
            db.add(Meta(key=SHIP_CFG_KEY, value=val))
        db.commit()
    return jsonify(cfg)


# --- Скидки на отправку (предоплата / доставка) ------------------------------------------
PREPAY_DISCOUNT_PERCENT = _env_float("PREPAY_DISCOUNT_PERCENT", 10)   # скидка на товар при предоплате
SHIP_DISCOUNT = _env_float("SHIP_DISCOUNT", 100)                      # скидка на доставку, ₽ (всегда)


def ship_fee_after_discount(price):
    return int(max(0, math.ceil(float(price)) - SHIP_DISCOUNT))


def ship_quote(mode, point_id, value, pay=None, kind="pvz", address=""):
    if mode == "cdek":
        return cdek_tariff_quote(kind, point_id, address, value, pay)
    return fp_quote(point_id, value, pay)


def ship_client_fee(mode, price):
    """Сколько доставки платит клиент. СДЭК: цена по сценарию уже итоговая; 5Post: минус скидка на доставку."""
    return int(math.ceil(price)) if mode == "cdek" else ship_fee_after_discount(price)   # для СДЭК обычно берётся q["fee"]


# --- СДЭК: пункты выдачи и расчёт доставки (API v2) ------------------------------------
# Ключи лежат ТОЛЬКО в переменных окружения сервера (Render → Environment): CDEK_CLIENT_ID, CDEK_CLIENT_SECRET.
CDEK_CLIENT_ID = (os.environ.get("CDEK_CLIENT_ID") or "").strip()
CDEK_CLIENT_SECRET = (os.environ.get("CDEK_CLIENT_SECRET") or "").strip()
CDEK_API_URL = (os.environ.get("CDEK_API_URL") or "https://api.cdek.ru").strip().rstrip("/")
CDEK_FROM_CODE = int(_env_float("CDEK_FROM_CODE", 424))                 # код города-отправителя (424 — Казань)
CDEK_TARIFF_PVZ = int(_env_float("CDEK_TARIFF_PVZ", 136))              # посылка склад-склад
CDEK_TARIFF_POSTAMAT = int(_env_float("CDEK_TARIFF_POSTAMAT", 368))    # посылка склад-постамат
CDEK_TARIFF_PREPAY = int(_env_float("CDEK_TARIFF_PREPAY", 0))          # 0 — по типу пункта; иначе свой тариф для предоплаты
CDEK_TARIFF_COD = int(_env_float("CDEK_TARIFF_COD", 0))                # то же для оплаты при получении
CDEK_PARCEL = {"weight": int(_env_float("CDEK_PARCEL_WEIGHT_G", 300)), "length": 20, "width": 15, "height": 10}
CDEK_META_KEY = "cdek_points_v1"
CDEK_STATE = {"state": "idle", "error": None}
CDEK_CACHE = {"loaded": False, "points": [], "fetched_at": None, "idx": None}   # [code, name, address, lat, lng, city_code, type]
CDEK_LOCK = threading.Lock()
_CDEK_TOKEN = {"token": None, "exp": 0.0}
_CDEK_QCACHE = {}


def cdek_get_token(force=False):
    if not force and _CDEK_TOKEN["token"] and time.time() < _CDEK_TOKEN["exp"]:
        return _CDEK_TOKEN["token"]
    body = urllib.parse.urlencode({"grant_type": "client_credentials", "client_id": CDEK_CLIENT_ID,
                                   "client_secret": CDEK_CLIENT_SECRET}).encode()
    status, raw = _fp_http("POST", f"{CDEK_API_URL}/v2/oauth/token", body,
                           {"Content-Type": "application/x-www-form-urlencoded"})
    try:
        j = json.loads(raw.decode("utf-8"))
    except Exception:
        j = {}
    token = j.get("access_token")
    if status != 200 or not token:
        snippet = raw.decode("utf-8", "replace")[:200].replace(CDEK_CLIENT_SECRET, "***")
        raise RuntimeError(f"СДЭК не выдал токен (HTTP {status}): {snippet}")
    _CDEK_TOKEN.update(token=token, exp=time.time() + max(60, int(j.get("expires_in") or 3600) - 120))
    return token


def _cdek_call(method, path, body=None, timeout=60):
    """Запрос к API СДЭК с одним автоматическим обновлением токена. Возвращает (status, raw, headers)."""
    for attempt in (0, 1):
        token = cdek_get_token(force=bool(attempt))
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(f"{CDEK_API_URL}{path}", data=data, method=method,
                                     headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, r.read(), r.headers
        except urllib.error.HTTPError as e:
            if e.code == 401 and not attempt:
                continue
            return e.code, e.read(), e.headers
    return 0, b"", {}


def cdek_parse_point(it):
    try:
        loc = it.get("location") or {}
        lat, lng = float(loc.get("latitude")), float(loc.get("longitude"))
        code = str(it["code"]).strip()
    except (TypeError, ValueError, KeyError):
        return None
    if not re.fullmatch(r"[A-Za-z0-9_-]{2,30}", code):
        return None
    ptype = str(it.get("type") or "PVZ").upper()
    addr = str(loc.get("address_full") or loc.get("address") or "").strip()
    name = str(it.get("name") or code).strip()
    if ptype == "POSTAMAT":
        name = "Постамат " + name
    return [code, name[:120], addr[:200], round(lat, 6), round(lng, 6), loc.get("city_code"), ptype]


def cdek_fetch_all():
    out, page, size = [], 0, 1000
    total_pages = 1
    while page < total_pages and page < 100:
        status, raw, hdr = _cdek_call("GET", f"/v2/deliverypoints?country_codes=RU&size={size}&page={page}")
        if status != 200:
            raise RuntimeError(f"СДЭК вернул HTTP {status}: {raw.decode('utf-8', 'replace')[:200]}")
        items = json.loads(raw.decode("utf-8"))
        try:
            total_pages = int(hdr.get("x-total-pages") or 0) or (page + 2 if len(items) >= size else page + 1)
        except (TypeError, ValueError):
            total_pages = page + 2 if len(items) >= size else page + 1
        for it in items or []:
            p = cdek_parse_point(it)
            if p:
                out.append(p)
        page += 1
    return out


def cdek_load_cache():
    if CDEK_CACHE["loaded"]:
        return
    try:
        with DocSession() as db:
            row = db.get(Meta, CDEK_META_KEY)
            raw = row.value if row else None
        if raw:
            j = json.loads(raw)
            CDEK_CACHE["points"] = j.get("points") or []
            CDEK_CACHE["fetched_at"] = j.get("fetched_at")
    except Exception:
        log.exception("Не удалось прочитать пункты СДЭК из базы")
    CDEK_CACHE["loaded"] = True


def cdek_sync_worker():
    try:
        pts = cdek_fetch_all()
        if not pts:
            raise RuntimeError("СДЭК вернул пустой список пунктов")
        stamp = datetime.now(timezone.utc).isoformat()
        with DocSession() as db:
            val = json.dumps({"fetched_at": stamp, "points": pts}, ensure_ascii=False, separators=(",", ":"))
            row = db.get(Meta, CDEK_META_KEY)
            if row:
                row.value = val
            else:
                db.add(Meta(key=CDEK_META_KEY, value=val))
            db.commit()
        CDEK_CACHE.update(points=pts, fetched_at=stamp, loaded=True, idx=None)
        CDEK_STATE.update(state="idle", error=None)
    except Exception as e:
        log.exception("Синхронизация пунктов СДЭК не удалась")
        CDEK_STATE.update(state="error", error=str(e)[:300])


def cdek_status():
    cdek_load_cache()
    return {"configured": bool(CDEK_CLIENT_ID and CDEK_CLIENT_SECRET), "state": CDEK_STATE["state"],
            "error": CDEK_STATE["error"], "count": len(CDEK_CACHE["points"]), "fetched_at": CDEK_CACHE["fetched_at"]}


def cdek_point_by_code(code):
    cdek_load_cache()
    if CDEK_CACHE.get("idx") is None:
        CDEK_CACHE["idx"] = {p[0]: p for p in CDEK_CACHE["points"]}
    return CDEK_CACHE["idx"].get(str(code))


# Тарифы СДЭК по Казани (все числа можно менять переменными окружения в Render)
CDEK_PVZ_PREPAY_BASE = _env_float("CDEK_PVZ_PREPAY_BASE", 94)         # ПВЗ, предоплата (отправка физлицом), ₽
CDEK_PVZ_COD_BASE = _env_float("CDEK_PVZ_COD_BASE", 94)               # ПВЗ, оплата при получении, ₽
CDEK_COURIER_PREPAY_BASE = _env_float("CDEK_COURIER_PREPAY_BASE", 335)  # курьер, предоплата, ₽
CDEK_COURIER_COD_BASE = _env_float("CDEK_COURIER_COD_BASE", 335)      # курьер, оплата при получении, ₽
CDEK_PREPAY_PCT = _env_float("CDEK_PREPAY_PCT", 0.7)                   # предоплата: страховка, % от стоимости товара
CDEK_COD_PCT = _env_float("CDEK_COD_PCT", 3.7)                          # оплата при получении: 0,7 страховка + 3 комиссия, % от товара


def cdek_tariff_quote(kind, point_code, address, value, pay):
    """Сценарии СДЭК по Казани: ровно база + % от стоимости товара (без скидок и упаковки).
    Другие города — known=False: цену считает менеджер."""
    kind = "courier" if kind == "courier" else "pvz"
    if kind == "pvz":
        p = cdek_point_by_code(point_code) if point_code else None
        in_kazan = (p[5] == CDEK_FROM_CODE) if p else ("казан" in str(address or "").lower())
    else:
        in_kazan = "казан" in str(address or "").lower()
    if not in_kazan:
        out = {"known": False}                         # цену назовёт менеджер, но срок покажем по калькулятору СДЭК
        if kind == "pvz" and point_code and CDEK_CLIENT_ID and CDEK_CLIENT_SECRET:
            api = cdek_quote(point_code, pay)
            if api.get("known"):
                out.update(days_min=api.get("days_min"), days_max=api.get("days_max"))
        return out
    value = max(0.0, float(value or 0))
    if pay == "prepay":      # ровно: база + % от стоимости товара (без доп. скидок и упаковки)
        base = CDEK_COURIER_PREPAY_BASE if kind == "courier" else CDEK_PVZ_PREPAY_BASE
        price = int(math.ceil(base + value * CDEK_PREPAY_PCT / 100.0))
        return {"known": True, "free": False, "price": price, "markup": 0, "fee": price,
                "kazan": True, "days_min": 1, "days_max": 1}
    base = CDEK_COURIER_COD_BASE if kind == "courier" else CDEK_PVZ_COD_BASE
    price = int(math.ceil(base + value * CDEK_COD_PCT / 100.0))
    return {"known": True, "free": False, "price": price, "markup": 0, "fee": price,
            "kazan": True, "days_min": 1, "days_max": 1}


def cdek_quote(code, pay=None):
    """Цена доставки СДЭК до пункта по калькулятору API (до скидки на доставку)."""
    if not (CDEK_CLIENT_ID and CDEK_CLIENT_SECRET):
        return {"known": False}
    p = cdek_point_by_code(code)
    if not p or not p[5]:
        return {"known": False}
    tariff = (CDEK_TARIFF_PREPAY if pay == "prepay" else CDEK_TARIFF_COD if pay == "cod" else 0) \
        or (CDEK_TARIFF_POSTAMAT if p[6] == "POSTAMAT" else CDEK_TARIFF_PVZ)
    key = (p[0], tariff)
    hit = _CDEK_QCACHE.get(key)
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    try:
        status, raw, _h = _cdek_call("POST", "/v2/calculator/tariff", {
            "tariff_code": tariff, "from_location": {"code": CDEK_FROM_CODE},
            "to_location": {"code": int(p[5])}, "packages": [dict(CDEK_PARCEL)]}, timeout=20)
        j = json.loads(raw.decode("utf-8"))
        if status != 200 or j.get("total_sum") is None:
            log.warning("СДЭК калькулятор: HTTP %s %s", status, raw.decode("utf-8", "replace")[:300])
            return {"known": False}
        q = {"known": True, "free": False, "price": int(math.ceil(float(j["total_sum"]))),
             "days_min": j.get("period_min"), "days_max": j.get("period_max")}
    except Exception:
        log.exception("Не удалось рассчитать доставку СДЭК")
        return {"known": False}
    _CDEK_QCACHE[key] = (time.time(), q)
    return q


@app.route("/api/admin/cdek/status", methods=["GET"])
def admin_cdek_status():
    require_admin()
    return jsonify(cdek_status())


@app.route("/api/admin/cdek/sync", methods=["POST"])
def admin_cdek_sync():
    require_admin()
    if not (CDEK_CLIENT_ID and CDEK_CLIENT_SECRET):
        return jsonify({"error": "На сервере не заданы CDEK_CLIENT_ID и CDEK_CLIENT_SECRET (Render → Environment)"}), 400
    with CDEK_LOCK:
        if CDEK_STATE["state"] != "running":
            CDEK_STATE.update(state="running", error=None)
            threading.Thread(target=cdek_sync_worker, daemon=True).start()
    return jsonify(cdek_status())


PP_LIMIT = 400


@app.route("/api/pickup_points", methods=["GET"])
def public_pickup_points():
    """Пункты для карты. С параметрами south/west/north/east отдаёт только видимую область
    (не больше PP_LIMIT ближайших к центру)."""
    service = request.args.get("service", "")
    pts = [[f"m{p['id']}", p["name"], p["address"], p["lat"], p["lng"], p["service"]]
           for p in load_pickup_points() if not service or p["service"] == service]
    if service in ("", "fivepost") and request.args.get("south") is not None:
        fp_load_cache()
        pts += [p + ["fivepost"] for p in FP_CACHE["points"]]
    if service in ("", "cdek") and request.args.get("south") is not None:
        cdek_load_cache()
        pts += [[p[0], p[1], p[2], p[3], p[4], "cdek"] for p in CDEK_CACHE["points"]]
    total = len(pts)
    truncated = False
    try:
        south, west = float(request.args["south"]), float(request.args["west"])
        north, east = float(request.args["north"]), float(request.args["east"])
    except (KeyError, ValueError):
        south = None
    if south is not None:
        pts = [p for p in pts if south <= p[3] <= north and west <= p[4] <= east]
        if len(pts) > PP_LIMIT:
            cy, cx = (south + north) / 2, (west + east) / 2
            pts.sort(key=lambda p: (p[3] - cy) ** 2 + (p[4] - cx) ** 2)
            pts, truncated = pts[:PP_LIMIT], True
    resp = jsonify({"total": total, "truncated": truncated,
                    "points": [{"id": p[0], "name": p[1], "address": p[2], "lat": p[3], "lng": p[4], "service": p[5]}
                               for p in pts]})
    resp.headers["Cache-Control"] = "public, max-age=30"
    return resp


@app.route("/api/admin/pickup_points", methods=["GET"])
@locked
def admin_get_pickup_points():
    require_admin()
    return jsonify(sorted(load_pickup_points(), key=lambda p: (p.get("service", ""), p.get("name", "").casefold())))


@app.route("/api/admin/pickup_points", methods=["POST"])
@locked
def admin_create_pickup_point():
    require_admin()
    data = request.get_json(force=True, silent=True) or {}
    items = data.get("points") if isinstance(data.get("points"), list) else [data]     # одиночный пункт или список
    pts = load_pickup_points()
    next_id = max([p["id"] for p in pts], default=0) + 1
    created = []
    for raw in items[:500]:
        clean, err = _pp_clean(raw)
        if err:
            return jsonify({"error": err}), 400
        if any(p["service"] == clean["service"] and p["address"].casefold() == clean["address"].casefold() for p in pts):
            continue                                     # дубль адреса у той же службы — пропускаем
        clean["id"] = next_id
        next_id += 1
        pts.append(clean)
        created.append(clean)
    save_pickup_points(pts)
    return jsonify(created[0] if len(items) == 1 and created else {"created": len(created)}), 201


@app.route("/api/admin/pickup_points/<int:pid>", methods=["PUT"])
@locked
def admin_update_pickup_point(pid):
    require_admin()
    pts = load_pickup_points()
    cur = next((p for p in pts if p["id"] == pid), None)
    if not cur:
        abort(404, description="Пункт не найден")
    clean, err = _pp_clean(request.get_json(force=True, silent=True) or {}, existing=cur)
    if err:
        return jsonify({"error": err}), 400
    cur.update(clean)
    save_pickup_points(pts)
    return jsonify(cur)


@app.route("/api/admin/pickup_points/<int:pid>", methods=["DELETE"])
@locked
def admin_delete_pickup_point(pid):
    require_admin()
    pts = load_pickup_points()
    if not any(p["id"] == pid for p in pts):
        abort(404, description="Пункт не найден")
    save_pickup_points([p for p in pts if p["id"] != pid])
    return jsonify({"ok": True})



@app.route("/api/admin/categories", methods=["GET"])
@locked
def admin_get_categories():
    require_admin()
    cats = sync_categories_with_products()
    prods = products_with_path(load_products())
    by_id = {c["id"]: c for c in cats}
    out = []
    for c in sorted(cats, key=lambda x: x["id"]):
        path = cat_names_path(by_id, c["id"])
        out.append({"id": c["id"], "name": c["name"], "parent_id": c.get("parent_id"),
                    "pos": c.get("pos"), "depth": len(path) - 1,
                    "products": sum(1 for p in prods if _path_startswith(p["path"], path))})
    return jsonify(out)


@app.route("/api/admin/categories/<int:cid>/move", methods=["POST"])
@locked
def admin_move_category(cid):
    """Сдвигает категорию на одну позицию выше (dir=-1) или ниже (dir=1) среди «соседей»."""
    require_admin()
    data = request.get_json(force=True, silent=True) or {}
    step = -1 if data.get("dir") in (-1, "-1", "up") else 1
    cats = sync_categories_with_products()
    cat = next((c for c in cats if c["id"] == cid), None)
    if not cat:
        abort(404, description="Категория не найдена")
    sibs = sorted((c for c in cats if c.get("parent_id") == cat.get("parent_id")), key=cat_sort_key)
    i = next(k for k, c in enumerate(sibs) if c["id"] == cid)
    j = i + step
    if 0 <= j < len(sibs):
        sibs[i], sibs[j] = sibs[j], sibs[i]
    for k, c in enumerate(sibs):          # фиксируем порядок всех «соседей»
        c["pos"] = k
    save_categories(cats)
    return admin_get_categories()


def _check_cat_input(cats, name, parent_id, self_id=None):
    """Возвращает текст ошибки или None."""
    if not name:
        return "Введите название категории"
    by_id = {c["id"]: c for c in cats}
    if parent_id is not None:
        if parent_id not in by_id:
            return "Родительская категория не найдена"
        if self_id is not None and (parent_id == self_id or parent_id in cat_descendants(cats, self_id)):
            return "Нельзя переместить категорию внутрь самой себя"
        if len(cat_names_path(by_id, parent_id)) >= MAX_CAT_DEPTH:
            return f"Максимальная вложенность — {MAX_CAT_DEPTH} уровней"
    for c in cats:
        if c["id"] != self_id and c.get("parent_id") == parent_id and c["name"].casefold() == name.casefold():
            return "На этом уровне уже есть категория с таким названием"
    return None


def _parse_parent(raw):
    if raw in (None, "", 0, "0"):
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return -1


@app.route("/api/admin/categories", methods=["POST"])
@locked
def admin_create_category():
    require_admin()
    data = request.get_json(force=True, silent=True) or {}
    cats = sync_categories_with_products()
    name = _clean_cat_name(data.get("name"))
    parent_id = _parse_parent(data.get("parent_id"))
    err = _check_cat_input(cats, name, parent_id)
    if err:
        return jsonify({"error": err}), 400
    cat = {"id": max([c["id"] for c in cats], default=0) + 1, "name": name, "parent_id": parent_id}
    cats.append(cat)
    save_categories(cats)
    return jsonify(cat), 201


@app.route("/api/admin/categories/<int:cid>", methods=["PUT"])
@locked
def admin_update_category(cid):
    require_admin()
    data = request.get_json(force=True, silent=True) or {}
    cats = sync_categories_with_products()
    cat = next((c for c in cats if c["id"] == cid), None)
    if not cat:
        abort(404, description="Категория не найдена")
    by_id = {c["id"]: c for c in cats}
    old_path = cat_names_path(by_id, cid)
    name = _clean_cat_name(data["name"]) if "name" in data else cat["name"]
    parent_id = _parse_parent(data["parent_id"]) if "parent_id" in data else cat.get("parent_id")
    err = _check_cat_input(cats, name, parent_id, self_id=cid)
    if err:
        return jsonify({"error": err}), 400
    # глубина поддерева не должна выйти за лимит при переносе
    sub_depth = max([len(cat_names_path(by_id, d)) for d in cat_descendants(cats, cid)] + [len(old_path)]) - len(old_path)
    parent_depth = len(cat_names_path(by_id, parent_id)) if parent_id is not None else 0
    if parent_depth + 1 + sub_depth > MAX_CAT_DEPTH:
        return jsonify({"error": f"Максимальная вложенность — {MAX_CAT_DEPTH} уровней"}), 400
    cat["name"], cat["parent_id"] = name, parent_id
    new_path = cat_names_path({c["id"]: c for c in cats}, cid)
    save_categories(cats)
    if new_path != old_path:
        prods = load_products()
        for p in prods:
            pp = product_path(p)
            if _path_startswith(pp, old_path):
                apply_path(p, new_path + pp[len(old_path):])
        save_products(prods)
    return jsonify(cat)


@app.route("/api/admin/categories/<int:cid>", methods=["DELETE"])
@locked
def admin_delete_category(cid):
    require_admin()
    cats = sync_categories_with_products()
    cat = next((c for c in cats if c["id"] == cid), None)
    if not cat:
        abort(404, description="Категория не найдена")
    if any(c.get("parent_id") == cid for c in cats):
        return jsonify({"error": "Сначала удалите или переместите вложенные категории"}), 400
    path = cat_names_path({c["id"]: c for c in cats}, cid)
    n = sum(1 for p in load_products() if _path_startswith(product_path(p), path))
    if n:
        return jsonify({"error": f"В категории есть товары ({n} шт.) — сначала перенесите или удалите их"}), 400
    save_categories([c for c in cats if c["id"] != cid])
    return jsonify({"ok": True})


@app.route("/api/admin/upload", methods=["POST"])
def admin_upload():
    require_admin()
    file = request.files.get("file")
    if not file or not file.filename:
        abort(400, description="Файл не передан")
    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in ALLOWED_IMAGE_EXT:
        abort(400, description="Недопустимый формат файла")
    data, content_type, ext = prepare_image(file.read(), ext)
    filename = f"{uuid.uuid4().hex}{ext}"
    with DocSession() as db:
        try:
            db.add(StoredImage(filename=filename, content_type=content_type, data=data))
            db.commit()
        except Exception:
            db.rollback()
            log.exception("Не удалось сохранить фото в базе")
            return jsonify({"error": "Не удалось сохранить фото"}), 500
    return jsonify({"url": f"/uploads/{filename}"}), 201


@app.route("/api/admin/promos", methods=["GET"])
def admin_get_promos():
    require_admin()
    promos = load_promos()
    promos.sort(key=lambda p: p.get("id", 0), reverse=True)
    return jsonify(promos)


@app.route("/api/admin/promos", methods=["POST"])
@locked
def admin_create_promo():
    require_admin()
    data = request.get_json(force=True, silent=True) or {}

    code = (data.get("code") or "").strip().upper()
    if not code:
        abort(400, description="Укажите код промокода")

    promo_type = (data.get("type") or "").strip().lower()
    if promo_type not in ALLOWED_PROMO_TYPES:
        abort(400, description="Некорректный тип скидки")

    try:
        value = float(data.get("value"))
    except (TypeError, ValueError):
        abort(400, description="Укажите значение скидки")
    if value <= 0:
        abort(400, description="Значение скидки должно быть больше нуля")
    if promo_type == "percent" and value > 100:
        abort(400, description="Скидка в процентах не может быть больше 100")

    promos = load_promos()
    if any(p.get("code") == code for p in promos):
        abort(400, description="Такой промокод уже существует")

    new_id = (max([p.get("id", 0) for p in promos], default=0) + 1)
    promo = {
        "id": new_id,
        "code": code,
        "type": promo_type,
        "value": value,
        "active": bool(data.get("active", True)),
        "max_uses": sanitize_positive_int(data.get("max_uses")),
        "used_count": 0,
        "min_total": sanitize_positive_int(data.get("min_total")),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    promos.append(promo)
    save_promos(promos)
    return jsonify(promo), 201


@app.route("/api/admin/promos/<int:pid>", methods=["PUT"])
@locked
def admin_update_promo(pid):
    require_admin()
    data = request.get_json(force=True, silent=True) or {}
    promos = load_promos()
    for p in promos:
        if p.get("id") == pid:
            if "code" in data:
                code = (data.get("code") or "").strip().upper()
                if not code:
                    abort(400, description="Укажите код промокода")
                if any(o.get("code") == code and o.get("id") != pid for o in promos):
                    abort(400, description="Такой промокод уже существует")
                p["code"] = code
            if "type" in data:
                promo_type = (data.get("type") or "").strip().lower()
                if promo_type not in ALLOWED_PROMO_TYPES:
                    abort(400, description="Некорректный тип скидки")
                p["type"] = promo_type
            if "value" in data:
                try:
                    value = float(data.get("value"))
                except (TypeError, ValueError):
                    abort(400, description="Укажите значение скидки")
                if value <= 0:
                    abort(400, description="Значение скидки должно быть больше нуля")
                if p.get("type") == "percent" and value > 100:
                    abort(400, description="Скидка в процентах не может быть больше 100")
                p["value"] = value
            if "active" in data:
                p["active"] = bool(data.get("active"))
            if "max_uses" in data:
                p["max_uses"] = sanitize_positive_int(data.get("max_uses"))
            if "min_total" in data:
                p["min_total"] = sanitize_positive_int(data.get("min_total"))
            save_promos(promos)
            return jsonify(p)
    abort(404, description="Промокод не найден")


@app.route("/api/admin/promos/<int:pid>", methods=["DELETE"])
@locked
def admin_delete_promo(pid):
    require_admin()
    promos = load_promos()
    new_promos = [p for p in promos if p.get("id") != pid]
    if len(new_promos) == len(promos):
        abort(404, description="Промокод не найден")
    save_promos(new_promos)
    return jsonify({"ok": True})


@app.route("/api/admin/orders", methods=["GET"])
def admin_get_orders():
    require_admin()
    orders = load_orders()
    orders.sort(key=lambda o: o.get("id", 0), reverse=True)
    return jsonify(orders)


@app.route("/api/admin/orders/<int:oid>/status", methods=["PUT"])
@locked
def admin_update_order_status(oid):
    require_admin()
    data = request.get_json(force=True, silent=True) or {}
    status = (data.get("status") or "").strip()
    if status not in ALL_STATUSES:
        abort(400, description="Некорректный статус")
    orders = load_orders()
    for o in orders:
        if o.get("id") == oid:
            err = apply_order_status(o, status)   # склад и баллы следуют за статусом
            if err:
                abort(400, description=err)
            save_orders(orders)
            return jsonify(o)
    abort(404, description="Заказ не найден")


@app.route("/api/admin/orders/<int:oid>/message", methods=["POST"])
@locked
def admin_message_customer(oid):
    require_admin()
    data = request.get_json(force=True, silent=True) or {}
    text = (data.get("text") or "").strip()
    if not text:
        abort(400, description="Введите текст сообщения")

    orders = load_orders()
    order = next((o for o in orders if o.get("id") == oid), None)
    if not order:
        abort(404, description="Заказ не найден")

    chat_id = order.get("customer_chat_id")
    if not chat_id:
        abort(400, description="У этого заказа нет чата с покупателем в Telegram")

    try:
        bot.send_message(
            chat_id,
            f"💬 Сообщение от Борис Бритва Шоп по заказу BB-{oid}:\n\n{text}"
        )
    except Exception as e:
        abort(400, description=f"Не удалось отправить сообщение: {e}")

    order.setdefault("messages", []).append({
        "text": text,
        "at": datetime.now(timezone.utc).isoformat(),
    })
    if order.get("status") == "new":
        order["status"] = "contacted"
    save_orders(orders)
    return jsonify(order)


# --- Управление баллами покупателей (админка) -----------------------------

def _loyalty_customers():
    """Покупатели с балансом + данные из их заказов (имя, @username, резерв баллов)."""
    with DocSession() as db:
        rows = [(u.telegram_id, int(u.points_balance or 0), float(u.total_spent or 0), u.created_at)
                for u in db.query(LoyaltyUser).all()]
    info = {}
    for o in sorted(load_orders(), key=lambda x: x.get("id", 0)):
        tg = o.get("customer_chat_id")
        if not tg:
            continue
        d = info.setdefault(tg, {"orders": 0, "reserved": 0, "name": "", "username": "", "phone": "", "last_order": None})
        d["orders"] += 1
        d["name"] = o.get("name") or d["name"]
        d["username"] = o.get("customer_username") or d["username"]
        d["phone"] = o.get("phone") or d["phone"]
        d["last_order"] = o.get("created_at") or d["last_order"]
        if o.get("status") in PENDING_STATUSES and o.get("loyalty_applied"):
            d["reserved"] += int(o.get("points_spent") or 0)
    out = []
    for tg, bal, spent, created in rows:
        d = info.get(tg, {})
        if not bal and not d:        # открыл магазин, но баллов и заказов нет — не показываем
            continue
        out.append({
            "telegram_id": tg, "points_balance": bal, "total_spent": round(spent, 2),
            "name": d.get("name", ""), "username": d.get("username", ""), "phone": d.get("phone", ""),
            "orders": d.get("orders", 0), "reserved": d.get("reserved", 0),
            "last_order": d.get("last_order"),
        })
    out.sort(key=lambda c: (-c["points_balance"], -c["orders"]))
    return out


@app.route("/api/admin/loyalty", methods=["GET"])
def admin_get_loyalty():
    require_admin()
    customers = _loyalty_customers()
    return jsonify({
        "customers": customers,
        "point_value": POINT_VALUE,
        "total_points": sum(c["points_balance"] for c in customers),
        "with_points": sum(1 for c in customers if c["points_balance"] > 0),
    })


@app.route("/api/admin/loyalty/<int:tg_id>/history", methods=["GET"])
def admin_loyalty_history(tg_id):
    require_admin()
    with DocSession() as db:
        rows = (db.query(LoyaltyLog).filter(LoyaltyLog.telegram_id == tg_id)
                .order_by(LoyaltyLog.id.desc()).limit(60).all())
        return jsonify([{
            "id": r.id, "delta": r.delta, "balance_after": r.balance_after, "kind": r.kind,
            "note": r.note or "", "at": r.created_at.isoformat() if r.created_at else None,
        } for r in rows])


@app.route("/api/admin/loyalty/<int:tg_id>/adjust", methods=["POST"])
def admin_loyalty_adjust(tg_id):
    """Начислить / списать / установить / обнулить баллы покупателя."""
    require_admin()
    data = request.get_json(force=True, silent=True) or {}
    action = (data.get("action") or "").strip()
    if action not in ("add", "subtract", "set", "reset"):
        abort(400, description="Некорректное действие")
    note = (data.get("note") or "").strip()[:200]

    amount = 0
    if action != "reset":
        try:
            amount = int(float(data.get("amount")))
        except (TypeError, ValueError):
            abort(400, description="Укажите количество баллов целым числом")
        if amount < 0 or (amount == 0 and action != "set"):
            abort(400, description="Количество баллов должно быть больше нуля")
        if amount > MAX_ADMIN_POINTS:
            abort(400, description="Слишком большое значение")

    try:
        old, new = loyalty_admin_adjust(tg_id, action, amount, note or "Корректировка администратором")
    except Exception:
        log.exception("Не удалось изменить баланс баллов")
        return jsonify({"error": "Не удалось изменить баланс, попробуйте ещё раз"}), 500

    delta = new - old
    notified = False
    if delta and data.get("notify"):
        if delta > 0:
            text = f"🎁 Вам начислено {delta} б. Баланс: {new} б."
        else:
            text = f"ℹ️ С вашего баланса списано {-delta} б. Баланс: {new} б."
        if note:
            text += f"\nПричина: {note}"
        try:
            bot.send_message(tg_id, text)
            notified = True
        except Exception as e:
            log.warning("Не удалось уведомить покупателя %s: %s", tg_id, e)

    return jsonify({"ok": True, "telegram_id": tg_id, "old_balance": old, "points_balance": new,
                    "delta": delta, "notified": notified})


@app.route("/api/admin/questions", methods=["GET"])
def admin_get_questions():
    require_admin()
    questions = load_questions()
    questions.sort(key=lambda q: q.get("id", 0), reverse=True)
    return jsonify(questions)


@app.route("/api/admin/questions/<int:qid>/message", methods=["POST"])
@locked
def admin_message_question(qid):
    require_admin()
    data = request.get_json(force=True, silent=True) or {}
    text = (data.get("text") or "").strip()
    if not text:
        abort(400, description="Введите текст ответа")

    questions = load_questions()
    q = next((x for x in questions if x.get("id") == qid), None)
    if not q:
        abort(404, description="Вопрос не найден")

    chat_id = q.get("customer_chat_id")
    if not chat_id:
        abort(400, description="У этого вопроса нет чата с покупателем в Telegram")

    try:
        bot.send_message(
            chat_id,
            f"💬 Ответ от Борис Бритва Шоп по товару «{q.get('product_name','')}»:\n\n{text}"
        )
    except Exception as e:
        abort(400, description=f"Не удалось отправить ответ: {e}")

    q.setdefault("messages", []).append({
        "text": text,
        "at": datetime.now(timezone.utc).isoformat(),
    })
    q["status"] = "answered"
    save_questions(questions)
    return jsonify(q)


@app.route(f"/webhook/{BOT_TOKEN}", methods=["POST"])
def webhook():
    if request.headers.get("content-type") != "application/json":
        abort(403)
    update = telebot.types.Update.de_json(request.get_data().decode("utf-8"))
    bot.process_new_updates([update])
    return "OK", 200


@app.errorhandler(400)
@app.errorhandler(401)
@app.errorhandler(403)
@app.errorhandler(404)
def handle_api_errors(err):
    if request.path.startswith("/api/"):
        return jsonify({"error": getattr(err, "description", str(err))}), err.code
    return err


def setup_webhook():
    if not BASE_URL:
        log.warning("WEBHOOK_URL / RENDER_EXTERNAL_URL не заданы — вебхук не установлен.")
        return
    url = f"{BASE_URL}/webhook/{BOT_TOKEN}"
    bot.remove_webhook()
    bot.set_webhook(url=url, allowed_updates=["message", "callback_query"])
    log.info("Webhook установлен: %s", url)


setup_webhook()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
