from __future__ import annotations

import os
import subprocess

from src.stages.base import BaseStage, StageContext, StageResult
from src.tracing.logger import get_logger

log = get_logger(component="testing_stage")


class TestingStage(BaseStage):
    """Runs tests -- scoped to affected packages when possible, falls back
    to the team-configured test command."""

    @property
    def name(self) -> str:
        return "testing"

    def execute(self, ctx: StageContext) -> StageResult:
        test_cmd = self._build_test_command(ctx)

        if not test_cmd:
            log.warning(
                "no_test_command_configured",
                ticket=ctx.ticket_id,
                team=ctx.team_config.get("team"),
            )
            return StageResult(
                success=True,
                data={"test_output": "No test command configured -- skipped"},
            )

        log.info(
            "testing_start",
            ticket=ctx.ticket_id,
            command=test_cmd,
            correlation_id=ctx.correlation_id,
        )

        try:
            result = subprocess.run(
                test_cmd,
                shell=True,
                cwd=ctx.workspace_path,
                capture_output=True,
                text=True,
                timeout=ctx.team_config.get("test_timeout_seconds", 300),
            )

            passed = result.returncode == 0
            output = result.stdout + "\n" + result.stderr
            truncated = output[-5000:] if len(output) > 5000 else output

            log.info(
                "testing_complete",
                ticket=ctx.ticket_id,
                passed=passed,
                return_code=result.returncode,
                output_tail=truncated[-1000:],
                correlation_id=ctx.correlation_id,
            )

            if passed:
                return StageResult(
                    success=True,
                    data={"test_output": truncated, "tests_passed": True},
                )

            return StageResult(
                success=False,
                error=f"Tests failed (exit code {result.returncode}):\n{truncated[-500:]}",
                data={"test_output": truncated, "tests_passed": False},
                retry=True,
            )

        except subprocess.TimeoutExpired:
            log.error(
                "testing_timeout",
                ticket=ctx.ticket_id,
                correlation_id=ctx.correlation_id,
            )
            return StageResult(
                success=False,
                error=f"Test execution timed out after {ctx.team_config.get('test_timeout_seconds', 300)}s",
                retry=False,
            )
        except Exception as exc:
            log.error(
                "testing_error",
                ticket=ctx.ticket_id,
                error=str(exc),
                correlation_id=ctx.correlation_id,
            )
            return StageResult(success=False, error=str(exc), retry=False)

    @staticmethod
    def _build_test_command(ctx: StageContext) -> str:
        """Build a targeted test command scoped to affected packages.

        For Go repos, converts changed file paths like
        ``cmd/lambda/internal_retrospective/main.go`` into
        ``go test ./cmd/lambda/internal_retrospective/...`` so we only test
        the packages the agent actually modified.

        Never falls back to ``go test ./...`` -- pre-existing failures in
        unrelated packages must not block the agent.
        """
        language = ctx.team_config.get("language", "")
        files_changed = ctx.stage_data.get("files_changed", [])

        log.info(
            "test_command_selection",
            language=language,
            files_changed=files_changed,
        )

        if language == "go" and files_changed:
            packages = set()
            for fpath in files_changed:
                pkg_dir = os.path.dirname(fpath)
                if pkg_dir:
                    packages.add(f"./{pkg_dir}/...")
            if packages:
                cmd = "go test " + " ".join(sorted(packages))
                log.info("targeted_test_command", command=cmd, packages=sorted(packages))
                return cmd
            log.warning(
                "targeted_test_no_packages",
                files_changed=files_changed,
                reason="Could not derive Go packages from changed files",
            )

        fallback = ctx.team_config.get("test_command", "")
        if fallback:
            log.warning(
                "test_command_fallback",
                command=fallback,
                reason="targeted test could not be determined",
            )
        return fallback
