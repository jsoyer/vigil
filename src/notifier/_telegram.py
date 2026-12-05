"""Telegram notification channel via Bot API (forum topics + inline confirm buttons).

Migration ntfy -> Telegram (cf. docs/telegram-brief.md) :
- Tous les messages du routeur (alertes + ops) vont dans le sujet du site
  (`TELEGRAM_THREAD_ID` : "Vigil - Dijon" ou "Vigil - Nice").
- Les messages `ops` de niveau INFO sont envoyes en silencieux
  (`disable_notification=True`), equivalent de la priorite ntfy 2.
- Regle "master seul" : sur un slave (`INSTANCE_PRIORITY > 1` avec `PEER_IP`),
  les alertes de site (`category != "ops"`) sont tues tant que le master est
  joignable, et reprennent automatiquement en relais si le master disparait.
  Les messages `ops` propres au slave partent toujours (option (a)).
- Boutons de confirmation TP-Link : inline_keyboard `callback_data` <= 64 octets
  reutilisant les jetons 256 bits de `confirm.py` (sans jamais exposer API_TOKEN
  ni TELEGRAM_BOT_TOKEN).
"""

import html
import json
import logging
import threading
import urllib.error
import urllib.request

from config import (
    INSTANCE_ID,
    INSTANCE_PRIORITY,
    PEER_IP,
    TELEGRAM_BOT_TOKEN,
    TELEGRAM_CHAT_ID,
    TELEGRAM_THREAD_ID,
    TELEGRAM_TIMEOUT,
)
from notifier._types import Level, NotificationContext, format_context_inline

_LEVEL_ICONS: dict[Level, str] = {
    Level.INFO: "ℹ️",
    Level.WARNING: "⚠️",
    Level.CRITICAL: "🚨",
}

_MAX_TEXT_CHARS = 4096
_TRUNCATION_SUFFIX = "\n... [tronque]"
_MAX_CALLBACK_BYTES = 64

# Etat de joignabilite du master (mis a jour par watchdog.py sur un slave).
# False par defaut pour ne jamais etouffer une alerte en standalone ou avant
# le premier check peer reussi.
_peer_lock = threading.Lock()
_master_reachable: bool = False


def set_master_reachable(reachable: bool) -> None:
    """Met a jour la joignabilite du master vue par un slave."""
    global _master_reachable
    with _peer_lock:
        _master_reachable = bool(reachable)


def is_master_reachable() -> bool:
    """Retourne True si le dernier check peer indique un master joignable."""
    with _peer_lock:
        return _master_reachable


def is_configured() -> bool:
    return bool(TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID)


def _should_suppress_as_slave(category: str) -> bool:
    """Regle 1 & 2 (brief Telegram) : un slave n'emet pas d'alerte de site
    tant que le master repond, mais emet toujours ses propres messages `ops`."""
    if category == "ops":
        return False
    if INSTANCE_PRIORITY <= 1 or not PEER_IP:
        return False
    return is_master_reachable()


def _truncate_text(text: str, max_chars: int = _MAX_TEXT_CHARS) -> str:
    if len(text) <= max_chars:
        return text
    limit = max_chars - len(_TRUNCATION_SUFFIX)
    return text[:limit] + _TRUNCATION_SUFFIX


