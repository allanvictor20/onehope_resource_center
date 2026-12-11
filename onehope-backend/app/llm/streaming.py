"""
app/llm/streaming.py
────────────────────
Reads a streamed answer as it arrives and decides what can be shown to the
user straight away.

The streaming prompt (app/llm/prompt.py) asks the model for:

    the answer text…
    FOLLOW-UPS:
    - question one
    - question two

or, for a question too vague to answer:

    CLARIFY: Which training do you mean?
    - Spark
    - Lead Today

Text before FOLLOW-UPS: is shown as it arrives. The marker itself and the
suggestions after it are never shown as answer text — even when the marker
arrives split across two pieces ("FOLLOW-" then "UPS:"), because the last few
characters are held back until it's clear they aren't the start of a marker.
A clarifying reply is held back entirely and sent as buttons at the end.
Any <think>…</think> reasoning a model writes is dropped.
"""

import re

from app.llm.prompt import CLARIFY_MARKER, FOLLOW_UPS_MARKER

_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL)
_LIST_ITEM_RE = re.compile(r"^\s*(?:[-•*]|\d+[.)])\s+(.*\S)\s*$")
_THINK_OPEN = "<think>"
_DECORATION = " \t*#_"            # markdown a model may wrap a marker in
_FOLLOW_UPS_LINE_RE = re.compile(r"(?im)^[ \t*#_]*" + re.escape(FOLLOW_UPS_MARKER))


def _strip_thinking(raw: str) -> str:
    text = _THINK_RE.sub("", raw)
    open_at = text.find(_THINK_OPEN)
    if open_at != -1:                        # reasoning still being written
        text = text[:open_at]
    return text


def _find_follow_ups(body: str):
    """(start of the marker line, end of the marker) or None. The marker only
    counts at the start of a line, so "plan your follow-ups: …" mid-sentence
    isn't mistaken for it."""
    m = _FOLLOW_UPS_LINE_RE.search(body)
    return (m.start(), m.end()) if m else None


def _held_back(body: str) -> int:
    """How many characters at the end might still turn into a marker line or
    a <think> tag, and so mustn't be shown yet."""
    line = body[body.rfind("\n") + 1:]
    core = line.lstrip(_DECORATION).upper()
    if line and (not core or FOLLOW_UPS_MARKER.startswith(core)):
        return len(line)
    for k in range(min(len(_THINK_OPEN) - 1, len(body)), 0, -1):
        if body.endswith(_THINK_OPEN[:k]):
            return k
    return 0


def _is_clarify(body: str) -> bool:
    return body.lstrip(_DECORATION).upper().startswith(CLARIFY_MARKER)


def _list_items(lines, limit: int) -> list:
    items = []
    for line in lines:
        m = _LIST_ITEM_RE.match(line)
        if m:
            item = m.group(1).strip().strip("*").strip()
            if item:
                items.append(item[:120])
    return items[:limit]


class AnswerStreamParser:
    def __init__(self):
        self.raw = ""
        self.emitted = 0          # characters of the answer already handed out
        self.mode = None          # None (not yet known), "answer" or "clarify"

    def _body(self) -> str:
        return _strip_thinking(self.raw).lstrip()

    def feed(self, piece: str) -> str:
        """Adds a piece of model output; returns the new text safe to show."""
        self.raw += piece
        body = self._body()
        if not body:
            return ""
        if self.mode is None:
            # Could still become "<think>" or "CLARIFY:" — wait for more.
            core = body.lstrip(_DECORATION).upper()
            if len(body) < len(_THINK_OPEN) and _THINK_OPEN.startswith(body):
                return ""
            if len(core) < len(CLARIFY_MARKER) and CLARIFY_MARKER.startswith(core):
                return ""
            self.mode = "clarify" if _is_clarify(body) else "answer"
        if self.mode == "clarify":
            return ""

        marker = _find_follow_ups(body)
        safe_end = marker[0] if marker else len(body) - _held_back(body)
        if safe_end <= self.emitted:
            return ""
        out = body[self.emitted:safe_end]
        self.emitted = safe_end
        return out

    def finish(self) -> dict:
        """The complete, cleaned-up result once the stream has ended."""
        body = self._body()
        if self.mode == "clarify" or (self.mode is None and _is_clarify(body)):
            rest = body.lstrip(_DECORATION)[len(CLARIFY_MARKER):]
            lines = rest.strip().splitlines()
            question = (lines[0].strip().strip("*").strip() if lines else "") \
                or "Could you be a bit more specific?"
            return {"needs_clarification": True, "answer": question,
                    "suggestions": _list_items(lines[1:], 4)}

        marker = _find_follow_ups(body)
        answer = body if marker is None else body[:marker[0]]
        suggestions = [] if marker is None else _list_items(body[marker[1]:].splitlines(), 3)
        answer = answer.rstrip()
        return {"needs_clarification": False,
                "answer": answer or "Sorry, I couldn't generate a response. Please try rephrasing.",
                "suggestions": suggestions}
