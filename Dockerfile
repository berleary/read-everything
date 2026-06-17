FROM python:3.11-slim

WORKDIR /app

# Install Playwright browsers to a shared, world-readable path so the non-root
# runtime user (app runs as uid 1000) can find them. Without this, `playwright
# install` lands them in /root/.cache (unreadable by uid 1000) and the runtime
# looks in $HOME/.cache (HOME=/), so /save's render silently fails.
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
 && playwright install --with-deps chromium

COPY . .

CMD ["uvicorn", "server.main:app", "--host", "0.0.0.0", "--port", "8081", "--proxy-headers", "--forwarded-allow-ips", "*"]
