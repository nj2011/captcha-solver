#!/bin/sh
set -e
export DISPLAY=:99
echo "starting recaptcha-solver on port ${PORT:-8866} (extension: $EXTENSION_PATH)"
Xvfb :99 -screen 0 1280x800x24 > /tmp/xvfb.log 2>&1 &
i=0
while [ $i -lt 100 ]; do
    if [ -e /tmp/.X11-unix/X99 ]; then echo "Xvfb ready"; break; fi
    i=$((i + 1)); sleep 0.2
done
cat /tmp/xvfb.log || true
exec python3 -u /app/server.py
