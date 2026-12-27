"""本地记忆库只读模块与路径越界安全单测。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from chirp.memory_reader import MemoryVaultReader


class TestMemoryVaultReader(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.vault = Path(self.tmp.name) / "memory"
        (self.vault / "projects").mkdir(parents=True)
        (self.vault / "INDEX.md").write_text("# 总索引\n- 取景 FRAME\n", encoding="utf-8")
        (self.vault / "projects" / "frame-film-camera.md").write_text(
            "# 取景 · FRAME\n当前版本 v2.4.3 已发布。\n",
            encoding="utf-8",
        )
        self.reader = MemoryVaultReader(self.vault)

    def test_list_and_read_project_by_keyword(self) -> None:
        listed = self.reader.list_projects()
        self.assertTrue(listed["available"])
        self.assertIn("projects/frame-film-camera.md", listed["files"])

        content = self.reader.read_project("取景")
        self.assertIn("v2.4.3", content)

    def test_block_path_traversal(self) -> None:
        for bad in ("../secret.txt", "..\\..\\Windows\\win.ini", "C:\\Windows\\win.ini"):
            with self.assertRaises(ValueError):
                self.reader.read_project(bad)


if __name__ == "__main__":
    unittest.main()
