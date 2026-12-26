# Mistral's vLLM fork with a community patch that makes it run on the DGX
# Spark's GB10 GPU. README.md says when to replace it with official vLLM.
# The base image has the torch, FlashInfer and Humming builds the fork needs
# for arm64; constraints.txt keeps pip from changing them.
# The tag is nightly-f6e0087788a977e906200deb77e2605f5a9ca5d1.
FROM vllm/vllm-omni@sha256:83ed4af2c538c67cb594874f64ab6eec0dcdde577f084cc99193a55d3d2c8c71

ARG RECIPE_COMMIT=fba9f8c731910077d80c33c121b670400b6a7ead
ARG FORK_COMMIT=16916ca8d880553d3fa46e40715654c1b6d2f2c3
# The fork's commit whose compiled kernels are downloaded, not built.
ARG KERNELS_COMMIT=5443de9e975463966b139b7d0432f074b3f0cfc2

RUN git init -q /opt/recipe && cd /opt/recipe \
 && git fetch -q --depth 1 \
      https://github.com/abhilashiig/Mistral5-NemoChonk-Nano-DGX-Spark.git \
      "$RECIPE_COMMIT" \
 && git checkout -q FETCH_HEAD
# Not shallow: the version number comes from the fork's tags.
RUN git clone -q https://github.com/mistral/Mistral5-NemoChonk-Preview.git \
      /opt/vllm-fork \
 && cd /opt/vllm-fork && git checkout -q "$FORK_COMMIT" \
 && git apply /opt/recipe/patches/all_patches.diff
RUN python3 -m venv --system-site-packages /opt/venv \
 && /opt/venv/bin/pip install --no-cache-dir "setuptools>=78.1.1,<81.0.0" \
      "setuptools-rust>=1.9.0,<1.14" "setuptools-scm>=8" \
 && cd /opt/vllm-fork \
 && VLLM_USE_PRECOMPILED=1 VLLM_MAIN_CUDA_VERSION=13.2 \
    VLLM_PRECOMPILED_WHEEL_COMMIT="$KERNELS_COMMIT" \
    /opt/venv/bin/pip install --no-cache-dir --no-build-isolation \
      -c /opt/recipe/scripts/constraints.txt -e .

# Without PYTHONPATH the base image's own vLLM wins over the fork. The empty
# VLLM_PLUGINS keeps the base image's plugins from loading.
ENV PYTHONPATH=/opt/vllm-fork VLLM_PLUGINS=""
WORKDIR /cache
ENTRYPOINT ["/opt/venv/bin/vllm", "serve"]
