#!/usr/bin/env bash

if command -v brew >/dev/null 2>&1; then
    FFMPEG_PREFIX="$(brew --prefix ffmpeg-full 2>/dev/null)"

    if [ -n "$FFMPEG_PREFIX" ] && [ -d "$FFMPEG_PREFIX/bin" ]; then
        export PATH="$FFMPEG_PREFIX/bin:$PATH"
    fi
fi

export PROJECT_ROOT=$( cd "$(dirname "$0")/.." ; pwd -P )
cd "$PROJECT_ROOT"

. venv/bin/activate

pip install -e '.[dev]'
python -m pytest