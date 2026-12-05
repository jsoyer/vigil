"""Tests unitaires pour le canal Telegram (migration ntfy -> Telegram)."""

import json
from unittest import mock


import confirm
from src.notifier import _telegram
from src.notifier._types import Level, NotificationContext


def _mock_http_ok(body: dict | None = None):
    raw = json.dumps(body or {"ok": True}).encode("utf-8")
    resp = mock.MagicMock()
    resp.status = 200
    resp.read.return_value = raw
    resp.__enter__ = mock.Mock(return_value=resp)
    resp.__exit__ = mock.Mock(return_value=False)
    return resp


class TestTelegramConfigured:
    def test_unconfigured_by_default(self):
        with (
            mock.patch.object(_telegram, "TELEGRAM_BOT_TOKEN", ""),
            mock.patch.object(_telegram, "TELEGRAM_CHAT_ID", ""),
        ):
            assert _telegram.is_configured() is False

    def test_configured_with_token_and_chat(self):
        with (
            mock.patch.object(_telegram, "TELEGRAM_BOT_TOKEN", "123:secret"),
            mock.patch.object(_telegram, "TELEGRAM_CHAT_ID", "-100123456"),
        ):
            assert _telegram.is_configured() is True


class TestTelegramSend:
    def test_send_alert_includes_thread_id_and_sound(self):
        with (
            mock.patch.object(_telegram, "TELEGRAM_BOT_TOKEN", "123:tok"),
            mock.patch.object(_telegram, "TELEGRAM_CHAT_ID", "-100999"),
            mock.patch.object(_telegram, "TELEGRAM_THREAD_ID", 42),
            mock.patch.object(_telegram, "INSTANCE_ID", "dijon-master"),
            mock.patch.object(_telegram, "INSTANCE_PRIORITY", 1),
            mock.patch("urllib.request.urlopen", return_value=_mock_http_ok()) as m_open,
        ):
            ok = _telegram.send(
                "Connexion perdue",
                Level.CRITICAL,
                NotificationContext(score=10, threshold=10, category="alert"),
                "bbh-network",
                "05/12/2026 14:00:00",
            )
        assert ok is True
        req = m_open.call_args[0][0]
        payload = json.loads(req.data.decode("utf-8"))
        assert payload["chat_id"] == "-100999"
        assert payload["message_thread_id"] == 42
        assert payload["disable_notification"] is False
        assert "dijon-master" in payload["text"]
        assert "Connexion perdue" in payload["text"]
        assert "score=10/10" in payload["text"]

    def test_ops_info_is_silent_in_site_topic(self):
        with (
            mock.patch.object(_telegram, "TELEGRAM_BOT_TOKEN", "123:tok"),
            mock.patch.object(_telegram, "TELEGRAM_CHAT_ID", "-100999"),
            mock.patch.object(_telegram, "TELEGRAM_THREAD_ID", 7),
            mock.patch.object(_telegram, "INSTANCE_PRIORITY", 1),
            mock.patch("urllib.request.urlopen", return_value=_mock_http_ok()) as m_open,
        ):
            ok = _telegram.send(
                "Rapport quotidien",
                Level.INFO,
                NotificationContext(category="ops"),
                "bbh-network",
                "05/12/2026 08:00:00",
            )
        assert ok is True
        payload = json.loads(m_open.call_args[0][0].data.decode("utf-8"))
        assert payload["message_thread_id"] == 7
        assert payload["disable_notification"] is True

    def test_ops_warning_keeps_sound(self):
        with (
            mock.patch.object(_telegram, "TELEGRAM_BOT_TOKEN", "123:tok"),
            mock.patch.object(_telegram, "TELEGRAM_CHAT_ID", "-100999"),
            mock.patch.object(_telegram, "TELEGRAM_THREAD_ID", 7),
            mock.patch.object(_telegram, "INSTANCE_PRIORITY", 1),
            mock.patch("urllib.request.urlopen", return_value=_mock_http_ok()) as m_open,
        ):
            ok = _telegram.send(
                "Backup UniFi en echec",
                Level.WARNING,
                NotificationContext(category="ops"),
                "bbh-network",
                "05/12/2026 04:05:00",
            )
        assert ok is True
        payload = json.loads(m_open.call_args[0][0].data.decode("utf-8"))
        assert payload["disable_notification"] is False

    def test_slave_suppresses_site_alert_when_master_reachable_but_sends_ops(self):
        _telegram.set_master_reachable(True)
        try:
            with (
                mock.patch.object(_telegram, "TELEGRAM_BOT_TOKEN", "123:tok"),
                mock.patch.object(_telegram, "TELEGRAM_CHAT_ID", "-100999"),
                mock.patch.object(_telegram, "INSTANCE_PRIORITY", 2),
                mock.patch.object(_telegram, "PEER_IP", "100.112.123.103"),
                mock.patch("urllib.request.urlopen", return_value=_mock_http_ok()) as m_open,
            ):
                ok_alert = _telegram.send(
                    "Alerte ligne",
                    Level.CRITICAL,
                    NotificationContext(category="alert"),
                    "bbh-dij-guardian",
                    "05/12/2026 14:00:00",
                )
                assert ok_alert is True
                m_open.assert_not_called()

                ok_ops = _telegram.send(
                    "Demarrage slave",
                    Level.INFO,
                    NotificationContext(category="ops"),
                    "bbh-dij-guardian",
                    "05/12/2026 14:00:00",
                )
                assert ok_ops is True
                m_open.assert_called_once()
        finally:
            _telegram.set_master_reachable(False)

    def test_slave_relays_site_alert_when_master_unreachable(self):
        _telegram.set_master_reachable(False)
        with (
            mock.patch.object(_telegram, "TELEGRAM_BOT_TOKEN", "123:tok"),
            mock.patch.object(_telegram, "TELEGRAM_CHAT_ID", "-100999"),
            mock.patch.object(_telegram, "INSTANCE_PRIORITY", 2),
            mock.patch.object(_telegram, "PEER_IP", "100.112.123.103"),
            mock.patch("urllib.request.urlopen", return_value=_mock_http_ok()) as m_open,
        ):
            ok = _telegram.send(
                "Relais slave : perte ligne",
                Level.CRITICAL,
                NotificationContext(category="alert"),
                "bbh-dij-guardian",
                "05/12/2026 14:05:00",
            )
        assert ok is True
        m_open.assert_called_once()

    def test_truncates_over_4096_chars(self):
        with (
            mock.patch.object(_telegram, "TELEGRAM_BOT_TOKEN", "123:tok"),
            mock.patch.object(_telegram, "TELEGRAM_CHAT_ID", "-100999"),
            mock.patch.object(_telegram, "INSTANCE_PRIORITY", 1),
            mock.patch("urllib.request.urlopen", return_value=_mock_http_ok()) as m_open,
        ):
            ok = _telegram.send("A" * 5000, Level.INFO, None, "host", "now")
        assert ok is True
        payload = json.loads(m_open.call_args[0][0].data.decode("utf-8"))
        assert len(payload["text"]) <= 4096
        assert "[tronque]" in payload["text"]


