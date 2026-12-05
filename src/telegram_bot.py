"""Telegram callback_query listener -- confirmations de reboot TP-Link.

Tourne dans un thread daemon en long-polling (`allowed_updates=["callback_query"]`)
uniquement si `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` ET `TELEGRAM_ALLOWED_USER_ID`
sont tous les trois renseignes (fail-closed).

Garanties de securite (docs/telegram-brief.md) :
- Verification stricte `from.id == TELEGRAM_ALLOWED_USER_ID`
  ET `message.chat.id == TELEGRAM_CHAT_ID`
  (ET `message.message_thread_id == TELEGRAM_THREAD_ID` s'il est configure).
- Validation par `confirm.py` (usage unique, TTL 600 s, `hmac.compare_digest`,
  fenetre d'idempotence).
- `answerCallbackQuery` systematique + edition du message pour retirer les
  boutons apres execution ou expiration.
- Aucun jeton (ni BotFather ni `confirm.py`) n'est jamais journalise.
"""

import html
import json
import logging
import threading
import urllib.error
import urllib.request

import confirm
import managed_devices
from config import (
    TELEGRAM_ALLOWED_USER_ID,
    TELEGRAM_BOT_TOKEN,
    TELEGRAM_CHAT_ID,
    TELEGRAM_THREAD_ID,
)

CANCEL_ACTION = "cancel"
_POLL_TIMEOUT_SECONDS = 25


def is_configured() -> bool:
    """Fail-closed : requiert token + chat_id + allowed_user_id."""
    return bool(
        TELEGRAM_BOT_TOKEN
        and TELEGRAM_CHAT_ID
        and TELEGRAM_ALLOWED_USER_ID is not None
    )


def _api(method: str, params: dict | None = None, timeout: int = 35) -> dict | None:
    """Appelle l'API Bot Telegram sans jamais lever ni exposer le token."""
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/{method}"
    try:
        if params is not None:
            data = json.dumps(params).encode("utf-8")
            req = urllib.request.Request(
                url, data=data, headers={"Content-Type": "application/json"}
            )
        else:
            req = urllib.request.Request(url)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        return json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        logging.warning("Telegram bot (%s): HTTP %d", method, e.code)
    except urllib.error.URLError:
        logging.debug("Telegram bot (%s): erreur reseau", method)
    except Exception:
        logging.debug("Telegram bot (%s): erreur inattendue", method)
    return None


def _answer_callback(
    callback_query_id: str, text: str, show_alert: bool = False
) -> None:
    if not callback_query_id:
        return
    _api(
        "answerCallbackQuery",
        {
            "callback_query_id": callback_query_id,
            "text": text[:200],
            "show_alert": show_alert,
        },
        timeout=10,
    )


def _finalize_message(message: dict, status_line: str) -> None:
    """Edite le message d'origine pour afficher le resultat et retirer les boutons."""
    chat = message.get("chat") or {}
    chat_id = chat.get("id")
    message_id = message.get("message_id")
    if chat_id is None or message_id is None:
        return
    orig_text = message.get("text") or "Confirmation Vigil"
    updated = f"{html.escape(orig_text)}\n\n<b>{html.escape(status_line)}</b>"
    _api(
        "editMessageText",
        {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": updated[:4096],
            "parse_mode": "HTML",
            "reply_markup": {"inline_keyboard": []},
        },
        timeout=10,
    )


def _is_authorized_callback(cb: dict) -> tuple[bool, str]:
    """Verifie strictement emetteur, groupe et sujet (si configure)."""
    sender = cb.get("from") or {}
    sender_id = sender.get("id")
    if TELEGRAM_ALLOWED_USER_ID is None or sender_id != TELEGRAM_ALLOWED_USER_ID:
        return False, "utilisateur non autorise"

    msg = cb.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    if chat_id is None or str(chat_id) != str(TELEGRAM_CHAT_ID):
        return False, "chat non autorise"

    if TELEGRAM_THREAD_ID is not None:
        thread_id = msg.get("message_thread_id")
        if thread_id is None or int(thread_id) != int(TELEGRAM_THREAD_ID):
            return False, "sujet non autorise"

    return True, "ok"


def handle_callback_query(cb: dict) -> str:
    """Traite un `callback_query` Telegram. Retourne un code d'issue pour les tests."""
    cb_id = str(cb.get("id") or "")
    msg = cb.get("message") or {}

    allowed, reason = _is_authorized_callback(cb)
    if not allowed:
        logging.warning("Telegram callback refuse : %s", reason)
        _answer_callback(cb_id, "Non autorise.", show_alert=True)
        return "unauthorized"

    data = str(cb.get("data") or "")
    if data.startswith("cx:"):
        token = data[3:]
        confirm.validate(token, CANCEL_ACTION)
        logging.info("Telegram: demande de confirmation annulee par l'operateur")
        _answer_callback(cb_id, "Redemarrage annule.")
        _finalize_message(msg, "❌ Annule par l'operateur (Telegram).")
        return "cancelled"

    if data.startswith("cf:"):
        rest = data[3:]
        action, sep, token = rest.partition(":")
        if not sep or not action or not token:
            _answer_callback(cb_id, "Requete invalide.", show_alert=True)
            return "invalid"

        is_replay, _ = confirm.check_recent_replay(token, action)
        if is_replay:
            _answer_callback(cb_id, "Deja execute.")
            _finalize_message(msg, "✅ Deja execute (Telegram).")
            return "replayed"

        if action == managed_devices.CONFIRM_ACTION_REBOOT:
            result = managed_devices.registry.confirm_reboot(token, origin="telegram")
            if bool(result.get("executed")) and bool(result.get("ok")):
                confirm.record_recent_success(token, action)
                _answer_callback(cb_id, "Redemarrage lance.")
                _finalize_message(msg, "✅ Redemarrage lance (Telegram).")
                return "executed"
            err = str(result.get("error") or "Demande expiree ou invalide.")
            _answer_callback(cb_id, err, show_alert=True)
            _finalize_message(msg, f"❌ Refuse / expire : {err}")
            return "rejected"

        logging.warning("Telegram callback: action inconnue '%s'", action)
        _answer_callback(cb_id, "Action non supportee.", show_alert=True)
        return "unsupported_action"

    _answer_callback(cb_id, "Action inconnue.", show_alert=True)
    return "unknown"


class TelegramConfirmBot:
    """Thread daemon de long-polling pour les boutons de confirmation Telegram."""

    def __init__(self) -> None:
        self._offset = 0
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> bool:
        if not is_configured():
            return False
        self._thread = threading.Thread(
            target=self._poll_loop,
            name="telegram-confirm-bot",
            daemon=True,
        )
        self._thread.start()
        logging.info("Telegram confirm bot demarre (long-polling callback_query)")
        return True

    def stop(self) -> None:
        self._stop_event.set()

    def _poll_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self._poll_once()
            except Exception as e:
                logging.debug("Telegram confirm bot poll error: %s", e)
                self._stop_event.wait(5)

    def _poll_once(self) -> None:
        res = _api(
            "getUpdates",
            {
                "offset": self._offset,
                "timeout": _POLL_TIMEOUT_SECONDS,
                "allowed_updates": ["callback_query"],
            },
            timeout=_POLL_TIMEOUT_SECONDS + 10,
        )
        if not res or not res.get("ok"):
            self._stop_event.wait(3)
            return
        for update in res.get("result", []):
            uid = update.get("update_id")
            if isinstance(uid, int):
                self._offset = max(self._offset, uid + 1)
            cb = update.get("callback_query")
            if isinstance(cb, dict):
                handle_callback_query(cb)
