import json
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

from analysis.tests.test_echidna_run_shrink_limit import SCRIPT, write_common_sh
from scripts.benchmark_run_state import validate_benchmark_inputs, validate_fuzzer_env_map


ROOT = Path(__file__).resolve().parents[2]


class EchidnaCoverageTests(unittest.TestCase):
    def run_runner(self, *, disabled="true", config="coverage: true\nseqLen: 77\n",
                   extra_args="", variant="echidna", ci=False, config_path="echidna.yaml"):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            common = write_common_sh(root)
            with common.open("a") as f:
                f.write('''
clone_target() {
  if [[ -n "${ECHIDNA_CONFIG}" ]]; then
    mkdir -p "$(dirname "${SCFUZZBENCH_WORKDIR}/target/${ECHIDNA_CONFIG}")"
    printf '%s' "${TEST_CONFIG}" > "${SCFUZZBENCH_WORKDIR}/target/${ECHIDNA_CONFIG}"
  fi
}
write_strict_descendant_file() { cat > "$1"; }
''')
            env = os.environ.copy()
            env.update({
                "SCFUZZBENCH_COMMON_SH": str(common),
                "SCFUZZBENCH_ROOT": str(root),
                "SCFUZZBENCH_FRAMEWORK_ROOT_ANCHOR": str(root),
                "SCFUZZBENCH_FRAMEWORK_ROOT_IDENTITY": "test",
                "SCFUZZBENCH_WORKDIR": str(root / "work"),
                "SCFUZZBENCH_LOG_DIR": str(root / "logs"),
                "SCFUZZBENCH_BENCHMARK_TYPE": "property",
                "SCFUZZBENCH_FUZZER_KEY": variant,
                "ECHIDNA_VERSION": "2.4.0",
                "ECHIDNA_CONFIG": config_path,
                "ECHIDNA_TARGET": "test/CryticTester.sol",
                "ECHIDNA_EXTRA_ARGS": extra_args,
                "ECHIDNA_CI_REPO": "https://github.com/crytic/echidna" if ci else "",
                "TEST_CONFIG": config,
            })
            if disabled is None:
                env.pop("SCFUZZBENCH_ECHIDNA_DISABLE_COVERAGE", None)
            else:
                env["SCFUZZBENCH_ECHIDNA_DISABLE_COVERAGE"] = disabled
            if ci:
                (root / "echidna_ci_commit").write_text("a" * 40)
            result = subprocess.run(["bash", str(SCRIPT)], env=env, text=True, capture_output=True)
            commands = root / "logs/commands.tsv"
            args = commands.read_text().strip().split("\t")[1:] if commands.exists() else []
            generated = root / "echidna-no-coverage.yaml"
            effective = yaml.safe_load(generated.read_text()) if generated.exists() else None
            original = root / "work/target" / config_path
            if config_path and original.exists():
                self.assertEqual(config, original.read_text(), "original configuration changed")
            return result, args, effective

    def test_disabled_applies_to_stable_ci_and_variant_runners(self):
        config = 'coverage: true\nseqLen: 77\nfilterFunctions: ["C.f(uint256)"]\n'
        for variant, ci in [("echidna", False), ("echidna", True), ("echidna-release", False), ("echidna-pr", True)]:
            with self.subTest(variant=variant, ci=ci):
                result, args, effective = self.run_runner(variant=variant, ci=ci, config=config,
                                                          config_path="configs/custom config.yaml")
                self.assertEqual(0, result.returncode, result.stderr)
                self.assertEqual({"coverage": False, "seqLen": 77, "filterFunctions": ["C.f(uint256)"]}, effective)
                self.assertEqual(1, args.count("--config"))
                self.assertTrue(args[args.index("--config") + 1].endswith("/echidna-no-coverage.yaml"))

    def test_default_preserves_target_coverage_setting(self):
        for disabled in [None, "false"]:
            for value in ["true", "false"]:
                with self.subTest(disabled=disabled, coverage=value):
                    result, args, effective = self.run_runner(disabled=disabled, config=f"coverage: {value}\n")
                    self.assertEqual(0, result.returncode, result.stderr)
                    self.assertIsNone(effective)
                    self.assertEqual("echidna.yaml", args[args.index("--config") + 1])

    def test_disabled_adds_coverage_to_missing_empty_or_merged_config(self):
        for path, config in [("", ""), ("echidna.yaml", ""), ("echidna.yaml", "seqLen: 77\n"),
                             ("echidna.yaml", "<<: &defaults {coverage: true, seqLen: 77}\n")]:
            with self.subTest(path=path, config=config):
                result, _, effective = self.run_runner(config_path=path, config=config)
                self.assertEqual(0, result.returncode, result.stderr)
                self.assertIs(effective["coverage"], False)
                if "seqLen" in config:
                    self.assertEqual(77, effective["seqLen"])

    def test_invalid_config_or_flag_fails_before_fuzzer(self):
        for config in ["[not, a, mapping]", "coverage: [", "!!python/object/apply:os.system ['false']"]:
            with self.subTest(config=config):
                result, args, _ = self.run_runner(config=config)
                self.assertNotEqual(0, result.returncode)
                self.assertEqual([], args)
        result, args, _ = self.run_runner(disabled="yes")
        self.assertNotEqual(0, result.returncode)
        self.assertEqual([], args)

    def test_extra_config_cannot_bypass_run_wide_setting(self):
        for extra in ["--config other.yaml", "--config=other.yaml"]:
            with self.subTest(extra=extra):
                result, args, _ = self.run_runner(extra_args=extra)
                self.assertNotEqual(0, result.returncode)
                self.assertEqual([], args)


