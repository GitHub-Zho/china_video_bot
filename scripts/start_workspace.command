#!/bin/zsh
set -e
REPO_DIR="${0:A:h:h}"
cd "$REPO_DIR"
if [[ ! -x .venv/bin/python ]]; then
  echo 'Create the project environment: python3 -m venv .venv; .venv/bin/python -m pip install -r requirements.txt'
  exit 1
fi
.venv/bin/python scripts/check_environment.py --mode workspace
exec .venv/bin/python -m workspace.app "$@"
