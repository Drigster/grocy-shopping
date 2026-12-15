#!/bin/sh
# Copy the current command-line scripts and known receipt characters into the app folder.
set -eu
cd "$(dirname "$0")/grocy_shopping/app"
mkdir -p bin
for f in grocy-prices grocy-receipt rimi-receipt; do install -m 755 "$HOME/.local/bin/$f" bin/; done
cp "$HOME/.local/share/rimi-receipt/glyphs.json" glyphs.json
