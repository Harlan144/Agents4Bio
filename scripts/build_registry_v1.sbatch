#!/bin/bash
#SBATCH -J a4b_registry_v1
#SBATCH -p short
#SBATCH -c 1
#SBATCH -t 00:30:00
#SBATCH --mem=4G
#SBATCH -o logs/%x_%j.out
# Memory: the full build peaked at ~2.9 GB, so 4G is ~1.3 times that, rounded up.
# Usage, from the repo root: A4B_PYTHON=/path/to/python sbatch scripts/build_registry_v1.sbatch /path/to/registry_sources
# Set A4B_PYTHON to the Python executable that has the project dependencies installed.
set -euo pipefail
SOURCES_DIR="$1"
PY="${A4B_PYTHON:?Set A4B_PYTHON to the python executable}"
/usr/bin/time -v "$PY" scripts/build_registry_v1.py build --sources-dir "$SOURCES_DIR"
if [ -e registry/registry_v1_taxonomy.jsonl.gz ]; then
  if [ ! -e "$SOURCES_DIR/registry_v1_taxonomy.jsonl.gz" ]; then
    mv registry/registry_v1_taxonomy.jsonl.gz "$SOURCES_DIR/registry_v1_taxonomy.jsonl.gz"
  else
    cmp -s registry/registry_v1_taxonomy.jsonl.gz "$SOURCES_DIR/registry_v1_taxonomy.jsonl.gz"
    rm registry/registry_v1_taxonomy.jsonl.gz
  fi
fi
PYTHONPATH=src /usr/bin/time -v "$PY" -c "from a4b.registry import Registry; r = Registry.load(); print(len(r.terms), 'terms indexed')"
