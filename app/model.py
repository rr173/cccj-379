"""角色与主体。"""

from __future__ import annotations

from dataclasses import dataclass

# 角色：
#   student  学员：提交题页、发更正、看自己的成绩
#   reviewer 评阅员：写评分、认领复评
#   lead     第三人裁决者（首席评阅）：裁决两份评分冲突
#   course   课程组：发布结果
#   mock     模拟账号：可查看评阅原文（学员/评阅员同理，但 mock 专用于演示与审计）
ROLES = frozenset({"student", "reviewer", "lead", "course", "mock"})

STAFF_ROLES = frozenset({"reviewer", "lead", "course", "mock"})


@dataclass(frozen=True)
class Principal:
    id: str
    role: str
    display_name: str = ""

    @property
    def is_staff(self) -> bool:
        return self.role in STAFF_ROLES


