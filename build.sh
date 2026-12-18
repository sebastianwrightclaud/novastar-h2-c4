#!/usr/bin/env bash
# Build the NovaStar H2 Control4 driver (.c4z) from src/.
#
#   ./build.sh            -> dist/novastar_h2_videowall_beta.c4z  (bench/beta build, the default)
#   ./build.sh release    -> dist/novastar_h2_videowall.c4z       (customer build)
#
# Steps: regenerate www/documentation.html from the Markdown, check driver.xml with xmllint,
# then zip the contents of src/ so driver.xml sits at the archive root. Dotfiles are left out.
# The release file name must never change: Composer identifies drivers by file name.
#
# Needs: bash, python3, zip, xmllint (libxml2-utils).

set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC="$HERE/src"
DIST="$HERE/dist"
MODE="${1:-beta}"

case "$MODE" in
  beta)    OUT_NAME="novastar_h2_videowall_beta.c4z" ;;
  release) OUT_NAME="novastar_h2_videowall.c4z" ;;
  -h|--help)
    sed -n '2,11p' "$0" | sed 's/^# \{0,1\}//'
    exit 0 ;;
  *)
    echo "usage: $0 [beta|release]" >&2
    exit 2 ;;
esac

die() { echo "build.sh: error: $*" >&2; exit 1; }

# Python: the project venv if tests/run.sh created one, otherwise python3 (or $PYTHON).
PYTHON="${PYTHON:-}"
if [ -z "$PYTHON" ]; then
  if [ -x "$HERE/.venv/bin/python" ]; then PYTHON="$HERE/.venv/bin/python"; else PYTHON="python3"; fi
fi
command -v "$PYTHON" >/dev/null 2>&1 || die "python not found ($PYTHON); set PYTHON=/path/to/python"
command -v zip >/dev/null 2>&1 || die "zip not found; install the 'zip' package"
command -v xmllint >/dev/null 2>&1 || die "xmllint not found; install libxml2-utils (Debian/Ubuntu) or libxml2 (macOS/Homebrew)"

# Required driver files. The lib/ modules are checked too, because driver.lua require()s them.
for f in driver.xml driver.lua www/documentation.md www/icons/device_sm.png www/icons/device_lg.png; do
  [ -f "$SRC/$f" ] || die "missing src/$f"
done
for m in util h2proto queue transport presets state; do
  [ -f "$SRC/lib/$m.lua" ] || die "missing src/lib/$m.lua"
done

echo "==> Generating documentation"
"$PYTHON" "$HERE/tools/mkdoc.py" "$SRC/www/documentation.md" "$SRC/www/documentation.html"

echo "==> Checking driver.xml"
xmllint --noout "$SRC/driver.xml"

echo "==> Packaging $OUT_NAME ($MODE)"
mkdir -p "$DIST"
OUT="$DIST/$OUT_NAME"
rm -f "$OUT"
# Zip from inside src/ so paths are relative and driver.xml is at the archive root.
# -X drops OS-specific extra attributes; the excludes drop dotfiles/dot-directories and editor or Python leftovers.
(
  cd "$SRC"
  zip -r -X -q "$OUT" . \
    -x '.*' -x '*/.*' -x '*~' -x '*.bak' -x '*.orig' -x '*.pyc' -x '*/__pycache__/*'
)

# Sanity-check the archive and print its listing.
"$PYTHON" - "$OUT" <<'PY'
import sys, zipfile
path = sys.argv[1]
with zipfile.ZipFile(path) as z:
    names = z.namelist()
    bad = z.testzip()
    if bad:
        sys.exit("build.sh: error: corrupt member %s" % bad)
    if "driver.xml" not in names:
        sys.exit("build.sh: error: driver.xml is not at the archive root")
    dots = [n for n in names if any(part.startswith(".") for part in n.split("/") if part)]
    if dots:
        sys.exit("build.sh: error: dotfiles in archive: %s" % ", ".join(dots))
    total = 0
    print("  %8s  %s" % ("bytes", "name"))
    for info in z.infolist():
        total += info.file_size
        print("  %8d  %s" % (info.file_size, info.filename))
    print("  %8d  %d files" % (total, len(names)))
PY

echo "==> Built $OUT"
