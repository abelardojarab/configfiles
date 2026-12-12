FROM python:3.12-slim

# pandoc parses Markdown and writes docx and HTML; PDFs and the rest
# are made in office-render.
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      pandoc \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY server.py .
USER 501:501
EXPOSE 8000
CMD ["python3", "-u", "server.py"]
