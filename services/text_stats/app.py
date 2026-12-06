"""Demo sync service: basic text statistics."""
import os
import re
from collections import Counter

from pydantic import BaseModel, Field

from flowforge_sdk import Context, Service


class Inputs(BaseModel):
    text: str = Field(description="Text to analyse")


class WordCount(BaseModel):
    word: str
    count: int


class Outputs(BaseModel):
    chars: int
    words: int
    lines: int
    top_words: list[WordCount]


class Config(BaseModel):
    top_n: int = Field(5, ge=1, le=100, description="How many frequent words to return")
    lowercase: bool = True


svc = Service(
    name="text-stats",
    version="1.0.0",
    mode="sync",
    title="Text statistics",
    description="Counts characters, words and lines; returns the most frequent words.",
    inputs=Inputs,
    outputs=Outputs,
    config=Config,
    tags=["text", "demo"],
    token=os.getenv("SERVICE_TOKEN") or None,
)


@svc.handler
def run(inputs: Inputs, config: Config, ctx: Context) -> Outputs:
    text = inputs.text.lower() if config.lowercase else inputs.text
    words = re.findall(r"\w+", text)
    top = Counter(words).most_common(config.top_n)
    return Outputs(
        chars=len(inputs.text),
        words=len(words),
        lines=inputs.text.count("\n") + 1 if inputs.text else 0,
        top_words=[WordCount(word=w, count=c) for w, c in top],
    )


app = svc.app
