"""Request-local selection of owner facts. No model calls or external index."""

from __future__ import annotations

import re
import unicodedata
from bisect import insort
from itertools import chain
from typing import TYPE_CHECKING

from .archive import PARTICLES
from .config import MemoryBudget
from .retrieval import encode_data

if TYPE_CHECKING:
    from .store import Store

_WORD = re.compile(r"\w+(?:[.-]\w+)*")
_PARTICLE = re.compile(r"(?<=..)(?:" + "|".join(PARTICLES) + r")$")
_STOP = frozenset("""
    the an of in is are was be do does did on for to it and or with about can could would
    me my mine you your his her their what when why how which tell please remember know
    prefer preferred preference preferences favorite
    나는 내가 나의 제가 저는 우리 나한테 대해 대해서 알려줘 알려주세요 해줘 해주세요 추천해줘
    언제 어디 어떻게 무엇 뭐야 기억 메모리 관련 선호 선호하는 좋아하는 하는 있는 싶은
""".split())
# A small local vocabulary keeps common bilingual requests useful without sending data out.
_TOPICS = {
    word: group[0] for group in (
        ("회의", "미팅", "meeting", "meetings"),
        ("일정", "스케줄", "schedule", "calendar"),
        ("점심", "lunch"), ("휴가", "vacation"), ("출장", "출장지"),
        ("마감", "기한", "deadline"), ("프로젝트", "project"), ("취미", "hobby", "hobbies"),
    ) for word in group
}


def _terms(text: str, *, limit: int | None = None) -> set[str]:
    terms = set()
    for original in _WORD.findall(unicodedata.normalize("NFKC", text)):
        token = original.casefold()
        if token in _STOP or (len(token) < 2 and not original.isupper()):
            continue
        if not token.isascii():
            token = _PARTICLE.sub("", token)
        if token not in _STOP:
            terms.add(_TOPICS.get(token, token))
            if limit and len(terms) >= limit:
                break
    return terms


def _match(query: set[str], identifiers: set[str], text: str) -> int:
    terms = _terms(text)
    if identifiers and identifiers.isdisjoint(terms):
        return 0
    if "취미" in query and terms.intersection({"plays", "playing", "hiking", "cycling", "swimming", "취미활동"}):
        terms.add("취미")
    # Prefer whole words. Allow a Korean query to find a compound such as 점심시간.
    score = 2 * len(query & terms)
    for word in query - terms:
        if re.fullmatch("[가-힣]+", word) and any(t.startswith(word) for t in terms):
            score += 1
    return score


def select_facts(store: Store, configured: list[str], query: str, budget: MemoryBudget,
                 *, visibilities: set[str] | None = None, list_profile: bool = False,
                 selected_ids: list[str] | None = None) -> list[str]:
    """Bound both the shortlist and the final JSON array, including escaping and delimiters.

    Only the legacy model-free profile response can list static configuration.
    Saved memories always need a match.
    """
    if not budget.max_items or budget.max_chars < 5:
        return []
    terms = _terms(query[:4096], limit=32)
    # Generic words such as "deadline" must not select a pinned fact about a different project.
    identifiers = set()
    if "프로젝트" in terms and len(terms) > 1:
        terms.remove("프로젝트")
        identifiers = {t for t in terms if t.isascii() and t not in {"status", "update", "plan", "team"}}
    else:
        terms = {t for t in terms if len(t) >= 2}
    if not terms and not list_profile:
        return []
    rows = store.active_memories(visibilities=visibilities, max_chars=budget.max_chars)
    static = ({"text": text} for text in configured)
    best = []
    # Keep extra choices so a long fact that won't fit needn't displace a shorter one.
    shortlist = 4 * budget.max_items
    for row in chain(static, rows):
        raw = row["text"]
        if not isinstance(raw, str) or len(raw) > budget.max_chars:
            continue
        text = " ".join(raw.split())
        if not text:
            continue
        score = 1 if list_profile and "id" not in row else _match(terms, identifiers, text)
        if not score:
            continue
        cost = len(encode_data(text)) + 1  # comma or opening bracket
        if cost + 1 > budget.max_chars:
            continue
        priority = int(bool(row.get("pinned"))) + int(bool(row.get("user_confirmed")))
        confidence = row.get("confidence")
        rank = (priority, score, confidence if confidence is not None else 0.5, row.get("created") or "")
        key = unicodedata.normalize("NFKC", text).casefold()
        candidate = (rank, key, text, cost, row.get("id", ""))
        if len(best) == shortlist and candidate <= best[0]:
            continue
        duplicate = next((item for item in best if item[1] == key), None)
        if duplicate:
            if candidate <= duplicate:
                continue
            best.remove(duplicate)
        insort(best, candidate)
        if len(best) > shortlist:
            best.pop(0)

    left = budget.max_chars - 1  # closing bracket
    selected = []
    for _, _, text, cost, mid in reversed(best):
        if cost <= left:
            selected.append(text)
            if mid and selected_ids is not None:
                selected_ids.append(mid)
            left -= cost
            if len(selected) == budget.max_items:
                break
    return selected


def render_facts(facts: list[str]) -> str:
    """Keep memory data separate from instructions and use the exact encoding budgeted above."""
    return encode_data(facts) if facts else ""
