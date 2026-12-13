#!/bin/bash
# API watchdog — keeps uvicorn alive and auto-restarts it when unresponsive.
# Run this instead of uvicorn directly.

BACKEND_DIR="$(cd "$(dirname "$0")" && pwd)"
VENV="$BACKEND_DIR/venv/bin"
PORT=5001
HEALTH_URL="http://localhost:$PORT/api/v1/setup/status"
LOG_FILE="/tmp/uvicorn.log"
CHECK_INTERVAL=20   # seconds between health checks
FAIL_THRESHOLD=3    # consecutive failures before restart

cd "$BACKEND_DIR"

start_uvicorn() {
    # Kill any process on the port that is NOT already our uvicorn PID
    for pid in $(lsof -ti :$PORT 2>/dev/null); do
        if [ "$pid" != "$UVICORN_PID" ]; then
            kill -9 "$pid" 2>/dev/null || true
        fi
    done
    sleep 1
    "$VENV/uvicorn" app.main:app --port $PORT --reload --reload-dir app --timeout-graceful-shutdown 5 \
        >> "$LOG_FILE" 2>&1 &
    UVICORN_PID=$!
    echo "[watchdog] Started uvicorn PID=$UVICORN_PID"
}

echo "[watchdog] Starting API watchdog (port $PORT, check every ${CHECK_INTERVAL}s)"
start_uvicorn
sleep 5  # give initial startup time

FAIL_COUNT=0

while true; do
    sleep $CHECK_INTERVAL

    # Check if uvicorn process is still alive
    if ! kill -0 $UVICORN_PID 2>/dev/null; then
        echo "[watchdog] uvicorn process died — restarting..."
        start_uvicorn
        sleep 5
        FAIL_COUNT=0
        continue
    fi

    # Check health endpoint
    STATUS=$(curl -s --max-time 5 "$HEALTH_URL" 2>/dev/null)
    if echo "$STATUS" | grep -q "completed"; then
        FAIL_COUNT=0
    else
        FAIL_COUNT=$((FAIL_COUNT + 1))
        echo "[watchdog] Health check failed ($FAIL_COUNT/$FAIL_THRESHOLD): $STATUS"

        if [ $FAIL_COUNT -ge $FAIL_THRESHOLD ]; then
            echo "[watchdog] Threshold reached — killing stuck uvicorn and restarting..."
            kill -9 $UVICORN_PID 2>/dev/null || true
            start_uvicorn
            sleep 5
            FAIL_COUNT=0
        fi
    fi
done
