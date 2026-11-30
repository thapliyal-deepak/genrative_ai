#!/bin/bash
set -e

# Virtual framebuffer (1920x1080, 24-bit colour)
Xvfb :99 -screen 0 1920x1080x24 &
sleep 1

# VNC server — no password, only listen on localhost so noVNC proxies it
x11vnc -display :99 -nopw -listen localhost -xkb -ncache 10 -forever &

# noVNC — browser UI at http://localhost:6080/vnc.html
websockify --web /usr/share/novnc/ 6080 localhost:5900 &

echo "App available at http://localhost:6080/vnc.html"

exec python main.py
