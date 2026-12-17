"""File storage over the S3 API (SeaweedFS, AWS S3, Garage, … — anything S3-compatible).

Artifacts are referenced in data as {"$artifact": "s3://<bucket>/<key>", "content_type", "size", "filename"}.

- The browser never talks to S3: it uploads through the API and downloads through short-lived
  links signed by the API (see routers/artifacts.py), so storage can stay on a private network.
- Services get pre-signed S3 URLs: a GET URL on each input file and, per invocation, a POST
  policy that only allows writing under runs/<run_id>/<node_id>/.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import re
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
from typing import IO, Any

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from .config import Settings, get_settings
from .contract import ARTIFACT_KEY

log = logging.getLogger("flowforge.storage")


class StorageError(Exception):
    pass


def safe_filename(name: str | None) -> str:
    name = (name or "file").replace("\\", "/").rsplit("/", 1)[-1]
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._") or "file"
    return name[:120]


@dataclass
class ObjectInfo:
    size: int
    content_type: str | None
    etag: str | None = None  # content fingerprint (MD5 for single-part uploads)


class Storage:
    def __init__(self, s: Settings):
        if not s.s3_endpoint:
            raise StorageError("file storage is not configured (FLOWFORGE_S3_ENDPOINT)")
        self.bucket = s.s3_bucket
        self.ttl = s.artifact_url_ttl_s
        self.max_bytes = s.max_artifact_mb * 1024 * 1024
        self._secret = s.secret_key.encode()
        cfg = Config(signature_version="s3v4", s3={"addressing_style": "path"}, retries={"max_attempts": 3})
        common = dict(aws_access_key_id=s.s3_access_key, aws_secret_access_key=s.s3_secret_key,
                      region_name=s.s3_region, config=cfg)
        self.client = boto3.client("s3", endpoint_url=s.s3_endpoint, **common)
        # Signing is local (no network): this client only builds URLs for services.
        self.signer = boto3.client("s3", endpoint_url=s.s3_service_endpoint or s.s3_endpoint, **common)
        self._bucket_ready = False

    # ------------------------------------------------------------------ refs & keys
    def ref(self, key: str, **meta: Any) -> dict:
        return {ARTIFACT_KEY: f"s3://{self.bucket}/{key}", **{k: v for k, v in meta.items() if v is not None}}

    def key_of(self, ref: dict) -> str:
        """The object key of a reference, refusing anything outside our bucket."""
        uri = ref.get(ARTIFACT_KEY, "")
        prefix = f"s3://{self.bucket}/"
        if not isinstance(uri, str) or not uri.startswith(prefix) or len(uri) == len(prefix) or ".." in uri:
            raise StorageError(f"not an artifact of this platform: {uri!r}")
        return uri[len(prefix):]

    @staticmethod
    def upload_key(filename: str | None) -> str:
        return f"uploads/{datetime.now(timezone.utc):%Y/%m}/{uuid.uuid4().hex}/{safe_filename(filename)}"

    @staticmethod
    def run_prefix(run_id: str, node_id: str) -> str:
        # node_id may be "<node>/<item>" for one item of a loop: one folder per item.
        return f"runs/{safe_filename(run_id)}/" + "".join(f"{safe_filename(part)}/" for part in node_id.split("/") if part)

    # -------------------------------------------------------------------- S3 calls
    async def _call(self, fn, *args, **kw):
        try:
            return await asyncio.to_thread(fn, *args, **kw)
        except ClientError as e:
            raise StorageError(e.response.get("Error", {}).get("Message") or str(e)) from e
        except Exception as e:  # connection errors
            raise StorageError(f"storage unreachable: {e}") from e

    async def ensure_bucket(self) -> None:
        if self._bucket_ready:
            return
        try:
            await asyncio.to_thread(self.client.head_bucket, Bucket=self.bucket)
        except ClientError:
            await self._call(self.client.create_bucket, Bucket=self.bucket)
            log.info("created bucket %s", self.bucket)
        except Exception as e:
            raise StorageError(f"storage unreachable: {e}") from e
        self._bucket_ready = True

    async def put(self, fileobj: IO[bytes], key: str, content_type: str | None) -> None:
        await self.ensure_bucket()
        extra = {"ContentType": content_type} if content_type else {}
        await self._call(self.client.upload_fileobj, fileobj, self.bucket, key, ExtraArgs=extra)

    async def head(self, key: str) -> ObjectInfo | None:
        try:
            r = await asyncio.to_thread(self.client.head_object, Bucket=self.bucket, Key=key)
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
                return None
            raise StorageError(str(e)) from e
        except Exception as e:
            raise StorageError(f"storage unreachable: {e}") from e
        return ObjectInfo(size=r["ContentLength"], content_type=r.get("ContentType"),
                          etag=(r.get("ETag") or "").strip('"') or None)

    async def list(self, prefix: str, max_keys: int = 20_000) -> tuple[list[dict], bool]:
        """Objects under `prefix`: [{key, size, modified}], and whether the listing stopped at max_keys."""
        await self.ensure_bucket()

        def run():
            out, token = [], None
            while True:
                kw = {"Bucket": self.bucket, "Prefix": prefix, "MaxKeys": min(1000, max_keys - len(out))}
                if token:
                    kw["ContinuationToken"] = token
                r = self.client.list_objects_v2(**kw)
                out += [{"key": o["Key"], "size": o["Size"], "modified": o["LastModified"]} for o in r.get("Contents", [])]
                token = r.get("NextContinuationToken")
                if not r.get("IsTruncated") or not token:
                    return out, False
                if len(out) >= max_keys:
                    return out, True

        return await self._call(run)

    async def delete(self, keys: list[str]) -> None:
        """Delete objects (missing ones are fine)."""
        def run():
            for i in range(0, len(keys), 1000):
                r = self.client.delete_objects(Bucket=self.bucket, Delete={"Objects": [{"Key": k} for k in keys[i:i + 1000]],
                                                                         "Quiet": True})
                if r.get("Errors"):
                    e = r["Errors"][0]
                    raise StorageError(f"could not delete {e.get('Key')}: {e.get('Message')}")

        if keys:
            await self._call(run)

    async def open(self, key: str):
        r = await self._call(self.client.get_object, Bucket=self.bucket, Key=key)
        return r["Body"], ObjectInfo(size=r["ContentLength"], content_type=r.get("ContentType"))

    # ----------------------------------------------------------- URLs for services
    def presign_get(self, key: str) -> str:
        return self.signer.generate_presigned_url("get_object", Params={"Bucket": self.bucket, "Key": key}, ExpiresIn=self.ttl)

    def presign_upload(self, prefix: str) -> dict:
        """POST policy: the service may write any key under `prefix` (and only there)."""
        post = self.signer.generate_presigned_post(
            self.bucket, prefix + "${filename}",
            Conditions=[["starts-with", "$key", prefix], ["starts-with", "$Content-Type", ""],
                        ["content-length-range", 0, self.max_bytes]],
            ExpiresIn=self.ttl,
        )
        return {"url": post["url"], "fields": post["fields"], "prefix": prefix, "max_bytes": self.max_bytes}

    # ----------------------------------------------------------- URLs for browsers
    def _sig(self, key: str, exp: int) -> str:
        return hmac.new(self._secret, f"artifact\n{key}\n{exp}".encode(), hashlib.sha256).hexdigest()

    def browser_link(self, key: str, ttl: int = 600) -> tuple[str, int]:
        exp = int(time.time()) + ttl
        return f"/api/artifacts/raw/{key}?exp={exp}&sig={self._sig(key, exp)}", exp

    def check_link(self, key: str, exp: int, sig: str) -> bool:
        return exp >= time.time() and hmac.compare_digest(sig, self._sig(key, exp))


@lru_cache
def _storage(endpoint: str | None) -> Storage | None:
    s = get_settings()
    return Storage(s) if s.s3_endpoint else None


def get_storage() -> Storage | None:
    """None when file storage is not configured."""
    return _storage(get_settings().s3_endpoint)
