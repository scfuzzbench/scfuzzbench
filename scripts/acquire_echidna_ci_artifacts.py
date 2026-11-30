#!/usr/bin/env python3
"""Cache verified Echidna Actions archives in a private S3 bucket before admission."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path
from typing import Any

from validate_bleeding_edge_tools import (
    ValidationError,
    github_repo_path,
    validate_echidna_artifact,
)

MAX_ARCHIVE_BYTES = 536_870_912
BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
PARAMETER_RE = re.compile(r"^/scfuzzbench/[A-Za-z0-9_./-]+$")


class AcquisitionError(RuntimeError):
    """The requested archive could not be acquired or verified."""


def aws(*args: str, region: str) -> str:
    try:
        result = subprocess.run(
            ["aws", *args, "--region", region, "--no-cli-pager"],
            check=False,
            text=True,
            capture_output=True,
            timeout=180,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AcquisitionError("AWS CLI invocation failed") from exc
    if result.returncode:
        # AWS responses can contain request and account details. Keep them out
        # of Actions output, especially when the SSM response is involved.
        raise AcquisitionError(f"AWS {args[0]} {args[1]} failed")
    return result.stdout


def require_private_bucket(bucket: str, *, public_bucket: str, region: str) -> None:
    if not BUCKET_RE.fullmatch(bucket) or bucket == public_bucket:
        raise AcquisitionError("set a separate private artifact bucket")
    block = json.loads(
        aws("s3api", "get-public-access-block", "--bucket", bucket, region=region)
    ).get("PublicAccessBlockConfiguration", {})
    for name in (
        "BlockPublicAcls",
        "IgnorePublicAcls",
        "BlockPublicPolicy",
        "RestrictPublicBuckets",
    ):
        if block.get(name) is not True:
            raise AcquisitionError(f"private artifact bucket must enable {name}")
    try:
        policy = subprocess.run(
            ["aws", "s3api", "get-bucket-policy-status", "--bucket", bucket,
             "--region", region, "--no-cli-pager"],
            check=False, text=True, capture_output=True, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AcquisitionError("could not verify private artifact bucket policy") from exc
    if policy.returncode:
        # A bucket without a policy is private when every public-access block
        # setting above is enabled. Other failures remain fatal.
        if "NoSuchBucketPolicy" not in policy.stderr:
            raise AcquisitionError("could not verify private artifact bucket policy")
    elif json.loads(policy.stdout).get("PolicyStatus", {}).get("IsPublic") is not False:
        raise AcquisitionError("artifact bucket policy must not be public")


def cache_prefix(ci: dict[str, str]) -> str:
    run_id = str(ci["run_id"])
    digest = str(ci["artifact_sha256"]).lower()
    if not run_id.isdigit() or not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise AcquisitionError("invalid Echidna archive cache identity")
    return f"echidna-ci-artifacts/{run_id}/{digest}"


def selected_artifacts(
    *,
    repo_url: str,
    run_id: str,
    artifact_name: str,
    artifact_sha256: str,
    commit: str,
    fuzzers: list[str],
    variants: list[dict[str, Any]],
) -> list[dict[str, str]]:
    base = {
        "repo_url": repo_url,
        "run_id": run_id,
        "artifact_name": artifact_name,
        "artifact_sha256": artifact_sha256.lower(),
        "commit": commit.lower(),
    }
    by_key = {item["key"]: item for item in variants}
    chosen: dict[str, dict[str, str]] = {}
    for key in fuzzers:
        variant = by_key.get(key)
        if key == "echidna" or (variant and variant.get("base") == "echidna"):
            if variant and variant.get("version"):
                continue
            ci = variant.get("ci") if variant else None
            source = base if not ci else {
                "repo_url": repo_url,
                "run_id": str(ci["run_id"]),
                "artifact_name": str(ci["artifact_name"]),
                "artifact_sha256": str(ci["artifact_sha256"]).lower(),
                "commit": str(ci["commit"]).lower(),
            }
            if source["repo_url"]:
                prefix = cache_prefix(source)
                if prefix in chosen and chosen[prefix] != source:
                    raise AcquisitionError("conflicting Echidna artifact inputs share a cache key")
                chosen[prefix] = source
    return list(chosen.values())


def _object_exists(bucket: str, key: str, *, region: str) -> bool:
    try:
        result = subprocess.run(
            ["aws", "s3api", "head-object", "--bucket", bucket, "--key", key,
             "--region", region, "--no-cli-pager"],
            check=False,
            text=True,
            capture_output=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AcquisitionError("could not inspect private artifact cache") from exc
    if result.returncode == 0:
        return True
    if "(404)" in result.stderr or "Not Found" in result.stderr:
        return False
    raise AcquisitionError("could not inspect private artifact cache")


def _verified_file(path: Path, expected_sha256: str) -> None:
    size = path.stat().st_size
    if not 0 < size <= MAX_ARCHIVE_BYTES:
        raise AcquisitionError("Echidna archive size is outside the allowed range")
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            hasher.update(chunk)
    digest = hasher.hexdigest()
    if digest != expected_sha256.lower():
        raise AcquisitionError("Echidna archive SHA-256 mismatch")


def _cached_provenance(value: Any, ci: dict[str, str]) -> dict[str, str]:
    if not isinstance(value, dict):
        raise AcquisitionError("cached Echidna provenance is invalid")
    expected = {
        "repository": github_repo_path(ci["repo_url"]),
        "run_id": ci["run_id"],
        "commit": ci["commit"].lower(),
        "artifact_name": ci["artifact_name"],
        "artifact_digest": f"sha256:{ci['artifact_sha256'].lower()}",
    }
    if any(value.get(key) != expected_value for key, expected_value in expected.items()):
        raise AcquisitionError("cached Echidna provenance does not match requested inputs")
    if not str(value.get("artifact_id", "")).isdigit():
        raise AcquisitionError("cached Echidna provenance lacks an artifact ID")
    return value


def _download_archive(repo: str, artifact_id: str, token: str, output: Path) -> None:
    url = f"https://api.github.com/repos/{repo}/actions/artifacts/{artifact_id}/zip"
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "scfuzzbench-artifact-acquisition",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    # GitHub redirects archive downloads. The credential must stay on the API
    # request and must never follow the redirect to the archive host.
    request.add_unredirected_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=120) as response, output.open("wb") as handle:
            size = 0
            while chunk := response.read(1024 * 1024):
                size += len(chunk)
                if size > MAX_ARCHIVE_BYTES:
                    raise AcquisitionError("Echidna archive exceeds the size limit")
                handle.write(chunk)
    except OSError as exc:
        raise AcquisitionError("Echidna archive download failed") from exc


def _verify_cache(
    ci: dict[str, str], *, bucket: str, region: str,
    archive: Path, provenance: Path,
) -> None:
    prefix = cache_prefix(ci)
    aws(
        "s3api", "get-object", "--bucket", bucket,
        "--key", f"{prefix}/provenance.json", str(provenance), region=region,
    )
    _cached_provenance(json.loads(provenance.read_text()), ci)
    aws(
        "s3api", "get-object", "--bucket", bucket,
        "--key", f"{prefix}/archive.zip", str(archive), region=region,
    )
    _verified_file(archive, ci["artifact_sha256"])


def _token(parameter: str, *, region: str) -> str:
    if not PARAMETER_RE.fullmatch(parameter):
        raise AcquisitionError(
            "configure repository variable ECHIDNA_CI_TOKEN_SSM_PARAMETER_NAME"
        )
    value = json.loads(
        aws(
            "ssm", "get-parameter", "--name", parameter, "--with-decryption",
            "--output", "json", region=region,
        )
    ).get("Parameter", {})
    if value.get("Name") != parameter or value.get("Type") != "SecureString":
        raise AcquisitionError("Echidna token parameter is not the requested SecureString")
    token = value.get("Value", "")
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_]+", token):
        raise AcquisitionError("Echidna token is empty or has an unexpected format")
    return token


def acquire_one(
    ci: dict[str, str], *, bucket: str, region: str, parameter: str
) -> str:
    prefix = cache_prefix(ci)
    archive_key = f"{prefix}/archive.zip"
    provenance_key = f"{prefix}/provenance.json"
    with tempfile.TemporaryDirectory(prefix="scfuzzbench-echidna-ci-") as directory:
        archive = Path(directory) / "archive.zip"
        provenance = Path(directory) / "provenance.json"
        archive_exists = _object_exists(bucket, archive_key, region=region)
        provenance_exists = _object_exists(bucket, provenance_key, region=region)
        if archive_exists and provenance_exists:
            _verify_cache(
                ci, bucket=bucket, region=region,
                archive=archive, provenance=provenance,
            )
            return archive_key

        token = _token(parameter, region=region)
        source = validate_echidna_artifact(
            repo_url=ci["repo_url"],
            run_id=ci["run_id"],
            artifact_name=ci["artifact_name"],
            artifact_sha256=ci["artifact_sha256"],
            expected_commit=ci["commit"],
            token=token,
        )
        _download_archive(source["repository"], source["artifact_id"], token, archive)
        del token
        _verified_file(archive, ci["artifact_sha256"])
        provenance.write_text(json.dumps(source, sort_keys=True, indent=2) + "\n")
        try:
            aws(
                "s3api", "put-object", "--bucket", bucket, "--key", archive_key,
                "--body", str(archive), "--server-side-encryption", "AES256",
                "--content-type", "application/zip", "--if-none-match", "*",
                region=region,
            )
        except AcquisitionError:
            # A concurrent launcher can win the conditional write. Re-read
            # both objects after it publishes provenance below.
            if not _object_exists(bucket, archive_key, region=region):
                raise
        try:
            aws(
                "s3api", "put-object", "--bucket", bucket, "--key", provenance_key,
                "--body", str(provenance), "--server-side-encryption", "AES256",
                "--content-type", "application/json", "--if-none-match", "*",
                region=region,
            )
        except AcquisitionError:
            if not _object_exists(bucket, provenance_key, region=region):
                raise
        _verify_cache(
            ci, bucket=bucket, region=region,
            archive=archive, provenance=provenance,
        )
    return archive_key


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bucket", required=True)
    parser.add_argument("--public-bucket", required=True)
    parser.add_argument("--region", required=True)
    parser.add_argument("--parameter", default="")
    parser.add_argument("--repo", default="")
    parser.add_argument("--run-id", default="")
    parser.add_argument("--artifact-name", default="")
    parser.add_argument("--artifact-sha256", default="")
    parser.add_argument("--commit", default="")
    parser.add_argument("--fuzzers-json", required=True)
    parser.add_argument("--variants-json", default="[]")
    args = parser.parse_args()
    try:
        fuzzers = json.loads(
            args.fuzzers_json.strip() or '["echidna","medusa","foundry","recon-fuzzer"]'
        )
        variants = json.loads(args.variants_json or "[]")
        if not isinstance(fuzzers, list) or not isinstance(variants, list):
            raise AcquisitionError("fuzzer inputs must be JSON lists")
        selected = selected_artifacts(
            repo_url=args.repo, run_id=args.run_id,
            artifact_name=args.artifact_name, artifact_sha256=args.artifact_sha256,
            commit=args.commit, fuzzers=fuzzers, variants=variants,
        )
        if selected:
            require_private_bucket(
                args.bucket, public_bucket=args.public_bucket, region=args.region
            )
        for ci in selected:
            key = acquire_one(
                ci, bucket=args.bucket, region=args.region, parameter=args.parameter
            )
            print(f"Verified private Echidna archive {key}")
    except (AcquisitionError, ValidationError, OSError, ValueError, KeyError) as exc:
        print(f"Echidna CI acquisition failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
