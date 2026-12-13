#!/bin/bash
# Coordinated registry garbage collection: waits for tag cleanup jobs, flips the
# registry Deployment into read-only mode, runs garbage-collect, and restores
# writes. Every kubectl call retries transient API errors (401 Unauthorized,
# connection failures) a few times with a short backoff: the API endpoints flap
# intermittently, and the healthy endpoint answers seconds later, so bounded
# retries save the nightly run without masking real garbage-collection errors.
set -Eeuo pipefail

: "${REGISTRY_NAMESPACE:?REGISTRY_NAMESPACE is required}"
: "${REGISTRY_DEPLOYMENT:?REGISTRY_DEPLOYMENT is required}"
: "${REGISTRY_CONTAINER:?REGISTRY_CONTAINER is required}"
: "${REGISTRY_BINARY:?REGISTRY_BINARY is required}"
: "${REGISTRY_CONFIG_PATH:?REGISTRY_CONFIG_PATH is required}"
: "${CLEANUP_JOB_SELECTOR:?CLEANUP_JOB_SELECTOR is required}"
: "${CLEANUP_WAIT_TIMEOUT_SECONDS:?CLEANUP_WAIT_TIMEOUT_SECONDS is required}"
: "${ROLLOUT_TIMEOUT:?ROLLOUT_TIMEOUT is required}"
: "${DELETE_UNTAGGED:?DELETE_UNTAGGED is required}"

readonly_env_name=REGISTRY_STORAGE_MAINTENANCE_READONLY
readonly_change_started=false
kubectl_max_attempts="${KUBECTL_MAX_ATTEMPTS:-5}"
kubectl_retry_backoff_seconds="${KUBECTL_RETRY_BACKOFF_SECONDS:-5}"
kubectl_stderr_file=/tmp/registry-gc-kubectl-stderr.log

# All script logging goes to stderr: command-substitution callers capture
# retry_kubectl stdout, and a log line on stdout would corrupt captured values.
log() {
  printf '[registry-gc] %s\n' "$*" >&2
}

fail() {
  log "ERROR: $*"
  exit 1
}

registry_kubectl() {
  kubectl --namespace "$REGISTRY_NAMESPACE" "$@"
}

validate_retry_settings() {
  case "$kubectl_max_attempts" in
    '' | *[!0-9]* | 0)
      fail "KUBECTL_MAX_ATTEMPTS must be a positive integer, got '$kubectl_max_attempts'"
      ;;
  esac
  case "$kubectl_retry_backoff_seconds" in
    '' | *[!0-9]*)
      fail "KUBECTL_RETRY_BACKOFF_SECONDS must be a non-negative integer, got '$kubectl_retry_backoff_seconds'"
      ;;
  esac
}

is_transient_kubectl_error() {
  local output=$1
  [[ -n "$output" ]] || return 1
  printf '%s\n' "$output" | grep -qi \
    -e 'unauthorized' \
    -e 'unable to upgrade connection' \
    -e 'connection refused' \
    -e 'connection reset by peer' \
    -e 'no such host' \
    -e 'i/o timeout'
}

report_kubectl_failure() {
  local output=$1
  if [[ -n "$output" ]]; then
    printf '%s\n' "$output" >&2
  fi
  rm -f "$kubectl_stderr_file"
}

# Retry wrapper for kubectl calls whose stderr the caller does not need to
# stream: transport/auth failures are retried with a short backoff, anything
# else (for example a rollout timeout) returns the original exit code at once.
retry_kubectl() {
  local attempt=1 exit_code stderr_content
  while true; do
    set +e
    registry_kubectl "$@" 2>"$kubectl_stderr_file"
    exit_code=$?
    set -e
    if (( exit_code == 0 )); then
      rm -f "$kubectl_stderr_file"
      return 0
    fi
    stderr_content="$(cat "$kubectl_stderr_file")"
    if ! is_transient_kubectl_error "$stderr_content"; then
      report_kubectl_failure "$stderr_content"
      return "$exit_code"
    fi
    if (( attempt >= kubectl_max_attempts )); then
      log "ERROR: kubectl $1 failed with a transient API error on all $attempt/$kubectl_max_attempts attempts"
      report_kubectl_failure "$stderr_content"
      return "$exit_code"
    fi
    log "kubectl $1 hit a transient API error (attempt $attempt/$kubectl_max_attempts); retrying in ${kubectl_retry_backoff_seconds}s"
    sleep "$kubectl_retry_backoff_seconds"
    attempt=$((attempt + 1))
  done
}

