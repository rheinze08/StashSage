"""Verified, resumable object uploads. Receipts are hints, never proof of bytes."""
from __future__ import annotations

import hashlib
import os
import shutil
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from .common import digest, read_json, sha256, under, write_json
from .snapshot import validate_bundle
from poe2trade.utils.scraper.state.locks import CategoryLock


class LocalStore:
    """Local object-store adapter for offline use and end-to-end tests."""
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.identity = "local:" + str(self.root)

    def verify(self, key, checksum, size):
        path = under(self.root, key)
        return path.is_file() and path.stat().st_size == size and sha256(path) == checksum

    def put(self, source, key, checksum):
        path = under(self.root, key)
        if sha256(source) != checksum:
            raise ValueError("Upload source changed")
        if path.exists():
            if not self.verify(key, checksum, Path(source).stat().st_size):
                raise ValueError("Refusing to replace an inconsistent immutable object")
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + ".tmp-" + uuid4().hex[:8])
        try:
            shutil.copyfile(source, temporary)
            # link() publishes atomically without replacing an existing object.
            try:
                os.link(temporary, path)
            except FileExistsError:
                if not self.verify(key, checksum, Path(source).stat().st_size):
                    raise ValueError("Conflicting immutable object")
        finally:
            temporary.unlink(missing_ok=True)


class S3Store:
    def __init__(self, bucket, *, endpoint=None, client=None):
        if not bucket or "/" in bucket:
            raise ValueError("An explicit object-storage bucket is required")
        if endpoint and (urlsplit(endpoint).scheme != "https" or urlsplit(endpoint).username):
            raise ValueError("Object-storage endpoint must use HTTPS without embedded credentials")
        if client is None:
            import boto3
            from botocore.config import Config
            client = boto3.client("s3", endpoint_url=endpoint,
                                  config=Config(retries={"max_attempts": 5, "mode": "standard"},
                                                connect_timeout=15, read_timeout=90))
        self.client, self.bucket = client, bucket
        self.identity = "s3:" + (endpoint or "aws") + "/" + bucket

    def _head(self, key):
        from botocore.exceptions import ClientError
        try:
            return self.client.head_object(Bucket=self.bucket, Key=key)
        except ClientError as exc:
            if str(exc.response.get("Error", {}).get("Code")) in {"404", "NoSuchKey", "NotFound"}:
                return None
            raise

    def verify(self, key, checksum, size):
        head = self._head(key)
        if head is None:
            return False
        if head["ContentLength"] != size or head.get("Metadata", {}).get("sha256") != checksum:
            return False
        # Multipart ETags are not SHA-256. Verify the actual remote bytes before
        # declaring a dataset ready, including when resuming an old receipt.
        body = self.client.get_object(Bucket=self.bucket, Key=key)["Body"]
        result = hashlib.sha256()
        count = 0
        try:
            for chunk in iter(lambda: body.read(1024 * 1024), b""):
                count += len(chunk)
                result.update(chunk)
        finally:
            body.close()
        return count == size and result.hexdigest() == checksum

    def put(self, source, key, checksum):
        if sha256(source) != checksum:
            raise ValueError("Upload source changed")
        if self._head(key) is not None:
            if not self.verify(key, checksum, Path(source).stat().st_size):
                raise ValueError("Refusing to replace an inconsistent immutable object")
            return
        from boto3.s3.transfer import TransferConfig
        self.client.upload_file(str(source), self.bucket, key,
                                ExtraArgs={"Metadata": {"sha256": checksum}},
                                Config=TransferConfig(multipart_threshold=64 * 1024 * 1024,
                                                      multipart_chunksize=16 * 1024 * 1024,
                                                      max_concurrency=2))

    def download_url(self, key, *, expires=300):
        if not 30 <= expires <= 604800:
            raise ValueError('Link lifetime must be between 30 seconds and 7 days')
        return self.client.generate_presigned_url("get_object",
                                                  Params={"Bucket": self.bucket, "Key": key},
                                                  ExpiresIn=expires)


def configured_store():
    bucket = os.environ.get("RESEARCH_BUCKET")
    if not bucket:
        raise ValueError("Set RESEARCH_BUCKET and configure AWS credentials locally")
    return S3Store(bucket, endpoint=os.environ.get("RESEARCH_S3_ENDPOINT"))


def publish_bundle(bundle, store, state_dir):
    bundle, state_dir = Path(bundle).resolve(), Path(state_dir).resolve()
    manifest = validate_bundle(bundle)
    build = manifest["build_id"]
    job_id = digest([build, store.identity])
    state_dir.mkdir(parents=True, exist_ok=True)
    path = state_dir / (job_id + ".json")
    with CategoryLock(state_dir / ".locks" / (job_id + ".lock"), "research-upload"):
        previous = read_json(path) if path.exists() else {}
        receipt = {"schema_version": 1, "build_id": build, "bundle": str(bundle),
                   "destination": store.identity, "state": "uploading",
                   "attempts": previous.get("attempts", 0) + 1, "objects": []}
        write_json(path, receipt)
        try:
            entries = [*manifest["artifacts"], {"path": "manifest.json", "sha256": sha256(bundle / "manifest.json"),
                                               "bytes": (bundle / "manifest.json").stat().st_size}]
            for entry in entries:
                key = f"datasets/{build}/{entry['path']}"
                if not store.verify(key, entry["sha256"], entry["bytes"]):
                    store.put(under(bundle, entry["path"]), key, entry["sha256"])
                    if not store.verify(key, entry["sha256"], entry["bytes"]):
                        raise ValueError(f"Remote checksum verification failed: {entry['path']}")
                receipt["objects"].append({"path": entry["path"], "key": key,
                                            "sha256": entry["sha256"], "bytes": entry["bytes"]})
                write_json(path, receipt)
            receipt["state"] = "uploaded"
            write_json(path, receipt)
            return receipt
        except Exception as exc:
            receipt["state"] = "failed"
            # Never put connection strings, presigned URLs or credentials in state.
            receipt["error_type"] = type(exc).__name__
            write_json(path, receipt)
            raise
