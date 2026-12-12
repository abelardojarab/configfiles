FROM python:3.12-slim

# pandoc turns Markdown into docx and HTML; WeasyPrint turns that HTML
# into PDF and needs Pango. fonts-dejavu covers accents and symbols.
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      pandoc libpango-1.0-0 libpangoft2-1.0-0 fonts-dejavu-core \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY server.py .
USER 501:501
EXPOSE 8000
CMD ["python3", "-u", "server.py"]
