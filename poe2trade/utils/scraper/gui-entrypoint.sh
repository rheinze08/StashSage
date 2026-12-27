#!/usr/bin/env sh
set -eu

export DISPLAY="${DISPLAY:-:0}"

Xvfb "$DISPLAY" -screen 0 1280x900x24 -nolisten tcp &
x11vnc -display "$DISPLAY" -localhost -forever -shared -nopw -rfbport 5900 &
websockify --web=/app/novnc 6080 localhost:5900 &

exec python gui.py
