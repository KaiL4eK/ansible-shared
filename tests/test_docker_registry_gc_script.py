import os
import subprocess
from pathlib import Path


REPOSITORY = Path(__file__).resolve().parents[1]
SCRIPT = REPOSITORY / "roles/k8s/docker-registry-gc/files/registry_gc.sh"

TRANSIENT_KUBECTL_ERROR = "error: You must be logged in to the server (Unauthorized)\n"
TRANSIENT_EXEC_ERROR = "error: unable to upgrade connection: Unauthorized\n"
NON_TRANSIENT_GC_ERROR = "registry: garbage collection failed: blob referenced\n"

# Fake kubectl: logs every invocation to KUBECTL_LOG, fails the first
# FAIL_<NAME>_TIMES invocations of each command kind with a transient error,
# then succeeds. The garbage-collect exec additionally honours GC_EXIT_CODE and
# GC_STDERR for its real (post-retry) outcome.
FAKE_KUBECTL = """#!/bin/bash
printf '%s\\n' "$*" >> "$KUBECTL_LOG"
count_and_fail() {
  local name=$1 allowed=$2 message=$3
  local state_file="$FAIL_STATE_DIR/$name" count=0
  mkdir -p "$FAIL_STATE_DIR"
  if [[ -f "$state_file" ]]; then count="$(cat "$state_file")"; fi
  count=$((count + 1))
  printf '%s' "$count" > "$state_file"
  if (( count <= allowed )); then
    printf '%s' "$message" >&2
    exit 1
  fi
}
case "$*" in
  *" get jobs "*)
    count_and_fail get-jobs "${FAIL_GET_JOBS_TIMES:-0}" "$TRANSIENT_KUBECTL_ERROR" ;;
  *" set env "*REGISTRY_STORAGE_MAINTENANCE_READONLY-*)
    count_and_fail unset-env "${FAIL_UNSET_ENV_TIMES:-0}" "$TRANSIENT_KUBECTL_ERROR" ;;
  *" set env "*)
    count_and_fail set-env "${FAIL_SET_ENV_TIMES:-0}" "$TRANSIENT_KUBECTL_ERROR" ;;
  *" rollout status "*)
    count_and_fail rollout "${FAIL_ROLLOUT_TIMES:-0}" "$TRANSIENT_KUBECTL_ERROR" ;;
  *" get deployment "*)
    count_and_fail get-deployment "${FAIL_GET_DEPLOYMENT_TIMES:-0}" "$TRANSIENT_KUBECTL_ERROR" ;;
  *" exec "*)
    count_and_fail exec "${FAIL_EXEC_TIMES:-0}" "$TRANSIENT_EXEC_ERROR"
    if [[ -n "${GC_STDERR:-}" ]]; then printf '%s\\n' "$GC_STDERR" >&2; fi
    exit "$GC_EXIT_CODE"
    ;;
  *jsonpath=*)
    exit 0 ;;
esac
exit 0
"""


def run_gc_script(
    tmp_path,
    gc_exit_code=0,
    gc_stderr="",
    fail_counts=None,
    max_attempts="5",
):
    fail_counts = fail_counts or {}
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    kubectl_log = tmp_path / "kubectl.log"
    fake_kubectl = fake_bin / "kubectl"
    fake_kubectl.write_text(FAKE_KUBECTL, encoding="utf-8")
    fake_kubectl.chmod(0o755)

    environment = os.environ.copy()
    environment.update(
        {
            "PATH": f"{fake_bin}:{environment['PATH']}",
            "KUBECTL_LOG": str(kubectl_log),
            "FAIL_STATE_DIR": str(tmp_path / "fail-state"),
            "TRANSIENT_KUBECTL_ERROR": TRANSIENT_KUBECTL_ERROR,
            "TRANSIENT_EXEC_ERROR": TRANSIENT_EXEC_ERROR,
            "GC_EXIT_CODE": str(gc_exit_code),
            "GC_STDERR": gc_stderr,
            "KUBECTL_MAX_ATTEMPTS": max_attempts,
            "KUBECTL_RETRY_BACKOFF_SECONDS": "0",
            "REGISTRY_NAMESPACE": "registry",
            "REGISTRY_DEPLOYMENT": "docker-registry",
            "REGISTRY_CONTAINER": "docker-registry",
            "REGISTRY_BINARY": "/bin/registry",
            "REGISTRY_CONFIG_PATH": "/etc/distribution/config.yml",
            "CLEANUP_JOB_SELECTOR": "app=docker-registry-cleanup",
            "CLEANUP_WAIT_TIMEOUT_SECONDS": "1",
            "ROLLOUT_TIMEOUT": "10m",
            "DELETE_UNTAGGED": "true",
        }
    )
    for name, allowed in fail_counts.items():
        environment[f"FAIL_{name.upper()}_TIMES"] = str(allowed)
    result = subprocess.run(
        ["bash", str(SCRIPT)],
        check=False,
        capture_output=True,
        text=True,
        env=environment,
    )
    commands = []
    if kubectl_log.exists():
        commands = kubectl_log.read_text(encoding="utf-8").splitlines()
    return result, commands


