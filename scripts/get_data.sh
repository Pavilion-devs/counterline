#!/bin/bash
# Download CUAD (CC BY 4.0, TheAtticusProject/cuad) into data/raw/.
# The dataset is NOT committed (see .gitignore).
set -euo pipefail
cd "$(dirname "$0")/.."

URL="https://github.com/TheAtticusProject/cuad/raw/main/data.zip"
DEST="data/raw"

mkdir -p "$DEST"
if [ -f "$DEST/test.json" ]; then
  echo "CUAD already present ($DEST/test.json) — delete it to re-download."
  exit 0
fi

echo "Downloading $URL ..."
curl -fL --retry 3 -o "$DEST/data.zip" "$URL"

echo "Unzipping ..."
unzip -o "$DEST/data.zip" -d "$DEST" > /dev/null
rm "$DEST/data.zip"

echo "Extracted files (sanity check: expect test.json and CUAD_v1/CUAD_v1.json):"
find "$DEST" -name "*.json" -o -name "*.csv" | head -20
