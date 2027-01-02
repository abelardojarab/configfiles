# Mistral 5 Nano on ubuntu03, with vLLM

ubuntu03 (DGX Spark) serves Mistral 5 Nano, a 95B mixture-of-experts model,
at `http://192.168.3.13:8000/v1`. It replaced Ollama
(`stack/ollama-mistral5`) on 2026-12-26. litellm's name for it is
`mistral-5-nano`; vLLM itself also answers to the old Ollama name,
`mistral-5-nano:95b`.

The GPU in the Spark (GB10) is not supported by Mistral's own vLLM fork. The
image adds the patch of a
[community recipe](https://github.com/abhilashiig/Mistral5-NemoChonk-Nano-DGX-Spark),
with the base image, the recipe, the fork and its compiled kernels pinned. To
keep memory free, it runs with less than the recipe's defaults:
`VLLM_ML5_SPARSE_W2` is 0, the context is 262,144 tokens instead of
1,048,576, four requests run at once instead of 16, and vLLM may take 65% of
the memory instead of 78%.

Measured on 2026-12-26: about 87 GB of the Spark's memory is in use. With four
prompts of 70,000 tokens at once it read about 3,500 tokens per second, then
wrote about 160 per second for the four together. A fifth request waits.

## What clients must know

- `reasoning_effort` can be `low`, `high` or `max`. vLLM answers 400 to any
  other value. Thinking cannot be turned off, so leave room for it in
  `max_tokens`.
- A system message after the first turn is also refused.
- litellm's `custom_callbacks.py` adapts requests to both rules. Clients that
  call vLLM directly have to follow them.

## Install

On ubuntu03, in `~/containers/vllm-mistral5`, with this folder's files
(`.dockerignore` too) copied there:

```
docker compose build
mkdir -p model cache
docker run --rm -v "$PWD/model:/model" --entrypoint hf \
  vllm-mistral5:20261226 download mistralai/NemoChonk-Nano-95B-A7B-Preview \
  --revision 001e8a39c5a0559a4da5683056bcc5547f0a2a18 --local-dir /model
sudo cp nvidia-devices.service /etc/systemd/system/
sudo systemctl enable --now nvidia-devices
sudo systemctl disable --now ollama
docker compose up -d
```

The recipe's `scripts/weights.sha256` has the checksums of the weights. The
first start takes about 3 minutes.

## Go back to Ollama

vLLM and Ollama's copy of the model do not fit in memory together. Ollama's
copy was deleted on 2027-01-01 because the full disk made Kubernetes evict
pods. It has to be downloaded again (53 GB), so first make sure that 220 GB of
the disk are free: below 147 GB (15%) the evictions start again. Deleting
vLLM's `model` folder frees 63 GB, but vLLM then needs its own download again.

```
docker compose down
sudo systemctl enable --now ollama
```

Download and create the model with "Install" in
`stack/ollama-mistral5/README.md`. Then point the clients back. Their settings
from before are on the Super-Server in `~/.local/state/mistral5-vllm`.

## Replace the patched fork

vLLM 0.37 is to support this model and the Spark without patches. Its
[recipe](https://recipes.vllm.ai/mistralai/NemoChonk-Nano-95B-A7B-Preview?hardware=dgx_spark_gb10)
asks for NVIDIA driver 595 or newer; the Spark has 580. Compare the speed
before switching: this image's 4-bit layers and GB10 kernels are not part of
it.
