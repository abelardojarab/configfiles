# vLLM's last release for CUDA 12.9, which is as far as the host's 575
# driver goes. Its torchcodec is a CUDA 13 build, and vLLM stops at startup
# when that cannot load (https://github.com/vllm-project/vllm/issues/63121).
# torchcodec only decodes audio and video, and vLLM starts without it.
FROM vllm/vllm-openai:v0.32.0-cu129
RUN uv pip uninstall --system torchcodec
