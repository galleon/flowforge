"""Demo stream service: counts up slowly, streaming each number and reporting progress."""
import asyncio
import os

from pydantic import BaseModel, Field

from flowforge_sdk import Context, Service


class Inputs(BaseModel):
    count: int = Field(10, ge=1, le=10_000, description="How many numbers to emit")


class Outputs(BaseModel):
    total: int = Field(description="Sum of the emitted numbers")
    emitted: int


class Emitted(BaseModel):
    value: int = Field(description="The number just counted")


class Config(BaseModel):
    delay_s: float = Field(0.5, ge=0, le=60, description="Pause between two numbers")


svc = Service(
    name="slow-counter",
    version="1.0.0",
    mode="stream",
    title="Slow counter",
    description="Emits 1..count with a delay, streaming each value. Useful to test long-running and streaming nodes.",
    inputs=Inputs,
    outputs=Outputs,
    config=Config,
    emits=Emitted,
    tags=["demo", "stream"],
    token=os.getenv("SERVICE_TOKEN") or None,
)


@svc.handler
async def run(inputs: Inputs, config: Config, ctx: Context) -> Outputs:
    total = 0
    for i in range(1, inputs.count + 1):
        await asyncio.sleep(config.delay_s)
        total += i
        ctx.emit({"value": i})
        ctx.progress(i / inputs.count, f"{i}/{inputs.count}")
    ctx.log(f"done, total={total}")
    return Outputs(total=total, emitted=inputs.count)


app = svc.app
