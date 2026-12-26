FROM bot-harness:arm64

RUN apt-get update && apt-get install -y --no-install-recommends \
        x11vnc x11-utils novnc websockify \
    && rm -rf /var/lib/apt/lists/*

COPY docker/login-viewer.sh /usr/local/bin/login-viewer
RUN chmod +x /usr/local/bin/login-viewer
