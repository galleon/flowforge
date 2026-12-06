"""Demo file service: gzip-compresses a file. Shows file inputs and outputs."""
import gzip
import hashlib
import os

from pydantic import BaseModel, Field

from flowforge_sdk import Artifact, Context, Service


class Inputs(BaseModel):
    file: Artifact = Field(description="Any file")


class Outputs(BaseModel):
    archive: Artifact = Field(description="The gzip-compressed file")
    original_size: int
    compressed_size: int
    ratio: float = Field(description="compressed / original")
    sha256: str = Field(description="SHA-256 of the original file")


class Config(BaseModel):
    level: int = Field(6, ge=1, le=9, description="Compression level")


svc = Service(
    name="gzip-file",
    version="1.0.0",
    mode="sync",
    title="Gzip a file",
    description="Compresses a file with gzip and returns the archive with size statistics.",
    inputs=Inputs,
    outputs=Outputs,
    config=Config,
    tags=["demo", "files"],
    token=os.getenv("SERVICE_TOKEN") or None,
)


@svc.handler
def run(inputs: Inputs, config: Config, ctx: Context) -> Outputs:
    data = ctx.read_artifact(inputs.file)
    packed = gzip.compress(data, compresslevel=config.level)
    name = (inputs.file.filename or "file") + ".gz"
    archive = ctx.write_artifact(packed, name, "application/gzip")
    return Outputs(
        archive=archive,
        original_size=len(data),
        compressed_size=len(packed),
        ratio=round(len(packed) / len(data), 4) if data else 0.0,
        sha256=hashlib.sha256(data).hexdigest(),
    )


app = svc.app