class CoverageInputTests(unittest.TestCase):
    def test_cloud_boolean_and_framework_override_boundaries(self):
        values = {"TARGET_REPO_URL": "https://github.com/example/target", "TARGET_COMMIT": "a" * 40,
                  "BENCHMARK_TYPE": "property", "INSTANCE_TYPE": "c6a.4xlarge",
                  "INSTANCES_PER_FUZZER": "2", "TIMEOUT_HOURS": "4"}
        for value, expected in [("", False), ("false", False), ("true", True)]:
            normalized = validate_benchmark_inputs({**values, "ECHIDNA_DISABLE_COVERAGE": value})
            self.assertIs(normalized["echidna_disable_coverage"], expected)
        for value in ["yes", "0", "False", "null"]:
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "echidna_disable_coverage"):
                validate_benchmark_inputs({**values, "ECHIDNA_DISABLE_COVERAGE": value})
        with self.assertRaisesRegex(ValueError, "may not override"):
            validate_fuzzer_env_map({"SCFUZZBENCH_ECHIDNA_DISABLE_COVERAGE": "false"})

    def test_request_boolean_validation_and_dispatch_wiring(self):
        request = (ROOT / ".github/workflows/benchmark-request.yml").read_text()
        helper = re.search(r"            function mustBoolean\(.*?\n            }", request, re.S).group()
        script = 'const ok = value => ({ok:true,value}); const fail = message => ({ok:false,message});\n' + helper
        script += '\nconsole.log(JSON.stringify([{}, {v:true}, {v:false}, {v:"false"}, {v:null}, {v:0}].map(p => mustBoolean(p,"v"))));'
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
        parsed = json.loads(result.stdout)
        self.assertEqual([False, True, False], [x["value"] for x in parsed[:3]])
        self.assertTrue(all(not x["ok"] for x in parsed[3:]))
        self.assertIn('mustBoolean(payload, "echidna_disable_coverage")', request)
        self.assertIn('fromJSON(needs.prepare.outputs.echidna_disable_coverage)', request)
        workflow = (ROOT / ".github/workflows/benchmark-run.yml").read_text()
        self.assertEqual(2, workflow.count('      echidna_disable_coverage:\n'))
        self.assertIn('-var "echidna_disable_coverage=${ECHIDNA_DISABLE_COVERAGE}"', workflow)
        self.assertEqual(2, workflow.count('"echidna_disable_coverage": os.environ["ECHIDNA_DISABLE_COVERAGE"] == "true"'))


if __name__ == "__main__":
    unittest.main()
