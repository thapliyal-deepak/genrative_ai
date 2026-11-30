FROM python:3.11-slim

RUN apt-get update && apt-get install -y \
    # Qt / PySide6 runtime
    libegl1 libgl1 libglib2.0-0 libdbus-1-3 \
    libxcb1 libxcb-icccm4 libxcb-image0 libxcb-keysyms1 \
    libxcb-randr0 libxcb-render-util0 libxcb-shape0 libxcb-xinerama0 \
    libxcb-xkb1 libxkbcommon-x11-0 libxkbcommon0 \
    libfontconfig1 libfreetype6 libx11-6 libx11-xcb1 libxext6 \
    libxfixes3 libxi6 libxrender1 libxtst6 \
    # QtWebEngine / Chromium
    libnss3 libnspr4 libatk1.0-0 libatk-bridge2.0-0 libcups2 \
    libdrm2 libxcomposite1 libxdamage1 libxrandr2 libgbm1 \
    libpango-1.0-0 libcairo2 libasound2 \
    # Virtual framebuffer + VNC + noVNC
    xvfb x11vnc novnc websockify \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# noVNC web UI (port 6080) and raw VNC (port 5900)
EXPOSE 6080 5900

ENV DISPLAY=:99
# Chromium flags: no GPU sandbox (no hardware GPU in container)
ENV QTWEBENGINE_CHROMIUM_FLAGS="--disable-gpu-sandbox --ignore-gpu-blocklist --no-sandbox --disable-dev-shm-usage"

COPY docker-entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

ENTRYPOINT ["/entrypoint.sh"]