# The registry writes its progress log to stderr, so it is captured to a file
# and echoed after the call instead of being streamed live; stdout streams
# normally. Only transport/auth failures are retried: a real garbage-collection
# error returns the original exit code immediately and never runs twice.
run_garbage_collection_with_retry() {
  local attempt=1 exit_code stderr_content
  while true; do
    set +e
    registry_kubectl exec "deployment/$REGISTRY_DEPLOYMENT" \
      --container="$REGISTRY_CONTAINER" -- \
      "$REGISTRY_BINARY" garbage-collect "--delete-untagged=$DELETE_UNTAGGED" \
      "$REGISTRY_CONFIG_PATH" 2>"$kubectl_stderr_file"
    exit_code=$?
    set -e
    stderr_content="$(cat "$kubectl_stderr_file")"
    report_kubectl_failure "$stderr_content"
    if (( exit_code == 0 )); then
      rm -f "$kubectl_stderr_file"
      return 0
    fi
    if ! is_transient_kubectl_error "$stderr_content"; then
      log "ERROR: registry garbage collection failed with a non-transient error (exit $exit_code); not retrying"
      rm -f "$kubectl_stderr_file"
      return "$exit_code"
    fi
    if (( attempt >= kubectl_max_attempts )); then
      log "ERROR: registry garbage collection failed with a transient API error on all $attempt/$kubectl_max_attempts attempts"
      rm -f "$kubectl_stderr_file"
      return 1
    fi
    log "registry garbage collection hit a transient API error (attempt $attempt/$kubectl_max_attempts); retrying in ${kubectl_retry_backoff_seconds}s"
    sleep "$kubectl_retry_backoff_seconds"
    attempt=$((attempt + 1))
  done
}

restore_registry_writes() {
  local exit_code=$?
  trap - EXIT INT TERM
  set +e

  if [[ "$readonly_change_started" == true ]]; then
    log "Restoring registry write access"
    if ! retry_kubectl set env "deployment/$REGISTRY_DEPLOYMENT" "${readonly_env_name}-"; then
      log "ERROR: unable to remove the temporary registry read-only setting"
      exit_code=1
    elif ! retry_kubectl rollout status "deployment/$REGISTRY_DEPLOYMENT" \
      --timeout="$ROLLOUT_TIMEOUT"; then
      log "ERROR: registry rollout did not complete after restoring write access"
      exit_code=1
    else
      log "Registry is ready with its normal write configuration"
    fi
  fi

  exit "$exit_code"
}

validate_retry_settings

trap restore_registry_writes EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

log "Waiting for registry tag cleanup jobs to finish"
start_seconds=$SECONDS
while true; do
  active_job_counts="$(retry_kubectl get jobs \
    --selector="$CLEANUP_JOB_SELECTOR" \
    -o 'jsonpath={range .items[*]}{.status.active}{" "}{end}')"
  if [[ ! "$active_job_counts" =~ (^|[[:space:]])[1-9][0-9]*([[:space:]]|$) ]]; then
    break
  fi
  if (( SECONDS - start_seconds >= CLEANUP_WAIT_TIMEOUT_SECONDS )); then
    fail "tag cleanup jobs did not finish within ${CLEANUP_WAIT_TIMEOUT_SECONDS}s"
  fi
  sleep 30
done

existing_readonly_state="$(retry_kubectl get deployment "$REGISTRY_DEPLOYMENT" \
  -o "jsonpath={range .spec.template.spec.containers[?(@.name==\"${REGISTRY_CONTAINER}\")].env[?(@.name==\"${readonly_env_name}\")]}{.name}{\"|\"}{.value}{\"|\"}{.valueFrom.secretKeyRef.name}{\"|\"}{.valueFrom.configMapKeyRef.name}{\"|\"}{.valueFrom.fieldRef.fieldPath}{\"|\"}{.valueFrom.resourceFieldRef.resource}{end}")"
if [[ -n "$existing_readonly_state" ]]; then
  IFS='|' read -r existing_name existing_value secret_ref configmap_ref field_ref resource_ref \
    <<< "$existing_readonly_state"
  [[ "$existing_name" == "$readonly_env_name" ]] || fail "unexpected read-only environment state"
  [[ -z "$secret_ref$configmap_ref$field_ref$resource_ref" ]] || \
    fail "read-only environment is already sourced from a Kubernetes reference"
  [[ -z "$existing_value" || "$existing_value" == '{"enabled":true}' || \
    "$existing_value" == '{"enabled":false}' ]] || \
    fail "read-only environment must be unset or a JSON enabled boolean"
fi

readonly_change_started=true
log "Enabling registry read-only mode (pulls remain available; writes are blocked)"
retry_kubectl set env "deployment/$REGISTRY_DEPLOYMENT" \
  "${readonly_env_name}={\"enabled\":true}"
retry_kubectl rollout status "deployment/$REGISTRY_DEPLOYMENT" \
  --timeout="$ROLLOUT_TIMEOUT"

log "Running registry garbage collection"
run_garbage_collection_with_retry
log "Registry garbage collection completed"
