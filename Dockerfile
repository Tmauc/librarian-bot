FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Anna's Archive is behind DDoS-Guard's JS challenge: a HEADED Chromium (under Xvfb) solves it
# where httpx and even headless Chromium fail. Install the browser + its OS libs (via Playwright's
# --with-deps) and the Xvfb virtual display the headed browser needs.
RUN playwright install --with-deps chromium \
    && apt-get update \
    && apt-get install -y --no-install-recommends xvfb xauth \
    && rm -rf /var/lib/apt/lists/*

COPY main.py .
COPY librarian ./librarian

# The headed Chromium needs a display. Start Xvfb in the background, point DISPLAY at it, then
# exec the bot as the main process (xvfb-run wrapping the whole bot silently prevented python from
# starting — this way python is PID 1, logs to stdout, and connects normally; the lazy browser
# picks up DISPLAY when the first search fires).
CMD ["sh", "-c", "Xvfb :99 -screen 0 1280x1024x24 -nolisten tcp >/tmp/xvfb.log 2>&1 & export DISPLAY=:99 && exec python main.py"]
