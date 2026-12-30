import copy
import fnmatch
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import tarfile
import unittest

from check_workflows import (
    EXPECTED_WORKFLOWS,
    WORKFLOWS_DIR,
    load_yaml,
    validate_release_bump_workflow,
    validate_release_workflow,
)


class RunnerSelectionTest(unittest.TestCase):
    MATRIX_DEFAULT = (
        '[{"architecture":"amd64","runner":"ubuntu-24.04"},'
        '{"architecture":"arm64","runner":"sh-ubuntu-24.04-arm"}]'
    )
    MATRIX_SELECTION = (
        "inputs.runner_matrix || "
        "(github.event.repository.private && vars.ACTIONS_RUNNER_MATRIX) || "
        f"'{MATRIX_DEFAULT}'"
    )

    def test_all_non_matrix_jobs_use_private_repository_variable_and_original_default(self):
        defaults = {
            "issue-userstory-create.yml": "ubuntu-latest",
            "pr-build.yml": None,
            "pr-delete-environment.yml": "ubuntu-latest",
            "pr-description.yml": "ubuntu-22.04",
            "pr-update-environment.yml": "ubuntu-24.04",
            "release-bump.yml": "ubuntu-latest",
            "release-create.yml": "ubuntu-24.04",
            "security-scan.yml": "ubuntu-latest",
            "test-coverage.yaml": "ubuntu-latest",
        }
        self.assertEqual(set(defaults), EXPECTED_WORKFLOWS)
        for filename, default in defaults.items():
            workflow = load_yaml(WORKFLOWS_DIR / filename)
            for name, job in workflow["jobs"].items():
                with self.subTest(workflow=filename, job=name):
                    if "strategy" in job:
                        self.assertEqual(job["runs-on"], "${{ matrix.runner }}")
                    else:
                        self.assertIsNotNone(default)
                        self.assertEqual(
                            job["runs-on"],
                            "${{ (github.event.repository.private && vars.ACTIONS_RUNNER) || "
                            f"'{default}'" + " }}",
                        )

    def test_all_native_matrices_honor_explicit_input_before_private_variable_and_defaults(self):
        for filename in ("pr-build.yml", "release-create.yml"):
            workflow = load_yaml(WORKFLOWS_DIR / filename)
            with self.subTest(workflow=filename):
                self.assertEqual(
                    workflow["on"]["workflow_call"]["inputs"]["runner_matrix"]["default"], "",
                )
                for job in workflow["jobs"].values():
                    if "strategy" in job:
                        self.assertEqual(
                            job["strategy"]["matrix"]["include"],
                            "${{ fromJson(" + self.MATRIX_SELECTION + ") }}",
                        )
                if filename == "release-create.yml":
                    self.assertEqual(
                        workflow["env"]["RUNNER_MATRIX"],
                        "${{ " + self.MATRIX_SELECTION + " }}",
                    )


