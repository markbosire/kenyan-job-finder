#!/bin/sh
# Launch Chrome/Chromium with CDP for Playwright connect_over_cdp.
# Environment overrides:
#   CHROME_CDP_PORT=9222            CDP port
#   CHROME_CDP_PROFILE=/tmp/chrome_cdp_bot   User data dir (required by Chrome 136+)
#   CHROME_CDP_HEADLESS=1           1 = --headless=new, 0 = headed (needs DISPLAY/xvfb)
set -e

PORT="${CHROME_CDP_PORT:-${CDP_PORT:-9222}}"
PROFILE="${CHROME_CDP_PROFILE:-/tmp/chrome_cdp_bot}"
HEADLESS="${CHROME_CDP_HEADLESS:-1}"

for bin in google-chrome google-chrome-stable chromium chromium-browser \
           /usr/bin/google-chrome /usr/bin/google-chrome-stable /snap/bin/chromium; do
    if command -v "$bin" >/dev/null 2>&1 || [ -x "$bin" ]; then
        mkdir -p "$PROFILE"
        echo "Starting $bin with CDP on port $PORT (profile: $PROFILE, headless: $HEADLESS)..." >&2
        set -- "$bin" \
            "--remote-debugging-port=$PORT" \
            "--user-data-dir=$PROFILE" \
            --no-first-run --no-default-browser-check \
            --no-sandbox --disable-dev-shm-usage \
            --disable-blink-features=AutomationControlled \
            --disable-gpu --disable-software-rasterizer \
            --window-size=1366,900 \
            "$@"
        if [ "$HEADLESS" = "1" ]; then
            set -- "$@" --headless=new
        fi
        exec "$@"
    fi
done

echo "ERROR: No Chrome/Chromium binary found. Install Chrome or chromium-browser." >&2
exit 1
