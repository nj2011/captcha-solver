#!/bin/sh
set -e
export SOLVER_LISTEN="0.0.0.0:${PORT:-10000}"
echo "starting captcha-solver on $SOLVER_LISTEN"

# Start Xvfb directly: xvfb-run hangs waiting for its ready signal when
# PID 1 / in restricted containers (Render). Poll for the socket instead.
Xvfb :99 -screen 0 1280x800x24 > /tmp/xvfb.log 2>&1 &
export DISPLAY=:99
i=0
while [ $i -lt 100 ]; do
    if [ -e /tmp/.X11-unix/X99 ]; then
        echo "Xvfb ready"
        break
    fi
    i=$((i + 1))
    sleep 0.2
done
cat /tmp/xvfb.log || true

echo "exec python solver (SOLVER_LISTEN=$SOLVER_LISTEN)..."
exec python3 -u /app/solver.py
