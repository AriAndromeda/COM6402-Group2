#!/usr/bin/env bash
# Start both Flask API and Django dashboard.
# Usage: ./start.sh
#
# If port 5000 is already in use by another app, Flask will start on port 5001 instead.

set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

# Activate virtual environment if it exists.
if [ -f "$SCRIPT_DIR/.env/bin/activate" ]; then
    echo "Activating virtual environment..."
    source "$SCRIPT_DIR/.env/bin/activate"
else
    echo "Warning: .env not found — using system Python."
fi

FLASK_PORT=5000
DJANGO_API_URL="http://127.0.0.1:5000/api"
FLASK_PID=""
DJANGO_PID=""

# Check if our Flask API is already running (expects JSON health response).
HEALTH_CHECK=$(curl -s -o /dev/null -w "%{http_code}" http://127.0.0.1:5000/api/health 2>/dev/null || echo "000")

if [ "$HEALTH_CHECK" = "200" ]; then
    echo "Flask API is already running on port 5000 — skipping."
else
    echo "Starting Flask API on port 5000..."
    PORT=5000 python app.py > /tmp/flask.log 2>&1 &
    FLASK_PID=$!

    for i in $(seq 1 10); do
        HC=$(curl -s -o /dev/null -w "%{http_code}" http://127.0.0.1:5000/api/health 2>/dev/null || echo "000")
        if [ "$HC" = "200" ]; then
            echo "Flask API is ready."
            break
        fi
        sleep 0.5
    done

    HC=$(curl -s -o /dev/null -w "%{http_code}" http://127.0.0.1:5000/api/health 2>/dev/null || echo "000")
    if [ "$HC" != "200" ]; then
        echo "Port 5000 unavailable — starting Flask on port 5001..."
        FLASK_PORT=5001
        DJANGO_API_URL="http://127.0.0.1:5001/api"

        # Kill the failed Flask process (only the one we started).
        kill "$FLASK_PID" 2>/dev/null || true
        wait "$FLASK_PID" 2>/dev/null || true
        sleep 0.5

        PORT=5001 python app.py > /tmp/flask.log 2>&1 &
        FLASK_PID=$!

        for i in $(seq 1 10); do
            HC=$(curl -s -o /dev/null -w "%{http_code}" http://127.0.0.1:5001/api/health 2>/dev/null || echo "000")
            if [ "$HC" = "200" ]; then
                echo "Flask API is ready on port $FLASK_PORT."
                break
            fi
            sleep 0.5
        done

        HC=$(curl -s -o /dev/null -w "%{http_code}" http://127.0.0.1:5001/api/health 2>/dev/null || echo "000")
        if [ "$HC" != "200" ]; then
            echo "Error: Could not start Flask API on port $FLASK_PORT."
            exit 1
        fi
    fi
fi

echo "Upgrading Flask SQLite schema (init-db)..."
PORT="$FLASK_PORT" python -m flask --app app init-db 2>&1 | grep -v "^$" || true

echo "Applying Django migrations..."
DJANGO_FLASK_API_URL="$DJANGO_API_URL" python manage.py migrate --noinput 2>&1 | grep -v "^$" || true

if [ -z "${HEATSHIELD_API_TOKEN_SIDNEY:-}" ] && [ -z "${HEATSHIELD_SKIP_STAFF_HINT:-}" ]; then
    echo "Hint: staff dashboard needs HEATSHIELD_API_TOKEN_<USERNAME> matching a Flask staff token."
    echo "      Example: export HEATSHIELD_API_TOKEN_SIDNEY=... after provision_staff('sidney', ...)"
fi

echo "Starting Django dashboard on port 8000..."
DJANGO_FLASK_API_URL="$DJANGO_API_URL" python manage.py runserver 8000 &
DJANGO_PID=$!

# Kill only the processes this script started (tracked by PID).
cleanup() {
    echo ""
    echo "Shutting down servers..."
    if [ -n "$FLASK_PID" ]; then
        kill "$FLASK_PID" 2>/dev/null || true
        wait "$FLASK_PID" 2>/dev/null || true
    fi
    if [ -n "$DJANGO_PID" ]; then
        kill "$DJANGO_PID" 2>/dev/null || true
        wait "$DJANGO_PID" 2>/dev/null || true
    fi
    echo "Done."
}
trap cleanup INT TERM

echo ""
echo "Services running:"
echo "  Flask API   → http://127.0.0.1:$FLASK_PORT"
echo "  Django      → http://127.0.0.1:8000"
echo "Press Ctrl+C to stop."

# Keep script alive so Ctrl+C triggers cleanup.
wait "$DJANGO_PID" 2>/dev/null || true
cleanup
