import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"


def workflow(name: str) -> str:
    return (WORKFLOWS / name).read_text()


def job_blocks(contents: str) -> dict[str, str]:
    _, marker, jobs = contents.partition("\njobs:\n")
    if not marker:
        raise AssertionError("workflow has no jobs mapping")
    matches = list(re.finditer(r"(?m)^  ([A-Za-z0-9_-]+):\n", jobs))
    return {
        match.group(1): jobs[
            match.start() : (
                matches[index + 1].start()
                if index + 1 < len(matches)
                else len(jobs)
            )
        ]
        for index, match in enumerate(matches)
    }


def run_bodies(contents: str) -> list[str]:
    lines = contents.splitlines()
    bodies: list[str] = []
    for index, line in enumerate(lines):
        if line.strip() != "run: |":
            continue
        indentation = len(line) - len(line.lstrip())
        body: list[str] = []
        for candidate in lines[index + 1 :]:
            if candidate.strip():
                candidate_indent = len(candidate) - len(candidate.lstrip())
                if candidate_indent <= indentation:
                    break
            body.append(candidate)
        bodies.append("\n".join(body))
    return bodies


class WorkflowSafetyContractTests(unittest.TestCase):
    def test_all_tool_metadata_preflights_receive_the_workflow_token(self):
        steps = re.split(r"(?m)^      - name: ", workflow("benchmark-run.yml"))
        preflights = [step for step in steps if "python3 scripts/validate_bleeding_edge_tools.py" in step]
        self.assertEqual(2, len(preflights))
        for step in preflights:
            self.assertIn("GITHUB_TOKEN: ${{ github.token }}", step)
            self.assertIn("--skip-echidna", step)

    def test_echidna_archive_is_verified_before_any_run_reservation(self):
        blocks = job_blocks(workflow("benchmark-run.yml"))
        admission = blocks["admission"]
        self.assertIn("if: ${{ !inputs.dry_run }}", admission)
        check = admission.index("python3 scripts/acquire_echidna_ci_artifacts.py")
        self.assertLess(admission.index("Configure AWS credentials"), check)
        self.assertLess(check, admission.index("Prepare recoverable run metadata"))
        self.assertLess(check, admission.index("Atomically reserve repository run capacity"))
        self.assertIn("needs.admission.result == 'success'", blocks["benchmark-run"])
        body = next(body for body in run_bodies(admission) if "acquire_echidna_ci_artifacts.py" in body)
        self.assertIn('--parameter "${ECHIDNA_CI_TOKEN_SSM_PARAMETER_NAME}"', body)
        self.assertIn('--bucket "${SCFUZZBENCH_PRIVATE_ARTIFACT_BUCKET}"', body)
        self.assertIn('--region "${AWS_REGION}"', body)
        self.assertIn("${{ vars.ECHIDNA_CI_TOKEN_SSM_PARAMETER_NAME }}", admission)
        self.assertIn("${{ vars.SCFUZZBENCH_PRIVATE_ARTIFACT_BUCKET }}", admission)

    def test_docs_build_does_not_publish_credential_configuration(self):
        build = job_blocks(workflow("docs.yml"))["build"]
        self.assertNotIn("ECHIDNA_CI_TOKEN_SSM_PARAMETER_NAME", build)
        self.assertNotIn("echidna_ci_credentials.py docs", build)
        self.assertNotIn("benchmark-defaults.json", build)
        self.assertIn("npm run docs:build", build)

    def test_queue_max_is_narrow_and_all_mutation_groups_are_lossless(self):
        expected = {
            ("benchmark-run.yml", "admission"),
            ("benchmark-run.yml", "admission-retry"),
            ("benchmark-run.yml", "benchmark-run"),
            ("benchmark-run.yml", "finalize-failed-run"),
            ("benchmark-cleanup.yml", "cleanup"),
            ("terraform-cd.yml", "terraform"),
        }
        actual: set[tuple[str, str]] = set()
        for path in sorted(WORKFLOWS.glob("*.yml")):
            for job_name, block in job_blocks(path.read_text()).items():
                if "queue:" not in block:
                    continue
                actual.add((path.name, job_name))
                self.assertIn("queue: max", block)
                self.assertIn("cancel-in-progress: false", block)
        self.assertEqual(expected, actual)

        ci = workflow("ci.yml")
        exact_ignore = (
            "-ignore '^unexpected key \"queue\" for \"concurrency\" section\\."
            " expected one of \"cancel-in-progress\", \"group\"$'"
        )
        self.assertIn(exact_ignore, ci)
        self.assertEqual(1, ci.count("-ignore "))
        self.assertIn(
            "analysis.tests.test_workflow_safety_contracts", ci
        )

    def test_every_privileged_job_depends_on_main_authorization(self):
        privileged_jobs = {
            "benchmark-run.yml": {
                "prepare-run",
                "admission",
                "cleanup-completed",
                "admission-retry",
                "benchmark-run",
                "finalize-failed-run",
            },
            "benchmark-cleanup.yml": {"discover", "cleanup"},
            "terraform-cd.yml": {"terraform"},
            "benchmark-preliminary.yml": {
                "discover",
                "analyze",
                "refresh-docs",
            },
            "benchmark-release.yml": {
                "discover",
                "release",
                "refresh_docs",
            },
            "docs.yml": {"build", "deploy"},
            "s3-inspect.yml": {"inspect"},
            "benchmark-supersede.yml": {"supersede"},
        }
        for filename, names in privileged_jobs.items():
            contents = workflow(filename)
            blocks = job_blocks(contents)
            self.assertIn("authorize-main", blocks)
            self.assertIn('refs/heads/main', blocks["authorize-main"])
            for name in names:
                with self.subTest(workflow=filename, job=name):
                    self.assertIn("authorize-main", blocks[name])
                    self.assertRegex(blocks[name], r"(?m)^    needs:")

        self.assertIn(
            "group: pages-${{ github.ref }}", workflow("docs.yml")
        )
        self.assertIn(
            "group: benchmark-preliminary-results-${{ github.ref }}",
            workflow("benchmark-preliminary.yml"),
        )

    def test_s3_inspect_handles_empty_prefix_without_hiding_list_errors(self):
        body = next(
            body
            for body in run_bodies(workflow("s3-inspect.yml"))
            if "aws s3api list-objects-v2" in body
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            temp = Path(temp_dir)
            aws = temp / "aws"
            aws.write_text(
                """#!/usr/bin/env bash
set -euo pipefail
[[ "$1" == "s3api" ]]
[[ "$2" == "list-objects-v2" ]]
case "${FAKE_AWS_RESULT}" in
  empty)
    echo None
    ;;
  objects)
    for index in $(seq -w 1 305); do
      printf '2026-07-20T00:00:00Z\\t1\\tlogs/object-%s\\n' "${index}"
    done
    ;;
  error)
    echo "Access denied" >&2
    exit 42
    ;;
esac
"""
            )
            aws.chmod(0o755)
            tail = temp / "tail"
            tail.write_text(
                """#!/usr/bin/env bash
set -euo pipefail
[[ "$#" == 2 ]]
[[ "$1" == "-n" ]]
[[ "$2" == 300 ]]
exec /usr/bin/tail "$@"
"""
            )
            tail.chmod(0o755)
            staging = temp / "staging"
            staging.mkdir()
            env = {
                **os.environ,
                "PATH": f"{temp}:{os.environ['PATH']}",
                "SCFUZZBENCH_BUCKET": "benchmark-bucket",
                "PREFIX": "logs/empty/",
                "TMPDIR": str(staging),
            }

            empty = subprocess.run(
                ["bash", "-c", body],
                check=False,
                capture_output=True,
                text=True,
                cwd=temp,
                env={**env, "FAKE_AWS_RESULT": "empty"},
            )
            self.assertEqual(0, empty.returncode, empty.stderr)
            self.assertEqual([], list(staging.iterdir()))
            self.assertIn(
                "No objects found under s3://benchmark-bucket/logs/empty/",
                empty.stdout,
            )
            self.assertNotIn("None", empty.stdout)

            objects = subprocess.run(
                ["bash", "-c", body],
                check=False,
                capture_output=True,
                text=True,
                cwd=temp,
                env={**env, "FAKE_AWS_RESULT": "objects"},
            )
            self.assertEqual(0, objects.returncode, objects.stderr)
            self.assertEqual([], list(staging.iterdir()))
            listing = [
                line for line in objects.stdout.splitlines() if "\t" in line
            ]
            self.assertEqual(300, len(listing))
            self.assertTrue(listing[0].endswith("logs/object-006"))
            self.assertTrue(listing[-1].endswith("logs/object-305"))

            error = subprocess.run(
                ["bash", "-c", body],
                check=False,
                capture_output=True,
                text=True,
                cwd=temp,
                env={**env, "FAKE_AWS_RESULT": "error"},
            )
            self.assertEqual(42, error.returncode)
            self.assertEqual([], list(staging.iterdir()))
            self.assertIn("Access denied", error.stderr)
            self.assertNotIn("No objects found", error.stdout)

    def test_failure_finalization_is_cancellation_aware_and_idempotent(self):
        contents = workflow("benchmark-run.yml")
        blocks = job_blocks(contents)
        benchmark = blocks["benchmark-run"]
        finalizer = blocks["finalize-failed-run"]

        self.assertIn("!cancelled()", benchmark)
        self.assertNotIn("always()", benchmark)
        self.assertEqual(1, contents.count("always()"))
        self.assertIn("always()", finalizer)
        self.assertIn("needs.admission.result != 'success'", finalizer)
        self.assertIn("needs.benchmark-run.result != 'success'", finalizer)
        self.assertIn("mark-failed-if-reserved", finalizer)
        self.assertNotIn("set +e", finalizer)

    def test_run_revalidates_reservation_after_lock_before_terraform(self):
        contents = workflow("benchmark-run.yml")
        block = job_blocks(contents)["benchmark-run"]
        self.assertIn("Revalidate reserved run after acquiring run lock", block)
        self.assertIn("--metadata-json", block)
        self.assertIn("--expected-status reserved", block)
        self.assertIn("--expected-commit", block)
        self.assertLess(
            block.index("Configure AWS credentials"),
            block.index("Revalidate reserved run after acquiring run lock"),
        )
        self.assertLess(
            block.index("Revalidate reserved run after acquiring run lock"),
            block.index("Terraform init (remote backend)"),
        )

    def test_captured_terraform_state_lists_disable_color_and_wrapper(self):
        capture_pattern = re.compile(
            r"(?m)^\s*(?P<variable>[A-Za-z_][A-Za-z0-9_]*)="
            r"\$\((?P<command>terraform[^\n]*\bstate\s+list\b[^\n]*)\)\s*$"
        )
        captures: dict[tuple[str, str], str] = {}
        for path in sorted(WORKFLOWS.glob("*.yml")):
            for match in capture_pattern.finditer(path.read_text()):
                captures[(path.name, match.group("variable"))] = match.group(
                    "command"
                )

        self.assertEqual(
            {
                ("benchmark-cleanup.yml", "state_resources"),
                ("benchmark-run.yml", "existing_state"),
                ("terraform-cd.yml", "state_resources"),
            },
            set(captures),
        )
        for location, command in captures.items():
            with self.subTest(location=location):
                self.assertRegex(
                    command,
                    r"\bstate\s+list\s+-no-color(?:\s|$)",
                )
                filename, variable = location
                capturing_job = next(
                    block
                    for block in job_blocks(workflow(filename)).values()
                    if f"{variable}=$(" in block
                )
                self.assertRegex(
                    capturing_job,
                    r"(?ms)uses: hashicorp/setup-terraform@v3\n"
                    r"\s+with:\n"
                    r"(?:\s+[^\n]+\n)*?"
                    r"\s+terraform_wrapper: false$",
                )

    def test_fresh_state_check_rejects_wrapper_output_but_direct_cli_is_empty(self):
        body = next(
            body
            for body in run_bodies(workflow("benchmark-run.yml"))
            if "existing_state=$(terraform " in body
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            temp = Path(temp_dir)
            direct_bin = temp / "direct-bin"
            direct_bin.mkdir()
            terraform = direct_bin / "terraform"
            terraform.write_text(
                """#!/usr/bin/env bash
set -euo pipefail
if [[ "${FAKE_TERRAFORM_ERROR:-0}" == "1" ]]; then
  echo "backend unavailable" >&2
  exit 1
fi
if [[ " $* " == *" state list -no-color "* ]]; then
  exit 0
fi
printf '\\033[0m'
"""
            )
            terraform.chmod(0o755)
            env = {
                **os.environ,
                "PATH": f"{direct_bin}:{os.environ['PATH']}",
                "RUN_ID": "gh-123-1",
            }

            ansi_probe = subprocess.run(
                [
                    str(terraform),
                    "-chdir=infrastructure",
                    "state",
                    "list",
                ],
                check=False,
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual("\x1b[0m", ansi_probe.stdout)

            wrapped_bin = temp / "wrapped-bin"
            wrapped_bin.mkdir()
            wrapper = wrapped_bin / "terraform"
            wrapper.write_text(
                f"""#!/usr/bin/env bash
set +e
{terraform} "$@"
status=$?
set -e
printf '%s\\n' \\
  '::set-output name=stdout::' \\
  '::set-output name=stderr::' \\
  "::set-output name=exitcode::${{status}}"
exit "${{status}}"
"""
            )
            wrapper.chmod(0o755)
            wrapped = subprocess.run(
                ["bash", "-c", body],
                check=False,
                capture_output=True,
                text=True,
                cwd=temp,
                env={
                    **env,
                    "PATH": f"{wrapped_bin}:{os.environ['PATH']}",
                },
            )
            self.assertNotEqual(0, wrapped.returncode)
            self.assertIn(
                "::set-output name=stdout::",
                wrapped.stderr,
            )

            fresh = subprocess.run(
                ["bash", "-c", body],
                check=False,
                capture_output=True,
                text=True,
                cwd=temp,
                env=env,
            )
            self.assertEqual(0, fresh.returncode, fresh.stderr)

            failed = subprocess.run(
                ["bash", "-c", body],
                check=False,
                capture_output=True,
                text=True,
                cwd=temp,
                env={**env, "FAKE_TERRAFORM_ERROR": "1"},
            )
            self.assertNotEqual(0, failed.returncode)
            self.assertIn("backend unavailable", failed.stderr)

    def test_forced_cleanup_is_explicit_and_never_global(self):
        contents = workflow("benchmark-cleanup.yml")
        self.assertIn("A validated run_id is required for forced cleanup.", contents)
        self.assertIn('--force-run-id "${REQUESTED_RUN_ID}"', contents)
        self.assertIn('--requested-run-id "${REQUESTED_RUN_ID}"', contents)
        self.assertNotIn("4102444800", contents)
        cleanup = job_blocks(contents)["cleanup"]
        self.assertIn(
            "Recheck exact reservation after acquiring run lock", cleanup
        )
        self.assertIn("reservation-exists", cleanup)
        self.assertIn(
            "steps.reservation.outputs.active == 'true'", cleanup
        )
        self.assertLess(
            cleanup.index("Recheck exact reservation after acquiring run lock"),
            cleanup.index("Verify run identity and fetch trusted recovery inputs"),
        )

    def test_admission_triggers_non_forced_cleanup_and_retries_once(self):
        cleanup_contents = workflow("benchmark-cleanup.yml")
        trigger_block = cleanup_contents.split("\npermissions:\n", 1)[0]
        self.assertIn("\n  workflow_call:\n", trigger_block)
        workflow_call_block = trigger_block.split("\n  workflow_call:\n", 1)[1].split(
            "\n  schedule:\n", 1
        )[0]
        self.assertNotIn("force_orphan_cleanup", workflow_call_block)
        self.assertNotIn("run_id", workflow_call_block)
        self.assertNotIn("inputs:", workflow_call_block)

        run_contents = workflow("benchmark-run.yml")
        blocks = job_blocks(run_contents)
        admission = blocks["admission"]
        cleanup_completed = blocks["cleanup-completed"]
        admission_retry = blocks["admission-retry"]
        benchmark = blocks["benchmark-run"]
        finalizer = blocks["finalize-failed-run"]

        self.assertIn("--allow-cleanup-retry", admission)
        self.assertIn("steps.admit.outputs.cleanup_needed == 'true'", admission)
        self.assertIn("uses: ./.github/workflows/benchmark-cleanup.yml", cleanup_completed)
        self.assertIn("needs.admission.outputs.cleanup_needed == 'true'", cleanup_completed)
        self.assertNotIn("force_orphan_cleanup", cleanup_completed)

        self.assertIn("group: scfuzzbench-run-admission", admission_retry)
        self.assertIn("queue: max", admission_retry)
        self.assertIn("validate-recovery-inputs", admission_retry)
        self.assertIn("--expected-status reserved", admission_retry)
        self.assertNotIn("--allow-cleanup-retry", admission_retry)
        self.assertLess(
            admission_retry.index("Validate staged reservation before retry"),
            admission_retry.index("Retry repository run capacity reservation after cleanup"),
        )

        self.assertIn("needs.cleanup-completed.result == 'success'", benchmark)
        self.assertIn("needs.admission-retry.result == 'success'", benchmark)
        self.assertIn("needs.admission-retry.outputs.admitted == 'true'", benchmark)
        self.assertIn("needs.cleanup-completed.result != 'success'", finalizer)
        self.assertIn("needs.admission-retry.result != 'success'", finalizer)

    def test_recovery_uses_current_validators_and_exact_provisioning_source(self):
        for filename in ("benchmark-cleanup.yml", "terraform-cd.yml"):
            contents = workflow(filename)
            with self.subTest(workflow=filename):
                self.assertIn("--metadata-json", contents)
                self.assertIn("active-metadata.json", contents)
                self.assertIn("validate-provisioning-commit", contents)
                self.assertIn(".head_commit =", contents)
                self.assertIn(
                    "/commits/${CURRENT_MAIN_COMMIT}", contents
                )
                self.assertIn("current-main-commit.json", contents)
                self.assertIn(
                    'url="https://codeload.github.com/${REPO}/tar.gz/${PROVISIONING_COMMIT}"',
                    contents,
                )
                self.assertNotIn("make terraform-init-backend", contents)
                self.assertNotIn("-chdir=infrastructure", contents)
                self.assertNotRegex(
                    contents,
                    r"python3\s+[^\n]*provisioning-source[^\n]*scripts/",
                )
                terraform_commands = re.findall(
                    r"terraform\s+-chdir=([^\s]+)", contents
                )
                self.assertTrue(terraform_commands)
                self.assertEqual(
                    {"provisioning-source/infrastructure"},
                    set(terraform_commands),
                )
                self.assertIn(
                    '${GITHUB_WORKSPACE}/scripts/benchmark_run_state.py',
                    contents,
                )
                self.assertLess(
                    contents.index(
                        "Prove provisioning commit belongs to current main"
                    ),
                    contents.index("Fetch exact provisioning source"),
                )
                self.assertLess(
                    contents.index("Fetch exact provisioning source"),
                    contents.index("Initialize"),
                )
                self.assertLess(
                    contents.index("validate-plan"),
                    contents.index("apply -auto-approve"),
                )

    def test_release_validates_identity_and_never_inlines_matrix_in_shell(self):
        contents = workflow("benchmark-release.yml")
        blocks = job_blocks(contents)
        discover = blocks["discover"]
        release = blocks["release"]
        self.assertLess(
            release.index("Revalidate release identity before credentials"),
            release.index("Configure AWS credentials"),
        )
        self.assertIn("validate_run_id", blocks["discover"])
        self.assertIn("validate_benchmark_uuid", blocks["discover"])
        self.assertIn("validate_benchmark_hours", blocks["discover"])
        self.assertIn(
            "exclude_fuzzers: ${{ steps.release_inputs.outputs.exclude_fuzzers }}",
            discover,
        )
        self.assertEqual(1, contents.count("inputs.exclude_fuzzers"))
        self.assertLess(
            discover.index("Validate and canonicalize release inputs"),
            discover.index("Configure AWS credentials"),
        )
        self.assertIn("normalize-excluded-fuzzers", discover)
        self.assertLess(
            release.index(
                "Revalidate canonical release inputs before credentials"
            ),
            release.index("Configure AWS credentials"),
        )
        self.assertIn("--require-canonical", release)
        run_analysis = release[
            release.index("- name: Run analysis") :
            release.index("- name: Collect analysis artifacts")
        ]
        self.assertIn(
            "EXCLUDE_FUZZERS: ${{ needs.discover.outputs.exclude_fuzzers }}",
            run_analysis,
        )
        self.assertNotIn("inputs.exclude_fuzzers", run_analysis)
        self.assertIn(
            "group: scfuzzbench-release-${{ matrix.run_id }}-${{ matrix.benchmark_uuid }}",
            release,
        )
        self.assertIn("cancel-in-progress: false", release)
        self.assertNotIn("queue:", release)
        for body in run_bodies(contents):
            with self.subTest(body=body[:80]):
                self.assertNotIn("${{ matrix.", body)

    def test_force_reanalysis_refreshes_existing_release_notes(self):
        release = job_blocks(workflow("benchmark-release.yml"))["release"]
        condition = "if: ${{ steps.gate.outputs.analyze == 'true' }}"
        gate = release[
            release.index("- name: Compute release gate") :
            release.index("- name: Setup Python")
        ]
        self.assertIn('"${RELEASE_EXISTS}" != "true"', gate)
        self.assertIn('"${FORCE_REANALYZE}" == "true"', gate)
        compose = release[
            release.index("- name: Compose release body") :
            release.index("- name: Create or update GitHub release")
        ]
        publish = release[
            release.index("- name: Create or update GitHub release") :
            release.index("- name: Close preliminary stream")
        ]

        self.assertIn(condition, compose)
        self.assertIn(condition, publish)
        self.assertIn(
            "RELEASE_EXISTS: ${{ steps.release_check.outputs.exists }}",
            publish,
        )
        self.assertIn('if [[ "${RELEASE_EXISTS}" == "true" ]]; then', publish)
        self.assertIn('gh release edit "${RELEASE_TAG}"', publish)
        self.assertIn('gh release create "${RELEASE_TAG}"', publish)
        self.assertIn('--notes-file "${RELEASE_BODY}"', publish)

        body = next(
            body
            for body in run_bodies(workflow("benchmark-release.yml"))
            if 'gh release edit "${RELEASE_TAG}"' in body
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            temp = Path(temp_dir)
            fake_gh = temp / "gh"
            calls = temp / "calls"
            release_body = temp / "RELEASE.md"
            fake_gh.write_text(
                '#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "${GH_CALLS}"\n'
            )
            fake_gh.chmod(0o755)
            # The publish body re-checks the supersession marker via
            # `python3 scripts/benchmark_run_state.py check-superseded`;
            # stub it to report an absent marker.
            fake_python = temp / "python3"
            fake_python.write_text(
                '#!/usr/bin/env bash\n'
                'printf \'{"detail": "", "status": "absent"}\\n\'\n'
            )
            fake_python.chmod(0o755)
            release_body.write_text("fresh report\n")
            env = os.environ.copy()
            env.update(
                {
                    "BENCHMARK_UUID": "a" * 32,
                    "GH_CALLS": str(calls),
                    "GITHUB_REPOSITORY": "owner/repo",
                    "PATH": f"{temp}:{env['PATH']}",
                    "RELEASE_BODY": str(release_body),
                    "RELEASE_TAG": "canonical-tag",
                    "RUN_ID": "gh-1-1",
                    "SCFUZZBENCH_BUCKET": "bucket",
                }
            )

            for exists, expected_action in (
                ("true", "edit"),
                ("false", "create"),
            ):
                with self.subTest(release_exists=exists):
                    calls.write_text("")
                    env["RELEASE_EXISTS"] = exists
                    subprocess.run(
                        ["bash", "-c", body],
                        check=True,
                        env=env,
                        capture_output=True,
                        text=True,
                    )
                    invocation = calls.read_text().splitlines()
                    self.assertEqual(1, len(invocation))
                    self.assertTrue(
                        invocation[0].startswith(
                            f"release {expected_action} canonical-tag "
                        )
                    )
                    self.assertIn("--repo owner/repo", invocation[0])
                    self.assertIn(
                        f"--notes-file {release_body}",
                        invocation[0],
                    )

    def test_release_discovery_and_publish_honor_supersession(self):
        contents = workflow("benchmark-release.yml")
        blocks = job_blocks(contents)
        discover = blocks["discover"]
        release = blocks["release"]

        # The manual dispatch path validates marker content; the hourly
        # auto-discovery excludes on marker presence from a single listing
        # (fail closed) before emitting a matrix entry.
        self.assertEqual(1, discover.count("superseded_status("))
        self.assertIn("Refusing to release", discover)
        self.assertIn("SUPERSEDED_KEY_RE", discover)
        self.assertIn("Skipping superseded run", discover)

        # The release job re-checks the marker (a re-run of an old workflow
        # can carry a stale matrix) and never edits draft/prerelease tags.
        self.assertIn("- name: Check supersession marker", release)
        self.assertLess(
            release.index("- name: Check supersession marker"),
            release.index("- name: Check for existing release"),
        )
        self.assertIn("check-superseded", release)
        self.assertIn("--json isDraft,isPrerelease", release)
        self.assertNotIn("--latest", release)

        # Every step after the gate is gated on its outputs, so a future
        # step cannot silently bypass the supersession/blocked guard.
        gate_index = release.index("- name: Compute release gate")
        tail = release[gate_index:]
        step_starts = [
            match.start()
            for match in re.finditer(r"(?m)^      - name: ", tail)
        ][1:]
        for index, start in enumerate(step_starts):
            end = (
                step_starts[index + 1]
                if index + 1 < len(step_starts)
                else len(tail)
            )
            step = tail[start:end]
            with self.subTest(step=step[:60]):
                self.assertIn("steps.gate.outputs.", step)

        # Publish and stream closure re-check the marker at the last
        # responsible moment (the analysis above can run for a long time).
        publish = release[
            release.index("- name: Create or update GitHub release") :
            release.index("- name: Close preliminary stream")
        ]
        self.assertIn("check-superseded", publish)
        self.assertIn("skipping release publish", publish)
        close_stream = release[
            release.index("- name: Close preliminary stream") :
        ]
        self.assertIn("check-superseded", close_stream)
        self.assertIn("steps.gate.outputs.proceed", close_stream)

    def test_supersede_workflow_validates_identity_before_credentials(self):
        contents = workflow("benchmark-supersede.yml")
        blocks = job_blocks(contents)
        supersede = blocks["supersede"]
        self.assertLess(
            supersede.index("Revalidate identity before credentials"),
            supersede.index("Configure AWS credentials"),
        )
        for command in ("check-superseded", "supersede", "restore-superseded"):
            self.assertIn(command, supersede)
        self.assertIn("mark-finalized", supersede)
        self.assertIn("--superseded-reference", supersede)
        self.assertIn("--prerelease", supersede)
        self.assertNotIn("--latest", supersede)
        for body in run_bodies(contents):
            with self.subTest(body=body[:80]):
                self.assertNotIn("${{", body)


if __name__ == "__main__":
    unittest.main()
