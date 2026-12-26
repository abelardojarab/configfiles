FROM python:3.12-slim

# Playwright's own Node.js needs libatomic1; --with-deps then installs what
# Chromium needs.
ENV PLAYWRIGHT_BROWSERS_PATH=/browsers
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      libatomic1 \
 && playwright install --with-deps --only-shell chromium \
 && rm -rf /var/lib/apt/lists/*
COPY assets.py bedrock.py bedrock_blocks.json blockmap.py design.py glb.py \
     model.py places.py placing.py server.py world.py ./
USER 501:501
EXPOSE 8000
CMD ["python3", "-u", "server.py"]
