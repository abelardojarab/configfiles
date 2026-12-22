# OpenSCAD and RobertCoop/openscad-mcp, after the project's own Dockerfile:
# OpenSCAD 2021.01 draws pictures only with an X display, so Xvfb runs too.
FROM python:3.12-slim-trixie

RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      curl openscad xvfb \
 && rm -rf /var/lib/apt/lists/*
# BOSL2, the parts library that the server's catalog and linter know.
RUN mkdir -p /usr/share/openscad/libraries/BOSL2 \
 && curl -fsSL "https://github.com/BelfrySCAD/BOSL2/archive/\
e3d33174a6c971cccd78fd3d7913c18387b89a43.tar.gz" \
      | tar -xz --strip-components=1 -C /usr/share/openscad/libraries/BOSL2
RUN pip install --no-cache-dir openscad-mcp==0.6.1
USER 501:501
ENV DISPLAY=:99
EXPOSE 8000
# The container ends, and Docker restarts it, when either program does.
CMD ["bash", "-c", \
     "Xvfb $DISPLAY -screen 0 1280x1024x24 -nolisten tcp & \
      openscad-mcp & wait -n; exit 1"]
