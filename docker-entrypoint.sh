#!/bin/sh
set -e
export SOLVER_LISTEN="0.0.0.0:${PORT:-8192}"
echo "starting captcha-solver on $SOLVER_LISTEN (xvfb + patchright chromium)"
exec xvfb-run -a -s "-screen 0 1280x800x24" python3 /app/solver.py
