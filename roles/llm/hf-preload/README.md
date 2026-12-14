# hf-preload role

Preloads a Hugging Face snapshot into the host cache directory with a
containerized `huggingface_hub` download, as a two-phase (start / wait)
async job so a playbook can overlap it with other long-running steps.

## Why two phases

Downloading a multi-gigabyte checkpoint and pulling the serving image are
both slow. The `start` mode fires the download as an Ansible async job
(`poll: 0`) and returns immediately; the playbook then runs whatever should
happen in parallel (example: `docker pull` of the serving image) and calls
the role again with `hf_preload_mode: wait` to block on the download before
starting the stack. Both phases run in the same play — the job id travels
through the `hf_preload_async_job_id` host fact set by `start`.

## Example: parallel with the serving image pull

```yaml
pre_tasks:
  - name: Start the checkpoint download in the background
    ansible.builtin.include_role:
      name: llm/hf-preload
    vars:
      hf_preload_model_id: org/model-id
      hf_preload_revision: "<sha>"
      hf_preload_mode: start
      hf_preload_min_free_disk_gb: 90

  - name: Pull the serving image in the background
    ansible.builtin.command:
      cmd: docker pull registry/serving-image:tag
    async: 3600
    poll: 0
    register: image_pull_job
    changed_when: true

  - name: Wait for the serving image pull to finish
    # mode omitted: the async_status default is the polling behavior
    # (this ansible-core restricts mode to status/cleanup).
    ansible.builtin.async_status:
      jid: "{{ image_pull_job.ansible_job_id }}"
    register: image_pull_result
    until: image_pull_result.finished | int != 0
    retries: 90
    delay: 20

  - name: Wait for the checkpoint download to finish
    ansible.builtin.include_role:
      name: llm/hf-preload
    vars:
      hf_preload_mode: wait
```

## Interface

Full defaults in `defaults/main.yml`:

- `hf_preload_model_id` (required in `start` mode) — Hugging Face repository
  id. The `wait` phase only polls the job id fact left by `start`, so it
  needs no model inputs.
- `hf_preload_revision` — optional commit sha pin. A serving engine does not
  read a pre-downloaded revision automatically (it resolves the repo default
  branch), so pin the same revision in the serving playbook.
- `hf_preload_mode` — `start` (default) or `wait`.
- `hf_preload_download_image` — small image providing python for the job;
  the job installs `huggingface_hub` itself (`python:3.13-slim` default).
- `hf_preload_cache_dir` — host cache directory; must match the directory
  the serving stack mounts as `/root/.cache/huggingface` (the `llm/vllm`
  role contract: `vllm_host_huggingface_cache_dir`).
- `hf_preload_hf_token` — optional, for gated or rate-limited repositories;
  rendered into a `0600` env file (never passed on argv).
- `hf_preload_min_free_disk_gb` — fail-fast preflight on the filesystem
  holding the cache directory (0 disables).
- `hf_preload_wait_retries` × `hf_preload_wait_delay` — wait budget and the
  async job timeout (default 360 × 30 s = 3 hours).

## Behavior notes

- Host networking (`--network host`) follows the `llm/vllm` bridge-DNS
  workaround: some hosts cannot resolve huggingface.co from container
  bridge networks.
- A container with the role's name still running from an interrupted run is
  force-removed on `start`; `huggingface_hub` resumes partially downloaded
  blobs, so restarting the download is safe. A removal failure other than
  "No such container" fails the play — the download start dispatches with
  `poll: 0`, which would otherwise hide an instant name-conflict death.
- Re-running after a completed download is a fast no-op: the snapshot check
  verifies existing files instead of re-downloading.
- The wait phase fails the play when the download failed, so a stack is
  never started against a missing or partial checkpoint.
