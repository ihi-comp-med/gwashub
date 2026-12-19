#!/usr/bin/env bash
# Draw the posters: each page here to a 3840 x 2160 PNG in docs/images. Needs Google Chrome (or CHROME=<path>) and, for
# the Inter typeface, a connection.    ./docs/posters/render.sh
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
chrome=${CHROME:-/Applications/Google Chrome.app/Contents/MacOS/Google Chrome}
for page in how-it-works stack; do
  profile=$(mktemp -d)
  "$chrome" --headless=new --user-data-dir="$profile" --no-first-run --hide-scrollbars --force-device-scale-factor=2 --window-size=1920,1080 \
    --virtual-time-budget=8000 --screenshot="$here/../images/GWASHub-$page.png" "file://$here/$page.html" 2>/dev/null
  rm -rf "$profile"
  echo "docs/images/GWASHub-$page.png"
done
