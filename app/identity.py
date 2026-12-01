"""稳定身份：公式与文字片段。

设计原则
--------
1. 所有位置一律按 Unicode 码点（见 :func:`codepoint_slice`），不是 UTF-8 字节，
   也不是 UTF-16 码元；对外 API 也只收码点下标。
2. 身份 = 规范化文字 + “同一规范化文字在文档中的第几次出现”。
   位置只用于定位与留痕，不参与身份推导：学员在别处插入字符导致位置漂移，
   片段身份不变。因此不能靠“看起来一样”去认领另一处公式。
3. 规范化为 NFKC + 折叠空白 + 去首尾。不做大小写折叠（公式里大小写有别）。
4. 显示名（F1/F2…）是别名，不是身份。
"""

from __future__ import annotations

import hashlib
import unicodedata
from dataclasses import dataclass
from typing import Iterable, Optional

_SEP = "\x1f"


def normalize(text: str) -> str:
    """规格化文字，仅折叠排印层差异（NFKC + 空白）。"""
    return " ".join(unicodedata.normalize("NFKC", text).split())


def text_hash(text: str) -> str:
    return hashlib.sha256(normalize(text).encode("utf-8")).hexdigest()


def stable_id(kind: str, text: str, occurrence: int) -> str:
    raw = _SEP.join((kind, normalize(text), str(occurrence)))
    return kind + "_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


def formula_id(text: str, occurrence: int = 0) -> str:
    """同一题页组内，同一规范化公式第 occurrence 次出现时的稳定身份。"""
    return stable_id("fx", text, occurrence)


def span_id(text: str, occurrence: int = 0) -> str:
    return stable_id("sp", text, occurrence)


@dataclass(frozen=True)
class Span:
    """原文中的一个片段：码点区间 [start, end)，外加稳定身份。"""

    start: int
    end: int
    text: str
    occurrence: int
    sid: str

    @property
    def range(self) -> tuple[int, int]:
        return (self.start, self.end)

    def as_dict(self) -> dict:
        return {"start": self.start, "end": self.end, "text": self.text,
                "occurrence": self.occurrence, "id": self.sid}


@dataclass(frozen=True)
class _Fold:
    text: str                        # 折叠后的文字
    origin: tuple[tuple[int, int], ...]  # 折叠后每个字符对应的原文区间
    offset: int                      # 折叠文字在原始折叠串中的起点（去首部空白后）


def _fold(original: str) -> _Fold:
    chars: list[str] = []
    origin: list[tuple[int, int]] = []
    i, n = 0, len(original)
    while i < n:
        if original[i].isspace():
            j = i
            while j < n and original[j].isspace():
                j += 1
            chars.append(" ")
            origin.append((i, j))
            i = j
            continue
        normalized = unicodedata.normalize("NFKC", original[i])
        for k, ch in enumerate(normalized):
            chars.append(ch)
            origin.append((i, i + 1))
        i += 1
    # 首尾空白压成空串，同时裁剪 origin。
    lead = 0
    while lead < len(chars) and chars[lead] == " ":
        lead += 1
    trail = len(chars)
    while trail > lead and chars[trail - 1] == " ":
        trail -= 1
    return _Fold("".join(chars[lead:trail]), tuple(origin[lead:trail]), lead)


def occurrences(original: str, quote: str) -> list[Span]:
    """quote 在原文里的每一次出现，按码点定位并给出稳定身份。"""
    target = normalize(quote)
    if not target:
        return []
    folded = _fold(original)
    out: list[Span] = []
    start = folded.text.find(target)
    k = 0
    while start != -1:
        first = folded.origin[start]
        last = folded.origin[start + len(target) - 1]
        s, e = first[0], last[1]
        while s < e and original[s].isspace():
            s += 1
        while e > s and original[e - 1].isspace():
            e -= 1
        out.append(Span(s, e, original[s:e], k, span_id(original[s:e], k)))
        k += 1
        start = folded.text.find(target, start + len(target))
    return out


def locate(original: str, quote: str, occurrence: int = 0) -> Optional[Span]:
    found = occurrences(original, quote)
    if 0 <= occurrence < len(found):
        return found[occurrence]
    return None


def codepoint_slice(original: str, start: int, end: int) -> str:
    """按码点切片；显式做边界检查，避免把字节/码元下标误当码点用。"""
    n = len(original)
    if not (0 <= start <= end <= n):
        raise ValueError("码点区间越界：[%d, %d) 不在 0..%d 内" % (start, end, n))
    return original[start:end]


def intersects(a: tuple[int, int], b: tuple[int, int]) -> bool:
    """两个码点区间是否相交；零长度区间视为单点。"""
    a0, a1 = a if a[1] > a[0] else (a[0], a[0] + 1)
    b0, b1 = b if b[1] > b[0] else (b[0], b[0] + 1)
    return not (a1 <= b0 or b1 <= a0)


def merged_containing(original: str, ranges: Iterable[tuple[int, int]]) -> list[tuple[int, int]]:
    """把相交或相邻的区间并起来，用于“改动的连续段”。"""
    ordered = sorted(r for r in ranges if r[1] > r[0])
    out: list[tuple[int, int]] = []
    for start, end in ordered:
        if out and start <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], end))
        else:
            out.append((start, end))
    return out
