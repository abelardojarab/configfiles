FROM python:3.12-slim

# LuaLaTeX with TikZ/pgfplots and the science packages, pandoc to turn
# office-mcp's documents into LaTeX, gnuplot, poppler (PDF to PNG) and
# headless LibreOffice, plus fonts: TeX Gyre for typesetting and
# Carlito/Caladea/Liberation, metric-compatible with Office's, so
# converted documents keep their layout.
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      texlive-luatex texlive-latex-recommended texlive-latex-extra \
      texlive-pictures texlive-science texlive-fonts-recommended \
      latexmk lmodern fonts-texgyre fonts-texgyre-math fonts-dejavu-core \
      fonts-dejavu-extra \
      fonts-crosextra-carlito fonts-crosextra-caladea fonts-liberation2 \
      pandoc gnuplot-nox poppler-utils \
      libreoffice-writer-nogui libreoffice-calc-nogui \
      libreoffice-impress-nogui \
 && rm -rf /var/lib/apt/lists/* \
 && luaotfload-tool --update

COPY requirements.txt /app/
RUN pip install --no-cache-dir -r /app/requirements.txt
WORKDIR /app
COPY server.py chart.py /app/
# One document and one TikZ picture, rendered as root, so LuaTeX's font
# caches for the fonts server.py uses land in TEXMFSYSVAR in the image
# instead of being rebuilt (tens of seconds) in every job's folder.
RUN printf '# Warm-up\n\nText, *italic*, **bold**, ***both*** and $x^2$.\n' \
      | pandoc -t json > /tmp/w.json \
 && python3 -c "import server; server.render({'job': 'markdown', \
      'source': open('/tmp/w.json').read(), 'to': 'pdf'}); \
      server.render({'job': 'latex', 'to': 'png', 'source': \
      r'\documentclass[tikz]{standalone}\begin{document}' \
      r'\tikz\draw (0,0) -- (1,1);\end{document}'})" \
 && rm -f /tmp/w.json
USER nobody
EXPOSE 8000
CMD ["python3", "-u", "server.py"]
