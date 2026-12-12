# Ubuntu 20.04, as on the cluster: its slurm-client is the same 19.05.5
# as slurmctld, and Slurm clients only talk to nearby versions. Python
# 3.12 for the mcp SDK comes from uv, as 20.04's own is 3.8.
FROM ghcr.io/astral-sh/uv:0.13.15 AS uv
FROM ubuntu:20.04
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      slurm-client munge ca-certificates tzdata \
 && rm -rf /var/lib/apt/lists/*
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PYTHON_INSTALL_DIR=/opt/python UV_NO_CACHE=1
WORKDIR /app
COPY requirements.txt .
RUN uv venv --python 3.12 /opt/venv \
 && uv pip install --python /opt/venv/bin/python -r requirements.txt
COPY server.py .
USER 501:501
CMD ["/opt/venv/bin/python", "-u", "server.py"]
