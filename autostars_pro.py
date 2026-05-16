"""
AutoStars Pro — FunPay автовыдача Telegram Stars через FragmentAPI (v1.fragmentapi.com).

Что делает бот:
  - Слушает заказы FunPay, парсит описание (например: "13 звёзд, @biznesvoLoda")
  - Покупает звёзды через FragmentAPI: search recipient -> create order -> ждём webhook
  - Дублирует чаты с покупателями в TG, обрабатывает !админ, авто-приветствие
  - Автоподнятие лотов в расписании FunPay
  - TON-страж: если баланс кошелька < порога, снимает лоты со звёздами с активности
  - Меню в TG: Статистика, Личный кабинет, Уведомления, Баланс TON, Автосообщения, Управление

Запуск:
  python -m venv venv && source venv/bin/activate
  pip install -r requirements.txt
  cp .env.example .env  (заполнить значения)
  python autostars_pro.py
  # написать /start TG-боту
"""
import os
import re
import json
import html
import asyncio
import logging
import aiohttp
from datetime import datetime
from typing import Any, Dict, List, Optional, Callable, Awaitable, Tuple

from dotenv import load_dotenv
from FunPayAPI import Account

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    Message, CallbackQuery,
    ReplyKeyboardMarkup, KeyboardButton,
    InlineKeyboardMarkup, InlineKeyboardButton,
)


logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
log = logging.getLogger("autostars")
logging.getLogger("aiogram").setLevel(logging.WARNING)
logging.getLogger("aiohttp").setLevel(logging.WARNING)


# ============================================================================
# .env
# ============================================================================
ENV_EXAMPLE = """# === FunPay ===
# golden_key cookie с funpay.com (DevTools -> Application -> Cookies)
FUNPAY_AUTH_TOKEN=

# === Telegram-бот управления ===
TELEGRAM_BOT_TOKEN=
ADMIN_ID=

# === FragmentAPI (https://api.fragment-api.com) ===
# API ключ из их dashboard
FRAGMENT_API_KEY=
# Номер телефона привязанного TG-аккаунта (в формате +79...)
FRAGMENT_PHONE=
# 24 слова мнемоники TON-кошелька через пробел
FRAGMENT_MNEMONICS=
# Версия кошелька (обычно V4R2)
FRAGMENT_WALLET_VERSION=V4R2
# Файл кэша JWT-токена (можно не трогать)
FRAGMENT_TOKEN_CACHE=fragment_token.json
# Таймаут запроса покупки (секунды)
FRAGMENT_ORDER_TIMEOUT_SEC=120

# === TON-страж (опционально) ===
# Адрес TON-кошелька (тот что у Fragment'а). Если задан — бот проверяет баланс.
# Можно также задать через бота (кнопка в Личном кабинете)
TON_WALLET_ADDRESS=
TON_MIN_BALANCE=1.1
TON_CHECK_INTERVAL_SEC=120
TONAPI_KEY=
TON_PROTECTED_KEYWORDS=звезд,stars,Telegram Stars

# === Поведение ===
ADMIN_TRIGGER=!админ
AUTO_RAISE_ENABLED=1
AUTO_RAISE_FALLBACK_INTERVAL_SEC=14400
ORDER_CHECK_INTERVAL_SEC=30
REQUEST_TIMEOUT_SEC=15

# === Файлы состояния ===
SETTINGS_PATH=settings.json
DB_PATH=db.json
"""


def _env_bool(key: str, default: bool = False) -> bool:
    v = os.getenv(key, "").strip().lower()
    if v in ("1", "true", "yes", "y", "on"): return True
    if v in ("0", "false", "no", "n", "off"): return False
    return default


def _env_int(key: str, default: int) -> int:
    v = os.getenv(key, "").strip()
    try: return int(v) if v else default
    except ValueError: return default


def _env_float(key: str, default: float) -> float:
    v = os.getenv(key, "").strip()
    try: return float(v) if v else default
    except ValueError: return default


def _env_list(key: str, default: List[str]) -> List[str]:
    v = os.getenv(key, "").strip()
    if not v: return default
    return [x.strip() for x in v.split(",") if x.strip()]


def load_env():
    if not os.path.exists(".env"):
        if not os.path.exists(".env.example"):
            with open(".env.example", "w", encoding="utf-8") as f:
                f.write(ENV_EXAMPLE)
        print("❌ Файл .env не найден. Создан .env.example, скопируй и заполни:\n"
              "    cp .env.example .env && nano .env")
        exit(1)
    load_dotenv()


class Config:
    def __init__(self):
        # FunPay
        self.fp_golden_key = os.getenv("FUNPAY_AUTH_TOKEN", "").strip()

        # TG-бот
        self.tg_bot_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        admin_id = os.getenv("ADMIN_ID", "").strip()
        self.admin_tg_id: Optional[int] = int(admin_id) if admin_id.isdigit() else None

        # FragmentAPI (api.fragment-api.com)
        self.fragment_api_key = os.getenv("FRAGMENT_API_KEY", "").strip()
        self.fragment_phone = os.getenv("FRAGMENT_PHONE", "").strip()
        self.fragment_mnemonics = os.getenv("FRAGMENT_MNEMONICS", "").strip()
        self.fragment_wallet_version = os.getenv("FRAGMENT_WALLET_VERSION", "V4R2").strip().upper()
        self.fragment_token_cache = os.getenv("FRAGMENT_TOKEN_CACHE", "fragment_token.json").strip()
        self.fragment_order_timeout = _env_int("FRAGMENT_ORDER_TIMEOUT_SEC", 120)

        # TON
        self.ton_wallet_address = os.getenv("TON_WALLET_ADDRESS", "").strip()
        self.ton_min_balance = _env_float("TON_MIN_BALANCE", 1.1)
        self.ton_check_interval_sec = _env_int("TON_CHECK_INTERVAL_SEC", 120)
        self.tonapi_key = os.getenv("TONAPI_KEY", "").strip()
        self.ton_protected_keywords = _env_list("TON_PROTECTED_KEYWORDS", ["звезд", "stars", "Telegram Stars"])

        # Поведение
        self.admin_trigger = os.getenv("ADMIN_TRIGGER", "!админ").strip().lower()
        self.auto_raise_enabled = _env_bool("AUTO_RAISE_ENABLED", True)
        self.auto_raise_fallback_interval_sec = _env_int("AUTO_RAISE_FALLBACK_INTERVAL_SEC", 14400)
        self.order_check_interval_sec = _env_int("ORDER_CHECK_INTERVAL_SEC", 30)
        self.request_timeout_sec = _env_int("REQUEST_TIMEOUT_SEC", 15)

        # Файлы
        self.settings_path = os.getenv("SETTINGS_PATH", "settings.json").strip()
        self.db_path = os.getenv("DB_PATH", "db.json").strip()

    def validate(self) -> List[str]:
        errors = []
        if not self.fp_golden_key: errors.append("FUNPAY_AUTH_TOKEN не задан")
        if not self.tg_bot_token: errors.append("TELEGRAM_BOT_TOKEN не задан")
        if not self.fragment_api_key: errors.append("FRAGMENT_API_KEY не задан")
        if not self.fragment_phone: errors.append("FRAGMENT_PHONE не задан (+79...)")
        if not self.fragment_mnemonics:
            errors.append("FRAGMENT_MNEMONICS не задан (24 слова через пробел)")
        elif len(self.fragment_mnemonics.split()) != 24:
            errors.append(
                f"FRAGMENT_MNEMONICS должен быть 24 слова, "
                f"найдено {len(self.fragment_mnemonics.split())}"
            )
        return errors

    def update_admin_in_env(self, tid: int):
        try:
            lines = []
            updated = False
            if os.path.exists(".env"):
                with open(".env", "r", encoding="utf-8") as f:
                    for line in f:
                        if line.lstrip().startswith("ADMIN_ID="):
                            lines.append(f"ADMIN_ID={tid}\n")
                            updated = True
                        else:
                            lines.append(line)
            if not updated:
                if lines and not lines[-1].endswith("\n"):
                    lines.append("\n")
                lines.append(f"ADMIN_ID={tid}\n")
            with open(".env", "w", encoding="utf-8") as f:
                f.writelines(lines)
        except Exception as e:
            log.warning(f"failed to persist ADMIN_ID: {e}")

    def update_ton_address_in_env(self, addr: str):
        try:
            lines = []
            updated = False
            if os.path.exists(".env"):
                with open(".env", "r", encoding="utf-8") as f:
                    for line in f:
                        if line.lstrip().startswith("TON_WALLET_ADDRESS="):
                            lines.append(f"TON_WALLET_ADDRESS={addr}\n")
                            updated = True
                        else:
                            lines.append(line)
            if not updated:
                if lines and not lines[-1].endswith("\n"):
                    lines.append("\n")
                lines.append(f"TON_WALLET_ADDRESS={addr}\n")
            with open(".env", "w", encoding="utf-8") as f:
                f.writelines(lines)
        except Exception as e:
            log.warning(f"failed to persist TON_WALLET_ADDRESS: {e}")


