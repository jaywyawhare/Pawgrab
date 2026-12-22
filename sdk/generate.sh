#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."

OUT="sdk/openapi.json"
echo ">> dumping OpenAPI schema -> $OUT"
python3 -m pawgrab.openapi > "$OUT"

GENERATOR_AND_DIR=(
  "python:sdk/python"
  "typescript-fetch:sdk/typescript"
  "go:sdk/go"
  "rust:sdk/rust"
  "java:sdk/java"
  "ruby:sdk/ruby"
  "php:sdk/php"
  "csharp:sdk/dotnet"
  "elixir:sdk/elixir"
)

for entry in "${GENERATOR_AND_DIR[@]}"; do
  gen="${entry%%:*}"
  dir="${entry##*:}"
  echo ">> generating $gen -> $dir"
  openapi-generator-cli generate \
    -i "$OUT" \
    -g "$gen" \
    -o "$dir/generated" \
    --additional-properties=packageName=pawgrab,projectName=pawgrab,invokerPackage=dev.pawgrab
done

echo ">> done. Generated clients are in sdk/<language>/generated."
