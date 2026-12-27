"""TriBodyClient 状态读取与远程决策拍板单测。"""

from __future__ import annotations

import json
import unittest

import httpx

from chirp.tribody_client import TriBodyClient, TriBodyUnavailableError


class TestTriBodyClient(unittest.TestCase):
    def _make_client(self, handler):
        transport = httpx.MockTransport(handler)
        http_client = httpx.Client(transport=transport)
        self.addCleanup(http_client.close)
        return TriBodyClient(base_url="http://127.0.0.1:8765", http_client=http_client)

    def test_get_state_and_tokens(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/state":
                return httpx.Response(200, json={"is_demo": False, "tasks": [], "decisions": []})
            if request.url.path == "/api/tokens":
                self.assertEqual(request.url.params.get("days"), "7")
                return httpx.Response(200, json={"days": 7, "totals": {"total": 1234}})
            return httpx.Response(404)

        client = self._make_client(handler)
        state = client.get_state()
        tokens = client.get_tokens(days=7)
        self.assertFalse(state["is_demo"])
        self.assertEqual(tokens["totals"]["total"], 1234)

    def test_resolve_decision_supports_index_and_validates_pending(self) -> None:
        captured_payload: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/state":
                return httpx.Response(
                    200,
                    json={
                        "decisions": [
                            {
                                "decision_id": "D-111111",
                                "question": "是否启用极简暗色主题？",
                                "options": ["启用", "暂不启用"],
                                "status": "pending",
                            },
                            {
                                "decision_id": "D-222222",
                                "question": "旧决策",
                                "options": ["A", "B"],
                                "status": "resolved",
                                "chosen": "A",
                            },
                        ]
                    },
                )
            if request.url.path == "/api/decisions/resolve" and request.method == "POST":
                captured_payload.update(json.loads(request.content.decode("utf-8")))
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "decision": {
                            "decision_id": "D-111111",
                            "question": "是否启用极简暗色主题？",
                            "chosen": captured_payload["chosen"],
                            "status": "resolved",
                        },
                    },
                )
            return httpx.Response(404)

        client = self._make_client(handler)
        res = client.resolve_decision("D-111111", "1")
        self.assertTrue(res["ok"])
        self.assertEqual(captured_payload, {"decision_id": "D-111111", "chosen": "启用"})

        with self.assertRaises(ValueError):
            client.resolve_decision("D-222222", "B")
        with self.assertRaises(ValueError):
            client.resolve_decision("D-999999", "A")

    def test_unavailable_raises_friendly_error(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused")

        client = self._make_client(handler)
        with self.assertRaises(TriBodyUnavailableError) as ctx:
            client.get_state()
        self.assertIn("TriBody", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