class ReleaseContractsTest(unittest.TestCase):
    def setUp(self):
        self.workflow = load_yaml(WORKFLOWS_DIR / "release-create.yml")

    def errors(self, workflow):
        errors = []
        validate_release_workflow(workflow, errors)
        return errors

    def test_current_release_contract(self):
        self.assertEqual(self.errors(self.workflow), [])

    def test_apk_catalog_gate_cannot_be_removed_skipped_or_moved_after_publication(self):
        for change in ("remove", "conditional", "before-sbom", "after-publish"):
            with self.subTest(change=change):
                workflow = copy.deepcopy(self.workflow)
                steps = workflow["jobs"]["hardened-images"]["steps"]
                gate = next(step for step in steps if step.get("name") == "Verify installed APK catalog completeness")
                if change == "conditional":
                    gate["if"] = "false"
                else:
                    steps.remove(gate)
                    if change != "remove":
                        target = "Generate SPDX SBOM" if change == "before-sbom" else "Publish staged image with provenance and SBOM"
                        index = next(i for i, step in enumerate(steps) if step.get("name") == target)
                        steps.insert(index if change == "before-sbom" else index + 1, gate)
                self.assertTrue(self.errors(workflow))

    def test_legacy_defaults_cannot_enable_hardening_or_disable_publication(self):
        for key, value in (("hardened", True), ("publish", False), ("finalize_release", True)):
            with self.subTest(key=key):
                workflow = copy.deepcopy(self.workflow)
                workflow["on"]["workflow_call"]["inputs"][key]["default"] = value
                self.assertTrue(self.errors(workflow))

    def test_native_registry_platform_is_required(self):
        self.workflow["jobs"]["hardened-images"]["env"]["TRIVY_PLATFORM"] = "linux/amd64"
        self.assertTrue(self.errors(self.workflow))

    def test_worker_profile_is_the_compatible_default(self):
        self.workflow["on"]["workflow_call"]["inputs"]["hardened_profile"]["default"] = "frontend"
        self.assertTrue(self.errors(self.workflow))

    def test_new_runtime_options_preserve_existing_defaults(self):
        for name, value in (("hardened_command", '["serve"]'),
                            ("hardened_workdir", "/home/other"),
                            ("browser_inventory", True),
                            ("hardened_dockerfile", "Dockerfile.cv"),
                            ("worker_additional_smoke", True),
                            ("smoke_predeclare_quorum", True),
                            ("free_disk_space", True),
                            ("smoke_mongodb_image", "mongo:7"),
                            ("artifact_prefix", "other")):
            with self.subTest(name=name):
                workflow = copy.deepcopy(self.workflow)
                workflow["on"]["workflow_call"]["inputs"][name]["default"] = value
                self.assertTrue(self.errors(workflow))

    def test_disk_cleanup_only_runs_on_request_on_hosted_runners(self):
        steps = self.workflow["jobs"]["hardened-images"]["steps"]
        step = next(step for step in steps if step.get("name") == "Free runner disk space")
        for condition in ("inputs.free_disk_space", "runner.environment == 'github-hosted'", None):
            with self.subTest(condition=condition):
                workflow = copy.deepcopy(self.workflow)
                mutated = next(s for s in workflow["jobs"]["hardened-images"]["steps"]
                               if s.get("name") == "Free runner disk space")
                if condition is None:
                    mutated.pop("if")
                else:
                    mutated["if"] = condition
                self.assertTrue(self.errors(workflow))
        self.assertEqual(step["if"], "inputs.free_disk_space && runner.environment == 'github-hosted'")

    def test_mongodb_smoke_image_must_use_the_caller_input(self):
        self.workflow["jobs"]["hardened-images"]["services"]["mongodb"]["image"] = (
            "${{ (inputs.hardened_profile == 'worker' || "
            "inputs.hardened_profile == 'api' || "
            "inputs.hardened_profile == 'mongo-task') && 'mongo:8' || '' }}"
        )
        self.assertTrue(self.errors(self.workflow))

    def test_artifact_namespaces_cover_all_uploads_and_manifest_downloads(self):
        for job_id in ("hardened-source", "hardened-images", "hardened-manifest"):
            workflow = copy.deepcopy(self.workflow)
            upload = next(
                step for step in workflow["jobs"][job_id]["steps"]
                if step.get("uses", "").startswith("actions/upload-artifact@")
            )
            upload["with"]["name"] = "unscoped-artifact"
            self.assertTrue(self.errors(workflow))
        download = next(
            step for step in self.workflow["jobs"]["hardened-manifest"]["steps"]
            if step.get("uses", "").startswith("actions/download-artifact@")
        )
        template = download["with"]["pattern"]
        prefixes = ("hardened", "assistant_api", "assistant_worker", "hardened_image")
        for prefix in prefixes:
            pattern = template.replace("${{ inputs.artifact_prefix }}", prefix)
            for other in prefixes:
                for architecture in ("amd64", "arm64", "arm"):
                    artifact = f"{other}-image-{architecture}"
                    self.assertEqual(fnmatch.fnmatchcase(artifact, pattern), prefix == other)
        download["with"]["pattern"] = "*-image-*"
        self.assertTrue(self.errors(self.workflow))

    def test_artifact_prefix_must_reach_source_validation(self):
        configuration = next(
            step for step in self.workflow["jobs"]["hardened-source"]["steps"]
            if step.get("name") == "Validate hardened release configuration"
        )
        configuration["env"].pop("ARTIFACT_PREFIX")
        self.assertTrue(self.errors(self.workflow))

    def test_signing_accepts_owned_workflow_refs_and_full_commit_pins_only(self):
        signing = next(
            step["run"] for step in self.workflow["jobs"]["hardened-manifest"]["steps"]
            if step.get("name") == "Assemble and verify staged multi-platform manifest"
        )
        pattern = re.search(r"--certificate-identity-regexp '([^']+)'", signing).group(1)
        workflow = "https://github.com/uug-ai/workflows/.github/workflows/release-create.yml@"
        for reference in ("refs/heads/main", "refs/heads/security/image-hardening-rollout",
                          "refs/tags/v1.0.0", "refs/pull/12/merge", "a" * 40):
            with self.subTest(reference=reference):
                self.assertIsNotNone(re.fullmatch(pattern, workflow + reference))
        for identity in (
            workflow + "a" * 39, workflow + "z" * 40, workflow + "refs/",
            workflow.replace("github.com", "githubXcom") + "refs/heads/main",
            workflow.replace("uug-ai/workflows", "other/workflows") + "refs/heads/main",
            workflow.replace("release-create.yml", "other.yml") + "refs/heads/main",
        ):
            with self.subTest(identity=identity):
                self.assertIsNone(re.fullmatch(pattern, identity))

    def test_repository_smoke_cannot_be_missing_or_unconditional(self):
        for condition in (None, "always()"):
            with self.subTest(condition=condition):
                workflow = copy.deepcopy(self.workflow)
                steps = workflow["jobs"]["hardened-images"]["steps"]
                for step in steps:
                    if step.get("name") == "Smoke test repository runtime contract":
                        if condition is None:
                            steps.remove(step)
                        else:
                            step["if"] = condition
                        break
                self.assertTrue(self.errors(workflow))

    def test_selected_dockerfile_is_used_by_every_native_build(self):
        for name in ("Run native tests and vulnerability reachability checks",
                     "Build final image for inspection", "Publish staged image with provenance and SBOM"):
            with self.subTest(name=name):
                workflow = copy.deepcopy(self.workflow)
                for step in workflow["jobs"]["hardened-images"]["steps"]:
                    if step.get("name") == name:
                        if "uses" in step:
                            step["with"].pop("file")
                        else:
                            step["env"].pop("DOCKERFILE")
                self.assertTrue(self.errors(workflow))

    def test_base_evidence_uses_the_selected_or_context_dockerfile(self):
        recording = next(
            step for step in self.workflow["jobs"]["hardened-images"]["steps"]
            if step.get("name") == "Record immutable digest and base references"
        )
        lines = recording["run"].splitlines()
        script = "\n".join(line for line in lines if "dockerfile=" in line or line.startswith("grep "))
        for selected, expected in (("", "FROM default@sha256:default\n"),
                                    ("custom with space.Dockerfile", "FROM selected@sha256:selected\n")):
            with self.subTest(selected=selected):
                with tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    (root / "nested").mkdir()
                    (root / "nested" / "Dockerfile").write_text("FROM default@sha256:default\n")
                    (root / "custom with space.Dockerfile").write_text("FROM selected@sha256:selected\n")
                    result = subprocess.run(
                        ["bash", "-e", "-c", script], cwd=root,
                        env=dict(os.environ, BUILD_CONTEXT="nested", DOCKERFILE=selected),
                        capture_output=True, text=True,
                    )
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertEqual((root / "base-images.txt").read_text(), expected)
        recording["env"].pop("DOCKERFILE")
        self.assertTrue(self.errors(self.workflow))

    def test_existing_entrypoint_is_the_compatible_default(self):
        self.workflow["on"]["workflow_call"]["inputs"]["hardened_entrypoint"]["default"] = '["./other"]'
        self.assertTrue(self.errors(self.workflow))

    def test_worker_smoke_must_select_the_tested_transport(self):
        for step in self.workflow["jobs"]["hardened-images"]["steps"]:
            if step.get("name") == "Smoke test with a read-only filesystem and no capabilities":
                step["run"] = step["run"].replace("-e QUEUE_SYSTEM=RABBITMQ", "")
        self.assertTrue(self.errors(self.workflow))

    def test_quorum_fixture_cannot_be_missing_or_unconditional(self):
        for condition in (None, "always()"):
            with self.subTest(condition=condition):
                workflow = copy.deepcopy(self.workflow)
                steps = workflow["jobs"]["hardened-images"]["steps"]
                fixture = next(step for step in steps if step.get("name") == "Prepare legacy worker quorum queue")
                if condition is None:
                    steps.remove(fixture)
                else:
                    fixture["if"] = condition
                self.assertTrue(self.errors(workflow))

    def test_quorum_fixture_option_must_reach_source_validation(self):
        configuration = next(
            step for step in self.workflow["jobs"]["hardened-source"]["steps"]
            if step.get("name") == "Validate hardened release configuration"
        )
        configuration["env"].pop("PREDECLARE_QUORUM")
        self.assertTrue(self.errors(self.workflow))

    def test_quorum_fixture_encodes_queue_names_and_propagates_http_errors(self):
        script = next(
            step["run"] for step in self.workflow["jobs"]["hardened-images"]["steps"]
            if step.get("name") == "Prepare legacy worker quorum queue"
        )
        for status in (0, 22):
            with self.subTest(status=status):
                result = subprocess.run(
                    ["bash", "-e", "-c",
                     'curl() { printf "%s\\n" "$@"; return "$CURL_STATUS"; }\n' + script],
                    env=dict(os.environ, CI_PASSWORD="fixture-password", CURL_STATUS=str(status),
                             SMOKE_QUEUE="queue/with space?"),
                    capture_output=True, text=True,
                )
                self.assertEqual(result.returncode, status, result.stdout + result.stderr)
                self.assertIn("http://localhost:15672/api/queues/%2F/queue%2Fwith%20space%3F", result.stdout)
                self.assertIn('{"durable":true,"arguments":{"x-queue-type":"quorum"}}', result.stdout)
                self.assertIn("-fsS", result.stdout)
                self.assertIn("--retry-connrefused", result.stdout)
                self.assertIn("ci:fixture-password", result.stdout)

    def test_entrypoint_inspection_cannot_ignore_the_declared_contract(self):
        for step in self.workflow["jobs"]["hardened-images"]["steps"]:
            if step.get("name") == "Inspect image contract":
                step["env"].pop("EXPECTED_ENTRYPOINT")
        self.assertTrue(self.errors(self.workflow))

    def test_entrypoint_inspection_matches_the_image_not_just_valid_json(self):
        inspection = next(
            step["run"] for step in self.workflow["jobs"]["hardened-images"]["steps"]
            if step.get("name") == "Inspect image contract"
        )
        assertion = next(
            line for line in inspection.splitlines()
            if "{{json .Config.Entrypoint}}" in line
        )
        for actual, expected, status in (
            ('["/app/main"]', '["/app/main"]', 0),
            ('["./hub-pipeline-counting"]', '[ "./hub-pipeline-counting" ]', 0),
            ('["/app/main"]', '["./hub-pipeline-counting"]', 1),
            ('null', '["/app/main"]', 1),
        ):
            with self.subTest(actual=actual, expected=expected):
                result = subprocess.run(
                    ["bash", "-e", "-c",
                     'docker() { printf "%s\\n" "$ACTUAL_ENTRYPOINT"; }\n' + assertion],
                    env=dict(os.environ, ACTUAL_ENTRYPOINT=actual, EXPECTED_ENTRYPOINT=expected),
                    capture_output=True, text=True,
                )
                self.assertEqual(result.returncode, status, result.stdout + result.stderr)

    def test_command_and_workdir_inspection_match_actual_metadata(self):
        inspection = next(
            step["run"] for step in self.workflow["jobs"]["hardened-images"]["steps"]
            if step.get("name") == "Inspect image contract"
        )
        for field, variable, actual, expected, status in (
            ("Cmd", "EXPECTED_COMMAND", '["./main"]', '["./main"]', 0),
            ("Cmd", "EXPECTED_COMMAND", '["./other"]', '["./main"]', 1),
            ("WorkingDir", "EXPECTED_WORKDIR", "/home/vault", "/home/vault", 0),
            ("WorkingDir", "EXPECTED_WORKDIR", "/app", "/home/vault", 1),
        ):
            with self.subTest(field=field, actual=actual):
                assertion = next(
                    line for line in inspection.splitlines() if f".Config.{field}}}" in line
                )
                result = subprocess.run(
                    ["bash", "-e", "-c",
                     'docker() { printf "%s\\n" "$ACTUAL_METADATA"; }\n' + assertion],
                    env=dict(os.environ, ACTUAL_METADATA=actual, **{variable: expected}),
                    capture_output=True, text=True,
                )
                self.assertEqual(result.returncode, status, result.stdout + result.stderr)

    def test_runtime_directory_and_trust_file_permissions_are_enforced(self):
        inspection = next(
            step["run"] for step in self.workflow["jobs"]["hardened-images"]["steps"]
            if step.get("name") == "Inspect image contract"
        )
        script = inspection.split("python3 - <<'PY'\n", 1)[1].split("\nPY", 1)[0]
        for path, mode, uid, gid, profile, expected in (
            ("etc", 0o755, 0, 0, "worker", 0),
            ("etc", 0o444, 0, 0, "worker", 1),
            ("etc/ssl", 0o444, 0, 0, "worker", 1),
            ("etc/ssl/certs", 0o444, 0, 0, "worker", 1),
            ("etc/ssl/certs/ca-certificates.crt", 0o444, 0, 0, "worker", 0),
            ("etc/ssl/certs/ca-certificates.crt", 0o400, 0, 0, "worker", 1),
            ("home/service", 0o444, 0, 0, "worker", 1),
            ("home/service", 0o700, 65532, 0, "worker", 0),
            ("home/service", 0o750, 0, 65532, "worker", 0),
            ("home/service", 0o750, 0, 0, "worker", 1),
            ("home/hub-api/keys", 0o444, 0, 0, "api", 1),
            ("home/hub-api/keys/public_key.pem", 0o400, 0, 0, "api", 1),
        ):
            with self.subTest(path=path, mode=oct(mode), uid=uid, gid=gid):
                with tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    (root / "image-inspect.json").write_text(json.dumps([
                        {"Config": {"WorkingDir": "/home/service"}},
                    ]))
                    with tarfile.open(root / "rootfs.tar", "w") as archive:
                        member = tarfile.TarInfo(path)
                        member.type = tarfile.REGTYPE if path.endswith((".crt", ".pem")) else tarfile.DIRTYPE
                        member.mode, member.uid, member.gid = mode, uid, gid
                        archive.addfile(member)
                    result = subprocess.run(
                        ["python3", "-c", script], cwd=root,
                        env=dict(os.environ, PROFILE=profile), capture_output=True, text=True,
                    )
                    self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
                    if expected:
                        self.assertIn("::error::runtime UID65532 cannot", result.stderr)

    def test_frontend_smoke_test_cannot_be_missing_or_unconditional(self):
        for condition in (None, "always()"):
            with self.subTest(condition=condition):
                workflow = copy.deepcopy(self.workflow)
                steps = workflow["jobs"]["hardened-images"]["steps"]
                for step in steps:
                    if step.get("name") == "Smoke test frontend routing and runtime configuration":
                        if condition is None:
                            steps.remove(step)
                        else:
                            step["if"] = condition
                        break
                self.assertTrue(self.errors(workflow))

    def test_api_smoke_test_cannot_be_missing_or_unconditional(self):
        for condition in (None, "always()"):
            with self.subTest(condition=condition):
                workflow = copy.deepcopy(self.workflow)
                steps = workflow["jobs"]["hardened-images"]["steps"]
                for step in steps:
                    if step.get("name") == "Smoke test API HTTP and database readiness":
                        if condition is None:
                            steps.remove(step)
                        else:
                            step["if"] = condition
                        break
                self.assertTrue(self.errors(workflow))

    def test_api_dependencies_cannot_be_skipped(self):
        for name in ("mongodb", "rabbitmq"):
            with self.subTest(service=name):
                workflow = copy.deepcopy(self.workflow)
                workflow["jobs"]["hardened-images"]["services"][name]["image"] = ""
                self.assertTrue(self.errors(workflow))

    def test_module_secrets_are_required_in_every_native_build_surface(self):
        for name in ("Run native tests and vulnerability reachability checks",
                     "Build final image for inspection", "Publish staged image with provenance and SBOM"):
            with self.subTest(step=name):
                workflow = copy.deepcopy(self.workflow)
                for step in workflow["jobs"]["hardened-images"]["steps"]:
                    if step.get("name") == name:
                        if "run" in step:
                            step["env"] = {}
                        else:
                            del step["with"]["secrets"]
                self.assertTrue(self.errors(workflow))

    def test_native_builds_cannot_reintroduce_credential_build_arguments(self):
        for name in ("Build final image for inspection", "Publish staged image with provenance and SBOM"):
            with self.subTest(step=name):
                workflow = copy.deepcopy(self.workflow)
                for step in workflow["jobs"]["hardened-images"]["steps"]:
                    if step.get("name") == name:
                        step["with"]["build-args"] += "\ngithub_token=unsafe"
                self.assertTrue(self.errors(workflow))

    def test_pr_buildkit_mode_uses_secret_ids_not_token_arguments(self):
        for name in ("pr-build.yml", "pr-update-environment.yml"):
            workflow = load_yaml(WORKFLOWS_DIR / name)
            self.assertFalse(workflow["on"]["workflow_call"]["inputs"]["use_buildkit_secrets"]["default"])
            build = next(step for job in workflow["jobs"].values() for step in job.get("steps", [])
                         if step.get("name") == "Run Build")
            script = build["run"]
            replacements = {
                "${{ inputs.use_buildkit_secrets }}": "true",
                "${{ inputs.use_private_module_auth }}": "true",
                "${{ secrets.USERNAME }}": "ci",
                "${{ secrets.TOKEN }}": "private-build-token",
                "${{ env.PROJECT }}": "example",
                "${{ env.BUILD_CONTEXT }}": ".",
                "${{ matrix.architecture }}": "amd64",
            }
            for old, new in replacements.items():
                script = script.replace(old, new)
            for token in ("private-build-token", ""):
                with self.subTest(workflow=name, supplied=bool(token)):
                    with tempfile.TemporaryDirectory() as directory:
                        root = Path(directory)
                        docker = root / "docker"
                        docker.write_text('#!/bin/bash\nprintf "%s\\n" "$@" > "$BUILD_ARGS"\n')
                        docker.chmod(0o755)
                        arguments = root / "arguments"
                        result = subprocess.run(
                            ["bash", "-e", "-c", script], cwd=root,
                            env=dict(os.environ, PATH=f"{root}:{os.environ['PATH']}",
                                     GH_TOKEN=token, BUILD_ARGS=str(arguments)),
                            capture_output=True, text=True,
                        )
                        if token:
                            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                            values = arguments.read_text()
                            self.assertIn("--secret\ngithub_token,env=GH_TOKEN", values.replace("id=", ""))
                            self.assertNotIn(token, values)
                            self.assertNotIn("github_username=", values)
                            self.assertNotIn("github_token=", values)
                        else:
                            self.assertNotEqual(result.returncode, 0)
                            self.assertIn("::error::TOKEN is required", result.stdout)
                            self.assertFalse(arguments.exists())

    def test_each_hardened_gate_is_required(self):
        steps = self.workflow["jobs"]["hardened-images"]["steps"]
        required = (
            "Enforce vulnerability and secret policy",
            "Scan immutable published image",
            "Gate immutable published image",
            "Smoke test with a read-only filesystem and no capabilities",
        )
        for name in required:
            with self.subTest(name=name):
                workflow = copy.deepcopy(self.workflow)
                workflow["jobs"]["hardened-images"]["steps"] = [
                    step for step in steps if step.get("name") != name
                ]
                self.assertTrue(self.errors(workflow))

    def test_publishing_requires_provenance_and_sbom(self):
        for key, value in (("provenance", False), ("sbom", False)):
            with self.subTest(key=key):
                workflow = copy.deepcopy(self.workflow)
                for step in workflow["jobs"]["hardened-images"]["steps"]:
                    if step.get("name") == "Publish staged image with provenance and SBOM":
                        step["with"][key] = value
                self.assertTrue(self.errors(workflow))

    def test_standard_signing_stays_opt_in_and_inherits_oidc(self):
        for change in ("default", "permissions", "unconditional", "before-manifest"):
            with self.subTest(change=change):
                workflow = copy.deepcopy(self.workflow)
                signer = workflow["jobs"]["sign-manifest"]
                if change == "default":
                    workflow["on"]["workflow_call"]["inputs"]["sign"]["default"] = True
                elif change == "permissions":
                    signer["permissions"] = {"id-token": "write", "packages": "write"}
                elif change == "unconditional":
                    signer["if"] = "${{ !inputs.hardened && inputs.publish }}"
                else:
                    signer["needs"] = "build"
                self.assertTrue(self.errors(workflow))

    def test_standard_signing_targets_the_pushed_digest(self):
        for change in ("tag", "digest-source", "output"):
            with self.subTest(change=change):
                workflow = copy.deepcopy(self.workflow)
                step = next(
                    step for step in workflow["jobs"]["sign-manifest"]["steps"]
                    if step.get("name") == "Sign and verify release manifest"
                )
                if change == "tag":
                    step["run"] = step["run"].replace('cosign sign --yes "$IMAGE@$DIGEST"', 'cosign sign --yes "$IMAGE:$TAG"')
                elif change == "digest-source":
                    step["env"]["DIGEST"] = "${{ inputs.tag }}"
                else:
                    workflow["jobs"]["create-manifest"].pop("outputs")
                self.assertTrue(self.errors(workflow))

    def test_every_verification_pins_the_caller_repository(self):
        targets = (
            ("sign-manifest", "Sign and verify release manifest"),
            ("hardened-manifest", "Assemble and verify staged multi-platform manifest"),
            ("hardened-manifest", "Attest and verify hardening result"),
        )
        for job, name in targets:
            for flag in (
                '--certificate-github-workflow-repository "$GITHUB_REPOSITORY"',
                "--certificate-oidc-issuer https://token.actions.githubusercontent.com",
            ):
                with self.subTest(job=job, name=name, flag=flag):
                    workflow = copy.deepcopy(self.workflow)
                    step = next(step for step in workflow["jobs"][job]["steps"] if step.get("name") == name)
                    self.assertIn(flag, step["run"])
                    step["run"] = step["run"].replace(flag, "")
                    self.assertTrue(self.errors(workflow))

    def test_hardening_attestation_cannot_be_removed_or_follow_promotion(self):
        for change in ("remove", "after-promotion", "tag", "predicate-type"):
            with self.subTest(change=change):
                workflow = copy.deepcopy(self.workflow)
                steps = workflow["jobs"]["hardened-manifest"]["steps"]
                attest = next(step for step in steps if step.get("name") == "Attest and verify hardening result")
                if change in ("remove", "after-promotion"):
                    steps.remove(attest)
                    if change == "after-promotion":
                        index = next(i for i, step in enumerate(steps) if step.get("name") == "Promote verified image tags")
                        steps.insert(index + 1, attest)
                elif change == "tag":
                    attest["run"] = attest["run"].replace('"$IMAGE@$digest"', '"$IMAGE:$TAG"')
                else:
                    attest["env"]["PREDICATE_TYPE"] = "custom"
                self.assertTrue(self.errors(workflow))

    def test_finalization_and_gitops_wait_for_requested_standard_signature(self):
        for job in ("finalize-release", "update-gitops"):
            for change in ("needs", "condition"):
                with self.subTest(job=job, change=change):
                    workflow = copy.deepcopy(self.workflow)
                    target = workflow["jobs"][job]
                    if change == "needs":
                        target["needs"] = [need for need in target["needs"] if need != "sign-manifest"]
                    else:
                        target["if"] = target["if"].replace(
                            " && (!inputs.sign || needs.sign-manifest.result == 'success')", "",
                        )
                    self.assertTrue(self.errors(workflow))

    def test_read_only_callers_do_not_need_an_oidc_permission_grant(self):
        self.assertNotIn("permissions", self.workflow)
        self.assertNotIn("permissions", self.workflow["jobs"]["hardened-manifest"])
        self.assertNotIn("permissions", self.workflow["jobs"]["sign-manifest"])

    def test_native_images_and_registry_scans_use_platform_package(self):
        for name, key in (
            ("Publish staged image with provenance and SBOM", "tags"),
            ("Scan immutable published image", "image-ref"),
        ):
            with self.subTest(name=name):
                workflow = copy.deepcopy(self.workflow)
                for step in workflow["jobs"]["hardened-images"]["steps"]:
                    if step.get("name") == name:
                        step["with"][key] = step["with"][key].replace("-platform", "")
                self.assertTrue(self.errors(workflow))

    def test_runtime_file_gates_reject_shells_and_special_permissions(self):
        inspection = next(
            step["run"] for step in self.workflow["jobs"]["hardened-images"]["steps"]
            if step.get("name") == "Inspect image contract"
        )
        gates = inspection[inspection.index("if grep -E"):]
        for files, permissions, expected in (
            ("app/main\nusr/lib/libc.so.6\n", "-r-xr-xr-x root/root app/main\n", 0),
            ("app/main\nbin/sh\n", "-r-xr-xr-x root/root app/main\n", 1),
            ("app/main\n", "-rwsr-xr-x root/root app/main\n", 1),
            ("app/main\n", "-r-xr-sr-x root/root app/main\n", 1),
        ):
            with self.subTest(files=files, permissions=permissions):
                with tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    (root / "rootfs-files.txt").write_text(files)
                    (root / "rootfs-permissions.txt").write_text(permissions)
                    result = subprocess.run(
                        ["bash", "-e", "-c", gates], cwd=root, capture_output=True, text=True
                    )
                    self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
                    if expected:
                        self.assertIn("::error::", result.stdout)

    def test_validation_only_cannot_push_or_promote(self):
        self.workflow["jobs"]["hardened-manifest"]["if"] = "inputs.hardened"
        self.assertTrue(self.errors(self.workflow))

    def test_standard_builds_run_in_validation_only_mode(self):
        self.workflow["jobs"]["build"]["if"] = "${{ !inputs.hardened && inputs.publish }}"
        self.assertTrue(self.errors(self.workflow))

    def test_standard_dry_run_smoke_uses_read_only_caller_without_oidc_or_secrets(self):
        workflow = load_yaml(WORKFLOWS_DIR / "workflow-tests.yml")
        smoke = workflow["jobs"]["legacy-release-permissions"]
        self.assertNotIn("if", smoke)
        self.assertEqual(smoke["permissions"], {"contents": "read", "packages": "write"})
        self.assertIs(smoke["with"]["publish"], False)
        self.assertIs(smoke["with"]["use_private_module_auth"], False)
        context = WORKFLOWS_DIR.parent.parent / smoke["with"]["docker_context"]
        self.assertTrue((context / "Dockerfile").is_file())
        self.assertEqual(json.loads(smoke["with"]["runner_matrix"]), [
            {"architecture": "amd64", "runner": "ubuntu-24.04"},
        ])

    def test_standard_validation_cannot_log_in_or_push(self):
        for name in ("Log in to GitHub Container Registry", "Build and push Docker image"):
            with self.subTest(name=name):
                workflow = copy.deepcopy(self.workflow)
                step = next(step for step in workflow["jobs"]["build"]["steps"] if step.get("name") == name)
                step.pop("if")
                self.assertTrue(self.errors(workflow))

    def test_standard_builds_use_the_requested_source_tag(self):
        self.workflow["jobs"]["build"]["steps"][0].pop("with")
        self.assertTrue(self.errors(self.workflow))

    def test_standard_builds_preserve_image_version_revision_and_created_metadata(self):
        for name in ("Run public dependency build", "Run private dependency build",
                     "Run private dependency build with BuildKit secret"):
            for argument, output in (("VERSION", "version"), ("REVISION", "revision"), ("CREATED", "created")):
                with self.subTest(name=name, argument=argument):
                    workflow = copy.deepcopy(self.workflow)
                    step = next(step for step in workflow["jobs"]["build"]["steps"] if step.get("name") == name)
                    step["run"] = step["run"].replace(
                        f'--build-arg "{argument}=${{{{ steps.metadata.outputs.{output} }}}}"', "",
                    )
                    self.assertTrue(self.errors(workflow))

    def test_standard_buildkit_authentication_is_scoped_and_exclusive(self):
        for name, key in (
            ("Run private dependency build with BuildKit secret", "env"),
            ("Run private dependency build with BuildKit secret", "if"),
            ("Run private dependency build", "if"),
        ):
            with self.subTest(name=name, key=key):
                workflow = copy.deepcopy(self.workflow)
                step = next(step for step in workflow["jobs"]["build"]["steps"] if step.get("name") == name)
                step.pop(key)
                self.assertTrue(self.errors(workflow))

    def test_promotion_must_wait_for_verified_manifest(self):
        self.workflow["jobs"]["update-gitops"]["needs"] = ["build"]
        self.assertTrue(self.errors(self.workflow))

    def test_native_version_tags_cannot_be_published_before_registry_gates(self):
        for step in self.workflow["jobs"]["hardened-images"]["steps"]:
            if step.get("id") == "publish":
                step["with"]["tags"] = (
                    "ghcr.io/${{ env.ORGANIZATION }}/${{ env.PROJECT }}-platform:"
                    "${{ matrix.architecture }}-${{ env.TAG }}"
                )
        self.assertTrue(self.errors(self.workflow))

    def test_manifest_verification_must_precede_promotion_and_finalization(self):
        steps = self.workflow["jobs"]["hardened-manifest"]["steps"]
        for name in (
            "Assemble and verify staged multi-platform manifest",
            "Promote verified image tags",
        ):
            with self.subTest(name=name):
                workflow = copy.deepcopy(self.workflow)
                workflow["jobs"]["hardened-manifest"]["steps"] = [
                    step for step in steps if step.get("name") != name
                ]
                self.assertTrue(self.errors(workflow))
        promotion = next(step for step in steps if step.get("name") == "Promote verified image tags")
        steps.remove(promotion)
        steps.insert(0, promotion)
        self.assertTrue(self.errors(self.workflow))

    def test_unsigned_manifest_cannot_use_a_version_tag(self):
        for step in self.workflow["jobs"]["hardened-manifest"]["steps"]:
            if step.get("name") == "Assemble and verify staged multi-platform manifest":
                step["run"] = step["run"].replace(
                    'staging="$IMAGE:staging-${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}"',
                    'staging="$IMAGE:$TAG"',
                )
        self.assertTrue(self.errors(self.workflow))

    def test_release_finalization_cannot_precede_evidence_upload(self):
        self.workflow["jobs"]["finalize-release"]["needs"] = ["hardened-images"]
        self.assertTrue(self.errors(self.workflow))

    def test_release_finalization_cannot_be_unconditional(self):
        self.workflow["jobs"]["finalize-release"]["if"] = "always()"
        self.assertTrue(self.errors(self.workflow))

    def test_release_finalization_supports_both_manifest_paths(self):
        for job in ("create-manifest", "hardened-manifest"):
            with self.subTest(job=job):
                workflow = copy.deepcopy(self.workflow)
                workflow["jobs"]["finalize-release"]["needs"] = [job]
                self.assertTrue(self.errors(workflow))

    def test_gitops_cannot_ignore_release_metadata_failure(self):
        self.workflow["jobs"]["update-gitops"]["if"] = (
            "${{ always() && !cancelled() && inputs.create_gitops_pr && inputs.publish && "
            "(needs.create-manifest.result == 'success' || needs.hardened-manifest.result == 'success') }}"
        )
        self.assertTrue(self.errors(self.workflow))

    def test_bump_preserves_legacy_default(self):
        workflow = load_yaml(WORKFLOWS_DIR / "release-bump.yml")
        errors = []
        validate_release_bump_workflow(workflow, errors)
        self.assertEqual(errors, [])
        workflow["on"]["workflow_call"]["inputs"]["draft"]["default"] = True
        validate_release_bump_workflow(workflow, errors)
        self.assertTrue(errors)


