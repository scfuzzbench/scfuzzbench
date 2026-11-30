from __future__ import annotations

import hashlib
import json
import sys
import unittest
from pathlib import Path
from unittest import mock


SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import acquire_echidna_ci_artifacts as acquisition  # noqa: E402


class EchidnaArtifactAcquisitionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.archive = b"verified Echidna archive"
        self.digest = hashlib.sha256(self.archive).hexdigest()
        self.ci = {
            "repo_url": "https://github.com/crytic/echidna",
            "run_id": "1234",
            "artifact_name": "echidna-redistributable-x86_64-linux",
            "artifact_sha256": self.digest,
            "commit": "a" * 40,
        }
        self.source = {
            "repository": "crytic/echidna",
            "run_id": "1234",
            "artifact_id": "5678",
            "artifact_name": self.ci["artifact_name"],
            "artifact_digest": f"sha256:{self.digest}",
            "artifact_size": str(len(self.archive)),
            "commit": "a" * 40,
            "expires_at": "2026-01-01T00:00:00Z",
        }

    def test_only_selected_ci_builds_are_acquired_once(self) -> None:
        variants = [
            {"key": "echidna-pr", "base": "echidna", "ci": {
                "run_id": "5678", "artifact_name": self.ci["artifact_name"],
                "artifact_sha256": "b" * 64, "commit": "b" * 40,
            }},
            {"key": "echidna-release", "base": "echidna", "version": "2.4.0"},
            {"key": "echidna-copy", "base": "echidna"},
        ]
        selected = acquisition.selected_artifacts(
            repo_url=self.ci["repo_url"], run_id=self.ci["run_id"],
            artifact_name=self.ci["artifact_name"],
            artifact_sha256=self.digest, commit=self.ci["commit"],
            fuzzers=["echidna", "echidna-pr", "echidna-release", "echidna-copy"],
            variants=variants,
        )
        self.assertEqual(["1234", "5678"], [item["run_id"] for item in selected])

    def test_private_bucket_accepts_no_policy_and_rejects_public_bucket(self) -> None:
        block = {"PublicAccessBlockConfiguration": {
            "BlockPublicAcls": True, "IgnorePublicAcls": True,
            "BlockPublicPolicy": True, "RestrictPublicBuckets": True,
        }}
        no_policy = mock.Mock(returncode=254, stderr="NoSuchBucketPolicy")
        with mock.patch.object(acquisition, "aws", return_value=json.dumps(block)):
            with mock.patch.object(acquisition.subprocess, "run", return_value=no_policy):
                acquisition.require_private_bucket(
                    "scfuzzbench-archive", public_bucket="scfuzzbench-logs",
                    region="us-east-1",
                )
        with self.assertRaisesRegex(acquisition.AcquisitionError, "separate private"):
            acquisition.require_private_bucket(
                "scfuzzbench-logs", public_bucket="scfuzzbench-logs",
                region="us-east-1",
            )

    def test_cached_archive_remains_usable_after_upstream_expiry(self) -> None:
        def fake_aws(*args: str, region: str) -> str:
            if args[:2] == ("s3api", "get-object"):
                key = args[args.index("--key") + 1]
                output = Path(args[args.index("--key") + 2])
                output.write_bytes(
                    self.archive if key.endswith("archive.zip")
                    else json.dumps(self.source).encode()
                )
            return ""

        with mock.patch.object(acquisition, "_object_exists", return_value=True):
            with mock.patch.object(acquisition, "aws", side_effect=fake_aws):
                with mock.patch.object(acquisition, "_token") as token:
                    with mock.patch.object(acquisition, "validate_echidna_artifact") as upstream:
                        key = acquisition.acquire_one(
                            self.ci, bucket="scfuzzbench-archive",
                            region="us-east-1", parameter="",
                        )
        self.assertTrue(key.endswith(f"{self.digest}/archive.zip"))
        token.assert_not_called()
        upstream.assert_not_called()

    def test_first_acquisition_and_incomplete_cache_repair(self) -> None:
        archive_key = f"{acquisition.cache_prefix(self.ci)}/archive.zip"
        provenance_key = f"{acquisition.cache_prefix(self.ci)}/provenance.json"
        for initial in ({}, {archive_key: self.archive}):
            with self.subTest(initial_keys=list(initial)):
                objects = dict(initial)
                writes = []

                def fake_aws(*args: str, region: str) -> str:
                    self.assertEqual("us-east-1", region)
                    self.assertEqual(("s3api",), args[:1])
                    operation = args[1]
                    key = args[args.index("--key") + 1]
                    if operation == "put-object":
                        self.assertEqual("*", args[args.index("--if-none-match") + 1])
                        self.assertEqual("AES256", args[args.index("--server-side-encryption") + 1])
                        if key in objects:
                            raise acquisition.AcquisitionError("conditional write lost")
                        objects[key] = Path(args[args.index("--body") + 1]).read_bytes()
                        writes.append(key)
                    elif operation == "get-object":
                        Path(args[args.index("--key") + 2]).write_bytes(objects[key])
                    else:
                        self.fail(f"unexpected AWS operation {operation}")
                    return ""

                def fake_download(repo: str, artifact_id: str, token: str, output: Path) -> None:
                    self.assertEqual(("crytic/echidna", "5678", "token"),
                                     (repo, artifact_id, token))
                    output.write_bytes(self.archive)

                with mock.patch.object(acquisition, "_object_exists",
                                       side_effect=lambda _bucket, key, **_: key in objects):
                    with mock.patch.object(acquisition, "_token", return_value="token") as token:
                        with mock.patch.object(acquisition, "validate_echidna_artifact",
                                               return_value=self.source) as upstream:
                            with mock.patch.object(acquisition, "_download_archive",
                                                   side_effect=fake_download):
                                with mock.patch.object(acquisition, "aws", side_effect=fake_aws):
                                    result = acquisition.acquire_one(
                                        self.ci, bucket="scfuzzbench-archive",
                                        region="us-east-1", parameter="/scfuzzbench/token",
                                    )
                self.assertEqual(archive_key, result)
                self.assertEqual(self.archive, objects[archive_key])
                self.assertEqual(self.source, json.loads(objects[provenance_key]))
                self.assertEqual([provenance_key] if initial else [archive_key, provenance_key], writes)
                token.assert_called_once()
                upstream.assert_called_once_with(
                    repo_url=self.ci["repo_url"], run_id=self.ci["run_id"],
                    artifact_name=self.ci["artifact_name"],
                    artifact_sha256=self.ci["artifact_sha256"],
                    expected_commit=self.ci["commit"], token="token",
                )

    def test_digest_failure_prevents_cache_write(self) -> None:
        def wrong_archive(_repo: str, _id: str, _token: str, output: Path) -> None:
            output.write_bytes(b"wrong archive")

        with mock.patch.object(acquisition, "_object_exists", return_value=False):
            with mock.patch.object(acquisition, "_token", return_value="token"):
                with mock.patch.object(acquisition, "validate_echidna_artifact",
                                       return_value=self.source):
                    with mock.patch.object(acquisition, "_download_archive",
                                           side_effect=wrong_archive):
                        with mock.patch.object(acquisition, "aws") as aws:
                            with self.assertRaisesRegex(
                                acquisition.AcquisitionError, "SHA-256 mismatch"
                            ):
                                acquisition.acquire_one(
                                    self.ci, bucket="scfuzzbench-archive",
                                    region="us-east-1", parameter="/scfuzzbench/token",
                                )
        aws.assert_not_called()


if __name__ == "__main__":
    unittest.main()
