FROM python:3.12-slim

# VTK draws through EGL with Mesa's software renderer: no display, no GPU.
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      libegl1 libgl1 libgl1-mesa-dri libxrender1 \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY cura.py qidi.py server.py ./
# A new volume takes its owner from here.
RUN install -d -o 501 -g 501 /gcode
USER 501:501
EXPOSE 8000
CMD ["python3", "-u", "server.py"]
