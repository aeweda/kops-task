FROM python:3.10-slim

WORKDIR /app

# Dependencies first so code edits don't bust the pip layer cache.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py entrypoint.sh ./
COPY templates/ templates/
COPY static/ static/

RUN useradd --system --uid 10001 appuser
USER 10001

EXPOSE 8000
ENTRYPOINT ["./entrypoint.sh"]
