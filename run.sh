#!/bin/sh
# Start the API so phones on the same network can reach it, and print the address to use.
cd "$(dirname "$0")" || exit 1
PORT="${PORT:-8000}"

# Set up (or repair) the Python environment, e.g. on first run or after moving this folder.
if ! .venv/bin/python -c "import fastapi, uvicorn, dotenv" >/dev/null 2>&1; then
  echo "Setting up the Python environment..."
  rm -rf .venv
  uv venv --python 3.12 .venv -q && uv pip install --python .venv/bin/python -q -r requirements.txt || {
    echo "Setup failed. Install uv (https://docs.astral.sh/uv/) and try again."; exit 1; }
fi

if [ ! -f .env ]; then
  echo "No .env file yet. Copy .env.example to .env and set SANDBOX_API_TOKEN."; exit 1
fi

IP=$(ipconfig getifaddr en0 2>/dev/null || ipconfig getifaddr en1 2>/dev/null || hostname -I 2>/dev/null | awk '{print $1}')
echo "On your phone (same Wi-Fi or hotspot), open:  http://${IP:-THIS-COMPUTER-IP}:${PORT}/docs"
echo "Press Ctrl+C to stop."
echo

# caffeinate keeps a Mac awake while the server runs; elsewhere it's skipped.
if command -v caffeinate >/dev/null 2>&1; then
  exec caffeinate -i .venv/bin/python -m uvicorn app.main:app --host 0.0.0.0 --port "$PORT"
else
  exec .venv/bin/python -m uvicorn app.main:app --host 0.0.0.0 --port "$PORT"
fi
