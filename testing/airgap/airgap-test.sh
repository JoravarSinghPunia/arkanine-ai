#!/bin/sh
# make airgap-test: build a test-tier Offline bundle, install it in a box with networking
# disabled, and run the API suite there. See docs/bundle.md.
set -eu

root=$(cd "$(dirname "$0")/../.." && pwd)
python=${PYTHON:-python3}
version=0.0.0-airgap
principal=release@arkanine
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

# A throwaway signing key: the release key never leaves the machine that builds releases.
ssh-keygen -q -t ed25519 -N "" -C "$principal" -f "$work/key"
echo "$principal namespaces=\"arkanine-bundle\" $(cut -d ' ' -f 1,2 "$work/key.pub")" \
	>"$work/allowed_signers"

"$python" "$root/bundle/build.py" --tier test --version "$version" --signing-key "$work/key" \
	--allowed-signers "$work/allowed_signers" --out "$work"
tar -xf "$work/arkanine-$version-test.tar" -C "$work"

echo "Building the air-gap box"
docker build -q -t arkanine/airgap-test "$root/testing/airgap" >/dev/null

echo "Installing and testing with networking disabled"
docker run --rm --privileged --network none \
	-v "$work/arkanine-$version-test:/bundle:ro" \
	-v "$work/allowed_signers:/keys/allowed_signers:ro" \
	-v "$root/tests/api:/suite/tests/api:ro" \
	arkanine/airgap-test
