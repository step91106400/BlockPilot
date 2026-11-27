"""No network or credentials: simulate delivery and response failures."""
import json
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
from blockpilot.bridge import Bridge, BridgeError
from blockpilot.settings import Settings


class BridgeTests(unittest.TestCase):
    def bridge(self):
        bridge = Bridge(Settings())
        bridge._port = bridge._base_port = 25580
        bridge._token = "offline-test"
        return bridge

    def test_timeout_after_delivery_is_unknown_not_disconnected(self):
        bridge = self.bridge()
        with patch.object(bridge, "_raw", side_effect=TimeoutError("response lost")) as raw:
            with self.assertRaises(BridgeError) as caught:
                bridge.call("container_click", slot=1)
        self.assertEqual(caught.exception.code, "ACTION_UNCONFIRMED")
        self.assertEqual(raw.call_count, 1)

    def test_refused_connection_can_retry_but_lost_second_reply_cannot(self):
        bridge = self.bridge()
        with patch.object(bridge, "_select"), patch.object(bridge, "_raw", side_effect=[
                urllib.error.URLError(ConnectionRefusedError()), TimeoutError("second response lost")]) as raw:
            with self.assertRaises(BridgeError) as caught:
                bridge.call("inventory_swap", slot=1, hotbar=2)
        self.assertEqual(caught.exception.code, "ACTION_UNCONFIRMED")
        self.assertEqual(raw.call_count, 2)

    def test_wrong_player_retry_preserves_uncertain_delivery(self):
        bridge = self.bridge()
        with patch.object(bridge, "_select"), patch.object(bridge, "_raw", side_effect=[
                {"ok": False, "error": {"code": "WRONG_PLAYER"}}, TimeoutError("lost")]):
            with self.assertRaises(BridgeError) as caught:
                bridge.call("send_command", command="fly")
        self.assertEqual(caught.exception.code, "ACTION_UNCONFIRMED")

    def test_old_mod_timeout_does_not_allow_click_replay(self):
        bridge = self.bridge()
        with patch.object(bridge, "_raw", return_value={"ok": False, "error": {"code": "TIMEOUT"}}):
            with self.assertRaises(BridgeError) as caught:
                bridge.call("container_click", slot=1)
        self.assertEqual(caught.exception.code, "ACTION_UNCONFIRMED")

    def test_expired_before_execution_remains_retryable(self):
        bridge = self.bridge()
        with patch.object(bridge, "_raw", return_value={"ok": False, "error": {"code": "REQUEST_EXPIRED"}}):
            with self.assertRaises(BridgeError) as caught:
                bridge.call("container_click", slot=1)
        self.assertEqual(caught.exception.code, "REQUEST_EXPIRED")

    def test_unknown_read_result_can_be_retried(self):
        bridge = self.bridge()
        with patch.object(bridge, "_raw", return_value={"ok": False, "error": {"code": "ACTION_UNCONFIRMED"}}):
            with self.assertRaises(BridgeError) as caught:
                bridge.call("inventory")
        self.assertEqual(caught.exception.code, "TIMEOUT")

    def test_request_carries_deadline_even_before_http_worker_starts(self):
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = b'{"ok": true, "result": {}}'
        with patch("blockpilot.bridge.time.time", return_value=100), \
                patch("blockpilot.bridge.urllib.request.urlopen", return_value=response) as send:
            self.bridge()._raw(25580, "container_click", 15, {"slot": 1})
        body = json.loads(send.call_args.args[0].data)
        self.assertEqual(body["deadline_ms"], 115000)


if __name__ == "__main__":
    unittest.main()
