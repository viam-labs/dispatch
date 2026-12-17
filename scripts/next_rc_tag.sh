#!/bin/sh
# Print "tag=vX.Y.Z-rcNNN" for the release candidate of a commit, or nothing when it gets none.
# Usage: scripts/next_rc_tag.sh <commit> [main-ref]
set -eu

commit=$(git rev-parse "$1^{commit}")
main=$(git rev-parse "${2:-origin/main}^{commit}")

# Only the tip of main gets one, so CI finishing late on an older commit cannot publish out of order.
[ "$commit" = "$main" ] || exit 0

# A commit that already carries a release or a candidate gets no second one.
if git tag --points-at "$commit" | grep -Eq '^v?[0-9]+\.[0-9]+\.[0-9]+(-rc[0-9]+)?$'; then
    exit 0
fi

latest=$(git tag --list --sort=-v:refname | grep -E '^v?[0-9]+\.[0-9]+\.[0-9]+$' | head -n1 || true)
latest=${latest:-v0.0.0}
IFS=. read -r major minor patch <<EOF
${latest#v}
EOF
base="v${major}.${minor}.$((patch + 1))"

last=$(git tag --list "${base}-rc*" | sed -n "s/^${base}-rc0*\([0-9][0-9]*\)$/\1/p" | sort -n | tail -n1)

# Zero-padded so candidates sort in order as text: semver puts rc10 before rc9.
printf 'tag=%s-rc%03d\n' "$base" "$((${last:-0} + 1))"
