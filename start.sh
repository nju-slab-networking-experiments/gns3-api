#!/bin/sh
set -eu
root=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
runtime="$root/runtime/python/bin/python3.13"
if [ ! -x "$runtime" ]; then
    echo 'Missing runtime. Extract the complete course package for this OS and CPU before starting.' >&2
    exit 1
fi
exec "$runtime" -I -S -B -X utf8 "$root/launch.py" "$@"
