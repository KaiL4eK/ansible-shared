"""Download a Hugging Face snapshot into the mounted cache directory.

Reads the model id and optional revision from the environment so the
container command line stays free of quoting-sensitive values:
HF_PRELOAD_MODEL_ID (required), HF_PRELOAD_REVISION (optional).
Run inside a container with the host cache mounted at /root/.cache/huggingface.
"""
import os

from huggingface_hub import snapshot_download

model_id = os.environ["HF_PRELOAD_MODEL_ID"]
revision = os.environ.get("HF_PRELOAD_REVISION") or None

path = snapshot_download(model_id, revision=revision)
print(path)
