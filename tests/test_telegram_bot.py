"""Tests unitaires pour le listener callback_query Telegram."""

from unittest import mock

import confirm
import managed_devices
import telegram_bot


def _make_cb(
    data: str,
    user_id: int = 111111,
    chat_id: int = -100999,
    thread_id: int | None = 42,
    cb_id: str = "cb-1",
) -> dict:
    msg = {
        "message_id": 55,
        "chat": {"id": chat_id},
        "text": "Confirmation requise",
    }
    if thread_id is not None:
        msg["message_thread_id"] = thread_id
    return {
        "id": cb_id,
        "from": {"id": user_id},
        "message": msg,
        "data": data,
    }


class TestTelegramBotConfig:
    def test_fail_closed_without_allowed_user_id(self):
        with (
            mock.patch.object(telegram_bot, "TELEGRAM_BOT_TOKEN", "tok"),
            mock.patch.object(telegram_bot, "TELEGRAM_CHAT_ID", "-100999"),
            mock.patch.object(telegram_bot, "TELEGRAM_ALLOWED_USER_ID", None),
        ):
            assert telegram_bot.is_configured() is False

    def test_configured_when_all_three_present(self):
        with (
            mock.patch.object(telegram_bot, "TELEGRAM_BOT_TOKEN", "tok"),
            mock.patch.object(telegram_bot, "TELEGRAM_CHAT_ID", "-100999"),
            mock.patch.object(telegram_bot, "TELEGRAM_ALLOWED_USER_ID", 111111),
        ):
            assert telegram_bot.is_configured() is True


class TestTelegramCallbackAuth:
    def test_rejects_wrong_user(self):
        with (
            mock.patch.object(telegram_bot, "TELEGRAM_ALLOWED_USER_ID", 111111),
            mock.patch.object(telegram_bot, "TELEGRAM_CHAT_ID", "-100999"),
            mock.patch.object(telegram_bot, "TELEGRAM_THREAD_ID", 42),
            mock.patch.object(telegram_bot, "_api") as m_api,
        ):
            res = telegram_bot.handle_callback_query(_make_cb("cx:abc", user_id=222222))
        assert res == "unauthorized"
        assert m_api.call_args[0][0] == "answerCallbackQuery"
        assert m_api.call_args[0][1]["show_alert"] is True

    def test_rejects_wrong_chat(self):
        with (
            mock.patch.object(telegram_bot, "TELEGRAM_ALLOWED_USER_ID", 111111),
            mock.patch.object(telegram_bot, "TELEGRAM_CHAT_ID", "-100999"),
            mock.patch.object(telegram_bot, "TELEGRAM_THREAD_ID", 42),
            mock.patch.object(telegram_bot, "_api"),
        ):
            res = telegram_bot.handle_callback_query(_make_cb("cx:abc", chat_id=-100888))
        assert res == "unauthorized"

    def test_rejects_wrong_thread(self):
        with (
            mock.patch.object(telegram_bot, "TELEGRAM_ALLOWED_USER_ID", 111111),
            mock.patch.object(telegram_bot, "TELEGRAM_CHAT_ID", "-100999"),
            mock.patch.object(telegram_bot, "TELEGRAM_THREAD_ID", 42),
            mock.patch.object(telegram_bot, "_api"),
        ):
            res = telegram_bot.handle_callback_query(_make_cb("cx:abc", thread_id=99))
        assert res == "unauthorized"


class TestTelegramCallbackExecution:
    def test_cancel_consumes_token_and_removes_buttons(self):
        token = confirm.request_confirmation("tplink_reboot", {"device_id": "d1"})
        with (
            mock.patch.object(telegram_bot, "TELEGRAM_ALLOWED_USER_ID", 111111),
            mock.patch.object(telegram_bot, "TELEGRAM_CHAT_ID", "-100999"),
            mock.patch.object(telegram_bot, "TELEGRAM_THREAD_ID", 42),
            mock.patch.object(telegram_bot, "_api") as m_api,
        ):
            res = telegram_bot.handle_callback_query(_make_cb(f"cx:{token}"))
        assert res == "cancelled"
        # Token must be consumed (single-use)
        assert confirm.validate(token, "tplink_reboot") is None
        methods = [c[0][0] for c in m_api.call_args_list]
        assert methods == ["answerCallbackQuery", "editMessageText"]
        assert m_api.call_args_list[1][0][1]["reply_markup"] == {"inline_keyboard": []}

    def test_confirm_reboot_executes_once_and_replays_idempotently(self):
        token = confirm.request_confirmation("tplink_reboot", {"device_id": "d1"})
        with (
            mock.patch.object(telegram_bot, "TELEGRAM_ALLOWED_USER_ID", 111111),
            mock.patch.object(telegram_bot, "TELEGRAM_CHAT_ID", "-100999"),
            mock.patch.object(telegram_bot, "TELEGRAM_THREAD_ID", 42),
            mock.patch.object(telegram_bot, "_api") as m_api,
            mock.patch.object(
                managed_devices.registry,
                "confirm_reboot",
                return_value={"ok": True, "executed": True},
            ) as m_reboot,
        ):
            res1 = telegram_bot.handle_callback_query(
                _make_cb(f"cf:tplink_reboot:{token}")
            )
            res2 = telegram_bot.handle_callback_query(
                _make_cb(f"cf:tplink_reboot:{token}")
            )
        assert res1 == "executed"
        assert res2 == "replayed"
        m_reboot.assert_called_once_with(token, origin="telegram")
        assert m_api.call_args_list[1][0][0] == "editMessageText"
        assert "Redemarrage lance" in m_api.call_args_list[1][0][1]["text"]

    def test_confirm_rejected_token_shows_alert_and_clears_buttons(self):
        with (
            mock.patch.object(telegram_bot, "TELEGRAM_ALLOWED_USER_ID", 111111),
            mock.patch.object(telegram_bot, "TELEGRAM_CHAT_ID", "-100999"),
            mock.patch.object(telegram_bot, "TELEGRAM_THREAD_ID", 42),
            mock.patch.object(telegram_bot, "_api") as m_api,
            mock.patch.object(
                managed_devices.registry,
                "confirm_reboot",
                return_value={"ok": False, "error": "jeton expire"},
            ),
        ):
            res = telegram_bot.handle_callback_query(_make_cb("cf:tplink_reboot:bogus"))
        assert res == "rejected"
        assert m_api.call_args_list[0][0][1]["show_alert"] is True
        assert m_api.call_args_list[1][0][0] == "editMessageText"
