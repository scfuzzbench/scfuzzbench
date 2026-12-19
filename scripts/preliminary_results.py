#!/usr/bin/env python3
"""Discover, verify, analyze, watermark, and publish preliminary checkpoints."""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import mimetypes
import math
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import zipfile


RUN_SCHEMA = "scfuzzbench-preliminary-run/v1"
SNAPSHOT_SCHEMA = "scfuzzbench-preliminary-snapshot/v1"
RESULT_SCHEMA = "scfuzzbench-preliminary-analysis/v1"
FINALIZED_SCHEMA = "scfuzzbench-preliminary-finalized/v1"
SNAPSHOT_SET_SCHEMA = "scfuzzbench-preliminary-snapshot-set/v1"
RUN_ID_PATTERN = r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}"
UUID_PATTERN = r"[0-9a-f]{32}"
RUN_KEY_RE = re.compile(
    rf"^preliminary/(?P<run>{RUN_ID_PATTERN})/(?P<uuid>{UUID_PATTERN})/run\.json$"
)
SNAPSHOT_KEY_RE = re.compile(
    rf"^preliminary/(?P<run>{RUN_ID_PATTERN})/(?P<uuid>{UUID_PATTERN})/"
    r"snapshots/(?P<checkpoint>[0-9]{6})/(?P<identity>[A-Za-z0-9][A-Za-z0-9._-]{0,255})/snapshot\.zip$"
)
ANALYSIS_META_RE = re.compile(
    rf"^preliminary/(?P<run>{RUN_ID_PATTERN})/(?P<uuid>{UUID_PATTERN})/"
    r"analysis/(?P<checkpoint>[0-9]{6})/preliminary\.json$"
)
FINALIZED_KEY_RE = re.compile(
    rf"^preliminary/(?P<run>{RUN_ID_PATTERN})/(?P<uuid>{UUID_PATTERN})/finalized\.json$"
)
SAFE_LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,199}$")
MAX_JSON_BYTES = 1024 * 1024
MAX_ARCHIVE_BYTES = 2 * 1024 * 1024 * 1024
MAX_SNAPSHOT_FILES = 512
MAX_SNAPSHOT_FILE_BYTES = 512 * 1024 * 1024
MAX_SNAPSHOT_TOTAL_BYTES = 2 * 1024 * 1024 * 1024
MAX_CAPTURE_LATENESS_SECONDS = 300
MAX_SETUP_GRACE_SECONDS = 3600
MAX_PUBLISHED_FILES = 2_048
COPY_CHUNK_BYTES = 1024 * 1024
MAX_LIST_PAGES = 64
MAX_LIST_KEYS = 50_000
MAX_RUN_MANIFESTS = 128
MAX_SELECTED_RUNS = 16
MAX_SNAPSHOTS_PER_CHECKPOINT = 80
MAX_CHECKPOINT_ARCHIVE_BYTES = 8 * 1024 * 1024 * 1024
MAX_CHECKPOINT_EXPANDED_BYTES = 8 * 1024 * 1024 * 1024


def utc_iso(epoch: int) -> str:
    return dt.datetime.fromtimestamp(epoch, tz=dt.timezone.utc).isoformat().replace(
        "+00:00", "Z"
    )


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(COPY_CHUNK_BYTES), b""):
            digest.update(chunk)
    return digest.hexdigest()


def run_prefix(run_id: str, benchmark_uuid: str) -> str:
    key = f"preliminary/{run_id}/{benchmark_uuid}"
    if not RUN_KEY_RE.fullmatch(f"{key}/run.json"):
        raise ValueError("unsafe preliminary run identity")
    return key


def analysis_prefix(run_id: str, benchmark_uuid: str, checkpoint: int) -> str:
    if checkpoint < 1 or checkpoint > 999999:
        raise ValueError("checkpoint is out of range")
    return f"{run_prefix(run_id, benchmark_uuid)}/analysis/{checkpoint:06d}"


def assert_preliminary_key(key: str) -> None:
    if not key.startswith("preliminary/"):
        raise ValueError(f"refusing non-preliminary S3 key: {key}")
    if any(part in {"", ".", ".."} for part in PurePosixPath(key).parts):
        raise ValueError(f"unsafe S3 key: {key}")


def aws_json(args: list[str]) -> dict:
    output = subprocess.check_output(["aws", *args, "--output", "json"], text=True)
    return json.loads(output) if output.strip() else {}


def list_keys(bucket: str, prefix: str) -> list[str]:
    keys: list[str] = []
    token = ""
    pages = 0
    while True:
        pages += 1
        if pages > MAX_LIST_PAGES:
            raise ValueError(
                f"S3 listing exceeded {MAX_LIST_PAGES} pages under {prefix}"
            )
        args = ["s3api", "list-objects-v2", "--bucket", bucket, "--prefix", prefix]
        if token:
            args.extend(["--continuation-token", token])
        payload = aws_json(args)
        contents = payload.get("Contents", [])
        if not isinstance(contents, list):
            raise ValueError("S3 listing Contents must be a list")
        page_keys = [
            str(item["Key"])
            for item in contents
            if isinstance(item, dict) and "Key" in item
        ]
        if len(page_keys) != len(contents):
            raise ValueError("S3 listing contained an invalid object entry")
        if len(keys) + len(page_keys) > MAX_LIST_KEYS:
            raise ValueError(
                f"S3 listing exceeded {MAX_LIST_KEYS} keys under {prefix}"
            )
        keys.extend(page_keys)
        if not payload.get("IsTruncated"):
            return keys
        token = str(payload.get("NextContinuationToken", ""))
        if not token:
            raise RuntimeError("S3 pagination was truncated without a continuation token")


def read_s3_json(bucket: str, key: str) -> dict:
    assert_preliminary_key(key)
    with tempfile.TemporaryDirectory(prefix="scfuzzbench-preliminary-json-") as tmp:
        path = Path(tmp) / "object.json"
        _download_verified_object(
            bucket,
            key,
            path,
            max_bytes=MAX_JSON_BYTES,
        )
        value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"{key} must contain a JSON object")
    return value


