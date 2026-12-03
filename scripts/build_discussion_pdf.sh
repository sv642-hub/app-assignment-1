#!/usr/bin/env bash
# Build discussion.pdf from docs/DISCUSSION.md to the Canvas rules: Times New
# Roman 12 pt, single-spaced, 1-inch margins, US Letter. Needs pandoc and a
# Chromium or Chrome binary (set CHROME to override). Where Times New Roman is
# not installed, the fallback Liberation Serif has identical metrics.
set -euo pipefail
cd "$(dirname "$0")/.."
CHROME="${CHROME:-$(command -v chromium chromium-browser google-chrome 2>/dev/null | head -1)}"
[ -z "$CHROME" ] && CHROME="$(ls /opt/pw-browsers/chromium-*/chrome-linux*/chrome 2>/dev/null | head -1)"
tmp="$(mktemp -d)"
cat > "$tmp/style.css" <<'CSS'
@page { size: Letter; margin: 1in; }
html { font-family: "Times New Roman", "Liberation Serif", Times, serif; font-size: 12pt; line-height: normal; }
body { margin: 0; text-align: justify; }
h1 { font-size: 14pt; text-align: center; margin: 0 0 4pt; }
h2 { break-after: avoid; font-size: 12pt; margin: 6pt 0 2pt; }
p { margin: 0 0 4pt; }
header { margin: 0; }
table { border-collapse: collapse; width: 100%; font-size: 12pt; margin: 14pt 0 14pt; }
tr { page-break-inside: avoid; }
th, td { vertical-align: top; border-top: 0.5pt solid #000; border-bottom: 0.5pt solid #000; padding: 0 4pt; }
th { text-align: left; }
td { text-align: left; }
CSS
pandoc docs/DISCUSSION.md -s --metadata pagetitle="Smart AI Gateway: Discussion" -c "$tmp/style.css" --embed-resources -o "$tmp/d.html" 2>/dev/null \
  || pandoc docs/DISCUSSION.md -s --self-contained -c "$tmp/style.css" -o "$tmp/d.html"
"$CHROME" --headless --no-sandbox --disable-gpu --no-pdf-header-footer --print-to-pdf=discussion.pdf "file://$tmp/d.html" 2>/dev/null
rm -rf "$tmp"
pdfinfo discussion.pdf | grep -E "Pages|Page size"
