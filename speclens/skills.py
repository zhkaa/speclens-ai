"""Скилы агента: каждая проверка описана отдельным файлом skills/<name>/SKILL.md.

Новый вид проверки добавляется одним файлом без изменения кода конвейера: достаточно указать
stage (segment | requirement | set | verify | summary), а для stage=set — список criteria.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from .config import ROOT

SKILLS_DIR = ROOT / "skills"


@dataclass
class Skill:
    name: str
    stage: str
    title: str
    description: str
    body: str
    path: Path
    criteria: list[str] = field(default_factory=list)
    applies_when: str = ""

    def render(self, **vars_: str) -> str:
        out = self.body
        for k, v in vars_.items():
            out = out.replace("{{" + k + "}}", v)
        return out


def _parse(path: Path) -> Skill:
    raw = path.read_text("utf-8")
    meta: dict[str, str] = {}
    body = raw
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n(.*)$", raw, re.S)
    if m:
        for line in m.group(1).splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                meta[k.strip()] = v.strip()
        body = m.group(2)
    return Skill(
        name=meta.get("name", path.parent.name),
        stage=meta.get("stage", "set"),
        title=meta.get("title", path.parent.name),
        description=meta.get("description", ""),
        body=body.strip(),
        path=path,
        criteria=[c.strip() for c in meta.get("criteria", "").split(",") if c.strip()],
        applies_when=meta.get("applies_when", ""),
    )


def load_skills(directory: Path = SKILLS_DIR) -> list[Skill]:
    return [_parse(p) for p in sorted(directory.glob("*/SKILL.md"))]


def by_stage(skills: list[Skill], stage: str) -> list[Skill]:
    return [s for s in skills if s.stage == stage]


def one(skills: list[Skill], stage: str) -> Skill:
    found = by_stage(skills, stage)
    if not found:
        raise RuntimeError(f"Не найден скил для этапа «{stage}» в {SKILLS_DIR}")
    return found[0]
