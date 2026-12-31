"""可热插拔 Agent Skills 技能引擎（标准 Markdown + YAML Frontmatter，支持飞书动态开关与按需触发）。"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .storage import BotStorage

logger = logging.getLogger(__name__)

_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n(.*)$", flags=re.DOTALL)


@dataclass
class SkillSpec:
    name: str
    title: str
    description: str
    instructions: str
    triggers: list[str] = field(default_factory=list)
    always_on: bool = False
    default_enabled: bool = True
    enabled: bool = True
    file_path: Path | None = None


def _parse_frontmatter(raw_text: str, fallback_name: str) -> SkillSpec:
    text = raw_text.lstrip("\ufeff")
    meta: dict[str, str] = {}
    body = text.strip()
    m = _FRONTMATTER_RE.match(text)
    if m:
        header, rest = m.group(1), m.group(2)
        body = rest.strip()
        for line in header.splitlines():
            clean = line.strip()
            if not clean or clean.startswith("#") or ":" not in clean:
                continue
            k, v = clean.split(":", 1)
            meta[k.strip().lower()] = v.strip().strip('"').strip("'")

    name = (meta.get("name") or fallback_name).strip().lower()
    title = (meta.get("title") or name).strip()
    desc = (meta.get("description") or "").strip()
    raw_triggers = meta.get("triggers", "")
    triggers = [
        t.strip()
        for t in re.split(r"[,，|、]", raw_triggers.strip("[]"))
        if t.strip()
    ]
    always_on = meta.get("always_on", "false").strip().lower() in ("1", "true", "yes", "on")
    default_enabled = meta.get("enabled", "true").strip().lower() not in ("0", "false", "no", "off")
    return SkillSpec(
        name=name,
        title=title,
        description=desc,
        instructions=body,
        triggers=triggers,
        always_on=always_on,
        default_enabled=default_enabled,
        enabled=default_enabled,
    )


class SkillsEngine:
    """扫描、热重载与按需路由 skills/*.md 的轻量插件化技能引擎。"""

    def __init__(self, skills_dir: Path, storage: BotStorage) -> None:
        self.skills_dir = Path(skills_dir)
        self.storage = storage
        self._skills: dict[str, SkillSpec] = {}
        self.reload()

    def reload(self, new_dir: Path | None = None) -> list[SkillSpec]:
        if new_dir is not None:
            self.skills_dir = Path(new_dir)
        loaded: dict[str, SkillSpec] = {}
        saved_states = self.storage.get_skill_states()

        if self.skills_dir.is_dir():
            for md_file in sorted(self.skills_dir.glob("*.md")):
                try:
                    raw = md_file.read_text(encoding="utf-8")
                    spec = _parse_frontmatter(raw, fallback_name=md_file.stem)
                    spec.file_path = md_file
                    spec.enabled = saved_states.get(spec.name, spec.default_enabled)
                    loaded[spec.name] = spec
                except Exception as exc:
                    logger.warning("加载技能文件 %s 失败：%s", md_file.name, exc)

        self._skills = loaded
        return list(loaded.values())

    def list_skills(self) -> list[SkillSpec]:
        return list(self._skills.values())

    def get_skill(self, query: str) -> SkillSpec | None:
        q = query.strip().lower()
        if not q:
            return None
        if q in self._skills:
            return self._skills[q]
        for spec in self._skills.values():
            if q == spec.title.lower() or q in spec.name or q in spec.title.lower():
                return spec
        return None

    def set_enabled(self, query: str, enabled: bool) -> SkillSpec | None:
        spec = self.get_skill(query)
        if spec is None:
            return None
        spec.enabled = bool(enabled)
        self.storage.set_skill_enabled(spec.name, spec.enabled)
        return spec

    def match_for_input(self, user_text: str, *, max_skills: int = 2) -> list[SkillSpec]:
        """根据用户输入按需激活匹配的技能（always_on 常驻技能不挤占按需触发名额）。"""
        text_low = (user_text or "").lower()
        always_matched: list[SkillSpec] = []
        trigger_matched: list[SkillSpec] = []
        for spec in self._skills.values():
            if not spec.enabled:
                continue
            if spec.always_on:
                always_matched.append(spec)
                continue
            if len(trigger_matched) < max_skills and any(t.lower() in text_low for t in spec.triggers):
                trigger_matched.append(spec)
        return always_matched + trigger_matched

    def build_prompt_block(self, user_text: str) -> str:
        active = self.match_for_input(user_text)
        if not active:
            return ""
        lines = ["【本轮已激活技能（请严格按以下技能规范输出）】"]
        for spec in active:
            lines.append(f"\n### 技能：{spec.title}（{spec.name}）")
            lines.append(spec.instructions)
        return "\n".join(lines)

    def format_catalog(self) -> str:
        skills = self.list_skills()
        if not skills:
            return f"技能目录 `{self.skills_dir}` 下暂无 `.md` 技能文件。"
        lines = [f"**已加载技能（{len(skills)} 套 · 支持热插拔）**", ""]
        for s in skills:
            badge = "✅ 已启用" if s.enabled else "⏸️ 已关闭"
            trig = "、".join(s.triggers[:4]) if s.triggers else ("全局生效" if s.always_on else "手动调用")
            lines.append(f"- `{s.name}` **{s.title}**（{badge}）— {s.description} *(触发：{trig})*")
        lines.append("")
        lines.append("用法：`/技能 <技能名> <内容>` 直接执行，`/开启技能` · `/关闭技能` 切换状态，往 `skills/` 新增 `.md` 后发 `/重载配置` 即生效。")
        return "\n".join(lines)
