"""TriBodyWatcher 冷启动静默建基线、增量去重播报与定时日报单测。"""

from __future__ import annotations

import datetime as dt
import tempfile
import unittest
from pathlib import Path
from typing import Any

from chirp.channels.base import BaseChannel, OutboundMessage
from chirp.config import BotConfig
from chirp.storage import BotStorage
from chirp.watcher import TriBodyWatcher


class FakeTriBodyClient:
    def __init__(self, state: dict[str, Any]) -> None:
        self.state = state

    def get_state(self) -> dict[str, Any]:
        return self.state

    def get_tokens(self, days: int = 7) -> dict[str, Any]:
        return {
            "days": days,
            "totals": {"hub": 1000, "executor": 2000, "advisor": 500, "total": 3500},
        }


class DummyChannel(BaseChannel):
    name = "dummy"

    def __init__(self) -> None:
        self.sent: list[OutboundMessage] = []

    @property
    def enabled(self) -> bool:
        return True

    def send_report(self, message: OutboundMessage) -> bool:
        self.sent.append(message)
        return True


class TestTriBodyWatcher(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.storage = BotStorage(Path(self.tmp.name) / "bot.db")
        self.addCleanup(self.storage.close)
        self.config = BotConfig(
            quota_alert_threshold=20.0,
            daily_report_time="21:30",
            data_dir=Path(self.tmp.name),
        )

    def test_seed_then_detect_new_events_without_duplicates(self) -> None:
        initial_state = {
            "quotas": {
                "hub": {"remaining_pct": 85.0},
                "executor": {"remaining_pct": 70.0},
                "advisor": {"remaining_pct": 60.0},
            },
            "tasks": [
                {
                    "task_id": "T-OLD",
                    "title": "旧已完成任务",
                    "project": "demo",
                    "owner": "executor",
                    "status": "done",
                    "progress": 100,
                    "receipt_verified": True,
                }
            ],
            "decisions": [],
            "dispatches": [],
        }
        client = FakeTriBodyClient(initial_state)
        ch = DummyChannel()
        watcher = TriBodyWatcher(self.config, self.storage, client, [ch])  # type: ignore[arg-type]

        # 第一次轮询：冷启动静默建基线（未到 21:30，不刷历史旧消息）
        morning = dt.datetime(2026, 12, 24, 10, 0)
        first = watcher.poll_once(now=morning)
        self.assertEqual(first, [])

        # 新增完成任务 + 新待决策 + 额度低于阈值
        client.state = {
            "quotas": {
                "hub": {"remaining_pct": 80.0},
                "executor": {"remaining_pct": 15.0, "resets_at": "2026-12-24T18:00:00Z"},
                "advisor": {"remaining_pct": 55.0},
            },
            "tasks": initial_state["tasks"]
            + [
                {
                    "task_id": "T-NEW",
                    "title": "实现飞书长连接机器人",
                    "project": "TriBody-Bot",
                    "owner": "executor",
                    "status": "done",
                    "progress": 100,
                    "receipt_verified": True,
                    "notes": "全部单测通过",
                }
            ],
            "decisions": [
                {
                    "decision_id": "D-NEW01",
                    "question": "日报默认发送时间选几点？",
                    "options": ["21:30", "22:00"],
                    "recommended": "21:30",
                    "status": "pending",
                }
            ],
            "dispatches": [
                {
                    "event_id": "EV-R01",
                    "source": "executor",
                    "target": "hub",
                    "kind": "receipt",
                    "summary": "已交付核心模块",
                }
            ],
        }

        second = watcher.poll_once(now=morning)
        titles = [m.title for m in second]
        self.assertEqual(len(second), 4)
        self.assertTrue(any("成果进展" in t for t in titles))
        self.assertTrue(any("协作回执" in t for t in titles))
        self.assertTrue(any("拍板决策" in t for t in titles))
        self.assertTrue(any("额度预警" in t for t in titles))

        # 相同状态再次轮询应全部去重，不再重复发送
        third = watcher.poll_once(now=morning)
        self.assertEqual(third, [])

        # 到达 21:35 触发一次每日成果汇报，当天再次轮询不重复
        night = dt.datetime(2026, 12, 24, 21, 35)
        fourth = watcher.poll_once(now=night)
        self.assertEqual(len(fourth), 1)
        self.assertIn("每日成果汇报", fourth[0].title)

        fifth = watcher.poll_once(now=dt.datetime(2026, 12, 24, 21, 50))
        self.assertEqual(fifth, [])


if __name__ == "__main__":
    unittest.main()