def _positive_int(value: object, name: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a positive integer")
    try:
        parsed = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be a positive integer") from None
    if parsed <= 0 or str(value).strip() not in {str(parsed), f"{parsed}.0"}:
        raise ValueError(f"{name} must be a positive integer")
    return parsed


def _nonnegative_int(value: object, name: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a non-negative integer")
    try:
        parsed = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be a non-negative integer") from None
    if parsed < 0 or str(value).strip() not in {str(parsed), f"{parsed}.0"}:
        raise ValueError(f"{name} must be a non-negative integer")
    return parsed


def validate_run_manifest(manifest: dict, *, run_id: str, benchmark_uuid: str) -> dict:
    run_prefix(run_id, benchmark_uuid)
    if manifest.get("schema") != RUN_SCHEMA:
        raise ValueError("invalid preliminary run schema")
    if manifest.get("run_id") != run_id:
        raise ValueError("run manifest run_id does not match its key")
    if manifest.get("benchmark_uuid") != benchmark_uuid:
        raise ValueError("run manifest benchmark_uuid does not match its key")
    started = _positive_int(manifest.get("run_started_at_epoch"), "run_started_at_epoch")
    try:
        timeout_hours = float(manifest.get("timeout_hours"))
    except (TypeError, ValueError):
        raise ValueError("timeout_hours must be positive") from None
    if not math.isfinite(timeout_hours) or timeout_hours < 0.25 or timeout_hours > 72:
        raise ValueError("timeout_hours must be in [0.25, 72]")
    preliminary = manifest.get("preliminary")
    if not isinstance(preliminary, dict):
        raise ValueError("run manifest is missing preliminary settings")
    enabled_raw = preliminary.get("enabled")
    if not isinstance(enabled_raw, bool):
        raise ValueError("preliminary.enabled must be a boolean")
    enabled = enabled_raw
    interval_raw = preliminary.get("interval_seconds", 0)
    if enabled:
        interval = _positive_int(interval_raw, "preliminary.interval_seconds")
        if interval < 60 or interval > 86400:
            raise ValueError(
                "enabled preliminary.interval_seconds must be in [60, 86400]"
            )
    else:
        try:
            interval = int(interval_raw)
        except (TypeError, ValueError):
            raise ValueError("disabled preliminary interval must be zero") from None
        if isinstance(interval_raw, bool) or str(interval_raw).strip() not in {
            "0",
            "0.0",
        }:
            raise ValueError("disabled preliminary interval must be zero")
        if interval != 0:
            raise ValueError("disabled preliminary interval must be zero")
    fuzzers = manifest.get("fuzzer_keys")
    if not isinstance(fuzzers, list) or not fuzzers:
        raise ValueError("fuzzer_keys must be a non-empty list")
    if len(fuzzers) > 64:
        raise ValueError("fuzzer_keys contains too many entries")
    if any(not isinstance(item, str) or not SAFE_LABEL_RE.fullmatch(item) for item in fuzzers):
        raise ValueError("fuzzer_keys contains an unsafe value")
    if len(fuzzers) != len(set(fuzzers)):
        raise ValueError("fuzzer_keys must be unique")
    instances = _positive_int(manifest.get("instances_per_fuzzer"), "instances_per_fuzzer")
    if instances > 20:
        raise ValueError("instances_per_fuzzer must be in [1, 20]")
    return {
        **manifest,
        "run_started_at_epoch": started,
        "timeout_hours": timeout_hours,
        "preliminary": {
            **preliminary,
            "enabled": enabled,
            "interval_seconds": interval,
        },
        "fuzzer_keys": fuzzers,
        "instances_per_fuzzer": instances,
    }


def validate_finalized_marker(
    marker: dict, *, run_id: str, benchmark_uuid: str
) -> dict:
    run_prefix(run_id, benchmark_uuid)
    if not isinstance(marker, dict) or marker.get("schema") != FINALIZED_SCHEMA:
        raise ValueError("invalid preliminary finalization schema")
    if marker.get("run_id") != run_id:
        raise ValueError("finalization run_id does not match its key")
    if marker.get("benchmark_uuid") != benchmark_uuid:
        raise ValueError("finalization benchmark_uuid does not match its key")
    if marker.get("preliminary_stream_closed") is not True:
        raise ValueError("finalization marker does not close the preliminary stream")
    if marker.get("superseded") is True:
        # Superseded runs may close their preliminary stream without ever
        # receiving a canonical release.
        if marker.get("canonical_release_tag") not in (None, ""):
            raise ValueError(
                "superseded finalization marker must not claim a canonical "
                "release tag"
            )
        reference = marker.get("superseded_reference")
        if (
            not isinstance(reference, str)
            or not reference.strip()
            or len(reference) > 200
        ):
            raise ValueError(
                "superseded finalization marker requires a superseded_reference "
                "of at most 200 characters"
            )
        return marker
    expected_tag = f"scfuzzbench-{benchmark_uuid}-{run_id}"
    if marker.get("canonical_release_tag") != expected_tag:
        raise ValueError("finalization marker has an unexpected canonical release tag")
    return marker


def expected_legs(manifest: dict) -> set[tuple[str, str]]:
    return {
        (fuzzer, str(index))
        for fuzzer in manifest["fuzzer_keys"]
        for index in range(manifest["instances_per_fuzzer"])
    }


def select_active_checkpoints(
    *,
    keys: list[str],
    manifests: dict[str, dict],
    now_epoch: int,
    settle_seconds: int = 300,
    requested_run_id: str = "",
    requested_benchmark_uuid: str = "",
    finalized_runs: set[tuple[str, str]] | None = None,
) -> list[dict]:
    if bool(requested_run_id) != bool(requested_benchmark_uuid):
        raise ValueError("run_id and benchmark_uuid must be supplied together")
    if requested_run_id:
        run_prefix(requested_run_id, requested_benchmark_uuid)
    if settle_seconds < 0 or settle_seconds > 3600:
        raise ValueError("settle_seconds must be in [0, 3600]")
    if len(manifests) > MAX_RUN_MANIFESTS:
        raise ValueError(
            f"preliminary discovery exceeded {MAX_RUN_MANIFESTS} run manifests"
        )
    snapshots: dict[tuple[str, str], set[int]] = {}
    published: set[tuple[str, str, int]] = set()
    for key in keys:
        if match := SNAPSHOT_KEY_RE.fullmatch(key):
            snapshots.setdefault((match["run"], match["uuid"]), set()).add(
                int(match["checkpoint"])
            )
        elif match := ANALYSIS_META_RE.fullmatch(key):
            published.add((match["run"], match["uuid"], int(match["checkpoint"])))

    selected: list[dict] = []
    finalized = finalized_runs or set()
    for key, raw_manifest in sorted(manifests.items()):
        match = RUN_KEY_RE.fullmatch(key)
        if not match:
            raise ValueError(f"invalid preliminary run-manifest key: {key}")
        run_id, uuid = match["run"], match["uuid"]
        if requested_run_id and (run_id, uuid) != (
            requested_run_id,
            requested_benchmark_uuid,
        ):
            continue
        manifest = validate_run_manifest(
            raw_manifest, run_id=run_id, benchmark_uuid=uuid
        )
        if not manifest["preliminary"]["enabled"] or (run_id, uuid) in finalized:
            continue
        started = manifest["run_started_at_epoch"]
        deadline = (
            started + int(manifest["timeout_hours"] * 3600) + MAX_SETUP_GRACE_SECONDS
        )
        if now_epoch < started or now_epoch >= deadline:
            continue
        interval = manifest["preliminary"]["interval_seconds"]
        settled = (now_epoch - started - max(0, settle_seconds)) // interval
        if settled < 1:
            continue
        candidates = [
            checkpoint
            for checkpoint in snapshots.get((run_id, uuid), set())
            if checkpoint <= settled
        ]
        if not candidates:
            continue
        checkpoint = max(candidates)
        if (run_id, uuid, checkpoint) in published:
            continue
        selected.append(
            {
                "run_id": run_id,
                "benchmark_uuid": uuid,
                "checkpoint": checkpoint,
                "checkpoint_padded": f"{checkpoint:06d}",
                "run_started_at_epoch": started,
                "timeout_hours": manifest["timeout_hours"],
                "interval_seconds": interval,
                "expected_snapshots": len(expected_legs(manifest)),
            }
        )
        if len(selected) > MAX_SELECTED_RUNS:
            raise ValueError(
                f"preliminary discovery exceeded {MAX_SELECTED_RUNS} selected runs"
            )
    return selected


def build_run_manifest(terraform_outputs: dict) -> dict:
    def output(name: str):
        item = terraform_outputs.get(name)
        if not isinstance(item, dict) or "value" not in item:
            raise ValueError(f"Terraform output is missing {name}")
        return item["value"]

    manifest = output("benchmark_manifest")
    if not isinstance(manifest, dict):
        raise ValueError("benchmark_manifest Terraform output must be an object")
    run_id = str(output("run_id"))
    uuid = str(output("benchmark_uuid"))
    started = _positive_int(output("run_started_at_epoch"), "run_started_at_epoch")
    run_prefix(run_id, uuid)
    interval = int(manifest.get("preliminary_interval_seconds", 3600))
    if interval != 0 and not 60 <= interval <= 86400:
        raise ValueError(
            "preliminary interval must be zero or in [60, 86400] seconds"
        )
    result = {
        **manifest,
        "schema": RUN_SCHEMA,
        "run_id": run_id,
        "benchmark_uuid": uuid,
        "run_started_at_epoch": started,
        "run_started_at_utc": utc_iso(started),
        "preliminary": {
            "enabled": interval > 0,
            "interval_seconds": interval,
            "non_terminal": True,
            "comparative_decisions_allowed": False,
            "optional_stopping_allowed": False,
        },
    }
    return validate_run_manifest(result, run_id=run_id, benchmark_uuid=uuid)


def content_type(path: Path) -> str:
    guessed, _ = mimetypes.guess_type(path.name)
    return guessed or "application/octet-stream"


def put_immutable(
    *,
    bucket: str,
    key: str,
    source: Path,
    max_attempts: int = 5,
    retry_delay: float = 5.0,
) -> str:
    assert_preliminary_key(key)
    digest = sha256_file(source)
    for attempt in range(1, max_attempts + 1):
        result = subprocess.run(
            [
                "aws",
                "s3api",
                "put-object",
                "--bucket",
                bucket,
                "--key",
                key,
                "--body",
                str(source),
                "--if-none-match",
                "*",
                "--metadata",
                f"sha256={digest}",
                "--content-type",
                content_type(source),
            ],
            text=True,
            capture_output=True,
            check=False,
        )
        if result.returncode == 0:
            return digest
        try:
            head = aws_json(
                ["s3api", "head-object", "--bucket", bucket, "--key", key]
            )
        except (subprocess.CalledProcessError, json.JSONDecodeError):
            head = {}
        remote = str(head.get("Metadata", {}).get("sha256", ""))
        if remote == digest:
            return digest
        if head:
            raise RuntimeError(
                f"refusing to overwrite divergent immutable object {key}: "
                f"local {digest}, remote {remote or 'missing SHA-256'}"
            )
        if attempt == max_attempts:
            raise RuntimeError(
                f"failed to upload immutable object {key}: {result.stderr.strip()}"
            )
        time.sleep(retry_delay)
    raise AssertionError("unreachable")


def publish_run_manifest(*, bucket: str, manifest_path: Path) -> str:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    run_id = str(manifest.get("run_id", ""))
    uuid = str(manifest.get("benchmark_uuid", ""))
    validate_run_manifest(manifest, run_id=run_id, benchmark_uuid=uuid)
    key = f"{run_prefix(run_id, uuid)}/run.json"
    put_immutable(bucket=bucket, key=key, source=manifest_path)
    return key


def _safe_zip_entries(
    bundle: zipfile.ZipFile,
    *,
    max_snapshot_bytes: int = MAX_SNAPSHOT_TOTAL_BYTES,
) -> dict[str, zipfile.ZipInfo]:
    if max_snapshot_bytes < 0:
        raise ValueError("snapshot byte budget cannot be negative")
    infos = bundle.infolist()
    if len(infos) > MAX_SNAPSHOT_FILES + 1:
        raise ValueError("snapshot archive contains too many entries")
    entries: dict[str, zipfile.ZipInfo] = {}
    snapshot_size = 0
    for info in infos:
        name = info.filename
        if name in entries:
            raise ValueError(f"duplicate snapshot archive member: {name}")
        if len(name.encode("utf-8")) > 1024:
            raise ValueError("snapshot archive member name is too long")
        path = PurePosixPath(name)
        if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
            raise ValueError(f"unsafe snapshot archive member: {name}")
        if name != "checkpoint.json" and not name.startswith("logs/"):
            raise ValueError(f"unexpected snapshot archive member: {name}")
        if info.is_dir() or info.flag_bits & 0x1:
            raise ValueError(f"unsupported snapshot archive member: {name}")
        mode = (info.external_attr >> 16) & 0o170000
        if mode not in {0, stat.S_IFREG}:
            raise ValueError(f"non-regular snapshot archive member: {name}")
        if info.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}:
            raise ValueError(f"unsupported compression for snapshot member: {name}")
        limit = MAX_JSON_BYTES if name == "checkpoint.json" else MAX_SNAPSHOT_FILE_BYTES
        if info.file_size < 0 or info.file_size > limit:
            raise ValueError(f"snapshot archive member exceeds its byte cap: {name}")
        if name != "checkpoint.json":
            snapshot_size += info.file_size
            if snapshot_size > max_snapshot_bytes:
                raise ValueError(
                    "snapshot archive exceeds its total uncompressed byte cap"
                )
        entries[name] = info
    if "checkpoint.json" not in entries:
        raise ValueError("snapshot archive must contain one checkpoint.json")
    return entries


def s3_object_identity_args(head: dict, key: str) -> list[str]:
    """Return CLI arguments that pin a GET to the object observed by HEAD."""

    def identity_value(name: str, *, max_bytes: int) -> str:
        raw = head.get(name)
        if raw is None:
            return ""
        if not isinstance(raw, str):
            raise ValueError(f"{key} has an invalid S3 {name}")
        if not raw or (name == "VersionId" and raw.lower() == "null"):
            return ""
        encoded = raw.encode("utf-8")
        if len(encoded) > max_bytes or any(ord(char) < 0x20 for char in raw):
            raise ValueError(f"{key} has an invalid S3 {name}")
        return raw

    version_id = identity_value("VersionId", max_bytes=2_048)
    etag = identity_value("ETag", max_bytes=1_024)
    if not version_id and not etag:
        raise ValueError(f"{key} HEAD response lacks a stable S3 object identity")
    args: list[str] = []
    if version_id:
        args.extend(["--version-id", version_id])
    if etag:
        args.extend(["--if-match", etag])
    return args


def _download_verified_object(
    bucket: str,
    key: str,
    destination: Path,
    *,
    max_bytes: int = MAX_ARCHIVE_BYTES,
) -> int:
    if (
        not isinstance(max_bytes, int)
        or isinstance(max_bytes, bool)
        or max_bytes < 1
    ):
        raise ValueError("download byte cap must be a positive integer")
    assert_preliminary_key(key)
    head = aws_json(["s3api", "head-object", "--bucket", bucket, "--key", key])
    expected_sha = str(head.get("Metadata", {}).get("sha256", ""))
    if not re.fullmatch(r"[0-9a-f]{64}", expected_sha):
        raise ValueError(f"{key} is missing immutable SHA-256 metadata")
    size = _positive_int(head.get("ContentLength"), "S3 ContentLength")
    if size > max_bytes:
        raise ValueError(f"{key} exceeds its download byte cap")
    identity_args = s3_object_identity_args(head, key)
    destination.parent.mkdir(parents=True, exist_ok=True)
    subprocess.check_call(
        [
            "aws",
            "s3api",
            "get-object",
            "--bucket",
            bucket,
            "--key",
            key,
            "--range",
            f"bytes=0-{max_bytes}",
            *identity_args,
            str(destination),
        ],
        stdout=subprocess.DEVNULL,
    )
    downloaded_size = destination.stat().st_size
    if downloaded_size > max_bytes:
        raise ValueError(f"downloaded object exceeds its byte cap for {key}")
    if downloaded_size != size:
        raise ValueError(f"downloaded size mismatch for {key}")
    actual_sha = sha256_file(destination)
    if actual_sha != expected_sha:
        raise ValueError(f"downloaded checksum mismatch for {key}")
    return size


def verify_and_extract_snapshot(
    *,
    archive_path: Path,
    output_dir: Path,
    run_manifest: dict,
    object_key: str,
    checkpoint: int,
    max_expanded_bytes: int = MAX_SNAPSHOT_TOTAL_BYTES,
) -> dict:
    match = SNAPSHOT_KEY_RE.fullmatch(object_key)
    if not match:
        raise ValueError(f"invalid snapshot object key: {object_key}")
    if (
        match["run"] != run_manifest["run_id"]
        or match["uuid"] != run_manifest["benchmark_uuid"]
        or int(match["checkpoint"]) != checkpoint
    ):
        raise ValueError("snapshot object key disagrees with requested run/checkpoint")
    if archive_path.stat().st_size > MAX_ARCHIVE_BYTES:
        raise ValueError("snapshot archive exceeds its byte cap")
    with zipfile.ZipFile(archive_path) as bundle:
        entries = _safe_zip_entries(
            bundle,
            max_snapshot_bytes=min(
                MAX_SNAPSHOT_TOTAL_BYTES,
                max_expanded_bytes,
            ),
        )
        with bundle.open(entries["checkpoint.json"]) as checkpoint_file:
            checkpoint_bytes = checkpoint_file.read(MAX_JSON_BYTES + 1)
        if len(checkpoint_bytes) > MAX_JSON_BYTES:
            raise ValueError("snapshot checkpoint metadata exceeds its byte cap")
        metadata = json.loads(checkpoint_bytes)
        if not isinstance(metadata, dict) or metadata.get("schema") != SNAPSHOT_SCHEMA:
            raise ValueError("invalid snapshot checkpoint metadata")
        expected_schedule = (
            run_manifest["run_started_at_epoch"]
            + checkpoint * run_manifest["preliminary"]["interval_seconds"]
        )
        expected_timeout = int(run_manifest["timeout_hours"] * 3600)
        required_matches = {
            "run_id": run_manifest["run_id"],
            "run_started_at_epoch": run_manifest["run_started_at_epoch"],
            "benchmark_uuid": run_manifest["benchmark_uuid"],
            "checkpoint": checkpoint,
            "interval_seconds": run_manifest["preliminary"]["interval_seconds"],
            "scheduled_at_epoch": expected_schedule,
            "scheduled_at_utc": utc_iso(expected_schedule),
            "elapsed_seconds": expected_schedule
            - run_manifest["run_started_at_epoch"],
            "planned_timeout_seconds": expected_timeout,
            "object_identity": match["identity"],
            "complete": False,
        }
        for field, expected in required_matches.items():
            if metadata.get(field) != expected:
                raise ValueError(
                    f"snapshot metadata field {field} disagrees with object/run metadata"
                )
        fuzzer_key = metadata.get("fuzzer_key")
        run_index = str(metadata.get("run_index", ""))
        if (fuzzer_key, run_index) not in expected_legs(run_manifest):
            raise ValueError("snapshot identifies an unexpected fuzzer replicate")
        instance_id = str(metadata.get("instance_id", ""))
        fuzzer_label = str(metadata.get("fuzzer_label", ""))
        if not re.fullmatch(r"i-[0-9a-f]+", instance_id):
            raise ValueError("snapshot instance_id is invalid")
        if not SAFE_LABEL_RE.fullmatch(fuzzer_label):
            raise ValueError("snapshot fuzzer_label is invalid")
        if metadata["object_identity"] != f"{fuzzer_key}-{run_index}-{instance_id}":
            raise ValueError("snapshot object identity is not derived from its replicate")
        captured_at = _positive_int(
            metadata.get("captured_at_epoch"), "captured_at_epoch"
        )
        if not (
            expected_schedule
            <= captured_at
            <= expected_schedule + MAX_CAPTURE_LATENESS_SECONDS
        ):
            raise ValueError("snapshot capture is outside the allowed settle window")
        if metadata.get("captured_at_utc") != utc_iso(captured_at):
            raise ValueError("snapshot captured_at_utc is inconsistent")
        raw_campaign_start = metadata.get("campaign_started_at_epoch")
        if raw_campaign_start is None:
            campaign_start = run_manifest["run_started_at_epoch"]
        else:
            campaign_start = _positive_int(
                raw_campaign_start, "campaign_started_at_epoch"
            )
            if not (
                run_manifest["run_started_at_epoch"]
                <= campaign_start
                <= run_manifest["run_started_at_epoch"] + MAX_SETUP_GRACE_SECONDS
            ):
                raise ValueError(
                    "snapshot campaign_started_at_epoch is outside the allowed setup window"
                )
        if expected_schedule <= campaign_start:
            raise ValueError("snapshot checkpoint precedes campaign start")
        if "campaign_elapsed_seconds" in metadata and metadata[
            "campaign_elapsed_seconds"
        ] != (expected_schedule - campaign_start):
            raise ValueError("snapshot campaign_elapsed_seconds is inconsistent")
        if expected_schedule >= campaign_start + expected_timeout:
            raise ValueError("snapshot checkpoint is at or after the terminal deadline")

        declared: dict[str, dict] = {}
        files = metadata.get("files")
        if not isinstance(files, list) or len(files) > MAX_SNAPSHOT_FILES:
            raise ValueError("invalid checkpoint file inventory")
        declared_total = 0
        for entry in files:
            if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
                raise ValueError("invalid checkpoint file entry")
            path = entry["path"]
            if path in declared:
                raise ValueError(f"duplicate checkpoint file entry: {path}")
            source_size = _nonnegative_int(
                entry.get("source_size_at_capture"), f"{path} source size"
            )
            captured_size = _nonnegative_int(
                entry.get("captured_bytes_before_line_trim"),
                f"{path} captured size",
            )
            snapshot_size = _nonnegative_int(
                entry.get("snapshot_size"), f"{path} snapshot size"
            )
            if source_size > MAX_SNAPSHOT_FILE_BYTES:
                raise ValueError(f"declared source exceeds its byte cap: {path}")
            if captured_size != source_size or snapshot_size > captured_size:
                raise ValueError(f"declared frozen-prefix sizes are inconsistent: {path}")
            if not isinstance(entry.get("partial_final_line_removed"), bool):
                raise ValueError(f"invalid partial-line marker: {path}")
            if not re.fullmatch(r"[0-9a-f]{64}", str(entry.get("sha256", ""))):
                raise ValueError(f"invalid checkpoint file SHA-256: {path}")
            declared_total += snapshot_size
            if declared_total > min(
                MAX_SNAPSHOT_TOTAL_BYTES,
                max_expanded_bytes,
            ):
                raise ValueError("declared checkpoint files exceed the total byte cap")
            declared[path] = entry
        skipped_files = metadata.get("skipped_files")
        if not isinstance(skipped_files, list) or len(skipped_files) > MAX_SNAPSHOT_FILES:
            raise ValueError("invalid skipped-file inventory")
        actual_files = set(entries) - {"checkpoint.json"}
        if actual_files != set(declared):
            raise ValueError("checkpoint file inventory does not match archive members")
        instance_dir = output_dir / f"{instance_id}-{fuzzer_label}"
        for name in sorted(actual_files):
            entry = declared[name]
            if entries[name].file_size != entry["snapshot_size"]:
                raise ValueError(f"snapshot size mismatch for {name}")
            relative = PurePosixPath(name).relative_to("logs")
            destination = instance_dir / "logs" / Path(*relative.parts)
            destination.parent.mkdir(parents=True, exist_ok=True)
            digest = hashlib.sha256()
            copied = 0
            with bundle.open(entries[name]) as source, destination.open("xb") as target:
                while True:
                    chunk = source.read(COPY_CHUNK_BYTES)
                    if not chunk:
                        break
                    copied += len(chunk)
                    if copied > entry["snapshot_size"]:
                        raise ValueError(f"snapshot size mismatch for {name}")
                    digest.update(chunk)
                    target.write(chunk)
            if copied != entry["snapshot_size"]:
                raise ValueError(f"snapshot size mismatch for {name}")
            if digest.hexdigest() != entry["sha256"]:
                raise ValueError(f"snapshot checksum mismatch for {name}")
    return metadata


def materialize_checkpoint(
    *,
    bucket: str,
    run_id: str,
    benchmark_uuid: str,
    checkpoint: int,
    destination: Path,
) -> dict:
    manifest_key = f"{run_prefix(run_id, benchmark_uuid)}/run.json"
    manifest = validate_run_manifest(
        read_s3_json(bucket, manifest_key),
        run_id=run_id,
        benchmark_uuid=benchmark_uuid,
    )
    prefix = f"{run_prefix(run_id, benchmark_uuid)}/snapshots/{checkpoint:06d}/"
    keys = sorted(
        key
        for key in list_keys(bucket, prefix)
        if SNAPSHOT_KEY_RE.fullmatch(key)
    )
    if not keys:
        raise ValueError(f"no snapshot bundles found under {prefix}")
    if len(keys) > MAX_SNAPSHOTS_PER_CHECKPOINT:
        raise ValueError(
            "checkpoint contains more than "
            f"{MAX_SNAPSHOTS_PER_CHECKPOINT} snapshot objects"
        )
    expected = expected_legs(manifest)
    if len(keys) > len(expected):
        raise ValueError("checkpoint contains more snapshot objects than expected legs")
    destination.mkdir(parents=True, exist_ok=False)
    zips_dir = destination / "zips"
    unzipped_dir = destination / "unzipped"
    seen_legs: set[tuple[str, str]] = set()
    captures: list[dict] = []
    archive_bytes = 0
    expanded_bytes = 0
    for key in keys:
        identity = SNAPSHOT_KEY_RE.fullmatch(key)["identity"]  # type: ignore[index]
        archive = zips_dir / f"{identity}.zip"
        remaining_archive_bytes = MAX_CHECKPOINT_ARCHIVE_BYTES - archive_bytes
        if remaining_archive_bytes <= 0:
            raise ValueError("checkpoint archives exceed their cumulative byte cap")
        archive_bytes += _download_verified_object(
            bucket,
            key,
            archive,
            max_bytes=min(MAX_ARCHIVE_BYTES, remaining_archive_bytes),
        )
        if archive_bytes > MAX_CHECKPOINT_ARCHIVE_BYTES:
            raise ValueError("checkpoint archives exceed their cumulative byte cap")
        remaining_expanded_bytes = MAX_CHECKPOINT_EXPANDED_BYTES - expanded_bytes
        if remaining_expanded_bytes < 0:
            raise ValueError("checkpoint snapshots exceed their cumulative byte cap")
        metadata = verify_and_extract_snapshot(
            archive_path=archive,
            output_dir=unzipped_dir,
            run_manifest=manifest,
            object_key=key,
            checkpoint=checkpoint,
            max_expanded_bytes=min(
                MAX_SNAPSHOT_TOTAL_BYTES,
                remaining_expanded_bytes,
            ),
        )
        expanded_bytes += sum(
            _nonnegative_int(item.get("snapshot_size"), "snapshot size")
            for item in metadata["files"]
        )
        if expanded_bytes > MAX_CHECKPOINT_EXPANDED_BYTES:
            raise ValueError("checkpoint snapshots exceed their cumulative byte cap")
        leg = (str(metadata["fuzzer_key"]), str(metadata["run_index"]))
        if leg in seen_legs:
            raise ValueError(f"duplicate snapshot for logical replicate {leg}")
        seen_legs.add(leg)
        captures.append(metadata)

    missing = sorted(expected - seen_legs)
    scheduled = (
        manifest["run_started_at_epoch"]
        + checkpoint * manifest["preliminary"]["interval_seconds"]
    )
    captured_epochs = [
        _positive_int(item.get("captured_at_epoch"), "captured_at_epoch")
        for item in captures
    ]
    campaign_start_epochs = [
        _positive_int(
            item.get("campaign_started_at_epoch", manifest["run_started_at_epoch"]),
            "campaign_started_at_epoch",
        )
        for item in captures
    ]
    earliest_campaign_start = min(campaign_start_epochs)
    as_of = max(captured_epochs)
    summary = {
        "schema": SNAPSHOT_SET_SCHEMA,
        "run_id": run_id,
        "benchmark_uuid": benchmark_uuid,
        "checkpoint": checkpoint,
        "campaign_started_at_epoch": earliest_campaign_start,
        "scheduled_at_epoch": scheduled,
        "scheduled_at_utc": utc_iso(scheduled),
        "capture_window_start_epoch": min(captured_epochs),
        "capture_window_end_epoch": as_of,
        "as_of_epoch": as_of,
        "as_of_utc": utc_iso(as_of),
        "elapsed_seconds": max(1, as_of - earliest_campaign_start),
        "planned_timeout_seconds": int(manifest["timeout_hours"] * 3600),
        "expected_snapshots": len(expected),
        "present_snapshots": len(seen_legs),
        "archive_bytes": archive_bytes,
        "expanded_bytes": expanded_bytes,
        "missing_replicates": [
            {"fuzzer_key": fuzzer, "run_index": index} for fuzzer, index in missing
        ],
        "incomplete": True,
        "non_terminal": True,
        "comparative_decisions_allowed": False,
        "optional_stopping_allowed": False,
        "captures": captures,
    }
    (destination / "run.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    (destination / "snapshot-set.json").write_text(
        json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return summary


def format_duration(seconds: int) -> str:
    hours, remainder = divmod(max(0, seconds), 3600)
    minutes = remainder // 60
    return f"{hours}h {minutes}m"


def validate_snapshot_set(context: dict) -> dict:
    if not isinstance(context, dict) or context.get("schema") != SNAPSHOT_SET_SCHEMA:
        raise ValueError("invalid preliminary snapshot-set schema")
    run_id = str(context.get("run_id", ""))
    uuid = str(context.get("benchmark_uuid", ""))
    run_prefix(run_id, uuid)
    checkpoint = _positive_int(context.get("checkpoint"), "checkpoint")
    if checkpoint > 999999:
        raise ValueError("checkpoint is out of range")
    scheduled = _positive_int(
        context.get("scheduled_at_epoch"), "scheduled_at_epoch"
    )
    capture_start = _positive_int(
        context.get("capture_window_start_epoch"), "capture_window_start_epoch"
    )
    capture_end = _positive_int(
        context.get("capture_window_end_epoch"), "capture_window_end_epoch"
    )
    as_of = _positive_int(context.get("as_of_epoch"), "as_of_epoch")
    elapsed = _positive_int(context.get("elapsed_seconds"), "elapsed_seconds")
    planned = _positive_int(
        context.get("planned_timeout_seconds"), "planned_timeout_seconds"
    )
    expected = _positive_int(
        context.get("expected_snapshots"), "expected_snapshots"
    )
    present = _nonnegative_int(
        context.get("present_snapshots"), "present_snapshots"
    )
    if present > expected:
        raise ValueError("present snapshots cannot exceed expected snapshots")
    if not scheduled <= capture_start <= capture_end == as_of:
        raise ValueError("snapshot-set capture window is inconsistent")
    if capture_end - capture_start > MAX_CAPTURE_LATENESS_SECONDS:
        raise ValueError("snapshot-set capture window is too wide")
    raw_campaign_start = context.get("campaign_started_at_epoch")
    campaign_start: int | None = None
    if raw_campaign_start is not None:
        campaign_start = _positive_int(
            raw_campaign_start, "campaign_started_at_epoch"
        )
        if campaign_start >= scheduled:
            raise ValueError(
                "snapshot-set campaign_started_at_epoch must precede schedule"
            )
    if elapsed > planned + MAX_CAPTURE_LATENESS_SECONDS:
        raise ValueError("preliminary elapsed time cannot exceed the planned budget")
    if context.get("scheduled_at_utc") != utc_iso(scheduled):
        raise ValueError("snapshot-set scheduled_at_utc is inconsistent")
    if context.get("as_of_utc") != utc_iso(as_of):
        raise ValueError("snapshot-set as_of_utc is inconsistent")
    missing = context.get("missing_replicates")
    if not isinstance(missing, list) or len(missing) != expected - present:
        raise ValueError("snapshot-set missing-replicate accounting is inconsistent")
    seen_missing: set[tuple[str, str]] = set()
    for item in missing:
        if not isinstance(item, dict):
            raise ValueError("invalid missing-replicate entry")
        fuzzer = str(item.get("fuzzer_key", ""))
        index = str(item.get("run_index", ""))
        if not SAFE_LABEL_RE.fullmatch(fuzzer) or not index.isdigit():
            raise ValueError("unsafe missing-replicate entry")
        if (fuzzer, index) in seen_missing:
            raise ValueError("duplicate missing-replicate entry")
        seen_missing.add((fuzzer, index))
    for field, expected_value in (
        ("incomplete", True),
        ("non_terminal", True),
        ("comparative_decisions_allowed", False),
        ("optional_stopping_allowed", False),
    ):
        if context.get(field) is not expected_value:
            raise ValueError(f"snapshot-set field {field} is invalid")
    return {
        **context,
        "checkpoint": checkpoint,
        "scheduled_at_epoch": scheduled,
        "capture_window_start_epoch": capture_start,
        "capture_window_end_epoch": capture_end,
        "as_of_epoch": as_of,
        "elapsed_seconds": elapsed,
        "planned_timeout_seconds": planned,
        "expected_snapshots": expected,
        "present_snapshots": present,
    }


def checkpoint_analysis_budget_hours(
    run_manifest: dict,
    snapshot_set: dict,
) -> float:
    run_id = str(run_manifest.get("run_id", ""))
    benchmark_uuid = str(run_manifest.get("benchmark_uuid", ""))
    manifest = validate_run_manifest(
        run_manifest,
        run_id=run_id,
        benchmark_uuid=benchmark_uuid,
    )
    context = validate_snapshot_set(snapshot_set)
    if (
        context["run_id"] != run_id
        or context["benchmark_uuid"] != benchmark_uuid
    ):
        raise ValueError("snapshot set does not belong to the run manifest")
    expected_scheduled = (
        manifest["run_started_at_epoch"]
        + context["checkpoint"] * manifest["preliminary"]["interval_seconds"]
    )
    if context["scheduled_at_epoch"] != expected_scheduled:
        raise ValueError("snapshot-set schedule disagrees with the run manifest")
    planned_seconds = int(manifest["timeout_hours"] * 3600)
    if context["planned_timeout_seconds"] != planned_seconds:
        raise ValueError("snapshot-set planned timeout disagrees with the run manifest")
    anchor_epoch = context.get(
        "campaign_started_at_epoch", manifest["run_started_at_epoch"]
    )
    if not (
        manifest["run_started_at_epoch"]
        <= anchor_epoch
        <= manifest["run_started_at_epoch"] + MAX_SETUP_GRACE_SECONDS
    ):
        raise ValueError(
            "snapshot-set campaign_started_at_epoch is outside the allowed setup window"
        )
    horizon_seconds = context["scheduled_at_epoch"] - anchor_epoch
    if horizon_seconds <= 0 or horizon_seconds >= planned_seconds:
        raise ValueError("checkpoint analysis horizon must be pre-terminal")
    return horizon_seconds / 3600


def preliminary_banner(context: dict) -> str:
    missing = context["expected_snapshots"] - context["present_snapshots"]
    return "\n".join(
        [
            "> [!CAUTION]",
            "> **PRELIMINARY — INCOMPLETE — DO NOT COMPARE OR STOP**",
            f"> As of **{context['as_of_utc']}**. "
            f"Elapsed **{format_duration(context['elapsed_seconds'])}** of "
            f"**{format_duration(context['planned_timeout_seconds'])}**.",
            f"> Snapshot coverage: **{context['present_snapshots']}/{context['expected_snapshots']}** "
            f"replicates ({missing} missing).",
            "> This non-terminal view cannot support rankings, pass/fail decisions, or optional stopping.",
            "> Saved-corpus selector distributions are unavailable in preliminary "
            "log-only checkpoints; wait for the canonical release.",
            "",
        ]
    )


def _watermark_png(path: Path, text_lines: list[str]) -> None:
    from PIL import Image, ImageDraw, ImageFont

    with Image.open(path) as source:
        image = source.convert("RGBA")
    banner_height = max(84, 24 * len(text_lines) + 12)
    output = Image.new("RGBA", (image.width, image.height + banner_height), "#8b0000")
    output.paste(image, (0, banner_height))
    draw = ImageDraw.Draw(output)
    font = ImageFont.load_default()
    y = 8
    for line in text_lines:
        draw.text((12, y), line, fill="white", font=font)
        y += 22
    output.convert("RGB").save(path, format="PNG")


def _tree_hashes(root: Path, *, exclude: set[str] | None = None) -> dict[str, str]:
    excluded = exclude or set()
    files = sorted(path for path in root.rglob("*") if path.is_file())
    if len(files) > MAX_PUBLISHED_FILES:
        raise ValueError("preliminary output tree contains too many files")
    hashes: dict[str, str] = {}
    for path in files:
        relative = path.relative_to(root).as_posix()
        if relative in excluded:
            continue
        if path.is_symlink():
            raise ValueError("preliminary output tree must not contain symlinks")
        hashes[relative] = sha256_file(path)
    return hashes


def watermark_tree(*, source: Path, destination: Path, snapshot_set: dict) -> dict:
    snapshot_set = validate_snapshot_set(snapshot_set)
    if source.resolve() == destination.resolve():
        raise ValueError("preliminary watermarking requires a copied output tree")
    if destination.exists():
        raise FileExistsError(destination)
    if any(path.is_symlink() for path in source.rglob("*")):
        raise ValueError("preliminary output source must not contain symlinks")
    source_hashes = _tree_hashes(source)
    shutil.copytree(source, destination)
    # Wall-clock performance of the Actions analysis job is operational debug
    # data, not benchmark data, and is intentionally nondeterministic. Keep it
    # out of the immutable checkpoint publication.
    for timing_file in destination.rglob("analysis_timing.json"):
        timing_file.unlink()
    banner = preliminary_banner(snapshot_set)
    watermarked: list[str] = []
    for path in sorted(destination.rglob("*.md")):
        original = path.read_text(encoding="utf-8")
        path.write_text(f"{banner}\n{original}", encoding="utf-8")
        watermarked.append(path.relative_to(destination).as_posix())
    chart_lines = [
        "PRELIMINARY - INCOMPLETE - DO NOT COMPARE OR STOP",
        f"As of {snapshot_set['as_of_utc']}",
        f"Elapsed {format_duration(snapshot_set['elapsed_seconds'])} of "
        f"{format_duration(snapshot_set['planned_timeout_seconds'])}",
        f"Replicates {snapshot_set['present_snapshots']}/{snapshot_set['expected_snapshots']}",
    ]
    for path in sorted(destination.rglob("*.png")):
        _watermark_png(path, chart_lines)
        watermarked.append(path.relative_to(destination).as_posix())
    preliminary_path = destination / "PRELIMINARY.md"
    preliminary_path.write_text(
        banner
        + "\nNo preliminary result is a terminal benchmark result. "
        "Wait for the canonical release before comparing fuzzers.\n",
        encoding="utf-8",
    )
    watermarked.append("PRELIMINARY.md")
    if _tree_hashes(source) != source_hashes:
        raise RuntimeError("source analysis tree changed during preliminary watermarking")
    published_hashes = _tree_hashes(destination)
    metadata = {
        **snapshot_set,
        "schema": RESULT_SCHEMA,
        "watermarked_files": sorted(watermarked),
        "source_file_sha256": source_hashes,
        "published_file_sha256": published_hashes,
    }
    (destination / "preliminary.json").write_text(
        json.dumps(metadata, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return metadata


def validate_result_metadata(
    metadata: dict,
    *,
    run_id: str | None = None,
    benchmark_uuid: str | None = None,
    checkpoint: int | None = None,
) -> dict:
    if not isinstance(metadata, dict) or metadata.get("schema") != RESULT_SCHEMA:
        raise ValueError("missing preliminary analysis metadata")
    normalized = validate_snapshot_set({**metadata, "schema": SNAPSHOT_SET_SCHEMA})
    if run_id is not None and normalized["run_id"] != run_id:
        raise ValueError("preliminary analysis run_id disagrees with its key")
    if benchmark_uuid is not None and normalized["benchmark_uuid"] != benchmark_uuid:
        raise ValueError("preliminary analysis benchmark_uuid disagrees with its key")
    if checkpoint is not None and normalized["checkpoint"] != checkpoint:
        raise ValueError("preliminary analysis checkpoint disagrees with its key")
    watermarked = metadata.get("watermarked_files")
    if not isinstance(watermarked, list) or len(watermarked) > MAX_PUBLISHED_FILES:
        raise ValueError("invalid preliminary watermark inventory")
    for value in watermarked:
        if not isinstance(value, str):
            raise ValueError("invalid preliminary watermark path")
        path = PurePosixPath(value)
        if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
            raise ValueError("unsafe preliminary watermark path")
    for field in ("source_file_sha256", "published_file_sha256"):
        hashes = metadata.get(field)
        if not isinstance(hashes, dict) or len(hashes) > MAX_PUBLISHED_FILES:
            raise ValueError(f"invalid {field} inventory")
        for value, digest in hashes.items():
            if not isinstance(value, str) or not re.fullmatch(
                r"[0-9a-f]{64}", str(digest)
            ):
                raise ValueError(f"invalid {field} entry")
            path = PurePosixPath(value)
            if path.is_absolute() or any(
                part in {"", ".", ".."} for part in path.parts
            ):
                raise ValueError(f"unsafe {field} path")
    return {**metadata, **normalized, "schema": RESULT_SCHEMA}


def validate_watermarked_tree(root: Path) -> dict:
    metadata_path = root / "preliminary.json"
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    metadata = validate_result_metadata(metadata)
    actual = sorted(
        path.relative_to(root).as_posix()
        for path in root.rglob("*")
        if path.is_file() and path.suffix.lower() in {".md", ".png"}
    )
    if actual != sorted(metadata.get("watermarked_files", [])):
        raise ValueError("watermark inventory does not cover every Markdown/PNG result")
    marker = "PRELIMINARY — INCOMPLETE — DO NOT COMPARE OR STOP"
    for path in root.rglob("*.md"):
        if marker not in path.read_text(encoding="utf-8"):
            raise ValueError(f"Markdown result is missing its preliminary warning: {path}")
    expected_hashes = metadata.get("published_file_sha256")
    if not isinstance(expected_hashes, dict):
        raise ValueError("preliminary publication is missing its file hashes")
    actual_hashes = _tree_hashes(root, exclude={"preliminary.json"})
    if actual_hashes != expected_hashes:
        raise ValueError("preliminary publication file hashes do not match")
    return metadata


def publish_tree(*, bucket: str, source: Path) -> str:
    metadata = validate_watermarked_tree(source)
    prefix = analysis_prefix(
        str(metadata["run_id"]),
        str(metadata["benchmark_uuid"]),
        int(metadata["checkpoint"]),
    )
    # Publish metadata last. Its existence is the atomic discovery marker that
    # tells docs and future workflow runs the whole immutable tree is available.
    files = sorted(path for path in source.rglob("*") if path.is_file())
    if len(files) > MAX_PUBLISHED_FILES:
        raise ValueError("preliminary publication contains too many files")
    if any(path.is_symlink() for path in files):
        raise ValueError("preliminary publication must not contain symlinks")
    files.sort(key=lambda path: path.name == "preliminary.json")
    for path in files:
        relative = path.relative_to(source).as_posix()
        put_immutable(
            bucket=bucket,
            key=f"{prefix}/{relative}",
            source=path,
        )
    return prefix


def mark_finalized(
    *,
    bucket: str,
    run_id: str,
    benchmark_uuid: str,
    canonical_tag: str = "",
    superseded_reference: str = "",
) -> str:
    if bool(canonical_tag) == bool(superseded_reference):
        raise ValueError(
            "exactly one of canonical_tag or superseded_reference is required"
        )
    prefix = run_prefix(run_id, benchmark_uuid)
    payload = {
        "schema": FINALIZED_SCHEMA,
        "run_id": run_id,
        "benchmark_uuid": benchmark_uuid,
        "canonical_release_tag": canonical_tag or None,
        "preliminary_stream_closed": True,
    }
    if superseded_reference:
        payload["superseded"] = True
        payload["superseded_reference"] = superseded_reference
    validate_finalized_marker(
        payload,
        run_id=run_id,
        benchmark_uuid=benchmark_uuid,
    )
    key = f"{prefix}/finalized.json"
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "finalized.json"
        path.write_text(
            json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        try:
            put_immutable(bucket=bucket, key=key, source=path)
        except Exception:
            # The stream may already be closed in the other mode (e.g. a
            # superseded-form marker written before the run was restored and
            # canonically released). Any valid marker closes the stream, so
            # converge instead of failing every subsequent release run.
            existing = json.loads(
                subprocess.check_output(
                    ["aws", "s3", "cp", f"s3://{bucket}/{key}", "-"], text=True
                )
            )
            validate_finalized_marker(
                existing, run_id=run_id, benchmark_uuid=benchmark_uuid
            )
            print(
                f"preliminary stream for {run_id}/{benchmark_uuid} is already "
                "closed by an existing valid finalization marker; keeping it",
                file=sys.stderr,
            )
    return key


def _write_github_output(path: str, *, has_runs: bool, matrix: dict) -> None:
    text = (
        f"has_runs={'true' if has_runs else 'false'}\n"
        f"matrix={json.dumps(matrix, separators=(',', ':'))}\n"
    )
    if path:
        with Path(path).open("a", encoding="utf-8") as handle:
            handle.write(text)
    else:
        print(text, end="")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    write_run = sub.add_parser("write-run-manifest")
    write_run.add_argument("--terraform-output", required=True, type=Path)
    write_run.add_argument("--out", required=True, type=Path)

    publish_run = sub.add_parser("publish-run")
    publish_run.add_argument("--bucket", required=True)
    publish_run.add_argument("--manifest", required=True, type=Path)

    discover = sub.add_parser("discover")
    discover.add_argument("--bucket", required=True)
    discover.add_argument("--run-id", default="")
    discover.add_argument("--benchmark-uuid", default="")
    discover.add_argument("--settle-seconds", type=int, default=300)
    discover.add_argument("--now-epoch", type=int, default=0)
    discover.add_argument("--github-output", default=os.environ.get("GITHUB_OUTPUT", ""))

    materialize = sub.add_parser("materialize")
    materialize.add_argument("--bucket", required=True)
    materialize.add_argument("--run-id", required=True)
    materialize.add_argument("--benchmark-uuid", required=True)
    materialize.add_argument("--checkpoint", required=True, type=int)
    materialize.add_argument("--dest", required=True, type=Path)

    analysis_budget = sub.add_parser("analysis-budget")
    analysis_budget.add_argument("--run-manifest", required=True, type=Path)
    analysis_budget.add_argument("--snapshot-set", required=True, type=Path)
    analysis_budget.add_argument(
        "--github-output",
        default=os.environ.get("GITHUB_OUTPUT", ""),
    )

    watermark = sub.add_parser("watermark")
    watermark.add_argument("--source", required=True, type=Path)
    watermark.add_argument("--dest", required=True, type=Path)
    watermark.add_argument("--snapshot-set", required=True, type=Path)

    publish = sub.add_parser("publish")
    publish.add_argument("--bucket", required=True)
    publish.add_argument("--source", required=True, type=Path)

    finalized = sub.add_parser("mark-finalized")
    finalized.add_argument("--bucket", required=True)
    finalized.add_argument("--run-id", required=True)
    finalized.add_argument("--benchmark-uuid", required=True)
    finalized.add_argument("--canonical-tag", default="")
    finalized.add_argument("--superseded-reference", default="")

    args = parser.parse_args()
    if args.command == "write-run-manifest":
        outputs = json.loads(args.terraform_output.read_text(encoding="utf-8"))
        manifest = build_run_manifest(outputs)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(
            json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
    elif args.command == "publish-run":
        print(publish_run_manifest(bucket=args.bucket, manifest_path=args.manifest))
    elif args.command == "discover":
        if bool(args.run_id) != bool(args.benchmark_uuid):
            raise ValueError("run_id and benchmark_uuid must be supplied together")
        discovery_prefix = (
            f"{run_prefix(args.run_id, args.benchmark_uuid)}/"
            if args.run_id
            else "preliminary/"
        )
        keys = list_keys(args.bucket, discovery_prefix)
        run_keys = sorted(key for key in keys if RUN_KEY_RE.fullmatch(key))
        if len(run_keys) > MAX_RUN_MANIFESTS:
            raise ValueError(
                f"preliminary discovery exceeded {MAX_RUN_MANIFESTS} run manifests"
            )
        manifests = {
            key: read_s3_json(args.bucket, key)
            for key in run_keys
        }
        finalized_runs: set[tuple[str, str]] = set()
        for key in sorted(item for item in keys if FINALIZED_KEY_RE.fullmatch(item)):
            match = FINALIZED_KEY_RE.fullmatch(key)
            if match is None:
                raise AssertionError("finalized key filter disagrees with parser")
            try:
                marker = read_s3_json(args.bucket, key)
                validate_finalized_marker(
                    marker,
                    run_id=match["run"],
                    benchmark_uuid=match["uuid"],
                )
            except Exception as exc:
                print(
                    "WARNING: ignoring invalid preliminary finalization marker "
                    f"{key}: {exc}",
                    file=sys.stderr,
                )
                continue
            finalized_runs.add((match["run"], match["uuid"]))
        selected = select_active_checkpoints(
            keys=keys,
            manifests=manifests,
            now_epoch=args.now_epoch or int(time.time()),
            settle_seconds=args.settle_seconds,
            requested_run_id=args.run_id,
            requested_benchmark_uuid=args.benchmark_uuid,
            finalized_runs=finalized_runs,
        )
        matrix = {"include": selected}
        _write_github_output(
            args.github_output, has_runs=bool(selected), matrix=matrix
        )
    elif args.command == "materialize":
        summary = materialize_checkpoint(
            bucket=args.bucket,
            run_id=args.run_id,
            benchmark_uuid=args.benchmark_uuid,
            checkpoint=args.checkpoint,
            destination=args.dest,
        )
        print(json.dumps(summary, sort_keys=True))
    elif args.command == "analysis-budget":
        manifest = json.loads(args.run_manifest.read_text(encoding="utf-8"))
        snapshot_set = json.loads(args.snapshot_set.read_text(encoding="utf-8"))
        budget = checkpoint_analysis_budget_hours(manifest, snapshot_set)
        rendered = format(budget, ".12g")
        if args.github_output:
            with Path(args.github_output).open("a", encoding="utf-8") as handle:
                handle.write(f"report_budget_hours={rendered}\n")
        else:
            print(rendered)
    elif args.command == "watermark":
        snapshot_set = json.loads(args.snapshot_set.read_text(encoding="utf-8"))
        metadata = watermark_tree(
            source=args.source, destination=args.dest, snapshot_set=snapshot_set
        )
        print(json.dumps(metadata, sort_keys=True))
    elif args.command == "publish":
        print(publish_tree(bucket=args.bucket, source=args.source))
    elif args.command == "mark-finalized":
        print(
            mark_finalized(
                bucket=args.bucket,
                run_id=args.run_id,
                benchmark_uuid=args.benchmark_uuid,
                canonical_tag=args.canonical_tag,
                superseded_reference=args.superseded_reference,
            )
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