# ============================================================================
# STORAGE
# ============================================================================
DEFAULT_SETTINGS = {
    "welcome_message": "Здравствуйте! Спасибо что обратились в наш магазин. Опишите ваш заказ — отвечу в ближайшее время.",
    "after_complete_message": "Благодарим за покупку! Будем рады видеть вас снова. Если всё устроило — оставьте, пожалуйста, отзыв ⭐",
    "review_reply_message": "Благодарю за покупку <3",

    "notify_errors": True,
    "notify_user_messages": True,
    "notify_sales": True,
    "notify_admin_calls": True,
    "notify_low_balance": True,
    "notify_new_reviews": True,

    "feature_auto_buy_stars": True,
    "feature_auto_raise": True,
    "feature_auto_welcome": True,
    "feature_auto_after_complete": True,
    "feature_auto_review_reply": True,
    "feature_ton_guard": True,

    "lots_deactivated_by_guard": False,
    "deactivated_lot_ids": [],

    "stats": {"total_sales": 0, "total_stars_sold": 0, "total_errors": 0, "total_lifts": 0},
}


class Storage:
    def __init__(self, settings_path: str, db_path: str):
        self.settings_path = settings_path
        self.db_path = db_path
        self._slock = asyncio.Lock()
        self._dlock = asyncio.Lock()
        self._scache: Optional[Dict[str, Any]] = None

    async def load_settings(self) -> Dict[str, Any]:
        async with self._slock:
            if self._scache is not None:
                return self._scache
            if not os.path.exists(self.settings_path):
                self._scache = dict(DEFAULT_SETTINGS)
                self._scache["stats"] = dict(DEFAULT_SETTINGS["stats"])
                await self._save_unlocked(self._scache)
                return self._scache
            try:
                with open(self.settings_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                data = {}
            merged = dict(DEFAULT_SETTINGS)
            merged["stats"] = dict(DEFAULT_SETTINGS["stats"])
            merged.update(data)
            stats = dict(DEFAULT_SETTINGS["stats"])
            stats.update(data.get("stats", {}) or {})
            merged["stats"] = stats
            self._scache = merged
            await self._save_unlocked(merged)
            return merged

    async def save_settings(self, settings: Dict[str, Any]):
        async with self._slock:
            self._scache = settings
            await self._save_unlocked(settings)

    async def _save_unlocked(self, settings: Dict[str, Any]):
        tmp = self.settings_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(settings, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.settings_path)

    async def update(self, **kwargs) -> Dict[str, Any]:
        s = await self.load_settings()
        s.update(kwargs)
        await self.save_settings(s)
        return s

    async def toggle(self, key: str) -> bool:
        s = await self.load_settings()
        new_val = not bool(s.get(key, False))
        s[key] = new_val
        await self.save_settings(s)
        return new_val

    async def bump_stat(self, key: str, by: int = 1):
        s = await self.load_settings()
        s["stats"][key] = s["stats"].get(key, 0) + by
        await self.save_settings(s)

    async def load_db(self) -> Dict[str, Any]:
        async with self._dlock:
            if not os.path.exists(self.db_path):
                return {
                    "processed_orders": [], "known_chats": [], "welcomed_chats": [],
                    "completed_thanked": [], "review_replied": [], "payment_history": [],
                }
            try:
                with open(self.db_path, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                return {
                    "processed_orders": [], "known_chats": [], "welcomed_chats": [],
                    "completed_thanked": [], "review_replied": [], "payment_history": [],
                }

    async def save_db(self, db: Dict[str, Any]):
        async with self._dlock:
            tmp = self.db_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(db, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.db_path)

    async def db_add_to_list(self, list_key: str, value):
        db = await self.load_db()
        lst = db.setdefault(list_key, [])
        if value not in lst:
            lst.append(value)
            if len(lst) > 5000:
                db[list_key] = lst[-5000:]
            await self.save_db(db)

    async def db_in_list(self, list_key: str, value) -> bool:
        db = await self.load_db()
        return value in db.get(list_key, [])


# ============================================================================
# ORDER PARSER
# ============================================================================
def parse_order(description: str) -> Tuple[Optional[str], Optional[int]]:
    """
    Извлекает (username, stars_quantity) из описания заказа FunPay.

    Примеры:
      "Telegram, Звёзды, 13 звёзд, Подарком, @biznesvoLoda."  -> ("biznesvoLoda", 13)
      "Telegram, Звёзды, 100 звёзд, Анонимно, @user."         -> ("user", 100)
      "Telegram, Stars, 200 stars, @durov"                    -> ("durov", 200)
    """
    if not description:
        return None, None

    qty = None
    for p in [r"(\d+)\s*зв[её]зд", r"(\d+)\s*stars?", r"(\d+)\s*★", r"(\d+)\s*шт"]:
        m = re.search(p, description, re.IGNORECASE)
        if m:
            qty = int(m.group(1))
            break

    blacklist = {
        "telegram", "stars", "звезды", "звёзды", "звезд", "звёзд",
        "подарком", "анонимно", "покупатель", "заказ", "order",
    }

    usernames = re.findall(r"@([A-Za-z][A-Za-z0-9_]{3,31})", description)
    username = None
    for u in reversed(usernames):
        if u.lower() not in blacklist:
            username = u
            break

    if not username:
        parts = [p.strip().rstrip(".,!? ").lstrip("@") for p in description.split(",")]
        for p in reversed(parts):
            if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", p) and p.lower() not in blacklist:
                username = p
                break

    return username, qty


# ============================================================================
# FRAGMENT API CLIENT (https://api.fragment-api.com/v1)
# ============================================================================
class FragmentAPIError(Exception):
    pass


class FragmentAPI:
    """
    Клиент для api.fragment-api.com.

    Flow:
      1. authenticate() — POST /auth/authenticate/ с api_key + phone + mnemonics
         Получаем JWT-токен, сохраняем в fragment_token.json для переиспользования.
      2. buy_stars() — POST /order/stars/ с JWT в заголовке. Sync: один запрос,
         либо успех, либо ошибка. Никакого polling.
    """
    BASE_URL = "https://api.fragment-api.com/v1"

    def __init__(self, api_key: str, phone: str, mnemonics: str,
                 wallet_version: str = "V4R2",
                 token_cache_path: str = "fragment_token.json",
                 timeout_sec: int = 120):
        self.api_key = api_key
        self.phone = phone
        self.mnemonics = [w for w in mnemonics.strip().split() if w]
        self.wallet_version = wallet_version
        self.token_cache_path = token_cache_path
        self.timeout_sec = timeout_sec
        self._token: Optional[str] = None
        self._auth_lock = asyncio.Lock()
        # backoff: если auth упал, не пытаемся снова сразу
        self._last_auth_failure_at: float = 0.0
        self._auth_backoff_sec: int = 60

    def _load_cached_token(self) -> Optional[str]:
        if os.path.exists(self.token_cache_path):
            try:
                with open(self.token_cache_path, "r", encoding="utf-8") as f:
                    return json.load(f).get("token")
            except Exception:
                pass
        return None

    def _save_cached_token(self, token: str):
        try:
            with open(self.token_cache_path, "w", encoding="utf-8") as f:
                json.dump({"token": token}, f)
        except Exception as e:
            log.warning(f"[fragment] cant save token cache: {e}")

    async def _authenticate(self) -> str:
        """POST /auth/authenticate/ → JWT token.
        Используем синхронный requests через executor — у aiohttp проблемы с этим API."""
        if len(self.mnemonics) != 24:
            raise FragmentAPIError(
                f"FRAGMENT_MNEMONICS должно быть 24 слова, найдено {len(self.mnemonics)}"
            )
        url = f"{self.BASE_URL}/auth/authenticate/"
        payload = {
            "api_key": self.api_key,
            "phone_number": self.phone,
            "mnemonics": self.mnemonics,
            "version": self.wallet_version,
        }

        # Diagnostic dump (masked)
        def _mask(s, keep=4):
            s = str(s)
            if len(s) <= keep * 2:
                return "*" * len(s)
            return s[:keep] + "***" + s[-keep:]

        log.info(
            f"[fragment] AUTH payload diag:\n"
            f"  url={url}\n"
            f"  api_key={_mask(self.api_key)} (len={len(self.api_key)})\n"
            f"  phone_number={_mask(self.phone, 3)!r} (len={len(self.phone)})\n"
            f"  mnemonics=[{len(self.mnemonics)} words], "
            f"first={self.mnemonics[0][:3]}***, last={self.mnemonics[-1][:3]}***\n"
            f"  version={self.wallet_version!r}"
        )

        loop = asyncio.get_event_loop()

        def _sync_post():
            import requests as _rq
            try:
                r = _rq.post(url, json=payload, timeout=120)
                return r.status_code, r.text
            except Exception as e:
                return None, f"ConnectionError: {e}"

        status, txt = await loop.run_in_executor(None, _sync_post)

        # ВАЖНО: не логируем тело целиком — там JWT-токен, секрет
        log.info(f"[fragment] AUTH response: HTTP {status}, body length={len(txt) if txt else 0}")

        if status is None:
            raise FragmentAPIError(f"connection error: {txt[:200]}")

        try:
            data = json.loads(txt)
        except Exception:
            raise FragmentAPIError(f"auth bad json [{status}]: {txt[:300]}")
        if status != 200:
            err = data.get("error") or data.get("message") or data.get("non_field_errors") or txt[:200]
            raise FragmentAPIError(f"auth failed [{status}]: {err}")
        token = data.get("token")
        if not token:
            raise FragmentAPIError(f"auth ok но нет token в ответе")
        log.info("[fragment] auth response ok, token received")
        return token

    async def ensure_token(self) -> str:
        async with self._auth_lock:
            if self._token:
                return self._token
            cached = self._load_cached_token()
            if cached:
                self._token = cached
                return cached

            # backoff: если последний auth упал недавно — не пытаемся снова
            import time as _t
            now = _t.time()
            if self._last_auth_failure_at > 0:
                elapsed = now - self._last_auth_failure_at
                if elapsed < self._auth_backoff_sec:
                    wait_left = int(self._auth_backoff_sec - elapsed)
                    raise FragmentAPIError(
                        f"Auth failed недавно, жду {wait_left}с до следующей попытки. "
                        f"Проверь FRAGMENT_PHONE/MNEMONICS или dashboard fragment-api.com"
                    )

            log.info("[fragment] authenticating...")
            try:
                token = await self._authenticate()
            except Exception as e:
                self._last_auth_failure_at = now
                self._auth_backoff_sec = min(self._auth_backoff_sec * 2, 1800)
                raise
            self._token = token
            self._save_cached_token(token)
            self._last_auth_failure_at = 0.0
            self._auth_backoff_sec = 60
            log.info("[fragment] auth ok, token cached")
            return token

    async def _invalidate_token(self):
        """Удалить кэш токена — нужно если получили 401."""
        async with self._auth_lock:
            self._token = None
            try:
                if os.path.exists(self.token_cache_path):
                    os.remove(self.token_cache_path)
            except Exception:
                pass

    async def _call(self, endpoint: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        """POST {BASE_URL}{endpoint} с JWT. Авто-перелогин при 401.
        Тоже синхронный requests через executor — для надёжности."""
        token = await self.ensure_token()
        url = f"{self.BASE_URL}{endpoint}"
        loop = asyncio.get_event_loop()
        timeout_sec = self.timeout_sec

        def _do_post(jwt):
            import requests as _rq
            try:
                r = _rq.post(
                    url,
                    json=payload,
                    headers={
                        "Authorization": f"JWT {jwt}",
                        "Content-Type": "application/json",
                    },
                    timeout=timeout_sec,
                )
                return r.status_code, r.text
            except Exception as e:
                return None, f"ConnectionError: {e}"

        status, txt = await loop.run_in_executor(None, _do_post, token)
        if status is None:
            raise FragmentAPIError(f"connection error: {txt[:200]}")

        # 401 → токен мёртв, перелогиниваемся и пробуем ещё раз
        if status == 401:
            log.info("[fragment] 401, re-authenticating...")
            await self._invalidate_token()
            new_token = await self.ensure_token()
            status, txt = await loop.run_in_executor(None, _do_post, new_token)
            if status is None:
                raise FragmentAPIError(f"connection error: {txt[:200]}")
        return self._parse_response(status, txt)

    @staticmethod
    def _parse_response(status: int, txt: str) -> Dict[str, Any]:
        try:
            data = json.loads(txt) if txt else {}
        except Exception:
            if status == 200:
                # API иногда возвращает обычный текст вместо JSON
                return {"_raw": txt}
            raise FragmentAPIError(f"bad JSON [{status}]: {txt[:300]}")
        if status not in (200, 201):
            err = (
                (data.get("error") if isinstance(data, dict) else None)
                or (data.get("message") if isinstance(data, dict) else None)
                or (data.get("detail") if isinstance(data, dict) else None)
                or txt[:300]
            )
            raise FragmentAPIError(f"HTTP {status}: {err}")
        return data if isinstance(data, dict) else {"_raw": data}

    async def buy_stars(self, username: str, quantity: int) -> Dict[str, Any]:
        """POST /order/stars/ — синхронно, один запрос."""
        username = username.lstrip("@").strip()
        if not username:
            raise FragmentAPIError("empty username")
        if quantity < 1:
            raise FragmentAPIError(f"invalid quantity: {quantity}")

        log.info(f"[fragment] buy {quantity} stars for @{username}")
        payload = {
            "username": username,
            "quantity": quantity,
            "show_sender": "false",
        }
        result = await self._call("/order/stars/", payload)
        # Возможные поля: tx_hash / hash / transaction / order_id
        tx_hash = (
            result.get("tx_hash")
            or result.get("hash")
            or result.get("transaction")
            or result.get("order_id")
            or "ok"
        )
        log.info(f"[fragment] stars sent, tx={tx_hash}")
        return {
            "success": True,
            "tx_hash": str(tx_hash)[:120],
            "username": username,
            "quantity": quantity,
            "order_id": result.get("order_id", ""),
            "raw": result,
        }


# ============================================================================
# TON WALLET (баланс)
# ============================================================================
class TonWallet:
    NANO = 1_000_000_000

    def __init__(self, api_key: str = ""):
        self.api_key = api_key.strip()

    async def get_balance(self, address: str) -> Optional[float]:
        if not address: return None
        for fn in (self._tonapi, self._toncenter):
            try:
                v = await fn(address.strip())
                if v is not None: return v
            except Exception as e:
                log.debug(f"TON {fn.__name__}: {e}")
        return None

    async def _tonapi(self, address: str) -> Optional[float]:
        url = f"https://tonapi.io/v2/accounts/{address}"
        headers = {"Accept": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        timeout = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(timeout=timeout) as s:
            async with s.get(url, headers=headers) as r:
                if r.status != 200: raise RuntimeError(f"HTTP {r.status}")
                data = await r.json()
                return int(data.get("balance", 0)) / self.NANO

    async def _toncenter(self, address: str) -> Optional[float]:
        url = "https://toncenter.com/api/v2/getAddressBalance"
        timeout = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(timeout=timeout) as s:
            async with s.get(url, params={"address": address}) as r:
                if r.status != 200: raise RuntimeError(f"HTTP {r.status}")
                data = await r.json()
                if not data.get("ok"): raise RuntimeError(data.get("error"))
                return int(data["result"]) / self.NANO


# ============================================================================
# FUNPAY HELPERS
# ============================================================================
async def fp_send_message(account, chat_id, text: str) -> bool:
    loop = asyncio.get_event_loop()
    def _s():
        try:
            account.send_message(chat_id, text)
            return True
        except Exception as e:
            log.warning(f"[fp-send] {e}")
            return False
    return await loop.run_in_executor(None, _s)


async def fp_get_order(account, order_id: str):
    loop = asyncio.get_event_loop()
    def _s():
        try: return account.get_order(order_id)
        except Exception as e:
            log.warning(f"[fp-get-order] {e}")
            return None
    return await loop.run_in_executor(None, _s)


async def fp_send_review_reply(account, order_id: str, text: str) -> bool:
    loop = asyncio.get_event_loop()
    def _s():
        for name in ("send_review", "reply_review", "send_review_reply"):
            if not hasattr(account, name): continue
            method = getattr(account, name)
            for args in ((order_id, text, 5), (order_id, text), (order_id, 5, text)):
                try:
                    method(*args); return True
                except TypeError: continue
                except Exception as e:
                    log.warning(f"[review-reply] {name}{args}: {e}")
                    break
        return False
    return await loop.run_in_executor(None, _s)


async def fp_try_raise_all(account) -> int:
    loop = asyncio.get_event_loop()
    def _s():
        wait_times = []
        try:
            user = account.get_user(account.id)
            categories = []
            for attr in ("get_sorted_lots", "get_lots", "lots"):
                if hasattr(user, attr):
                    val = getattr(user, attr)
                    if callable(val):
                        try: val = val(2)
                        except TypeError:
                            try: val = val()
                            except: val = None
                    if val: categories = val; break
        except Exception as e:
            log.warning(f"[raise] {e}")
            return 4 * 3600

        seen = set()
        for lot in (categories if isinstance(categories, list) else []):
            sub = getattr(lot, "subcategory", None)
            if not sub: continue
            sub_id = getattr(sub, "id", None) or getattr(sub, "subcategory_id", None)
            cat = getattr(sub, "category", None)
            cat_id = getattr(cat, "id", None) if cat else None
            if sub_id and (cat_id, sub_id) not in seen:
                seen.add((cat_id, sub_id))

        for cat_id, sub_id in seen:
            try:
                if hasattr(account, "raise_lots"):
                    res = account.raise_lots(cat_id, sub_id) if cat_id else account.raise_lots(sub_id)
                elif hasattr(account, "raise_lot"):
                    res = account.raise_lot(cat_id, sub_id) if cat_id else account.raise_lot(sub_id)
                else: continue
                if isinstance(res, (int, float)): wait_times.append(int(res))
                elif isinstance(res, dict):
                    w = res.get("wait") or res.get("seconds")
                    if isinstance(w, (int, float)): wait_times.append(int(w))
            except Exception as e:
                msg = str(e)
                m = re.search(r"(\d+):(\d+):(\d+)", msg)
                if m:
                    h, mn, s = map(int, m.groups())
                    wait_times.append(h*3600 + mn*60 + s)
                else:
                    m2 = re.search(r"(\d+)\s*(сек|мин|час)", msg, re.IGNORECASE)
                    if m2:
                        n = int(m2.group(1)); unit = m2.group(2).lower()
                        mul = 1 if "сек" in unit else (60 if "мин" in unit else 3600)
                        wait_times.append(n * mul)
        return max(wait_times) if wait_times else 4 * 3600
    return await loop.run_in_executor(None, _s)


async def fp_deactivate_lots(account, keywords: List[str]) -> List[int]:
    loop = asyncio.get_event_loop()
    def _s():
        deactivated = []
        try:
            user = account.get_user(account.id)
            lots = []
            for attr in ("get_lots", "lots"):
                if hasattr(user, attr):
                    val = getattr(user, attr)
                    if callable(val):
                        try: val = val()
                        except: val = None
                    if val: lots = val; break
            kw_lower = [k.lower() for k in keywords]
            for lot in lots:
                title = (getattr(lot, "title", "") or getattr(lot, "description", "") or "").lower()
                if not any(k in title for k in kw_lower): continue
                lot_id = getattr(lot, "id", None)
                if not lot_id: continue
                try:
                    if hasattr(account, "get_lot_fields"):
                        fields = account.get_lot_fields(lot_id)
                        if hasattr(fields, "active"): fields.active = False
                        elif isinstance(fields, dict): fields["active"] = 0
                        if hasattr(account, "save_lot"):
                            account.save_lot(fields); deactivated.append(lot_id)
                except Exception as e:
                    log.warning(f"[deactivate] lot {lot_id}: {e}")
        except Exception as e:
            log.warning(f"[deactivate] {e}")
        return deactivated
    return await loop.run_in_executor(None, _s)


async def fp_activate_lots(account, lot_ids: List[int]) -> int:
    loop = asyncio.get_event_loop()
    def _s():
        ok = 0
        for lot_id in lot_ids:
            try:
                if hasattr(account, "get_lot_fields"):
                    fields = account.get_lot_fields(lot_id)
                    if hasattr(fields, "active"): fields.active = True
                    elif isinstance(fields, dict): fields["active"] = 1
                    if hasattr(account, "save_lot"):
                        account.save_lot(fields); ok += 1
            except Exception as e:
                log.warning(f"[activate] {lot_id}: {e}")
        return ok
    return await loop.run_in_executor(None, _s)


# ============================================================================
# TG BOT
# ============================================================================
def _check(val: bool) -> str:
    return "✅" if val else "❌"


class ReplyStates(StatesGroup):
    waiting_reply = State()
    waiting_welcome = State()
    waiting_after_complete = State()
    waiting_review_reply = State()
    waiting_ton_address = State()


class TgBotApp:
    def __init__(
        self, bot_token: str, storage: Storage,
        get_admin_id: Callable[[], Optional[int]],
        set_admin_id: Callable[[int], Awaitable[None]],
        send_funpay_message_cb: Callable[[int, str], Awaitable[bool]],
        get_ton_balance_cb: Callable[[], Awaitable[Optional[float]]],
        get_ton_address_cb: Callable[[], str],
        set_ton_address_cb: Callable[[str], Awaitable[None]],
        activate_lots_cb: Callable[[], Awaitable[int]],
    ):
        self.bot = Bot(token=bot_token)
        self.dp = Dispatcher(storage=MemoryStorage())
        self.storage = storage
        self.get_admin_id = get_admin_id
        self.set_admin_id = set_admin_id
        self.send_funpay_message_cb = send_funpay_message_cb
        self.get_ton_balance_cb = get_ton_balance_cb
        self.get_ton_address_cb = get_ton_address_cb
        self.set_ton_address_cb = set_ton_address_cb
        self.activate_lots_cb = activate_lots_cb
        self._register()

    async def notify(self, text, parse_mode="HTML", reply_markup=None):
        admin_id = self.get_admin_id()
        if not admin_id: return
        try:
            await self.bot.send_message(
                chat_id=admin_id, text=text, parse_mode=parse_mode,
                reply_markup=reply_markup, disable_web_page_preview=True,
            )
        except Exception as e:
            log.warning(f"[tg notify] {e}")

    async def notify_user_message(self, fp_chat_id, buyer, msg_text):
        s = await self.storage.load_settings()
        if not s.get("notify_user_messages", True): return
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="💬 Ответить", callback_data=f"reply:{fp_chat_id}:{buyer[:30]}")
        ]])
        await self.notify(
            f"📨 <b>Новое сообщение от @{html.escape(str(buyer))}</b>\n"
            f"<i>chat_id: <code>{fp_chat_id}</code></i>\n\n{html.escape(msg_text)}",
            reply_markup=kb,
        )

    async def notify_admin_call(self, fp_chat_id, buyer, full_text):
        s = await self.storage.load_settings()
        if not s.get("notify_admin_calls", True): return
        url = f"https://funpay.com/chat/?node={fp_chat_id}"
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🔗 Открыть чат", url=url)],
            [InlineKeyboardButton(text="💬 Ответить", callback_data=f"reply:{fp_chat_id}:{buyer[:30]}")],
        ])
        await self.notify(
            f"🚨 <b>ВЫЗОВ АДМИНА</b>\nОт: <b>@{html.escape(str(buyer))}</b>\n"
            f"chat_id: <code>{fp_chat_id}</code>\n\n💬 {html.escape(full_text)}",
            reply_markup=kb,
        )

    async def notify_low_balance(self, balance, threshold, deactivated_count):
        s = await self.storage.load_settings()
        if not s.get("notify_low_balance", True): return
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="✅ Активировать лоты", callback_data="ton:activate_lots"),
        ]])
        await self.notify(
            f"⚠️ <b>НИЗКИЙ БАЛАНС TON</b>\n\n"
            f"Текущий: <b>{balance:.4f} TON</b>\nПорог: <b>{threshold} TON</b>\n\n"
            f"🛑 Снято с активности: <b>{deactivated_count}</b>\n\n"
            f"<i>Пополни кошелёк и нажми кнопку.</i>",
            reply_markup=kb,
        )

    def _is_admin(self, m: Message) -> bool:
        admin = self.get_admin_id()
        return admin is not None and m.from_user.id == admin

    def _main_kb(self) -> ReplyKeyboardMarkup:
        return ReplyKeyboardMarkup(
            keyboard=[
                [KeyboardButton(text="📊 Статистика"), KeyboardButton(text="👤 Личный кабинет")],
                [KeyboardButton(text="🔔 Уведомления"), KeyboardButton(text="💎 Баланс TON")],
                [KeyboardButton(text="📝 Автосообщения"), KeyboardButton(text="⚙️ Управление")],
            ], resize_keyboard=True,
        )

    def _notif_kb(self, s) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=f"{_check(s.get('notify_errors'))} Ошибки", callback_data="notify:notify_errors")],
            [InlineKeyboardButton(text=f"{_check(s.get('notify_user_messages'))} Сообщения от пользователей", callback_data="notify:notify_user_messages")],
            [InlineKeyboardButton(text=f"{_check(s.get('notify_sales'))} Продажи", callback_data="notify:notify_sales")],
            [InlineKeyboardButton(text=f"{_check(s.get('notify_admin_calls'))} Вызов админа (!админ)", callback_data="notify:notify_admin_calls")],
            [InlineKeyboardButton(text=f"{_check(s.get('notify_low_balance'))} Низкий баланс TON", callback_data="notify:notify_low_balance")],
            [InlineKeyboardButton(text=f"{_check(s.get('notify_new_reviews'))} Новые отзывы", callback_data="notify:notify_new_reviews")],
        ])

    def _control_kb(self, s) -> InlineKeyboardMarkup:
        rows = [
            [InlineKeyboardButton(text=f"{_check(s.get('feature_auto_buy_stars'))} Автовыдача звёзд", callback_data="feat:feature_auto_buy_stars")],
            [InlineKeyboardButton(text=f"{_check(s.get('feature_auto_raise'))} Автоподнятие", callback_data="feat:feature_auto_raise")],
            [InlineKeyboardButton(text=f"{_check(s.get('feature_auto_welcome'))} Авто-приветствие", callback_data="feat:feature_auto_welcome")],
            [InlineKeyboardButton(text=f"{_check(s.get('feature_auto_after_complete'))} После-выполнения", callback_data="feat:feature_auto_after_complete")],
            [InlineKeyboardButton(text=f"{_check(s.get('feature_auto_review_reply'))} Ответ на отзыв", callback_data="feat:feature_auto_review_reply")],
            [InlineKeyboardButton(text=f"{_check(s.get('feature_ton_guard'))} TON-страж", callback_data="feat:feature_ton_guard")],
        ]
        if s.get("lots_deactivated_by_guard"):
            rows.append([InlineKeyboardButton(text="✅ Активировать лоты", callback_data="ton:activate_lots")])
        return InlineKeyboardMarkup(inline_keyboard=rows)

    def _register(self):
        dp = self.dp

        @dp.message(Command("start"))
        async def cmd_start(m: Message, state: FSMContext):
            if not self.get_admin_id():
                await self.set_admin_id(m.from_user.id)
                await m.answer(
                    f"✅ Ты зарегистрирован как админ (id: <code>{m.from_user.id}</code>).\nID сохранён в .env.",
                    parse_mode="HTML", reply_markup=self._main_kb(),
                )
            else:
                await m.answer("🤖 <b>AutoStars Pro</b>\nГлавное меню:",
                               parse_mode="HTML", reply_markup=self._main_kb())

        @dp.message(Command("cancel"))
        async def cmd_cancel(m: Message, state: FSMContext):
            await state.clear()
            await m.answer("Отменено.", reply_markup=self._main_kb())

        @dp.message(F.text == "📊 Статистика")
        async def stats(m: Message):
            if not self._is_admin(m): return
            s = await self.storage.load_settings()
            db = await self.storage.load_db()
            st = s.get("stats", {})
            await m.answer(
                f"📊 <b>Статистика</b>\n\n"
                f"💰 Продаж: <b>{st.get('total_sales', 0)}</b>\n"
                f"⭐ Звёзд продано: <b>{st.get('total_stars_sold', 0)}</b>\n"
                f"⚠️ Ошибок: <b>{st.get('total_errors', 0)}</b>\n"
                f"⬆️ Поднятий лотов: <b>{st.get('total_lifts', 0)}</b>\n\n"
                f"📂 Известных чатов: <b>{len(db.get('known_chats', []))}</b>\n"
                f"💸 Записей в истории: <b>{len(db.get('payment_history', []))}</b>",
                parse_mode="HTML",
            )

        @dp.message(F.text == "👤 Личный кабинет")
        async def account_menu(m: Message):
            if not self._is_admin(m): return
            s = await self.storage.load_settings()
            ton_addr = self.get_ton_address_cb() or "<i>не задан</i>"
            kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="✏️ Изменить TON-адрес", callback_data="acc:set_ton")],
            ])
            await m.answer(
                f"👤 <b>Личный кабинет</b>\n\n"
                f"Telegram ID: <code>{m.from_user.id}</code>\n"
                f"TON-кошелёк (для проверки баланса): <code>{html.escape(str(ton_addr))}</code>\n\n"
                f"<b>Состояние функций:</b>\n"
                f"{_check(s.get('feature_auto_buy_stars'))} Автовыдача звёзд (FragmentAPI)\n"
                f"{_check(s.get('feature_auto_raise'))} Автоподнятие лотов\n"
                f"{_check(s.get('feature_auto_welcome'))} Авто-приветствие\n"
                f"{_check(s.get('feature_auto_after_complete'))} Авто-сообщение после выполнения\n"
                f"{_check(s.get('feature_auto_review_reply'))} Автоответ на отзывы\n"
                f"{_check(s.get('feature_ton_guard'))} TON-страж баланса",
                parse_mode="HTML", reply_markup=kb,
            )

        @dp.message(F.text == "🔔 Уведомления")
        async def notif_menu(m: Message):
            if not self._is_admin(m): return
            s = await self.storage.load_settings()
            await m.answer("🔔 <b>Уведомления</b>\nНажми на плашку, чтобы переключить:",
                           parse_mode="HTML", reply_markup=self._notif_kb(s))

        @dp.message(F.text == "💎 Баланс TON")
        async def balance_menu(m: Message):
            if not self._is_admin(m): return
            addr = self.get_ton_address_cb()
            if not addr:
                await m.answer("❌ TON-адрес не задан.\nПерейди в «Личный кабинет» → «Изменить TON-адрес».")
                return
            await m.answer("⏳ Запрашиваю баланс...")
            bal = await self.get_ton_balance_cb()
            if bal is None:
                await m.answer("⚠️ Не удалось получить баланс.")
                return
            await m.answer(
                f"💎 <b>Баланс TON</b>\n\nАдрес: <code>{html.escape(addr)}</code>\n"
                f"Баланс: <b>{bal:.4f} TON</b>",
                parse_mode="HTML",
            )

        @dp.message(F.text == "📝 Автосообщения")
        async def msgs_menu(m: Message):
            if not self._is_admin(m): return
            s = await self.storage.load_settings()
            kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="✏️ Приветствие", callback_data="msg:edit_welcome")],
                [InlineKeyboardButton(text="✏️ После выполнения", callback_data="msg:edit_after")],
                [InlineKeyboardButton(text="✏️ Ответ на отзыв", callback_data="msg:edit_review")],
            ])
            await m.answer(
                "📝 <b>Автосообщения</b>\n\n"
                f"<b>Приветствие нового клиента</b>\n<i>{html.escape(s.get('welcome_message', ''))}</i>\n\n"
                f"<b>После подтверждения заказа</b>\n<i>{html.escape(s.get('after_complete_message', ''))}</i>\n\n"
                f"<b>Ответ на отзыв</b>\n<i>{html.escape(s.get('review_reply_message', ''))}</i>",
                parse_mode="HTML", reply_markup=kb,
            )

        @dp.message(F.text == "⚙️ Управление")
        async def control_menu(m: Message):
            if not self._is_admin(m): return
            s = await self.storage.load_settings()
            extra = ""
            if s.get("lots_deactivated_by_guard"):
                ids = s.get("deactivated_lot_ids", [])
                extra = f"\n\n🛑 Снято с активности: <b>{len(ids)}</b> лотов"
            await m.answer(f"⚙️ <b>Управление функциями</b>{extra}",
                           parse_mode="HTML", reply_markup=self._control_kb(s))

        # callbacks
        @dp.callback_query(F.data.startswith("notify:"))
        async def cb_notify(cb: CallbackQuery):
            key = cb.data.split(":", 1)[1]
            allowed = {"notify_errors", "notify_user_messages", "notify_sales",
                       "notify_admin_calls", "notify_low_balance", "notify_new_reviews"}
            if key not in allowed:
                await cb.answer("Неизвестный ключ"); return
            await self.storage.toggle(key)
            s = await self.storage.load_settings()
            try: await cb.message.edit_reply_markup(reply_markup=self._notif_kb(s))
            except Exception: pass
            await cb.answer("Переключено")

        @dp.callback_query(F.data.startswith("feat:"))
        async def cb_feat(cb: CallbackQuery):
            key = cb.data.split(":", 1)[1]
            allowed = {"feature_auto_raise", "feature_auto_welcome",
                       "feature_auto_after_complete", "feature_auto_review_reply",
                       "feature_ton_guard", "feature_auto_buy_stars"}
            if key not in allowed:
                await cb.answer("Неизвестный ключ"); return
            new_val = await self.storage.toggle(key)
            await cb.answer("Включено" if new_val else "Выключено")
            s = await self.storage.load_settings()
            try: await cb.message.edit_reply_markup(reply_markup=self._control_kb(s))
            except Exception: pass

        @dp.callback_query(F.data == "ton:activate_lots")
        async def cb_activate(cb: CallbackQuery):
            await cb.answer("Активирую...")
            n = await self.activate_lots_cb()
            await cb.message.answer(f"✅ Активировано лотов: <b>{n}</b>", parse_mode="HTML")

        @dp.callback_query(F.data == "acc:set_ton")
        async def cb_set_ton(cb: CallbackQuery, state: FSMContext):
            await state.set_state(ReplyStates.waiting_ton_address)
            await cb.message.answer("Отправь адрес TON-кошелька одним сообщением.\nИли /cancel чтобы отменить.")
            await cb.answer()

        @dp.callback_query(F.data == "msg:edit_welcome")
        async def cb_edit_w(cb: CallbackQuery, state: FSMContext):
            await state.set_state(ReplyStates.waiting_welcome)
            await cb.message.answer("Введи новый текст приветствия (или /cancel):"); await cb.answer()

        @dp.callback_query(F.data == "msg:edit_after")
        async def cb_edit_a(cb: CallbackQuery, state: FSMContext):
            await state.set_state(ReplyStates.waiting_after_complete)
            await cb.message.answer("Введи новый текст после подтверждения (или /cancel):"); await cb.answer()

        @dp.callback_query(F.data == "msg:edit_review")
        async def cb_edit_r(cb: CallbackQuery, state: FSMContext):
            await state.set_state(ReplyStates.waiting_review_reply)
            await cb.message.answer("Введи новый текст автоответа на отзыв (или /cancel):"); await cb.answer()

        @dp.callback_query(F.data.startswith("reply:"))
        async def cb_reply(cb: CallbackQuery, state: FSMContext):
            try:
                _, chat_id, buyer = cb.data.split(":", 2)
                chat_id = int(chat_id)
            except Exception:
                await cb.answer("Ошибка данных"); return
            await state.set_state(ReplyStates.waiting_reply)
            await state.update_data(fp_chat_id=chat_id, buyer=buyer)
            await cb.message.answer(
                f"✏️ Ответ для @{buyer} (chat_id <code>{chat_id}</code>).\n"
                f"Следующее сообщение уйдёт в FunPay.\n/cancel — отмена.",
                parse_mode="HTML",
            )
            await cb.answer()

        @dp.message(ReplyStates.waiting_reply, F.text)
        async def fsm_reply(m: Message, state: FSMContext):
            data = await state.get_data()
            chat_id = data.get("fp_chat_id"); buyer = data.get("buyer", "")
            if not chat_id:
                await state.clear(); await m.answer("Ошибка: чат не определён."); return
            ok = await self.send_funpay_message_cb(int(chat_id), m.text)
            await state.clear()
            await m.answer(f"✅ Отправлено @{buyer}" if ok else "❌ Не удалось отправить.",
                           reply_markup=self._main_kb())

        @dp.message(ReplyStates.waiting_ton_address, F.text)
        async def fsm_set_ton(m: Message, state: FSMContext):
            addr = m.text.strip()
            await self.set_ton_address_cb(addr)
            await state.clear()
            await m.answer(f"✅ TON-адрес сохранён:\n<code>{html.escape(addr)}</code>",
                           parse_mode="HTML", reply_markup=self._main_kb())

        @dp.message(ReplyStates.waiting_welcome, F.text)
        async def fsm_w(m: Message, state: FSMContext):
            await self.storage.update(welcome_message=m.text)
            await state.clear()
            await m.answer("✅ Сохранено.", reply_markup=self._main_kb())

        @dp.message(ReplyStates.waiting_after_complete, F.text)
        async def fsm_a(m: Message, state: FSMContext):
            await self.storage.update(after_complete_message=m.text)
            await state.clear()
            await m.answer("✅ Сохранено.", reply_markup=self._main_kb())

        @dp.message(ReplyStates.waiting_review_reply, F.text)
        async def fsm_r(m: Message, state: FSMContext):
            await self.storage.update(review_reply_message=m.text)
            await state.clear()
            await m.answer("✅ Сохранено.", reply_markup=self._main_kb())

    async def run(self):
        await self.dp.start_polling(self.bot)


