#!/bin/bash
# publishes this project's central code to the running site and restarts it
set -e
SRC="$(cd "$(dirname "$0")" && pwd)/central/tischlab_central/"
sudo rsync -a --exclude '__pycache__' --exclude '*.bak' "$SRC" /opt/tischlab/central/tischlab_central/
sudo systemctl restart tischlab-central
echo "Live site updated. Press Ctrl+Shift+R in the browser."
