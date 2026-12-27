import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RELEASE = ROOT / ".github" / "workflows" / "release.yaml"
if not RELEASE.is_file():
    RELEASE = ROOT / ".github" / "workflows" / "release.yml"


def job_block(workflow: str, name: str) -> str:
    match = re.search(
        rf"(?ms)^  {re.escape(name)}:\s*\n(.*?)(?=^  [a-zA-Z0-9_-]+:\s*$|\Z)",
        workflow,
    )
    if not match:
        raise AssertionError(f"Missing release job: {name}")
    return match.group(1)


class CandidateFirstWorkflowTest(unittest.TestCase):
    def test_new_candidate_persists_the_version_with_its_rc_suffix(self) -> None:
        """Keep the RC suffix in package metadata and verify the packaged version."""
        workflow = RELEASE.read_text(encoding="utf-8")
        candidate = job_block(workflow, "candidate")
        tag = candidate.index('tag="$tag-rc.$RC_NUMBER"')
        version = candidate.index('version="$(release_version_from_tag "$tag")"', tag)
        self.assertGreater(candidate.index('npm version "$version"', version), version)
        self.assertIn(
            "VersionInfo.ProductVersion", job_block(workflow, "prepare-draft")
        )

    def test_release_pipeline_orders_validation_publish_and_promotion(self) -> None:
        workflow = RELEASE.read_text(encoding="utf-8")
        names = ["candidate", "validate", "prepare-draft", "promote"]
        positions = [workflow.index(f"\n  {name}:") for name in names]
        self.assertEqual(positions, sorted(positions))
        self.assertRegex(job_block(workflow, "validate"), r"candidate_sha:")
        self.assertRegex(job_block(workflow, "prepare-draft"), r"needs:.*validate")
        self.assertIn("needs: candidate", job_block(workflow, "promote"))
        self.assertIn(
            "if: inputs.release_action == 'publish-draft'",
            job_block(workflow, "promote"),
        )
        self.assertIn(
            "if: inputs.release_action != 'publish-draft'",
            job_block(workflow, "validate"),
        )
        self.assertRegex(job_block(workflow, "candidate"), r"candidate_ref_present=")
        self.assertRegex(
            job_block(workflow, "prepare-draft"), r"assert_candidate_ref_state"
        )
        self.assertRegex(job_block(workflow, "promote"), r"assert_candidate_ref_state")
        self.assertRegex(job_block(workflow, "promote"), r"promote_refs?")
        self.assertNotRegex(job_block(workflow, "prepare-draft"), r"promote_refs?")
        self.assertRegex(workflow, r"release-candidate/")
        self.assertRegex(workflow, r"assert_ref_state")
        publish = job_block(workflow, "prepare-draft")
        self.assertLess(
            publish.index("scripts/test-windows-runtime.ps1"),
            publish.index("scripts/build-windows.ps1"),
        )
        self.assertLess(
            publish.index("scripts/build-windows.ps1"),
            publish.index("scripts/smoke-windows-backend.mjs"),
        )
        self.assertLess(
            publish.index("scripts/smoke-windows-backend.mjs"),
            publish.index("Upload and verify Windows release assets"),
        )

    def test_coverage_check_requires_the_parallel_test_and_docker_jobs(self) -> None:
        coverage = (ROOT / ".github" / "workflows" / "coverage.yml").read_text(
            encoding="utf-8"
        )
        gate = job_block(coverage, "coverage")
        self.assertIn("needs: [test-coverage, docker-smoke]", gate)
        self.assertIn("if: ${{ always() && !inputs.coverage_only }}", gate)
        self.assertIn(
            'test "$TEST_RESULT" = success && test "$DOCKER_RESULT" = success', gate
        )
        self.assertIn("python -m coverage run", job_block(coverage, "test-coverage"))
        docker = job_block(coverage, "docker-smoke")
        self.assertRegex(docker, r"ref:.*inputs\.candidate_sha")
        self.assertIn("scripts/smoke-docker.sh", docker)

    def test_new_release_candidate_refreshes_openapi_snapshot(self) -> None:
        workflow = RELEASE.read_text(encoding="utf-8")
        candidate = job_block(workflow, "candidate")
        self.assertRegex(candidate, r"Set up Python for OpenAPI snapshot generation")
        self.assertRegex(
            candidate,
            r"Install Python dependencies for OpenAPI snapshot generation",
        )
        version_bump = candidate.index('sed -i "s/^__version__ =')
        export = candidate.index("python orchestrator/scripts/export_openapi.py\n")
        snapshot_check = candidate.index(
            "python orchestrator/scripts/export_openapi.py --check"
        )
        stage_snapshot = candidate.index("git add \\\n")
        commit_candidate = candidate.index('git commit -m "chore: release $tag"')
        self.assertLess(version_bump, export)
        self.assertLess(export, snapshot_check)
        self.assertLess(snapshot_check, stage_snapshot)
        self.assertLess(stage_snapshot, commit_candidate)

    def test_coordinated_release_pins_the_verified_web_build(self) -> None:
        workflow = RELEASE.read_text(encoding="utf-8")
        candidate = job_block(workflow, "candidate")
        version_check = candidate.index('if [[ "$web_version" != "$version" ]]')
        stage_pin = candidate.index("git add deploy/web-revision.txt")
        commit = candidate.index('git commit -m "chore: release $tag"')
        self.assertIn("repos/Loco-CTO/zenstream/contents/package.json", candidate)
        self.assertLess(version_check, stage_pin)
        self.assertLess(stage_pin, commit)
        self.assertIn("Get-Content deploy/web-revision.txt", workflow)

    def test_preview_compose_uses_the_matching_sealed_images(self) -> None:
        candidate = job_block(RELEASE.read_text(encoding="utf-8"), "candidate")
        self.assertIn("image: ghcr.io/loco-cto/zenstream:$tag", candidate)
        self.assertIn("image: ghcr.io/loco-cto/zenstream-orchestrator:$tag", candidate)
        self.assertLess(
            candidate.index("git add compose.server.yaml"),
            candidate.index('git commit -m "chore: release $tag"'),
        )
        image_workflow = (
            ROOT / ".github" / "workflows" / "server-image.yml"
        ).read_text(encoding="utf-8")
        self.assertIn(".isDraft and .isPrerelease", image_workflow)
        self.assertIn(".targetCommitish == env.SOURCE_SHA", image_workflow)
        self.assertIn('test "${seal%%$\'\\n\'*}" = "$SOURCE_SHA"', image_workflow)
        self.assertIn('test "$GITHUB_REF" = refs/heads/main', image_workflow)
        seal_check = job_block(image_workflow, "verify-draft")
        image_build = job_block(image_workflow, "linux")
        self.assertIn("contents: write", seal_check)
        self.assertNotIn("packages: write", seal_check)
        self.assertIn("needs: verify-draft", image_build)
        self.assertIn("contents: read", image_build)
        self.assertNotIn("contents: write", image_build)
        self.assertIn(
            'sudo -- "$(command -v python3)" scripts/smoke-unified.py', image_workflow
        )
        self.assertIn('test "$GITHUB_REF" = "refs/tags/$tag"', image_workflow)
        compose = (ROOT / "compose.server.yaml").read_text(encoding="utf-8")
        self.assertIn("api.version !== web.version", compose)

    def test_bundled_web_release_keeps_only_distribution_assets(self) -> None:
        workflow = RELEASE.read_text(encoding="utf-8")
        prepare = job_block(workflow, "prepare-draft")
        promote = job_block(workflow, "promote")
        self.assertNotIn("update-player.ps1", prepare)
        self.assertNotIn("ZenStream-Web-", prepare)
        self.assertIn(
            """4 '*.exe' compose.server.yaml SHA256SUMS.txt""",
            promote,
        )

    def test_reusable_ci_checks_explicit_candidate_sha(self) -> None:
        coverage = (ROOT / ".github" / "workflows" / "coverage.yml").read_text(
            encoding="utf-8"
        )
        windows = (ROOT / ".github" / "workflows" / "windows-launcher.yml").read_text(
            encoding="utf-8"
        )
        for workflow in (coverage, windows):
            self.assertRegex(workflow, r"workflow_call:")
            self.assertRegex(workflow, r"candidate_sha:")
            self.assertRegex(workflow, r"ref:.*inputs\.candidate_sha")
            self.assertNotRegex(workflow, r"format --write|spotlessApply")

    def test_reviewed_draft_publishes_verified_artifacts_without_rebuilding(
        self,
    ) -> None:
        workflow = RELEASE.read_text(encoding="utf-8")
        prepare = job_block(workflow, "prepare-draft")
        publish = job_block(workflow, "promote")
        self.assertIn("create_release_draft", prepare)
        self.assertIn("seal_release_draft", prepare)
        self.assertNotIn("publish_release_draft", prepare)
        self.assertLess(
            publish.index("verify_release_draft_assets"),
            publish.index('publish_release_draft "$TAG"'),
        )
        self.assertIn(
            "if: ${{ !contains(needs.candidate.outputs.tag, '-rc.') }}", publish
        )
        self.assertLess(
            publish.index('publish_release_draft "$TAG"'),
            publish.index("      - name: Promote"),
        )

    def test_updates_preview_after_publication_and_stable_promotion(self) -> None:
        """Refresh Preview only after publication and any stable promotion."""
        workflow = RELEASE.read_text(encoding="utf-8")
        sync_command = "sync_preview_branch"
        step_name = "      - name: Update the preview branch"
        prepare = job_block(workflow, "prepare-draft")
        publish = job_block(workflow, "promote")
        self.assertNotIn(sync_command, prepare)
        before_sync, _, sync_step = publish.partition(step_name)
        self.assertIn('publish_release_draft "$TAG"', before_sync)
        self.assertIn("      - name: Promote", before_sync)
        self.assertIn(sync_command, sync_step)
        self.assertIn(
            "source .release-workflow/scripts/release-candidate.sh", sync_step
        )
        self.assertNotIn("if:", sync_step)


if __name__ == "__main__":
    unittest.main()
