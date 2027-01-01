#!/usr/bin/env bash
# Fail unless an MSI really contains the given file: an empty package once built "successfully".
# Usage: check-msi.sh <file.msi> <file name that must be inside>
set -euo pipefail
msi=$1 want=$2
out=$(mktemp -d)
wix msi decompile -acceptEula wix7 "$msi" -o "$out/decompiled.wxs"
count=$(grep -o '<File ' "$out/decompiled.wxs" | wc -l | tr -d ' ')
echo "$msi: $count files"
grep -q "$want" "$out/decompiled.wxs" || { echo "::error::$msi doesn't contain $want"; exit 1; }
[ "$count" -ge 2 ] || { echo "::error::$msi contains only $count files"; exit 1; }
