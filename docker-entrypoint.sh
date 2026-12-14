#!/bin/sh
set -e
export DISPLAY=:99
export MALLOC_ARENA_MAX=2
echo "starting recaptcha-solver on port ${PORT:-8866} (extension: $EXTENSION_PATH)"

start_xvfb() {
    rm -f /tmp/.X99-lock
    rm -f /tmp/.X11-unix/X99
    Xvfb :99 -screen 0 1280x800x24 > /tmp/xvfb.log 2>&1 &
    XVFB_PID=$!
    i=0
    while [ $i -lt 50 ]; do
        if [ -e /tmp/.X11-unix/X99 ] && kill -0 "$XVFB_PID" 2>/dev/null; then
            echo "Xvfb ready (pid $XVFB_PID)"
            return 0
        fi
        kill -0 "$XVFB_PID" 2>/dev/null || break
        i=$((i + 1))
        sleep 0.2
    done
    echo "Xvfb failed to start, log:"
    cat /tmp/xvfb.log || true
    kill "$XVFB_PID" 2>/dev/null || true
    return 1
}

start_xvfb || start_xvfb || echo "WARNING: Xvfb not running, server will retry browser launch"
sleep 1
exec python3 -u /app/server.py
