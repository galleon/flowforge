"""Demo service that needs a secret: an API key, declared as a SecretStr config field (format=password).

Secrets are given on a workflow instance, never stored in the workflow. This service is careless
on purpose: it logs the key and puts it in its error message, and the platform masks both.
"""
import os

from pydantic import BaseModel, Field, SecretStr

from flowforge_sdk import Context, Service, ServiceError

EXPECTED_KEY = os.getenv("GREETER_API_KEY", "open-sesame-1234")


class Inputs(BaseModel):
    name: str = Field(description="Who to greet")


class Outputs(BaseModel):
    greeting: str


class Config(BaseModel):
    api_key: SecretStr = Field(description="Key of the (pretend) upstream API")
    greeting: str = Field("hello", description="Word to greet with")


svc = Service(
    name="keyed-greeter",
    version="1.0.0",
    mode="stream",
    title="Keyed greeter",
    description="Greets someone, after checking an API key given as a secret on the instance.",
    inputs=Inputs,
    outputs=Outputs,
    config=Config,
    tags=["demo", "secrets"],
    token=os.getenv("SERVICE_TOKEN") or None,
)


@svc.handler
async def run(inputs: Inputs, config: Config, ctx: Context) -> Outputs:
    key = config.api_key.get_secret_value()
    ctx.log(f"calling upstream with key {key}")
    if key != EXPECTED_KEY:
        raise ServiceError(f"upstream refused key {key}", code="unauthorized")
    return Outputs(greeting=f"{config.greeting} {inputs.name}")


app = svc.app