class TestTelegramConfirmActions:
    def test_callback_data_fits_telegram_64_byte_limit(self):
        token = confirm.request_confirmation("tplink_reboot", {"device_id": "tplink-1"})
        c_cb, x_cb = _telegram.build_confirm_callback_data("tplink_reboot", token)
        assert len(c_cb.encode("utf-8")) <= 64
        assert len(x_cb.encode("utf-8")) <= 64
        assert c_cb == f"cf:tplink_reboot:{token}"
        assert x_cb == f"cx:{token}"

    def test_send_confirm_actions_builds_inline_keyboard(self):
        token = confirm.request_confirmation("tplink_reboot", {"device_id": "tplink-1"})
        with (
            mock.patch.object(_telegram, "TELEGRAM_BOT_TOKEN", "123:tok"),
            mock.patch.object(_telegram, "TELEGRAM_CHAT_ID", "-100999"),
            mock.patch.object(_telegram, "TELEGRAM_THREAD_ID", 11),
            mock.patch.object(_telegram, "INSTANCE_ID", "dijon-slave"),
            mock.patch("urllib.request.urlopen", return_value=_mock_http_ok()) as m_open,
        ):
            ok = _telegram.send_confirm_actions(
                label="secours-4g-dijon",
                warning=True,
                warning_reason="Lien actif",
                action="tplink_reboot",
                token=token,
            )
        assert ok is True
        payload = json.loads(m_open.call_args[0][0].data.decode("utf-8"))
        assert payload["message_thread_id"] == 11
        buttons = payload["reply_markup"]["inline_keyboard"][0]
        assert buttons[0]["callback_data"] == f"cf:tplink_reboot:{token}"
        assert buttons[1]["callback_data"] == f"cx:{token}"
        assert "123:tok" not in json.dumps(payload)
