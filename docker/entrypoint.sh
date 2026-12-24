#!/bin/sh
# Start a virtual display, then exec the harness. Chromium runs headed under
# Xvfb (no --headless marker) which looks far more like a real desktop session.
set -e

case "${1##*/} ${2:-}" in
  "bot-harness dashboard"|"bot-harness status"|"bot-harness migrate") exec "$@" ;;
esac

if [ ! -e /tmp/.X11-unix/X99 ]; then
  Xvfb :99 -screen 0 1280x800x24 -nolisten tcp &
fi

export DISPLAY=:99
exec "$@"
