#!/bin/bash
set -e

cd central

# Use PORT from environment (provided by Render), default to 8080
export TISCHLAB_PORT=${PORT:-8080}
export TISCHLAB_HOST="0.0.0.0"

python -m tischlab_central serve
