#!/usr/bin/env bash
set -Eeuo pipefail

PACKAGING_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
SPEC_FILE="${PACKAGING_DIR}/../hicast.spec"
RPMBUILD_DIR="${HOME}/rpmbuild"

die() {
    echo "Error: $*" >&2
    exit 1
}

for cmd in rpmbuild tar awk; do
    command -v "$cmd" >/dev/null 2>&1 || die "Required command not found: $cmd"
done

[[ -f "$SPEC_FILE" ]] || die "SPEC file not found: $SPEC_FILE"

PROJECT_CANDIDATE="${PACKAGING_DIR}/.."

if [[ -d "${PROJECT_CANDIDATE}/hicast/hicast" ]]; then
    PROJECT_ROOT="$(cd -- "$PROJECT_CANDIDATE" && pwd)"
elif [[ -d "${PROJECT_CANDIDATE}/../hicast/hicast" ]]; then
    PROJECT_ROOT="$(cd -- "${PROJECT_CANDIDATE}/.." && pwd)"
else
    die "Could not locate the project root containing hicast/hicast."
fi

VERSION="$(awk '$1 == "Version:" { print $2; exit }' "$SPEC_FILE")"
[[ -n "$VERSION" ]] || die "Could not read Version from the SPEC file."

mkdir -p \
    "${RPMBUILD_DIR}/BUILD" \
    "${RPMBUILD_DIR}/BUILDROOT" \
    "${RPMBUILD_DIR}/RPMS" \
    "${RPMBUILD_DIR}/SOURCES" \
    "${RPMBUILD_DIR}/SPECS" \
    "${RPMBUILD_DIR}/SRPMS"

SOURCE_FILE="${RPMBUILD_DIR}/SOURCES/v${VERSION}.tar.gz"

echo "Creating source archive from: ${PROJECT_ROOT}"
tar \
    --directory="$PROJECT_ROOT" \
    --exclude='./.git' \
    --exclude='./.git/*' \
    --transform="s|^\\./|screen-share-${VERSION}/|" \
    -czf "$SOURCE_FILE" \
    .

echo "Building RPM from: ${SPEC_FILE}"
rpmbuild --define "_topdir ${RPMBUILD_DIR}" -ba "$SPEC_FILE"

echo
echo "Build complete. Generated packages:"
find "${RPMBUILD_DIR}/RPMS" "${RPMBUILD_DIR}/SRPMS" \
    -type f \( -name 'hicast-*.rpm' -o -name 'hicast-*.src.rpm' \) \
    -print
