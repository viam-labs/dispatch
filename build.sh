#!/bin/sh

cd `dirname $0`

VENV_NAME="venv"
PYTHON="$VENV_NAME/bin/python"

# pyinstaller persists in the cached venv; wheelhouse first, PyPI fallback (see setup.sh).
if ! "$PYTHON" -c "import PyInstaller" 2>/dev/null; then
    echo "Installing pyinstaller..."
    "$PYTHON" -m pip install --no-index pyinstaller -q 2>/dev/null || "$PYTHON" -m pip install pyinstaller -q || exit 1
else
    echo "pyinstaller already present — skipping install."
fi

# Stamp the build for the status reply: UTC build time, commit, and the
# release tag when git can see it.
TAG=$(git describe --tags --exact-match 2>/dev/null || true)
COMMIT=$(git rev-parse --short HEAD 2>/dev/null || true)
printf '{"version": "%s", "commit": "%s", "built_at": "%s"}\n' "$TAG" "$COMMIT" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
    > src/dispatch/build_info.json
echo "Build stamp: $(cat src/dispatch/build_info.json)"

# onedir skips onefile's compressed PKG archive; tar -czf below is the sole compressor.
"$PYTHON" -m PyInstaller --onedir --noconfirm --collect-all viam \
    --add-data "src/dispatch/build_info.json:dispatch" --paths src src/main.py
echo "PyInstaller output size: $(du -sh dist/main | cut -f1)"

tar -czf dist/archive.tar.gz meta.json ./dist/main
echo "Archive size: $(du -h dist/archive.tar.gz | cut -f1)"
