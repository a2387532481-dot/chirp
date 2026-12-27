"""本地跨对话记忆库只读检索模块（严格防路径越界）。"""

from __future__ import annotations

from pathlib import Path
from typing import Any


class MemoryVaultReader:
    """只读访问本地持久化记忆库目录（默认 D:\\AgentData\\memory）。"""

    def __init__(self, vault_dir: Path) -> None:
        self.vault_dir = Path(vault_dir).resolve()

    def _safe_resolve(self, relative_path: str) -> Path:
        raw = relative_path.strip()
        if not raw:
            raise ValueError("文件路径不能为空。")
        candidate_input = Path(raw)
        if candidate_input.is_absolute() or ".." in candidate_input.parts:
            raise ValueError(f"非法路径访问：{relative_path}")
        resolved = (self.vault_dir / candidate_input).resolve()
        try:
            resolved.relative_to(self.vault_dir)
        except ValueError as exc:
            raise ValueError(f"非法路径访问（超出记忆库目录）：{relative_path}") from exc
        return resolved

    def _collect_markdown_files(self) -> list[Path]:
        if not self.vault_dir.is_dir():
            return []
        files: list[Path] = []
        for pattern in ("*.md", "projects/*.md"):
            for path in sorted(self.vault_dir.glob(pattern)):
                if path.is_file():
                    files.append(path)
        return files

    def list_projects(self) -> dict[str, Any]:
        """返回记忆库索引内容与全部可读档案清单。"""
        if not self.vault_dir.is_dir():
            return {
                "available": False,
                "vault_dir": str(self.vault_dir),
                "message": f"未找到本地记忆库目录：{self.vault_dir}",
                "files": [],
                "index_content": "",
            }

        files = [
            path.relative_to(self.vault_dir).as_posix()
            for path in self._collect_markdown_files()
        ]
        index_path = self.vault_dir / "INDEX.md"
        index_content = index_path.read_text(encoding="utf-8", errors="replace") if index_path.is_file() else ""
        return {
            "available": True,
            "vault_dir": str(self.vault_dir),
            "files": files,
            "index_content": index_content,
        }

    def read_project(self, name: str, max_chars: int = 6000) -> str:
        """按文件名或关键词只读检索对应记忆档案。"""
        query = name.strip()
        if not query:
            raise ValueError("请提供要查询的项目名称或档案名。")

        # 显式阻断路径穿越与绝对路径
        if ".." in Path(query).parts or Path(query).is_absolute() or ":" in query:
            raise ValueError(f"非法路径访问：{query}")

        if not self.vault_dir.is_dir():
            return f"本地记忆库目录不存在：{self.vault_dir}"

        all_files = self._collect_markdown_files()
        if not all_files:
            return "本地记忆库中暂无可读的 Markdown 档案。"

        # 1. 精确相对路径或文件名匹配
        normalized_candidates = [
            query,
            f"{query}.md" if not query.lower().endswith(".md") else query,
            f"projects/{query}",
            f"projects/{query}.md" if not query.lower().endswith(".md") else f"projects/{query}",
        ]
        for rel in normalized_candidates:
            try:
                candidate = self._safe_resolve(rel)
            except ValueError:
                continue
            if candidate.is_file():
                return self._read_truncated(candidate, max_chars)

        # 2. 按文件名模糊匹配
        q_lower = query.lower()
        for path in all_files:
            rel_posix = path.relative_to(self.vault_dir).as_posix().lower()
            if q_lower in rel_posix or q_lower in path.stem.lower():
                return self._read_truncated(path, max_chars)

        # 3. 按档案正文标题/中文关键词匹配（优先 projects/ 下的独立档案）
        prioritized = sorted(all_files, key=lambda p: (0 if p.parent.name == "projects" else 1, p.name))
        for path in prioritized:
            text = path.read_text(encoding="utf-8", errors="replace")
            if q_lower in text.lower():
                return self._read_truncated(path, max_chars, preloaded=text)

        available = "、".join(p.relative_to(self.vault_dir).as_posix() for p in all_files)
        return f"未找到与「{query}」匹配的记忆库档案。可用档案：{available}"

    def _read_truncated(self, path: Path, max_chars: int, preloaded: str | None = None) -> str:
        content = preloaded if preloaded is not None else path.read_text(encoding="utf-8", errors="replace")
        rel = path.relative_to(self.vault_dir).as_posix()
        header = f"【记忆库档案：{rel}】\n\n"
        if len(content) > max_chars:
            return header + content[:max_chars].rstrip() + "\n\n……（内容较长，已截断）"
        return header + content.strip()
