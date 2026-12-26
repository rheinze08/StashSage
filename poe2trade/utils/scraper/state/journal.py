import hashlib
import json
import os
from pathlib import Path

try:
    from ..core.file_io import replace_with_retry
except ImportError:
    from core.file_io import replace_with_retry


class CorruptStateError(RuntimeError):
    pass


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2, sort_keys=True)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    replace_with_retry(temporary, path)


def load_json(path, *, source_of_truth=True, default=None):
    try:
        with open(path, "r", encoding="utf-8") as stream:
            return json.load(stream)
    except FileNotFoundError:
        if default is not None:
            return default
        raise
    except (OSError, json.JSONDecodeError) as exc:
        if not source_of_truth and default is not None:
            return default
        raise CorruptStateError(f"Cannot read durable state {path}: {exc}") from exc


def append_jsonl(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(value, ensure_ascii=False, sort_keys=True) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def read_jsonl(path, *, tolerate_torn_tail=True):
    records = []
    with open(path, "r", encoding="utf-8") as stream:
        lines = stream.readlines()
    for index, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError as exc:
            if tolerate_torn_tail and index == len(lines) - 1 and not line.endswith("\n"):
                break
            raise CorruptStateError(f"Invalid JSONL record {path}:{index + 1}") from exc
    return records
