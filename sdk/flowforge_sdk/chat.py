"""Conversations: the earlier turns of a chat, as a service input.

A chat assistant's workflow gets `history` (the conversation so far, oldest first) next to the new
`message`; services that call a model take it as an input and put it before the new prompt:

    class Inputs(BaseModel):
        prompt: str
        history: list[Turn] = Field(default_factory=list, description=HISTORY_HELP)

    messages = history_messages(inputs.history) + [{"role": "user", "content": inputs.prompt}]
"""
from typing import Literal

from pydantic import BaseModel, Field

HISTORY_HELP = "Earlier turns of the conversation, oldest first (map params.history in a chat assistant)"


class Turn(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(description="What was said, as text")


def history_messages(history: list[Turn] | list[dict] | None) -> list[dict]:
    """The turns as model messages that a new user message can follow: alternating, starting with the
    user and ending with the assistant (as every API accepts). Consecutive turns of the same speaker
    are merged; empty ones and an opening assistant greeting are dropped."""
    out: list[dict] = []
    for t in history or []:
        role, content = (t.role, t.content) if isinstance(t, Turn) else (t.get("role"), t.get("content"))
        if role not in ("user", "assistant") or not isinstance(content, str) or not content.strip():
            continue
        if not out and role == "assistant":
            continue
        if out and out[-1]["role"] == role:
            out[-1]["content"] += "\n\n" + content
        else:
            out.append({"role": role, "content": content})
    if out and out[-1]["role"] == "user":  # (an unanswered message: it goes with the new one)
        out.pop()
    return out
