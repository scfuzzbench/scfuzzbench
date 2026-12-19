import importlib.util
import json
import sys
import unittest
from pathlib import Path
from unittest import mock


def load_module():
    path = Path(__file__).resolve().parents[2] / "scripts" / "preliminary_results.py"
    spec = importlib.util.spec_from_file_location("preliminary_results", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"failed to load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class FinalizedMarkerTests(unittest.TestCase):
    RUN_ID = "gh-29816663987-1"
    UUID = "f" * 32

    @classmethod
    def setUpClass(cls):
        cls.module = load_module()

    def base_marker(self, **overrides):
        payload = {
            "schema": self.module.FINALIZED_SCHEMA,
            "run_id": self.RUN_ID,
            "benchmark_uuid": self.UUID,
            "canonical_release_tag": f"scfuzzbench-{self.UUID}-{self.RUN_ID}",
            "preliminary_stream_closed": True,
        }
        payload.update(overrides)
        return payload

    def test_canonical_marker_still_validates(self):
        marker = self.base_marker()
        self.assertIs(
            marker,
            self.module.validate_finalized_marker(
                marker, run_id=self.RUN_ID, benchmark_uuid=self.UUID
            ),
        )

    def test_superseded_marker_validates_without_canonical_release(self):
        marker = self.base_marker(
            canonical_release_tag=None,
            superseded=True,
            superseded_reference="superseded by #258",
        )
        self.assertIs(
            marker,
            self.module.validate_finalized_marker(
                marker, run_id=self.RUN_ID, benchmark_uuid=self.UUID
            ),
        )

    def test_superseded_marker_must_not_claim_a_canonical_release(self):
        marker = self.base_marker(
            superseded=True,
            superseded_reference="superseded by #258",
        )
        with self.assertRaises(ValueError):
            self.module.validate_finalized_marker(
                marker, run_id=self.RUN_ID, benchmark_uuid=self.UUID
            )

    def test_superseded_marker_requires_bounded_reference(self):
        for reference in ("", "   ", "x" * 201, 258, None):
            with self.subTest(reference=reference):
                marker = self.base_marker(
                    canonical_release_tag=None,
                    superseded=True,
                    superseded_reference=reference,
                )
                with self.assertRaises(ValueError):
                    self.module.validate_finalized_marker(
                        marker, run_id=self.RUN_ID, benchmark_uuid=self.UUID
                    )

    def test_non_superseded_marker_still_requires_exact_canonical_tag(self):
        marker = self.base_marker(canonical_release_tag="forged")
        with self.assertRaises(ValueError):
            self.module.validate_finalized_marker(
                marker, run_id=self.RUN_ID, benchmark_uuid=self.UUID
            )

    def test_mark_finalized_requires_exactly_one_mode(self):
        for kwargs in (
            {},
            {
                "canonical_tag": f"scfuzzbench-{self.UUID}-{self.RUN_ID}",
                "superseded_reference": "superseded by #258",
            },
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    self.module.mark_finalized(
                        bucket="bucket",
                        run_id=self.RUN_ID,
                        benchmark_uuid=self.UUID,
                        **kwargs,
                    )

    def test_mark_finalized_writes_superseded_payload(self):
        module = self.module
        captured = {}

        def capture(*, bucket, key, source, **_kwargs):
            captured["bucket"] = bucket
            captured["key"] = key
            captured["payload"] = json.loads(source.read_text(encoding="utf-8"))
            return "digest"

        with mock.patch.object(module, "put_immutable", side_effect=capture):
            key = module.mark_finalized(
                bucket="bucket",
                run_id=self.RUN_ID,
                benchmark_uuid=self.UUID,
                superseded_reference="superseded by #258",
            )
        self.assertEqual(
            f"preliminary/{self.RUN_ID}/{self.UUID}/finalized.json", key
        )
        payload = captured["payload"]
        self.assertIsNone(payload["canonical_release_tag"])
        self.assertIs(True, payload["superseded"])
        self.assertEqual("superseded by #258", payload["superseded_reference"])
        self.assertIs(True, payload["preliminary_stream_closed"])

    def test_mark_finalized_converges_on_existing_valid_marker(self):
        # A superseded-form marker written before a restore must not wedge
        # the later canonical closure: any valid marker closes the stream.
        module = self.module
        existing = self.base_marker(
            canonical_release_tag=None,
            superseded=True,
            superseded_reference="superseded by #258",
        )
        with mock.patch.object(
            module, "put_immutable", side_effect=RuntimeError("divergent")
        ), mock.patch.object(
            module.subprocess,
            "check_output",
            return_value=json.dumps(existing),
        ):
            key = module.mark_finalized(
                bucket="bucket",
                run_id=self.RUN_ID,
                benchmark_uuid=self.UUID,
                canonical_tag=f"scfuzzbench-{self.UUID}-{self.RUN_ID}",
            )
        self.assertEqual(
            f"preliminary/{self.RUN_ID}/{self.UUID}/finalized.json", key
        )

        forged = self.base_marker(canonical_release_tag="forged")
        with mock.patch.object(
            module, "put_immutable", side_effect=RuntimeError("divergent")
        ), mock.patch.object(
            module.subprocess,
            "check_output",
            return_value=json.dumps(forged),
        ):
            with self.assertRaises(ValueError):
                module.mark_finalized(
                    bucket="bucket",
                    run_id=self.RUN_ID,
                    benchmark_uuid=self.UUID,
                    canonical_tag=f"scfuzzbench-{self.UUID}-{self.RUN_ID}",
                )

    def test_mark_finalized_writes_canonical_payload(self):
        module = self.module
        captured = {}

        def capture(*, bucket, key, source, **_kwargs):
            captured["payload"] = json.loads(source.read_text(encoding="utf-8"))
            return "digest"

        with mock.patch.object(module, "put_immutable", side_effect=capture):
            module.mark_finalized(
                bucket="bucket",
                run_id=self.RUN_ID,
                benchmark_uuid=self.UUID,
                canonical_tag=f"scfuzzbench-{self.UUID}-{self.RUN_ID}",
            )
        payload = captured["payload"]
        self.assertEqual(
            f"scfuzzbench-{self.UUID}-{self.RUN_ID}",
            payload["canonical_release_tag"],
        )
        self.assertNotIn("superseded", payload)


class PreliminarySetupTimingTests(unittest.TestCase):
    RUN_ID = "gh-46533193763-1"
    UUID = "c" * 32

    @classmethod
    def setUpClass(cls):
        cls.module = load_module()
        snap_path = (
            Path(__file__).resolve().parents[2]
            / "scripts"
            / "preliminary_snapshot.py"
        )
        spec = importlib.util.spec_from_file_location(
            "preliminary_snapshot_for_timing_test", snap_path
        )
        assert spec is not None and spec.loader is not None
        snap_mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = snap_mod
        spec.loader.exec_module(snap_mod)
        cls.snapshot = snap_mod

    def _manifest(self, *, run_started=1_800_000_000, timeout_hours=0.5, interval=900):
        return {
            "schema": self.module.RUN_SCHEMA,
            "run_id": self.RUN_ID,
            "benchmark_uuid": self.UUID,
            "run_started_at_epoch": run_started,
            "timeout_hours": timeout_hours,
            "instances_per_fuzzer": 1,
            "fuzzer_keys": ["foundry"],
            "preliminary": {
                "enabled": True,
                "interval_seconds": interval,
            },
        }

    def test_discovery_and_verification_allow_checkpoints_within_setup_grace(self):
        import tempfile

        run_started = 1_800_000_000
        # 30-minute smoke with 15-minute checkpoints and 22-minute Foundry build:
        # checkpoint 2 (dispatch+30m) and checkpoint 3 (dispatch+45m) both fall
        # during live fuzzing (dispatch+22m .. dispatch+52m).
        manifest = self._manifest(
            run_started=run_started, timeout_hours=0.5, interval=900
        )
        prefix = f"preliminary/{self.RUN_ID}/{self.UUID}"
        run_key = f"{prefix}/run.json"
        cp2_key = f"{prefix}/snapshots/000002/foundry-0-i-0123abcd/snapshot.zip"
        cp3_key = f"{prefix}/snapshots/000003/foundry-0-i-0123abcd/snapshot.zip"

        selected = self.module.select_active_checkpoints(
            keys=[run_key, cp2_key, cp3_key],
            manifests={run_key: manifest},
            now_epoch=run_started + 2150,
            settle_seconds=300,
        )
        self.assertEqual(1, len(selected))
        self.assertEqual(2, selected[0]["checkpoint"])

        # After timeout + setup grace, discovery stops even without finalized.json.
        expired = self.module.select_active_checkpoints(
            keys=[run_key, cp2_key, cp3_key],
            manifests={run_key: manifest},
            now_epoch=run_started + 1800 + self.module.MAX_SETUP_GRACE_SECONDS,
            settle_seconds=300,
        )
        self.assertEqual([], expired)

        campaign_started = run_started + 1320
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            logs = root / "logs"
            logs.mkdir()
            (logs / "foundry.log").write_text("pulse\n", encoding="utf-8")
            archive = root / "snapshot.zip"
            self.snapshot.capture_snapshot(
                log_dir=logs,
                archive_path=archive,
                run_id=self.RUN_ID,
                run_started_at_epoch=run_started,
                campaign_started_at_epoch=campaign_started,
                benchmark_uuid=self.UUID,
                checkpoint=2,
                interval_seconds=900,
                scheduled_at_epoch=run_started + 1800,
                captured_at_epoch=run_started + 1805,
                instance_id="i-0123abcd",
                fuzzer_key="foundry",
                run_index="0",
                fuzzer_label="foundry-test",
                timeout_seconds=1800,
            )
            verified = self.module.verify_and_extract_snapshot(
                archive_path=archive,
                output_dir=root / "out",
                run_manifest=manifest,
                object_key=cp2_key,
                checkpoint=2,
            )
            self.assertEqual(campaign_started, verified["campaign_started_at_epoch"])
            self.assertEqual(480, verified["campaign_elapsed_seconds"])

        context = {
            "schema": self.module.SNAPSHOT_SET_SCHEMA,
            "run_id": self.RUN_ID,
            "benchmark_uuid": self.UUID,
            "checkpoint": 2,
            "campaign_started_at_epoch": campaign_started,
            "scheduled_at_epoch": run_started + 1800,
            "scheduled_at_utc": self.module.utc_iso(run_started + 1800),
            "capture_window_start_epoch": run_started + 1805,
            "capture_window_end_epoch": run_started + 1805,
            "as_of_epoch": run_started + 1805,
            "as_of_utc": self.module.utc_iso(run_started + 1805),
            "elapsed_seconds": 485,
            "planned_timeout_seconds": 1800,
            "expected_snapshots": 1,
            "present_snapshots": 1,
            "missing_replicates": [],
            "incomplete": True,
            "non_terminal": True,
            "comparative_decisions_allowed": False,
            "optional_stopping_allowed": False,
        }
        budget = self.module.checkpoint_analysis_budget_hours(manifest, context)
        self.assertAlmostEqual(480 / 3600, budget)


if __name__ == "__main__":
    unittest.main()