class ReleaseExecutionTest(unittest.TestCase):
    COMMAND_STUB = """#!/bin/bash
set -euo pipefail
tool=${0##*/}
printf '%s' "$tool" >> "$EVENT_LOG"
printf ' %s' "$@" >> "$EVENT_LOG"
printf '\\n' >> "$EVENT_LOG"
case "$tool" in
  docker)
    if [ "$3" = create ]; then
      target=$5
      case "$target" in
        *:staging-*) point=stage ;;
        *-platform:*) point=native ;;
        *:latest) point=latest ;;
        *) point=version ;;
      esac
      if [ "$FAIL_AT" = "$point" ]; then exit 1; fi
      source=${@: -1}
      digest=${source##*@}
      if [ "$point" = stage ]; then digest=sha256:verified; fi
      if [ "$FAIL_AT" = mismatch ] && [ "$point" = version ]; then digest=sha256:wrong; fi
      printf '%s\\n' "$digest" > "$STATE_DIR/${target##*:}"
    elif [ "$5" = --raw ]; then
      printf '{"schemaVersion":2}\\n'
    else
      if [ "$FAIL_AT" = stage-inspect ] && [[ "$4" == *:staging-* ]]; then exit 1; fi
      cat "$STATE_DIR/${4##*:}"
    fi
    ;;
  cosign)
    if [ "$FAIL_AT" = "$1" ]; then exit 1; fi
    printf '[]\\n'
    ;;
  gh)
    if [ "$2" = view ]; then
      if [ "$FAIL_AT" = release-view ]; then exit 1; fi
      cat "$STATE_DIR/release-state.json"
    elif [ "$2" = edit ]; then
      if [ "$FAIL_AT" = release-edit ]; then exit 1; fi
      jq --rawfile body release-notes.md '.body = $body | .isDraft = false' \
        "$STATE_DIR/release-state.json" > "$STATE_DIR/updated-release.json"
      mv "$STATE_DIR/updated-release.json" "$STATE_DIR/release-state.json"
    fi
    ;;
  git)
    if [ "$FAIL_AT" = "$1" ]; then exit 1; fi
    ;;
esac
"""

    def setUp(self):
        workflow = load_yaml(WORKFLOWS_DIR / "release-create.yml")
        self.finalization_script = workflow["jobs"]["finalize-release"]["steps"][0]["run"]
        self.steps = [
            *workflow["jobs"]["hardened-manifest"]["steps"],
            *workflow["jobs"]["finalize-release"]["steps"],
        ]
        self.registry_gate = next(
            step["run"] for step in workflow["jobs"]["hardened-images"]["steps"]
            if step.get("name") == "Gate immutable published image"
        )
        self.image_gate = next(
            step["run"] for step in workflow["jobs"]["hardened-images"]["steps"]
            if step.get("name") == "Enforce vulnerability and secret policy"
        )
        self.apk_gate = next(
            step["run"] for step in workflow["jobs"]["hardened-images"]["steps"]
            if step.get("name") == "Verify installed APK catalog completeness"
        )
        bump = load_yaml(WORKFLOWS_DIR / "release-bump.yml")
        self.bump_script = bump["jobs"]["bump-release"]["steps"][-1]["run"]

    def execute(self, scripts, fail_at="", draft_state="true", draft="true", report=None,
                profile="worker", browser_report=None, browser_inventory=False, rootfs_files="",
                apk_database=None, spdx_report=None, published_report=None,
                apk_path="lib/apk/db/installed", hardened=True, signed=False,
                release_body="Existing release notes.\n", latest=True):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "release-state.json").write_text(json.dumps({
                "isDraft": json.loads(draft_state), "body": release_body,
            }))
            for command in ("docker", "cosign", "gh", "git"):
                executable = root / command
                executable.write_text(self.COMMAND_STUB)
                executable.chmod(0o755)
            for arch in ("amd64", "arm64"):
                (root / f"digest-{arch}.txt").write_text(f"sha256:{arch}\n")
            if report is not None:
                (root / "published-image-security.json").write_text(json.dumps(report))
                (root / "image-security.json").write_text(json.dumps(report))
            if browser_report is not None:
                (root / "browser-security.json").write_text(json.dumps(browser_report))
            if rootfs_files is not None:
                (root / "rootfs-files.txt").write_text(rootfs_files)
            if apk_database is not None:
                database = root / "installed"
                database.write_text(apk_database)
                with tarfile.open(root / "rootfs.tar", "w") as archive:
                    archive.add(database, arcname=apk_path)
            if spdx_report is not None:
                (root / "image.spdx.json").write_text(json.dumps(spdx_report))
            if published_report is not None:
                (root / "published-image-security.json").write_text(json.dumps(published_report))
            env = dict(
                os.environ,
                PATH=f"{root}{os.pathsep}{os.environ['PATH']}",
                EVENT_LOG=str(root / "events"),
                STATE_DIR=str(root),
                FAIL_AT=fail_at,
                DRAFT_STATE=draft_state,
                DRAFT=draft,
                HARDENED=str(hardened).lower(),
                LATEST=str(latest).lower(),
                SIGNED=str(signed).lower(),
                PROFILE=profile,
                BROWSER_INVENTORY="true" if profile == "frontend" or browser_inventory else "false",
                NATIVE_INVENTORY_POLICY=load_yaml(WORKFLOWS_DIR / "release-create.yml")[
                    "jobs"]["hardened-images"]["env"]["NATIVE_INVENTORY_POLICY"],
                PREDICATE_TYPE="https://github.com/uug-ai/workflows/attestations/image-hardening/v1",
                IMAGE="ghcr.io/uug-ai/example",
                PLATFORM_IMAGE="ghcr.io/uug-ai/example-platform",
                TAG="v1.2.3",
                GITHUB_SHA="source-commit",
                GITHUB_REPOSITORY="uug-ai/example",
                GITHUB_RUN_ID="42",
                GITHUB_RUN_ATTEMPT="2",
                GITHUB_STEP_SUMMARY=str(root / "summary"),
            )
            result = subprocess.run(
                ["bash", "-e", "-c", "\n".join(scripts)],
                cwd=root, env=env, capture_output=True, text=True,
            )
            event_log = root / "events"
            events = event_log.read_text().splitlines() if event_log.exists() else []
            return result, events, (root / "verified-digest.txt").exists()

    def apk_fixture(self, packages=None):
        if packages is None:
            packages = [
                {"Name": "glibc", "Version": "2.42-r2"},
                {"Name": "librdkafka", "Version": "2.16.0-r0"},
            ]
        database = "".join(f"P:{p['Name']}\nV:{p['Version']}\n\n" for p in packages)
        report = {
            "Metadata": {"OS": {"Family": "wolfi", "EOSL": False}},
            "Results": [{"Class": "os-pkgs", "Packages": packages}],
        }
        spdx = {"packages": [
            {"name": p["Name"], "versionInfo": p["Version"], "externalRefs": [
                {"referenceType": "purl", "referenceLocator": f"pkg:apk/wolfi/{p['Name']}@{p['Version']}"}
            ]} for p in packages
        ]}
        return database, report, spdx

    def test_complete_apk_catalogs_pass_for_normal_and_relative_archive_paths(self):
        database, report, spdx = self.apk_fixture()
        for path in ("lib/apk/db/installed", "./lib/apk/db/installed",
                     "usr/lib/apk/db/installed", "./usr/lib/apk/db/installed"):
            with self.subTest(path=path):
                result, _, _ = self.execute(
                    [self.apk_gate, self.registry_gate], report=report, spdx_report=spdx,
                    apk_database=database, rootfs_files=path + "\n", apk_path=path,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_incomplete_or_incorrect_scanner_and_spdx_catalogs_fail(self):
        for catalog in ("scanner", "spdx"):
            for corruption in ("missing", "extra", "version", "empty"):
                with self.subTest(catalog=catalog, corruption=corruption):
                    database, report, spdx = self.apk_fixture()
                    packages = report["Results"][0]["Packages"] if catalog == "scanner" else spdx["packages"]
                    if corruption == "missing":
                        packages.pop()
                    elif corruption == "extra":
                        package = copy.deepcopy(packages[0])
                        package["Name" if catalog == "scanner" else "name"] = "unexpected"
                        packages.append(package)
                    elif corruption == "version":
                        packages[0]["Version" if catalog == "scanner" else "versionInfo"] = "wrong"
                    else:
                        packages.clear()
                    result, _, _ = self.execute(
                        [self.apk_gate], report=report, spdx_report=spdx,
                        apk_database=database, rootfs_files="lib/apk/db/installed\n",
                    )
                    self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_missing_empty_and_malformed_apk_database_fail(self):
        valid_database, report, spdx = self.apk_fixture()
        for database in (
            None, "", "P:glibc\nV:\n", "V:2.42-r2\n",
            valid_database + "P:omitted-version\n",
            valid_database.replace("\n\n", "\n"),
        ):
            with self.subTest(database=database):
                result, _, _ = self.execute(
                    [self.apk_gate], report=report, spdx_report=spdx,
                    apk_database=database, rootfs_files="lib/apk/db/installed\n",
                )
                self.assertNotEqual(result.returncode, 0)

    def test_missing_or_malformed_apk_reports_fail(self):
        for catalog in ("scanner", "spdx"):
            for corruption in (None, {}):
                with self.subTest(catalog=catalog, corruption=corruption):
                    database, report, spdx = self.apk_fixture()
                    result, _, _ = self.execute(
                        [self.apk_gate],
                        report=corruption if catalog == "scanner" else report,
                        spdx_report=corruption if catalog == "spdx" else spdx,
                        apk_database=database, rootfs_files="lib/apk/db/installed\n",
                    )
                    self.assertNotEqual(result.returncode, 0)

    def test_non_apk_images_do_not_require_apk_evidence(self):
        for files in ("", "var/lib/dpkg/status\n"):
            with self.subTest(files=files):
                result, _, _ = self.execute([self.apk_gate], rootfs_files=files)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        result, _, _ = self.execute([self.apk_gate], rootfs_files=None)
        self.assertNotEqual(result.returncode, 0)

    def test_published_apk_catalog_cannot_omit_or_change_installed_packages(self):
        for corruption in ("missing", "extra", "version", "empty"):
            with self.subTest(corruption=corruption):
                database, report, spdx = self.apk_fixture()
                published = copy.deepcopy(report)
                packages = published["Results"][0]["Packages"]
                if corruption == "missing":
                    packages.pop()
                elif corruption == "extra":
                    packages.append({"Name": "unexpected", "Version": "1"})
                elif corruption == "version":
                    packages[0]["Version"] = "wrong"
                else:
                    packages.clear()
                result, _, _ = self.execute(
                    [self.apk_gate, self.registry_gate], report=report, spdx_report=spdx,
                    published_report=published, apk_database=database,
                    rootfs_files="lib/apk/db/installed\n",
                )
                self.assertNotEqual(result.returncode, 0)

    def test_published_apk_catalog_requires_prior_installed_package_evidence(self):
        _, report, _ = self.apk_fixture()
        result, _, _ = self.execute(
            [self.registry_gate], report=report, rootfs_files="lib/apk/db/installed\n",
        )
        self.assertNotEqual(result.returncode, 0)

    def test_native_package_databases_require_supported_scanned_os_inventory(self):
        for gate in (self.image_gate, self.registry_gate):
            for database in ("var/lib/dpkg/status", "var/lib/dpkg/status.d/libc6",
                             "lib/apk/db/installed"):
                for family, eosl, packages, expected in (
                    ("debian", False, [{"Name": "libc6", "Version": "1"}], 0),
                    ("wolfi", False, [{"Name": "glibc", "Version": "1"}], 0),
                    ("none", False, [{"Name": "libc6", "Version": "1"}], 1),
                    ("", False, [{"Name": "libc6", "Version": "1"}], 1),
                    ("debian", True, [{"Name": "libc6", "Version": "1"}], 1),
                    ("debian", False, [], 1),
                ):
                    with self.subTest(database=database, family=family, eosl=eosl,
                                      packages=packages, gate=gate[:30]):
                        report = {
                            "Metadata": {"OS": {"Family": family, "EOSL": eosl}},
                            "Results": [{"Class": "os-pkgs", "Packages": packages}],
                        }
                        scripts = [gate]
                        fixture = {}
                        if database == "lib/apk/db/installed":
                            raw, _, spdx = self.apk_fixture(packages)
                            fixture = {"apk_database": raw, "spdx_report": spdx}
                            scripts.insert(0, self.apk_gate)
                        result, _, _ = self.execute(
                            scripts, report=report, rootfs_files=database + "\n", **fixture,
                        )
                        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)

    def test_missing_rootfs_inventory_cannot_bypass_os_package_checks(self):
        for gate in (self.image_gate, self.registry_gate):
            with self.subTest(gate=gate[:30]):
                result, _, _ = self.execute([gate], report={"Results": []}, rootfs_files=None)
                self.assertNotEqual(result.returncode, 0)

    def manifest_scripts(self):
        return [step["run"] for step in self.steps if "run" in step]

    def step_script(self, job, name):
        workflow = load_yaml(WORKFLOWS_DIR / "release-create.yml")
        return next(step["run"] for step in workflow["jobs"][job]["steps"] if step.get("name") == name)

    def test_hardening_attestation_describes_the_verified_release(self):
        result, events, _ = self.execute([
            self.step_script("hardened-manifest", "Assemble and verify staged multi-platform manifest"),
            self.step_script("hardened-manifest", "Attest and verify hardening result"),
            "cat hardening-predicate.json",
        ], profile="api")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        predicate = json.loads(result.stdout[result.stdout.index("{"):])
        self.assertEqual(predicate["result"], "passed")
        self.assertEqual(predicate["repository"], "uug-ai/example")
        self.assertEqual(predicate["tag"], "v1.2.3")
        self.assertEqual(predicate["profile"], "api")
        self.assertEqual(predicate["platforms"], {"amd64": "sha256:amd64", "arm64": "sha256:arm64"})
        self.assertTrue(predicate["run"].endswith("/uug-ai/example/actions/runs/42/attempts/2"))
        attest = next(event for event in events if event.startswith("cosign attest "))
        self.assertTrue(attest.endswith(" ghcr.io/uug-ai/example@sha256:verified"))
        verify = next(event for event in events if event.startswith("cosign verify-attestation "))
        self.assertIn("--certificate-github-workflow-repository uug-ai/example", verify)
        self.assertGreater(events.index(verify), events.index(attest))

    def test_attestation_failure_prevents_promotion_and_release(self):
        for point in ("attest", "verify-attestation"):
            with self.subTest(point=point):
                result, events, _ = self.execute(self.manifest_scripts(), fail_at=point)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(any("example:v1.2.3" in event or "example:latest" in event for event in events))
                self.assertFalse(any(event.startswith("gh release ") for event in events))

    def test_standard_signing_signs_and_verifies_the_digest_for_the_caller_repository(self):
        digest = "sha256:" + "a" * 64
        result, events, _ = self.execute([
            f"export DIGEST={digest}",
            self.step_script("sign-manifest", "Sign and verify release manifest"),
        ])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(events[0], f"cosign sign --yes ghcr.io/uug-ai/example@{digest}")
        self.assertTrue(events[1].startswith("cosign verify "))
        self.assertIn("--certificate-github-workflow-repository uug-ai/example", events[1])
        self.assertTrue(events[1].endswith(f" ghcr.io/uug-ai/example@{digest}"))

    def test_standard_signing_rejects_missing_or_malformed_digests(self):
        for digest in ("", "v1.2.3", "sha256:abc", "sha256:" + "A" * 64):
            with self.subTest(digest=digest):
                result, events, _ = self.execute([
                    f"export DIGEST='{digest}'",
                    self.step_script("sign-manifest", "Sign and verify release manifest"),
                ])
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(events, [])

    def test_standard_signing_failure_is_not_reported_as_success(self):
        for point in ("sign", "verify"):
            with self.subTest(point=point):
                result, _, _ = self.execute([
                    "export DIGEST=sha256:" + "b" * 64,
                    self.step_script("sign-manifest", "Sign and verify release manifest"),
                ], fail_at=point)
                self.assertNotEqual(result.returncode, 0)

    def test_final_tags_and_github_publication_follow_verification(self):
        result, events, verified = self.execute(self.manifest_scripts())
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(verified)
        verify_index = next(i for i, event in enumerate(events) if event.startswith("cosign verify "))
        staging = [event for event in events[:verify_index] if event.startswith("docker buildx imagetools create")]
        self.assertEqual(len(staging), 1)
        self.assertIn("example:staging-42-2 ", staging[0])
        for target in (
            "example-platform:amd64-v1.2.3",
            "example-platform:arm64-v1.2.3",
            "example:v1.2.3",
            "example:latest",
        ):
            index = next(i for i, event in enumerate(events) if event.startswith(
                f"docker buildx imagetools create -t ghcr.io/uug-ai/{target} "
            ))
            self.assertGreater(index, verify_index)
        self.assertEqual(
            events[-1],
            "gh release edit v1.2.3 --repo uug-ai/example "
            "--notes-file release-notes.md --draft=false --verify-tag",
        )

    def test_hotfix_release_keeps_latest_tag_and_badge(self):
        result, events, verified = self.execute(self.manifest_scripts(), latest=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(verified)
        self.assertTrue(any("ghcr.io/uug-ai/example:v1.2.3 " in event for event in events))
        self.assertFalse(any("example:latest" in event for event in events))
        self.assertEqual(
            events[-1],
            "gh release edit v1.2.3 --repo uug-ai/example "
            "--notes-file release-notes.md --draft=false --verify-tag --latest=false",
        )

    def test_unexpected_latest_state_is_an_explicit_error(self):
        result, events, _ = self.execute([self.finalization_script], latest="maybe")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("::error::Unexpected latest state", result.stdout)
        self.assertFalse(any(event.startswith("gh release edit ") for event in events))

    def test_staging_or_signing_failure_does_not_expose_final_tags(self):
        for point in ("stage", "stage-inspect", "sign", "verify"):
            with self.subTest(point=point):
                result, events, verified = self.execute(self.manifest_scripts(), fail_at=point)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(verified)
                self.assertFalse(any("example:v1.2.3" in event or "example:latest" in event for event in events))
                self.assertFalse(any(event.startswith("gh release ") for event in events))

    def test_registry_policy_failure_prevents_all_finalization(self):
        for kind in ("Vulnerabilities", "Secrets"):
            for severity in ("MEDIUM", "HIGH", "CRITICAL"):
                with self.subTest(kind=kind, severity=severity):
                    report = {"Results": [{kind: [{"Severity": severity}]}]}
                    result, events, verified = self.execute(
                        [self.registry_gate, *self.manifest_scripts()], report=report,
                    )
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(events, [])
                    self.assertFalse(verified)

    def test_every_image_secret_blocks_regardless_of_severity(self):
        for gate in (self.image_gate, self.registry_gate):
            for secret in (
                {"Severity": "LOW"}, {"Severity": "UNKNOWN"},
                {"Severity": None}, {"RuleID": "fixture-without-severity"},
            ):
                with self.subTest(gate=gate[:30], secret=secret):
                    result, events, verified = self.execute(
                        [gate, *self.manifest_scripts()],
                        report={"Results": [{"Secrets": [secret]}]},
                    )
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(events, [])
                    self.assertFalse(verified)

    def test_every_browser_secret_blocks_even_when_image_is_clean(self):
        for secret in (
            {"Severity": "LOW"}, {"Severity": "UNKNOWN"},
            {"Severity": None}, {"RuleID": "fixture-without-severity"},
        ):
            with self.subTest(secret=secret):
                result, events, verified = self.execute(
                    [self.image_gate, *self.manifest_scripts()],
                    profile="frontend", report={"Results": []},
                    browser_report={"Results": [{"Secrets": [secret]}]},
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(events, [])
                self.assertFalse(verified)

    def test_browser_findings_block_even_when_os_image_scan_is_clean(self):
        for severity in ("MEDIUM", "HIGH", "CRITICAL"):
            with self.subTest(severity=severity):
                result, events, _ = self.execute(
                    [self.image_gate, *self.manifest_scripts()],
                    profile="frontend", report={"Results": []},
                    browser_report={"Results": [{"Vulnerabilities": [{"Severity": severity}]}]},
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(events, [])

    def test_frontend_cannot_pass_with_a_missing_browser_scan(self):
        result, events, _ = self.execute(
            [self.image_gate, *self.manifest_scripts()],
            profile="frontend", report={"Results": []},
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(events, [])

    def test_worker_policy_does_not_require_frontend_inventory(self):
        result, _, _ = self.execute([self.image_gate], report={"Results": []})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_nonblocking_inventory_findings_preserve_existing_policy(self):
        for severity in ("UNKNOWN", "LOW"):
            with self.subTest(severity=severity):
                report = {"Results": [{"Vulnerabilities": [{"Severity": severity}]}]}
                result, events, verified = self.execute(
                    [self.registry_gate, *self.manifest_scripts()], report=report,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertTrue(verified)
                self.assertTrue(events[-1].startswith("gh release edit "))

    def test_promotion_failure_or_digest_mismatch_keeps_release_draft(self):
        for point in ("native", "version", "latest", "mismatch"):
            with self.subTest(point=point):
                result, events, verified = self.execute(self.manifest_scripts(), fail_at=point)
                self.assertNotEqual(result.returncode, 0)
                self.assertTrue(verified)
                self.assertFalse(any(event.startswith("gh release ") for event in events))
                if point == "mismatch":
                    self.assertIn("::error::Promoted digest", result.stdout)

    def test_github_errors_are_not_reported_as_success(self):
        for point in ("release-view", "release-edit"):
            with self.subTest(point=point):
                result, _, _ = self.execute(self.manifest_scripts(), fail_at=point)
                self.assertNotEqual(result.returncode, 0)

    def test_already_published_release_state_is_preserved_when_notes_are_refreshed(self):
        result, events, _ = self.execute(self.manifest_scripts(), draft_state="false")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        edit = next(event for event in events if event.startswith("gh release edit "))
        self.assertNotIn("--draft=false", edit)
        self.assertIn("already published", result.stdout)

    def test_release_notes_show_verified_signed_or_standard_status_without_losing_notes(self):
        for hardened, signed, status in (
            (True, False, "Verified (security checks, SBOM, provenance and signing)"),
            (True, True, "Verified (security checks, SBOM, provenance and signing)"),
            (False, True, "Signed (standard build, not hardened)"),
            (False, False, "Not verified (standard build)"),
        ):
            with self.subTest(hardened=hardened, signed=signed):
                notes = "## Changes\n\nOriginal notes, translations and [assets](https://example.com).\n"
                result, events, _ = self.execute(
                    [self.finalization_script, "cat release-notes.md"],
                    hardened=hardened, signed=signed, release_body=notes,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(f"**Image hardening: {status}**", result.stdout)
                self.assertTrue(result.stdout.endswith(notes))
                self.assertIn("--draft=false --verify-tag", events[-1])

    def test_release_note_indicator_is_idempotent(self):
        for notes in ("Release notes without a final newline", "Release notes\n", None, ""):
            with self.subTest(notes=notes):
                result, _, _ = self.execute([
                    self.finalization_script,
                    "cp release-notes.md first-notes.md",
                    self.finalization_script,
                    "cmp first-notes.md release-notes.md",
                    "cat release-notes.md",
                ], release_body=notes)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(result.stdout.count("<!-- image-hardening:start -->"), 1)

    def test_retry_replaces_previous_hardening_status(self):
        for hardened in (False, True):
            with self.subTest(hardened=hardened):
                previous = (
                    "<!-- image-hardening:start -->\n"
                    "**Image hardening: Old status**\n"
                    "<!-- image-hardening:end -->\n\n"
                    "Original release notes.\n"
                )
                result, _, _ = self.execute(
                    [self.finalization_script, "cat release-notes.md"],
                    hardened=hardened, release_body=previous,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(result.stdout.count("<!-- image-hardening:start -->"), 1)
                self.assertNotIn("Old status", result.stdout)
                self.assertTrue(result.stdout.endswith("Original release notes.\n"))

    def test_standard_private_build_uses_buildkit_secret_and_surfaces_errors(self):
        workflow = load_yaml(WORKFLOWS_DIR / "release-create.yml")
        script = next(
            step["run"] for step in workflow["jobs"]["build"]["steps"]
            if step.get("name") == "Run private dependency build with BuildKit secret"
        )
        for expression, value in (("${{ matrix.architecture }}", "amd64"),
                                  ("${{ env.PROJECT }}", "example"),
                                  ("${{ env.BUILD_CONTEXT }}", "."),
                                  ("${{ steps.metadata.outputs.version }}", "v1.2.3"),
                                  ("${{ steps.metadata.outputs.revision }}", "source-commit"),
                                  ("${{ steps.metadata.outputs.created }}", "2026-10-29T11:54:26Z")):
            script = script.replace(expression, value)
        for token, docker_status, expected in (("", 0, 1), ("fixture-secret", 0, 0),
                                                ("fixture-secret", 42, 42)):
            with self.subTest(token=bool(token), docker_status=docker_status):
                result = subprocess.run(
                    ["bash", "-e", "-c",
                     'docker() { printf "%s\\n" "$@"; return "$DOCKER_STATUS"; }\n' + script],
                    env=dict(os.environ, GH_TOKEN=token, DOCKER_STATUS=str(docker_status)),
                    capture_output=True, text=True,
                )
                self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
                self.assertNotIn("fixture-secret", result.stdout + result.stderr)
                if token:
                    self.assertIn("id=github_token,env=GH_TOKEN", result.stdout)
                else:
                    self.assertIn("::error::Private module builds require the TOKEN secret", result.stdout)

    def test_standard_builds_pass_extra_build_args(self):
        workflow = load_yaml(WORKFLOWS_DIR / "release-create.yml")
        scripts = [step["run"] for step in workflow["jobs"]["build"]["steps"]
                   if "dependency build" in step.get("name", "")]
        self.assertEqual(len(scripts), 3)
        for script in scripts:
            script = re.sub(r"\$\{\{.*?\}\}", "value", script)
            for extra, expected in (("", []), ("VARIANT=cpu\nNOTE=a b\n", ["VARIANT=cpu", "NOTE=a b"])):
                with self.subTest(extra=extra):
                    result = subprocess.run(
                        ["bash", "-e", "-c", 'docker() { printf "%s\\n" "$@"; }\n' + script],
                        env=dict(os.environ, GH_TOKEN="fixture", EXTRA_BUILD_ARGS=extra),
                        capture_output=True, text=True,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    lines = result.stdout.splitlines()
                    self.assertNotIn("", lines)
                    for value in expected:
                        self.assertEqual(lines[lines.index(value) - 1], "--build-arg")

    def test_invalid_release_state_is_an_explicit_error(self):
        result, events, _ = self.execute(self.manifest_scripts(), draft_state="null")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("::error::Unexpected draft state", result.stdout)
        self.assertFalse(any(event.startswith("gh release edit ") for event in events))

    def test_draft_bump_reserves_source_tag_before_creating_draft(self):
        result, events, _ = self.execute([self.bump_script])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(events[:2], [
            "git tag v1.2.3 source-commit",
            "git push origin refs/tags/v1.2.3",
        ])
        self.assertIn("--draft --verify-tag", events[2])

    def test_source_tag_failure_prevents_draft_creation(self):
        for point in ("tag", "push"):
            with self.subTest(point=point):
                result, events, _ = self.execute([self.bump_script], fail_at=point)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(any(event.startswith("gh release create ") for event in events))

    def test_legacy_bump_does_not_reserve_or_draft(self):
        result, events, _ = self.execute([self.bump_script], draft="false")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(events), 1)
        self.assertTrue(events[0].startswith("gh release create v1.2.3 "))
        self.assertNotIn("--draft", events[0])
        self.assertNotIn("--verify-tag", events[0])

    def test_hotfix_bump_targets_release_branch_without_latest_badge(self):
        result, events, _ = self.execute([
            "TARGET=branch-head NOTES_START=v1.2.2.1 LATEST=false",
            self.bump_script,
        ])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(events[:2], [
            "git tag v1.2.3 branch-head",
            "git push origin refs/tags/v1.2.3",
        ])
        self.assertIn("--target branch-head ", events[2])
        self.assertIn("--notes-start-tag v1.2.2.1 --latest=false --draft --verify-tag", events[2])

    def test_hardened_configuration_requires_only_profile_dependencies(self):
        workflow = load_yaml(WORKFLOWS_DIR / "release-create.yml")
        script = next(
            step["run"] for step in workflow["jobs"]["hardened-source"]["steps"]
            if step.get("name") == "Validate hardened release configuration"
        )
        for profile, queue, auth, expected in (
            ("worker", "queue", "false", 0),
            ("worker", "", "false", 1),
            ("frontend", "", "false", 0),
            ("api", "", "true", 0),
            ("standalone", "", "false", 0),
            ("mongo-task", "", "false", 0),
            ("worker", "queue", "true", 0),
            ("frontend", "", "true", 1),
            ("unknown", "queue", "false", 1),
        ):
            with self.subTest(profile=profile, queue=queue):
                result = subprocess.run(
                    ["bash", "-e", "-c", script],
                    env=dict(os.environ, ARTIFACT_PREFIX="hardened", PROFILE=profile, SMOKE_QUEUE=queue,
                             PRIVATE_MODULE_AUTH=auth, PUBLISH="false", RELEASE_TAG="",
                             EXPECTED_ENTRYPOINT='["/app/main"]', MODULE_TOKEN="fixture-token",
                             ADDITIONAL_SMOKE="false"),
                    capture_output=True, text=True,
                )
                self.assertEqual(result.returncode, expected, result.stdout + result.stderr)

    def test_artifact_prefix_validation_prevents_overlapping_or_glob_namespaces(self):
        workflow = load_yaml(WORKFLOWS_DIR / "release-create.yml")
        script = next(
            step["run"] for step in workflow["jobs"]["hardened-source"]["steps"]
            if step.get("name") == "Validate hardened release configuration"
        )
        for prefix, expected in (
            ("hardened", 0), ("assistant_api", 0), ("assistant_worker", 0),
            ("hardened_image", 0), ("", 1), ("hardened-image", 1),
            ("../other", 1), ("image*", 1), ("image with space", 1),
        ):
            with self.subTest(prefix=prefix):
                result = subprocess.run(
                    ["bash", "-e", "-c", script],
                    env=dict(os.environ, ARTIFACT_PREFIX=prefix, PROFILE="standalone",
                             SMOKE_QUEUE="", PRIVATE_MODULE_AUTH="false", PUBLISH="false",
                             RELEASE_TAG="", EXPECTED_ENTRYPOINT='["/app/main"]',
                             MODULE_TOKEN="", ADDITIONAL_SMOKE="false", PREDECLARE_QUORUM="false"),
                    capture_output=True, text=True,
                )
                self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
                if expected:
                    self.assertIn("::error::artifact_prefix", result.stdout)

    def test_additional_worker_smoke_cannot_be_silently_ignored(self):
        workflow = load_yaml(WORKFLOWS_DIR / "release-create.yml")
        script = next(
            step["run"] for step in workflow["jobs"]["hardened-source"]["steps"]
            if step.get("name") == "Validate hardened release configuration"
        )
        for profile, expected in (("worker", 0), ("frontend", 1),
                                  ("api", 1), ("standalone", 1), ("mongo-task", 1)):
            with self.subTest(profile=profile):
                result = subprocess.run(
                    ["bash", "-e", "-c", script],
                    env=dict(os.environ, ARTIFACT_PREFIX="hardened", PROFILE=profile, SMOKE_QUEUE="queue",
                             PRIVATE_MODULE_AUTH="false", PUBLISH="false", RELEASE_TAG="",
                             EXPECTED_ENTRYPOINT='["/app/main"]', MODULE_TOKEN="",
                             ADDITIONAL_SMOKE="true"),
                    capture_output=True, text=True,
                )
                self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
                if expected:
                    self.assertIn("worker_additional_smoke", result.stdout)

    def test_quorum_predeclaration_is_rejected_for_nonworker_profiles(self):
        workflow = load_yaml(WORKFLOWS_DIR / "release-create.yml")
        script = next(
            step["run"] for step in workflow["jobs"]["hardened-source"]["steps"]
            if step.get("name") == "Validate hardened release configuration"
        )
        for profile in ("worker", "frontend", "api", "standalone", "mongo-task"):
            with self.subTest(profile=profile):
                result = subprocess.run(
                    ["bash", "-e", "-c", script],
                    env=dict(os.environ, ARTIFACT_PREFIX="hardened", PROFILE=profile, SMOKE_QUEUE="queue",
                             PRIVATE_MODULE_AUTH="false", PUBLISH="false", RELEASE_TAG="",
                             EXPECTED_ENTRYPOINT='["/app/main"]', MODULE_TOKEN="",
                             ADDITIONAL_SMOKE="false", PREDECLARE_QUORUM="true"),
                    capture_output=True, text=True,
                )
                self.assertEqual(result.returncode, 0 if profile == "worker" else 1,
                                 result.stdout + result.stderr)
                if profile != "worker":
                    self.assertIn("smoke_predeclare_quorum", result.stdout)

    def test_cmd_only_images_preserve_both_parts_of_the_contract(self):
        workflow = load_yaml(WORKFLOWS_DIR / "release-create.yml")
        script = next(
            step["run"] for step in workflow["jobs"]["hardened-source"]["steps"]
            if step.get("name") == "Validate hardened release configuration"
        )
        for entrypoint, command, expected in (
            ("null", '["./main"]', 0), ("[]", '["./main"]', 0),
            ("null", "", 1), ("null", "[]", 1), ("[]", "[]", 1),
            ("null", "null", 1), ("null", '[""]', 1),
            ("null", " ", 1), ("null", '["./main"] ["./other"]', 1),
            ('["/app/main"]', "[]", 0),
        ):
            with self.subTest(entrypoint=entrypoint, command=command):
                result = subprocess.run(
                    ["bash", "-e", "-c", script],
                    env=dict(os.environ, ARTIFACT_PREFIX="hardened", PROFILE="standalone", SMOKE_QUEUE="",
                             PRIVATE_MODULE_AUTH="false", PUBLISH="false", RELEASE_TAG="",
                             EXPECTED_ENTRYPOINT=entrypoint, EXPECTED_COMMAND=command,
                             MODULE_TOKEN="", ADDITIONAL_SMOKE="false"),
                    capture_output=True, text=True,
                )
                self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
                if expected:
                    self.assertIn("::error::hardened_", result.stdout)

    def test_hardened_entrypoint_configuration_rejects_invalid_shapes(self):
        workflow = load_yaml(WORKFLOWS_DIR / "release-create.yml")
        script = next(
            step["run"] for step in workflow["jobs"]["hardened-source"]["steps"]
            if step.get("name") == "Validate hardened release configuration"
        )
        for entrypoint, expected in (
            ('["/app/main"]', 0),
            ('[ "./hub-pipeline-counting" ]', 0),
            ('[]', 1), ('null', 1), ('{}', 1), ('"main"', 1),
            ('[""]', 1), ('[false]', 1), ('not-json', 1),
            ('', 1), (' ', 1), ('["/app/main"] ["./other"]', 1),
        ):
            with self.subTest(entrypoint=entrypoint):
                result = subprocess.run(
                    ["bash", "-e", "-c", script],
                    env=dict(os.environ, ARTIFACT_PREFIX="hardened", PROFILE="worker", SMOKE_QUEUE="queue",
                             PRIVATE_MODULE_AUTH="false", PUBLISH="false", RELEASE_TAG="",
                             EXPECTED_ENTRYPOINT=entrypoint, MODULE_TOKEN=""),
                    capture_output=True, text=True,
                )
                self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
                if expected:
                    self.assertIn("::error::hardened_entrypoint", result.stdout)

    def test_non_frontend_browser_inventory_is_required_and_gated(self):
        for browser_report, expected in (
            (None, 1), ({"Results": []}, 0),
            ({"Results": [{"Vulnerabilities": [{"Severity": "MEDIUM"}]}]}, 1),
        ):
            with self.subTest(browser_report=browser_report):
                result, _, _ = self.execute(
                    [self.image_gate], report={"Results": []}, profile="mongo-task",
                    browser_report=browser_report, browser_inventory=True,
                )
                self.assertEqual(result.returncode == 0, expected == 0,
                                 result.stdout + result.stderr)

    def test_private_module_authentication_requires_a_token(self):
        workflow = load_yaml(WORKFLOWS_DIR / "release-create.yml")
        script = next(
            step["run"] for step in workflow["jobs"]["hardened-source"]["steps"]
            if step.get("name") == "Validate hardened release configuration"
        )
        for profile in ("worker", "api"):
            with self.subTest(profile=profile):
                result = subprocess.run(
                    ["bash", "-e", "-c", script],
                    env=dict(os.environ, ARTIFACT_PREFIX="hardened", PROFILE=profile, SMOKE_QUEUE="queue",
                             PRIVATE_MODULE_AUTH="true", PUBLISH="false", RELEASE_TAG="",
                             EXPECTED_ENTRYPOINT='["/app/main"]', MODULE_TOKEN=""),
                    capture_output=True, text=True,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("requires secrets.TOKEN", result.stdout)

class ReleaseVersionTest(unittest.TestCase):
    def setUp(self):
        bump = load_yaml(WORKFLOWS_DIR / "release-bump.yml")
        self.script = next(
            step["run"] for step in bump["jobs"]["bump-release"]["steps"]
            if step.get("name") == "Determine next version"
        )
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "test@example.com")
        self.git("config", "user.name", "Test")

    def tearDown(self):
        self.directory.cleanup()

    def git(self, *args):
        return subprocess.run(
            ["git", *args], cwd=self.root, check=True, capture_output=True, text=True,
        ).stdout.strip()

    def commit(self, *tags):
        # Unique messages: identical empty commits made in the same second share a SHA.
        self.commits = getattr(self, "commits", 0) + 1
        self.git("commit", "-q", "--allow-empty", "-m", f"commit {self.commits}")
        for tag in tags:
            self.git("tag", tag)
        return self.git("rev-parse", "HEAD")

    def branch(self, name, sha):
        self.git("update-ref", f"refs/remotes/origin/{name}", sha)

    def run_version(self, hotfix_base="", bump=None):
        if bump is None:
            bump = "hotfix" if hotfix_base else "patch"
        output = self.root / "output"
        output.write_text("")
        result = subprocess.run(
            ["bash", "-e", "-c", self.script], cwd=self.root, capture_output=True, text=True,
            env=dict(os.environ, BUMP=bump, HOTFIX_BASE=hotfix_base,
                     GITHUB_SHA=self.git("rev-parse", "HEAD"), GITHUB_OUTPUT=str(output)),
        )
        values = dict(line.split("=", 1) for line in output.read_text().splitlines() if line)
        return result, values

    def test_first_hotfix_tags_release_branch_head(self):
        self.commit("v1.19.29")
        head = self.commit()
        self.branch("release/v1.19.29", head)
        self.git("checkout", "-q", "-b", "other")
        self.commit("v1.19.34")
        result, values = self.run_version("v1.19.29")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(values, {
            "tag": "v1.19.29.1", "target": head, "notes_start": "v1.19.29", "latest": "false",
        })

    def test_next_hotfix_increments_highest_existing_number(self):
        self.commit("v1.19.29")
        self.commit("v1.19.29.1")
        self.commit("v1.19.29.9")
        self.commit("v1.19.29.10")
        head = self.commit()
        self.branch("release/v1.19.29", head)
        self.git("tag", "v1.19.290")
        result, values = self.run_version("v1.19.29")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(values["tag"], "v1.19.29.11")
        self.assertEqual(values["notes_start"], "v1.19.29.10")

    def test_hotfix_rejects_unchanged_or_missing_branch_and_bad_base(self):
        base = self.commit("v1.19.29")
        cases = (
            ("v1.19.29", None, "does not exist; create it"),
            ("v1.19.29", base, "already released"),
            ("v1.19", base, "must be a release such as"),
            ("v1.19.29-rc.1", base, "must be a release such as"),
            ("v1.19.30", base, "Release tag v1.19.30 does not exist"),
        )
        for hotfix_base, branch_head, message in cases:
            with self.subTest(hotfix_base=hotfix_base, branch=bool(branch_head)):
                if branch_head:
                    self.branch("release/v1.19.29", branch_head)
                result, values = self.run_version(hotfix_base)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stdout)
                self.assertEqual(values, {})

    def test_hotfix_base_accepts_hotfix_tags_and_missing_prefix(self):
        self.commit("v1.19.29")
        self.commit("v1.19.29.1")
        head = self.commit()
        self.branch("release/v1.19.29", head)
        for hotfix_base in ("v1.19.29.1", "1.19.29", " v1.19.29.1 ", "v1.19.29.7"):
            with self.subTest(hotfix_base=hotfix_base):
                result, values = self.run_version(hotfix_base)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(values["tag"], "v1.19.29.2")
                self.assertEqual(values["target"], head)

    def test_hotfix_bump_and_base_must_be_given_together(self):
        self.commit("v1.19.29")
        for hotfix_base, bump, message in (
            ("", "hotfix", "needs the release to fix"),
            ("v1.19.29", "patch", "only used with bump hotfix"),
        ):
            with self.subTest(bump=bump):
                result, values = self.run_version(hotfix_base, bump=bump)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stdout)
                self.assertEqual(values, {})

    def test_hotfix_rejects_already_released_hotfix_head(self):
        self.commit("v1.19.29")
        head = self.commit("v1.19.29.1")
        self.branch("release/v1.19.29", head)
        result, _ = self.run_version("v1.19.29")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("already released", result.stdout)

    def test_hotfix_rejects_branch_without_base(self):
        self.commit("v1.19.29")
        self.git("checkout", "-q", "--orphan", "unrelated")
        self.branch("release/v1.19.29", self.commit())
        result, _ = self.run_version("v1.19.29")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("does not contain v1.19.29", result.stdout)

    def test_regular_bump_ignores_hotfix_tags(self):
        self.commit("v1.19.34")
        self.commit("v1.19.34.1")
        for bump, expected in (("patch", "v1.19.35"), ("minor", "v1.20.0"), ("major", "v2.0.0")):
            with self.subTest(bump=bump):
                result, values = self.run_version(bump=bump)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(values["tag"], expected)
                self.assertEqual(values["latest"], "true")
                self.assertEqual(values["notes_start"], "")

    def test_regular_bump_starts_at_first_patch_without_tags(self):
        self.commit()
        result, values = self.run_version()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(values["tag"], "v0.0.1")


if __name__ == "__main__":
    unittest.main()
