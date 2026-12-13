#!/usr/bin/env bash
# Check the Chart.js Subresource Integrity hash in the dashboard.
#
# The dashboard loads Chart.js from jsDelivr with an integrity hash and nothing is committed.
# This script downloads the same version from the npm registry and fails if the hash in the page
# is not the sha384 of dist/chart.umd.min.js in that package.
#
# Usage: status/check_chartjs_sri.sh [path/to/index.html]   (default: status/index.html)
set -euo pipefail

html=${1:-status/index.html}

version=$(grep -o 'chart\.js@[0-9][0-9.]*' "$html" | head -n 1 | cut -d@ -f2 || true)
want=$(grep -o 'integrity="sha384-[^"]*"' "$html" | head -n 1 | cut -d'"' -f2 || true)
if [ -z "$version" ] || [ -z "$want" ]; then
    echo "Could not find the Chart.js version and the integrity hash in $html" >&2
    exit 1
fi

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
(cd "$tmp" && npm pack "chart.js@$version" --silent >/dev/null && tar -xzf "chart.js-$version.tgz")
got=sha384-$(openssl dgst -sha384 -binary "$tmp/package/dist/chart.umd.min.js" | openssl base64 -A)

echo "page:    $want"
echo "package: $got (chart.js@$version)"
if [ "$got" != "$want" ]; then
    echo "The integrity hash in $html does not match chart.js@$version" >&2
    exit 1
fi