def exec_invocation_count(commands):
    return sum(1 for command in commands if " exec " in command)


def unset_env_command_count(commands):
    return sum(
        1 for command in commands
        if "REGISTRY_STORAGE_MAINTENANCE_READONLY-" in command
    )


def test_gc_script_restores_writes_after_success(tmp_path):
    result, commands = run_gc_script(tmp_path, gc_exit_code=0)

    assert result.returncode == 0, result.stderr
    enable_index = next(
        index for index, command in enumerate(commands)
        if 'REGISTRY_STORAGE_MAINTENANCE_READONLY={"enabled":true}' in command
    )
    gc_index = next(index for index, command in enumerate(commands) if " exec " in command)
    restore_index = next(
        index for index, command in enumerate(commands)
        if "REGISTRY_STORAGE_MAINTENANCE_READONLY-" in command
    )
    assert enable_index < gc_index < restore_index
    assert "rollout status deployment/docker-registry" in commands[-1]


def test_gc_script_restores_writes_after_gc_failure(tmp_path):
    result, commands = run_gc_script(
        tmp_path,
        gc_exit_code=23,
        gc_stderr=NON_TRANSIENT_GC_ERROR,
    )

    assert result.returncode == 23
    # A real garbage-collection error must not be retried.
    assert exec_invocation_count(commands) == 1
    assert NON_TRANSIENT_GC_ERROR in result.stderr
    assert unset_env_command_count(commands) >= 1
    assert "rollout status deployment/docker-registry" in commands[-1]


def test_gc_script_retries_transient_api_errors(tmp_path):
    result, commands = run_gc_script(
        tmp_path,
        gc_exit_code=0,
        fail_counts={
            "get_jobs": 2,
            "set_env": 1,
            "rollout": 1,
            "exec": 2,
        },
    )

    assert result.returncode == 0, result.stderr
    assert "transient API error" in result.stderr
    assert "[registry-gc]" not in result.stdout
    # 2 failed attempts plus the successful one.
    assert exec_invocation_count(commands) == 3
    assert unset_env_command_count(commands) == 1
    enable_index = next(
        index for index, command in enumerate(commands)
        if 'REGISTRY_STORAGE_MAINTENANCE_READONLY={"enabled":true}' in command
    )
    gc_index = next(index for index, command in enumerate(commands) if " exec " in command)
    restore_index = next(
        index for index, command in enumerate(commands)
        if "REGISTRY_STORAGE_MAINTENANCE_READONLY-" in command
    )
    assert enable_index < gc_index < restore_index


def test_gc_script_gives_up_after_transient_attempts_exhausted(tmp_path):
    result, commands = run_gc_script(
        tmp_path,
        gc_exit_code=1,
        gc_stderr=TRANSIENT_EXEC_ERROR,
        fail_counts={"exec": 99},
        max_attempts="3",
    )

    assert result.returncode == 1
    assert exec_invocation_count(commands) == 3
    assert "transient API error" in result.stderr
    assert TRANSIENT_EXEC_ERROR in result.stderr
    # The exit trap still restores write access after giving up.
    assert unset_env_command_count(commands) == 1
    assert "rollout status deployment/docker-registry" in commands[-1]


def test_gc_script_retries_read_only_restore(tmp_path):
    result, commands = run_gc_script(
        tmp_path,
        gc_exit_code=0,
        fail_counts={"unset_env": 2},
    )

    assert result.returncode == 0, result.stderr
    assert unset_env_command_count(commands) == 3
    assert "rollout status deployment/docker-registry" in commands[-1]


def test_gc_script_rejects_invalid_retry_settings(tmp_path):
    result, commands = run_gc_script(tmp_path, max_attempts="0")

    assert result.returncode != 0
    assert "KUBECTL_MAX_ATTEMPTS" in result.stderr
    assert not commands


def test_gc_script_retries_read_only_state_get(tmp_path):
    # Regression: a transient failure on the deployment read-only state GET used
    # to pollute the captured stdout with a retry log line, so the validation
    # block saw the log text instead of the jsonpath output and aborted the run
    # with "unexpected read-only environment state" (HomeLab issue #45).
    result, commands = run_gc_script(
        tmp_path,
        gc_exit_code=0,
        fail_counts={"get_deployment": 1},
    )

    assert result.returncode == 0, result.stderr
    assert "unexpected read-only environment state" not in result.stderr
    assert "transient API error" in result.stderr
    assert unset_env_command_count(commands) == 1
    assert "rollout status deployment/docker-registry" in commands[-1]
