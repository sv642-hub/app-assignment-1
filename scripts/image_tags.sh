#!/usr/bin/env bash
# Print the image tags to publish, one per line.
#
# Usage: image_tags.sh <ref_type> <ref_name> <sha> [pyproject.toml]
#
# Every push gets the commit sha. A tag named exactly vX.Y.Z also gets X.Y.Z,
# but only when it matches the version in pyproject.toml; a mismatched release
# tag fails with no output so nothing is published. Any other tag or branch
# gets the sha only.
set -euo pipefail

ref_type="${1:?ref type}"
ref_name="${2:?ref name}"
sha="${3:?commit sha}"
pyproject="${4:-pyproject.toml}"

echo "${sha}"

if [ "${ref_type}" = "tag" ] && [[ "${ref_name}" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  declared="$(python3 -c 'import sys, tomllib; print(tomllib.load(open(sys.argv[1], "rb"))["project"]["version"])' "${pyproject}")"
  if [ "${ref_name#v}" != "${declared}" ]; then
    echo "release tag ${ref_name} does not match pyproject.toml version ${declared}" >&2
    exit 1
  fi
  echo "${declared}"
fi