def _post_api(method: str, payload: dict) -> dict | None:
    """Appelle l'API Bot Telegram sans jamais lever ni journaliser le token."""
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/{method}"
    try:
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url, data=data, headers={"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(req, timeout=TELEGRAM_TIMEOUT) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        return json.loads(raw) if raw else {"ok": True}
    except urllib.error.HTTPError as e:
        logging.warning("Telegram (%s): HTTP %d", method, e.code)
    except urllib.error.URLError as e:
        if "timed out" in str(e.reason).lower():
            logging.warning("Telegram (%s): timeout", method)
        else:
            logging.warning(
                "Telegram (%s): erreur reseau (normal si connexion DOWN)", method
            )
    except Exception:
        logging.warning(
            "Telegram (%s): erreur inattendue (details masques pour proteger le token)",
            method,
        )
    return None


def send(
    message: str,
    level: Level,
    context: NotificationContext | None,
    hostname: str,
    timestamp: str,
) -> bool:
    """Envoie une notification Telegram dans le sujet du site. Never raises."""
    category = context.category if context is not None else "alert"
    if _should_suppress_as_slave(category):
        logging.debug(
            "Telegram: alerte de site ignoree sur slave %s (master joignable)",
            INSTANCE_ID,
        )
        return True

    icon = _LEVEL_ICONS.get(level, "")
    escaped_msg = html.escape(message)
    escaped_id = html.escape(INSTANCE_ID or hostname)
    header = f"<b>{icon} Vigil · {escaped_id}</b>\n<i>{html.escape(timestamp)}</i>"
    ctx_block = ""
    if context is not None:
        ctx_str = format_context_inline(context)
        if ctx_str:
            ctx_block = f"\n\n<code>{html.escape(ctx_str)}</code>"
    overhead = len(header) + 2 + len(ctx_block)
    if overhead + len(escaped_msg) > _MAX_TEXT_CHARS:
        budget = _MAX_TEXT_CHARS - overhead
        if budget > len(_TRUNCATION_SUFFIX):
            escaped_msg = _truncate_text(escaped_msg, max_chars=budget)
        else:
            ctx_block = ""
            budget = max(len(_TRUNCATION_SUFFIX) + 1, _MAX_TEXT_CHARS - len(header) - 2)
            escaped_msg = _truncate_text(escaped_msg, max_chars=budget)
    body = f"{header}\n\n{escaped_msg}{ctx_block}"

    disable_notif = category == "ops" and level == Level.INFO
    payload: dict = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": body,
        "parse_mode": "HTML",
        "disable_notification": disable_notif,
    }
    if TELEGRAM_THREAD_ID is not None:
        payload["message_thread_id"] = TELEGRAM_THREAD_ID

    res = _post_api("sendMessage", payload)
    if res is not None and res.get("ok", True):
        logging.debug("Telegram: notification envoyee (category=%s)", category)
        return True
    return False


def build_confirm_callback_data(action: str, token: str) -> tuple[str, str]:
    """Construit (confirm_cb, cancel_cb) dans la limite Telegram de 64 octets."""
    confirm_cb = f"cf:{action}:{token}"
    cancel_cb = f"cx:{token}"
    confirm_len = len(confirm_cb.encode("utf-8"))
    cancel_len = len(cancel_cb.encode("utf-8"))
    if confirm_len > _MAX_CALLBACK_BYTES:
        raise ValueError(
            f"callback_data trop long ({confirm_len} > {_MAX_CALLBACK_BYTES})"
        )
    if cancel_len > _MAX_CALLBACK_BYTES:
        raise ValueError(
            f"callback_data annulation trop long ({cancel_len} > {_MAX_CALLBACK_BYTES})"
        )
    return confirm_cb, cancel_cb


def send_confirm_actions(
    label: str,
    warning: bool,
    warning_reason: str | None,
    action: str,
    token: str,
) -> bool:
    """Publie un message Telegram avec boutons inline (Confirmer / Annuler)
    pour un jeton deja enregistre dans `confirm.py`. Never raises."""
    try:
        confirm_cb, cancel_cb = build_confirm_callback_data(action, token)
    except ValueError as e:
        logging.warning("Telegram: impossible de construire les boutons -- %s", e)
        return False

    escaped_id = html.escape(INSTANCE_ID)
    escaped_label = html.escape(label)
    lines = [
        f"<b>🚨 Vigil · {escaped_id} — Confirmation requise</b>",
        "",
        f"Redemarrage demande pour <b>{escaped_label}</b>.",
    ]
    if warning and warning_reason:
        lines.append(f"⚠️ <b>ATTENTION :</b> {html.escape(warning_reason)}")
    lines.append(
        "Appuyer sur <b>Confirmer</b> pour executer ou <b>Annuler</b> pour abandonner "
        "(expire automatiquement)."
    )

    payload: dict = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": _truncate_text("\n".join(lines)),
        "parse_mode": "HTML",
        "disable_notification": False,
        "reply_markup": {
            "inline_keyboard": [
                [
                    {"text": "✅ Confirmer le redemarrage", "callback_data": confirm_cb},
                    {"text": "❌ Annuler", "callback_data": cancel_cb},
                ]
            ]
        },
    }
    if TELEGRAM_THREAD_ID is not None:
        payload["message_thread_id"] = TELEGRAM_THREAD_ID

    res = _post_api("sendMessage", payload)
    if res is not None and res.get("ok", True):
        logging.debug("Telegram: boutons de confirmation envoyes")
        return True
    return False
