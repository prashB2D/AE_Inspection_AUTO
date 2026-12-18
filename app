#!/bin/zsh
# Usage: ./app   (opens the search-and-compare page in your browser)
cd "${0:A:h}" && exec .venv/bin/python -m ae_compare.app "$@"
