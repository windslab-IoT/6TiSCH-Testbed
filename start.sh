#!/bin/bash
set -e

cd central

# Use PORT from environment (provided by Render), default to 8080
export TISCHLAB_PORT=${PORT:-8080}
export TISCHLAB_HOST="0.0.0.0"
export TISCHLAB_DATA_DIR=${TISCHLAB_DATA_DIR:-/tmp/tischlab}
export TISCHLAB_ADMIN_PASSWORD=${TISCHLAB_ADMIN_PASSWORD:-admin-demo-pw}
export TISCHLAB_REGISTRATION_OPEN="true"

# Create data directory
mkdir -p "$TISCHLAB_DATA_DIR"

python -m tischlab_central serve
