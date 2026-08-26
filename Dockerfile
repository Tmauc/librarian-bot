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

# xvfb-run gives the headed Chromium a virtual display (:99) for the whole process.
CMD ["xvfb-run", "-a", "--server-args=-screen 0 1280x1024x24", "python", "main.py"]