# ============================================================================
# MAIN APP
# ============================================================================
class AutoStarsPro:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.admin_trigger = cfg.admin_trigger
        self.storage = Storage(cfg.settings_path, cfg.db_path)
        self.ton = TonWallet(cfg.tonapi_key)
        self.fragment = FragmentAPI(
            api_key=cfg.fragment_api_key,
            phone=cfg.fragment_phone,
            mnemonics=cfg.fragment_mnemonics,
            wallet_version=cfg.fragment_wallet_version,
            token_cache_path=cfg.fragment_token_cache,
            timeout_sec=cfg.fragment_order_timeout,
        )
        self.account: Optional[Account] = None
        self.account_id: Optional[int] = None
        self.account_username: Optional[str] = None
        self.tg: Optional[TgBotApp] = None
        self._admin_id: Optional[int] = cfg.admin_tg_id
        self._ton_addr: str = cfg.ton_wallet_address

    def _get_admin_id(self): return self._admin_id

    async def _set_admin_id(self, tid: int):
        self._admin_id = tid
        self.cfg.admin_tg_id = tid
        self.cfg.update_admin_in_env(tid)

    def _get_ton_addr(self) -> str:
        return self._ton_addr

    async def _set_ton_addr(self, addr: str):
        self._ton_addr = addr.strip()
        self.cfg.ton_wallet_address = self._ton_addr
        self.cfg.update_ton_address_in_env(self._ton_addr)

    async def _send_fp(self, chat_id: int, text: str) -> bool:
        return False if not self.account else await fp_send_message(self.account, chat_id, text)

    async def _get_ton_balance(self) -> Optional[float]:
        if not self._ton_addr:
            return None
        return await self.ton.get_balance(self._ton_addr)

    async def _activate_lots(self) -> int:
        s = await self.storage.load_settings()
        ids = s.get("deactivated_lot_ids", [])
        if not ids or not self.account:
            await self.storage.update(lots_deactivated_by_guard=False, deactivated_lot_ids=[])
            return 0
        n = await fp_activate_lots(self.account, ids)
        await self.storage.update(lots_deactivated_by_guard=False, deactivated_lot_ids=[])
        return n

    async def _init_account(self):
        loop = asyncio.get_event_loop()
        def _s():
            acc = Account(self.cfg.fp_golden_key); acc.get(); return acc
        self.account = await loop.run_in_executor(None, _s)
        self.account_id = getattr(self.account, "id", None)
        self.account_username = getattr(self.account, "username", None)
        log.info(f"[funpay] logged in as {self.account_username} (id {self.account_id})")

    async def process_order(self, order):
        order_id = str(getattr(order, "id", ""))
        if not order_id: return

        # КРИТИЧНО: атомарная блокировка по order_id чтобы предотвратить
        # двойную выдачу при гонке между Runner и fallback_orders_poller.
        # Используем общий лок класса (создаём при первом обращении).
        if not hasattr(self, "_order_locks"):
            self._order_locks: Dict[str, asyncio.Lock] = {}
            self._order_locks_guard = asyncio.Lock()

        # получаем или создаём лок именно для этого order_id
        async with self._order_locks_guard:
            lock = self._order_locks.get(order_id)
            if lock is None:
                lock = asyncio.Lock()
                self._order_locks[order_id] = lock

        async with lock:
            # повторная проверка ВНУТРИ лока — за время ожидания другой
            # таск мог уже обработать этот заказ
            if await self.storage.db_in_list("processed_orders", order_id):
                log.info(f"[order] {order_id} уже обработан, пропускаю")
                return

            # ВАЖНО: помечаем заказ как processed СРАЗУ, ДО любых сетевых вызовов.
            # Если FragmentAPI упадёт — ошибка попадёт в TG, выдашь руками.
            # Зато точно НЕ будет двойной выдачи при ретраях/гонках.
            await self.storage.db_add_to_list("processed_orders", order_id)
            log.info(f"[order] {order_id} помечен как processed, начинаю обработку")

            description = getattr(order, "description", "") or getattr(order, "title", "") or ""
            username, stars = parse_order(description)
            count = getattr(order, "amount", 1) or 1

            if not username or not stars or stars < 1:
                s = await self.storage.load_settings()
                if s.get("notify_errors", True):
                    await self.tg.notify(
                        f"⚠️ <b>Заказ #{order_id}</b>\nНе удалось распарсить.\n"
                        f"<code>{html.escape(description[:300])}</code>"
                    )
                await self.storage.bump_stat("total_errors")
                return

            total_stars = stars * count
            s = await self.storage.load_settings()

            if not s.get("feature_auto_buy_stars", True):
                await self.tg.notify(
                    f"📦 <b>Новый заказ #{order_id}</b>\n"
                    f"👤 @{username}, ⭐ {total_stars}\n\n"
                    f"<i>Автовыдача выключена, выдай вручную.</i>"
                )
                return

            # Покупка через FragmentAPI
            try:
                result = await self.fragment.buy_stars(username, total_stars)
                await self._on_order_success(order, username, total_stars, result)
            except FragmentAPIError as e:
                await self._on_order_error(order_id, username, total_stars, str(e))
            except Exception as e:
                log.exception("buy_stars failed")
                await self._on_order_error(order_id, username, total_stars, f"Системная: {e}")

    async def _on_order_success(self, order, login, total_stars, result):
        order_id = str(order.id)
        tx_hash = result.get("tx_hash", "ok")
        fragment_order_id = result.get("order_id", "")

        s = await self.storage.load_settings()
        if s.get("notify_sales", True):
            await self.tg.notify(
                f"✨ <b>УСПЕШНАЯ ВЫДАЧА</b>\n\n"
                f"🆔 FunPay: #{order_id}\n"
                f"🆔 Fragment: <code>{html.escape(str(fragment_order_id))}</code>\n"
                f"👤 @{login}\n⭐ {total_stars}\n"
                f"📜 TX: <code>{html.escape(str(tx_hash))[:80]}</code>\n"
                f"<a href='https://funpay.com/orders/{order_id}/'>🔗 Заказ</a>"
            )

        buyer = getattr(order, "buyer_username", None) or getattr(order, "buyer", None)
        if buyer and self.account:
            fp_msg = (
                f"🌟 ВАШ ЗАКАЗ #{order_id} ВЫПОЛНЕН!\n\n"
                f"✔ Получатель: @{login}\n✔ Звёзд: {total_stars}\n\n"
                f"Звёзды зачислены автоматически. Подтвердите получение."
            )
            try:
                chat = self.account.get_chat_by_name(buyer, make_request=True)
                if chat and getattr(chat, "id", None):
                    await fp_send_message(self.account, chat.id, fp_msg)
            except Exception as e:
                log.warning(f"[order] fp msg: {e}")

        await self.storage.bump_stat("total_sales")
        await self.storage.bump_stat("total_stars_sold", total_stars)
        db = await self.storage.load_db()
        db.setdefault("payment_history", []).append({
            "order_id": order_id, "login": login, "stars": total_stars,
            "fragment_order_id": fragment_order_id, "tx_hash": tx_hash,
            "date": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        })
        await self.storage.save_db(db)

    async def _on_order_error(self, order_id, login, total_stars, error):
        s = await self.storage.load_settings()
        if s.get("notify_errors", True):
            await self.tg.notify(
                f"⚠️ <b>ОШИБКА ВЫДАЧИ #{order_id}</b>\n\n"
                f"👤 @{login}\n⭐ {total_stars}\n\n"
                f"❌ <code>{html.escape(str(error))[:500]}</code>\n\n"
                f"<i>Выдай вручную или проверь FragmentAPI dashboard.</i>"
            )
        await self.storage.bump_stat("total_errors")

    async def funpay_listener(self):
        loop = asyncio.get_event_loop()
        queue: asyncio.Queue = asyncio.Queue()
        runner_available = False

        # Пробуем импортировать класс Runner и создать его руками.
        # В свежих форках (включая твою установку) Runner существует, но привязывать
        # его к аккаунту надо явно.
        runner_instance = None
        try:
            from FunPayAPI.updater.runner import Runner as _Runner
            try:
                runner_instance = _Runner(self.account)
                runner_available = True
                log.info("[funpay] Runner создан вручную через Runner(account)")
            except Exception as e:
                log.warning(f"[funpay] не удалось создать Runner(): {type(e).__name__}: {e}")
        except ImportError:
            log.info("[funpay] FunPayAPI.updater.runner недоступен в этой версии библиотеки")

        # Фолбек: попытаться через метод аккаунта (для других форков)
        if not runner_instance:
            try:
                if hasattr(self.account, "get_updater"):
                    candidate = self.account.get_updater()
                    if candidate is not None:
                        runner_instance = candidate
                        runner_available = True
                        log.info("[funpay] Runner получен через account.get_updater()")
            except Exception as e:
                log.warning(f"[funpay] get_updater(): {e}")

        if not runner_instance:
            try:
                attr = getattr(self.account, "runner", None)
                if attr is not None:
                    runner_instance = attr
                    runner_available = True
                    log.info("[funpay] Runner получен через account.runner")
            except Exception:
                pass

        def thread_fn():
            if not runner_instance:
                log.warning("[funpay] runner недоступен — fallback на polling")
                return
            try:
                for event in runner_instance.listen(requests_delay=4):
                    try:
                        loop.call_soon_threadsafe(queue.put_nowait, event)
                    except Exception as e:
                        log.warning(f"[fp listen] {e}")
            except Exception as e:
                log.exception(f"[funpay listener crash] {e}")

        loop.run_in_executor(None, thread_fn)
        asyncio.create_task(self.fallback_orders_poller())
        asyncio.create_task(self.review_poller())

        # Запускаем chat_poller ТОЛЬКО если runner вообще не получился
        if not runner_available:
            log.info("[init] runner недоступен — стартую chat_poller (polling режим)")
            asyncio.create_task(self.chat_poller())
        else:
            log.info("[init] runner работает — chat_poller не нужен")

        while True:
            try:
                event = await queue.get()
                await self._handle_event(event)
            except Exception as e:
                log.exception(f"[event] {e}")
                s = await self.storage.load_settings()
                if s.get("notify_errors", True) and self.tg:
                    await self.tg.notify(f"⚠️ Ошибка FunPay-обработчика:\n<code>{html.escape(str(e))[:400]}</code>")

    async def _handle_event(self, event):
        etype = str(getattr(event, "type", None) or type(event).__name__).upper()

        # КРИТИЧНО: при первом запросе runner отдаёт ВСЕ существующие чаты/заказы
        # как InitialChatEvent / InitialOrderEvent. Игнорируем их полностью,
        # чтобы не залить TG старыми сообщениями и не пытаться выдать звёзды
        # по уже завершённым заказам.
        if "INITIAL" in etype:
            log.debug(f"[event] skipping INITIAL: {etype}")
            return

        # Игнорируем служебные события без полезной нагрузки
        if "LIST_CHANGED" in etype or "CHATS_LIST" in etype:
            return

        # NEW_MESSAGE / LastChatMessageChangedEvent → .message
        if "MESSAGE" in etype or hasattr(event, "message"):
            msg = getattr(event, "message", None) or event
            if msg is event:
                # это не реальное сообщение, а служебное событие — пропускаем
                return
            await self._handle_msg(msg); return

        # NEW_ORDER / ORDER_STATUS_CHANGED → .order
        if "ORDER" in etype or hasattr(event, "order"):
            # Реагируем только на НОВЫЕ заказы. Не на статус-изменения.
            if "NEW_ORDER" not in etype and "ORDER_STATUS" not in etype:
                return
            order = getattr(event, "order", None) or event
            if order is event:
                return
            await self.process_order(order); return

    async def _handle_msg(self, msg):
        """
        Универсальный обработчик нового сообщения в чате.
        Подходит под разные формы объекта msg (runner-event и сообщение из chat_history).
        """
        try:
            # text может быть в .text / .content / .message
            text = (
                getattr(msg, "text", None)
                or getattr(msg, "content", None)
                or getattr(msg, "message", None)
                or ""
            )
            text = str(text or "").strip()

            # chat_id может быть в .chat_id / .node_id / .node
            chat_id = (
                getattr(msg, "chat_id", None)
                or getattr(msg, "node_id", None)
                or getattr(msg, "node", None)
            )

            # автор может быть строкой (никнейм) или объектом
            author_raw = (
                getattr(msg, "author", None)
                or getattr(msg, "author_username", None)
                or getattr(msg, "user", None)
                or ""
            )
            if hasattr(author_raw, "username"):
                author = author_raw.username
            else:
                author = str(author_raw or "")

            author_id = (
                getattr(msg, "author_id", None)
                or getattr(msg, "user_id", None)
                or (getattr(author_raw, "id", None) if hasattr(author_raw, "id") else None)
            )
        except Exception as e:
            log.debug(f"[handle-msg] parse err: {e}")
            return

        # игнорируем свои сообщения
        if author_id is not None and self.account_id is not None and author_id == self.account_id:
            return
        if author and self.account_username and str(author).lower() == str(self.account_username).lower():
            return

        # игнорируем системные/служебные пустые
        if not chat_id or not text:
            return

        # игнорируем сообщения которые сами шлём с экрана типа автоприветствия — но
        # для надёжности достаточно фильтра по author выше

        s = await self.storage.load_settings()

        # 1) Дубль в TG с кнопкой Ответить
        if self.tg:
            await self.tg.notify_user_message(int(chat_id), str(author or "noname"), text)

        # 2) Триггер !админ
        if self.admin_trigger and self.admin_trigger in text.lower() and self.tg:
            await self.tg.notify_admin_call(int(chat_id), str(author or "noname"), text)

        db = await self.storage.load_db()
        chat_key = str(chat_id)
        if chat_key not in db.get("known_chats", []):
            await self.storage.db_add_to_list("known_chats", chat_key)
            if s.get("feature_auto_welcome", True) and chat_key not in db.get("welcomed_chats", []):
                welcome = s.get("welcome_message", "")
                if welcome:
                    await fp_send_message(self.account, int(chat_id), welcome)
                    await self.storage.db_add_to_list("welcomed_chats", chat_key)

    async def fallback_orders_poller(self):
        while True:
            await asyncio.sleep(self.cfg.order_check_interval_sec)
            try:
                loop = asyncio.get_event_loop()
                sells = await loop.run_in_executor(None, lambda: self.account.get_sells())
                if not sells or len(sells) < 2: continue
                orders = sells[1]
                # Не выдаём по уже завершённым/возвращённым заказам.
                # Активные новые обычно в статусе PAID или подобном.
                excluded = {"REFUNDED", "CLOSED", "COMPLETED"}
                for order in orders:
                    if not order or not hasattr(order, "id"): continue
                    st = str(getattr(order, "status", "")).upper()
                    # пропускаем заведомо неподходящие статусы
                    if any(x in st for x in excluded): continue
                    if await self.storage.db_in_list("processed_orders", str(order.id)): continue
                    await self.process_order(order)
            except Exception as e:
                log.warning(f"[poll] {e}")

    async def chat_poller(self):
        """
        Опрашивает чаты FunPay (woopertail/FunPayAPI v1.1.0).
        """
        loop = asyncio.get_event_loop()

        db = await self.storage.load_db()
        last_seen = db.setdefault("last_seen_message_id", {})
        is_first_run = not last_seen
        log.info(f"[chat-poll] start; first_run={is_first_run}; known chats in db={len(last_seen)}")

        while True:
            try:
                # 1. Получаем свежий список чатов с FunPay.
                # В woopertail v1.1.0 request_chats() ВОЗВРАЩАЕТ list[ChatShortcut] —
                # это и есть актуальные чаты. get_chats() читает только кэш, который
                # без явного add_chats() остаётся пустым.
                log.info("[chat-poll] requesting chats...")
                def _fetch_chats():
                    try:
                        result = self.account.request_chats()
                        return result or []
                    except Exception as e:
                        log.warning(f"[chat-poll] request_chats EXCEPTION: {type(e).__name__}: {e}")
                        return []

                chats_list = await loop.run_in_executor(None, _fetch_chats)
                if not chats_list:
                    log.warning("[chat-poll] request_chats returned empty, sleeping 8s")
                    await asyncio.sleep(8)
                    continue

                # Превращаем list в dict {chat_id: shortcut}
                chats_dict: Dict[int, Any] = {}
                for sc in chats_list:
                    cid = getattr(sc, "id", None) or getattr(sc, "node_id", None)
                    if cid is None:
                        continue
                    try:
                        chats_dict[int(cid)] = sc
                    except Exception:
                        continue
                log.info(f"[chat-poll] got {len(chats_dict)} chats")

                if not chats_dict:
                    await asyncio.sleep(8)
                    continue

                # дамп первого чата для диагностики на первом запуске
                if is_first_run:
                    first_key = next(iter(chats_dict))
                    first_val = chats_dict[first_key]
                    log.info(f"[chat-poll] sample chat: key={first_key} ({type(first_key).__name__}), "
                             f"val_type={type(first_val).__name__}, "
                             f"attrs={[a for a in dir(first_val) if not a.startswith('_')][:15]}")
                    log.info(f"[chat-poll]   id={getattr(first_val, 'id', None)}, "
                             f"name={getattr(first_val, 'name', None)}, "
                             f"last_message_id={getattr(first_val, 'last_message_id', None)}")

                # 3. Сравниваем last_message_id с тем что в БД
                db = await self.storage.load_db()
                last_seen = db.setdefault("last_seen_message_id", {})

                chats_to_fetch: Dict[int, Optional[int]] = {}
                for chat_id, shortcut in chats_dict.items():
                    cid = getattr(shortcut, "id", None) or getattr(shortcut, "node_id", None) or chat_id
                    try:
                        cid = int(cid)
                    except Exception:
                        continue
                    last_msg_in_chat = getattr(shortcut, "last_message_id", None)
                    try:
                        last_msg_in_chat = int(last_msg_in_chat) if last_msg_in_chat else 0
                    except Exception:
                        last_msg_in_chat = 0

                    last_known = last_seen.get(str(cid), 0)

                    if is_first_run:
                        if last_msg_in_chat:
                            last_seen[str(cid)] = last_msg_in_chat
                        continue

                    if last_msg_in_chat > last_known:
                        chats_to_fetch[cid] = last_known if last_known else None

                # 4. Если первый запуск — сохраняем baseline и ждём
                if is_first_run:
                    db["last_seen_message_id"] = last_seen
                    await self.storage.save_db(db)
                    log.info(f"[chat-poll] BASELINE OK: tracking {len(last_seen)} chats")
                    is_first_run = False
                    await asyncio.sleep(8)
                    continue

                if not chats_to_fetch:
                    log.debug("[chat-poll] no new messages")
                    await asyncio.sleep(8)
                    continue

                log.info(f"[chat-poll] fetching new messages in {len(chats_to_fetch)} chat(s)")

                # 5. Тянем истории всех изменившихся чатов одним вызовом
                def _get_histories(data=chats_to_fetch):
                    try:
                        prepared = {int(k): (str(v) if v else None) for k, v in data.items()}
                        return self.account.get_chats_histories(prepared) or {}
                    except Exception as e:
                        log.warning(f"[chat-poll] get_chats_histories EXCEPTION: {type(e).__name__}: {e}")
                        return {}

                histories = await loop.run_in_executor(None, _get_histories)
                log.info(f"[chat-poll] got histories for {len(histories)} chats")

                for cid, messages in histories.items():
                    if not messages:
                        continue

                    try:
                        messages_sorted = sorted(messages, key=lambda m: int(getattr(m, "id", 0) or 0))
                    except Exception:
                        messages_sorted = list(messages)

                    last_known = last_seen.get(str(cid), 0)
                    max_id = last_known

                    log.info(f"[chat-poll] chat {cid}: {len(messages_sorted)} msgs (last_known={last_known})")

                    for m in messages_sorted:
                        try:
                            mid = int(getattr(m, "id", 0) or 0)
                        except Exception:
                            mid = 0
                        if mid <= last_known:
                            continue
                        if mid > max_id:
                            max_id = mid
                        if not getattr(m, "chat_id", None):
                            try:
                                setattr(m, "chat_id", cid)
                            except Exception:
                                pass

                        # Лог для диагностики
                        try:
                            preview = str(getattr(m, "text", "") or getattr(m, "content", "") or "")[:60]
                            log.info(f"[chat-poll]   new msg id={mid} preview={preview!r}")
                        except Exception:
                            pass

                        await self._handle_msg(m)

                    if max_id > last_known:
                        last_seen[str(cid)] = max_id

                db["last_seen_message_id"] = last_seen
                await self.storage.save_db(db)

            except Exception as e:
                log.exception(f"[chat-poll] OUTER EXCEPTION: {e}")

            await asyncio.sleep(8)

    async def review_poller(self):
        while True:
            await asyncio.sleep(60)
            try:
                s = await self.storage.load_settings()
                db = await self.storage.load_db()
                history = db.get("payment_history", [])[-50:]
                for entry in history:
                    order_id = entry.get("order_id")
                    if not order_id: continue
                    order = await fp_get_order(self.account, order_id)
                    if not order: continue
                    status = str(getattr(order, "status", ""))

                    if (s.get("feature_auto_after_complete", True)
                        and "COMPLETED" in status.upper()
                        and order_id not in db.get("completed_thanked", [])):
                        buyer = getattr(order, "buyer_username", None) or getattr(order, "buyer", None)
                        if buyer:
                            try:
                                chat = self.account.get_chat_by_name(buyer, make_request=True)
                                if chat and getattr(chat, "id", None):
                                    await fp_send_message(self.account, chat.id,
                                                          s.get("after_complete_message", ""))
                            except Exception as e:
                                log.warning(f"[after-complete] {e}")
                        await self.storage.db_add_to_list("completed_thanked", order_id)

                    review = getattr(order, "review", None)
                    if (review and s.get("feature_auto_review_reply", True)
                        and order_id not in db.get("review_replied", [])):
                        has_reply = bool(getattr(review, "reply", None) or getattr(review, "answer", None))
                        if not has_reply:
                            text = s.get("review_reply_message", "Благодарю за покупку <3")
                            ok = await fp_send_review_reply(self.account, order_id, text)
                            if ok:
                                await self.storage.db_add_to_list("review_replied", order_id)
                                if s.get("notify_new_reviews", True) and self.tg:
                                    await self.tg.notify(f"📝 Отзыв по #{order_id}, ответ отправлен.")
            except Exception as e:
                log.warning(f"[review-poll] {e}")

    async def auto_raise(self):
        if not self.cfg.auto_raise_enabled: return
        await asyncio.sleep(15)
        while True:
            s = await self.storage.load_settings()
            if not s.get("feature_auto_raise", True):
                await asyncio.sleep(300); continue
            try:
                wait_seconds = await fp_try_raise_all(self.account)
                await self.storage.bump_stat("total_lifts")
                wait_seconds = max(60, min(wait_seconds, 6 * 3600))
                log.info(f"[raise] sleep {wait_seconds}s")
                await asyncio.sleep(wait_seconds)
            except Exception as e:
                log.warning(f"[raise] {e}")
                await asyncio.sleep(self.cfg.auto_raise_fallback_interval_sec)

    async def ton_guard(self):
        while True:
            await asyncio.sleep(self.cfg.ton_check_interval_sec)
            try:
                s = await self.storage.load_settings()
                if not s.get("feature_ton_guard", True): continue
                if not self._ton_addr: continue
                balance = await self.ton.get_balance(self._ton_addr)
                if balance is None: continue
                if balance < self.cfg.ton_min_balance and not s.get("lots_deactivated_by_guard", False):
                    deactivated = await fp_deactivate_lots(self.account, self.cfg.ton_protected_keywords)
                    await self.storage.update(lots_deactivated_by_guard=True, deactivated_lot_ids=deactivated)
                    if self.tg:
                        await self.tg.notify_low_balance(balance, self.cfg.ton_min_balance, len(deactivated))
            except Exception as e:
                log.warning(f"[ton-guard] {e}")

    async def _baseline_existing_orders(self):
        """
        При первом запуске НЕ выдавать звёзды по уже существующим заказам.
        Берём текущий список продаж и помечаем их все как processed,
        даже если они в статусе PAID. Реагируем только на ВПЕРВЫЕ увиденные после старта.
        """
        db = await self.storage.load_db()
        already_processed = set(db.get("processed_orders", []))
        if already_processed:
            # уже не первый запуск — baseline не нужен
            log.info(f"[baseline] resume mode: {len(already_processed)} orders already processed")
            return

        log.info("[baseline] first run — marking all existing orders as processed (no payout)")
        try:
            loop = asyncio.get_event_loop()
            sells = await loop.run_in_executor(None, lambda: self.account.get_sells())
            if not sells or len(sells) < 2:
                log.info("[baseline] no orders found, ready for new ones")
                return
            orders = sells[1] or []
            ids = []
            for order in orders:
                if not order or not hasattr(order, "id"):
                    continue
                ids.append(str(order.id))
            # пишем в БД одним махом
            db = await self.storage.load_db()
            existing = set(db.get("processed_orders", []))
            for oid in ids:
                existing.add(oid)
            db["processed_orders"] = list(existing)
            await self.storage.save_db(db)
            log.info(f"[baseline] marked {len(ids)} existing orders as processed")
            if self.tg and self._admin_id:
                await self.tg.notify(
                    f"🛡 <b>Первый запуск:</b> найдено {len(ids)} существующих заказов, "
                    f"они <u>пропущены</u> (выдача только по новым).",
                )
        except Exception as e:
            log.warning(f"[baseline] {e}")

    async def run(self):
        log.info("[init] AutoStars Pro starting…")
        await self.storage.load_settings()
        await self._init_account()

        self.tg = TgBotApp(
            bot_token=self.cfg.tg_bot_token,
            storage=self.storage,
            get_admin_id=self._get_admin_id,
            set_admin_id=self._set_admin_id,
            send_funpay_message_cb=self._send_fp,
            get_ton_balance_cb=self._get_ton_balance,
            get_ton_address_cb=self._get_ton_addr,
            set_ton_address_cb=self._set_ton_addr,
            activate_lots_cb=self._activate_lots,
        )

        # КРИТИЧНО: пометить все существующие заказы как processed,
        # чтобы НЕ выдавать звёзды по старым (уже завершённым) заказам
        await self._baseline_existing_orders()

        tasks = [
            asyncio.create_task(self.tg.run(), name="tg"),
            asyncio.create_task(self.funpay_listener(), name="fp"),
            asyncio.create_task(self.auto_raise(), name="raise"),
            asyncio.create_task(self.ton_guard(), name="ton_guard"),
        ]

        async def hello():
            await asyncio.sleep(2)
            if self._admin_id:
                await self.tg.notify("✅ <b>AutoStars Pro запущен.</b>\nFragment API готов к выдаче.")

        tasks.append(asyncio.create_task(hello(), name="hello"))
        await asyncio.gather(*tasks)


# ============================================================================
# ENTRY
# ============================================================================
if __name__ == "__main__":
    load_env()
    cfg = Config()
    errors = cfg.validate()
    if errors:
        print("❌ Ошибки в .env:")
        for e in errors: print(f"  - {e}")
        exit(1)
    app = AutoStarsPro(cfg)
    try:
        asyncio.run(app.run())
    except KeyboardInterrupt:
        print("\n[stop]")