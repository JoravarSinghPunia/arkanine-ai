#!/bin/sh
# Runs inside the air-gap box, which has no network: install the Offline bundle in /bundle with
# the public key in /keys/allowed_signers, then run the API suite in /suite against it.
set -eu

fail() {
	echo "airgap-test: $*" >&2
	exit 1
}

egress_log=/var/log/egress.log
: >"$egress_log"

# The box has no network. Give it a default route and a DNS server on a dummy interface that
# leads nowhere, so any attempt to reach outside sends a packet there and is caught. The
# addresses are reserved for documentation, so they can't be anything real.
ip link add egress type dummy
ip address add 192.0.2.1/24 dev egress
ip -6 address add 2001:db8::1/64 dev egress nodad
ip link set egress up
ip route add default via 192.0.2.254 dev egress
ip -6 route add default via 2001:db8::fffe dev egress
echo "nameserver 198.51.100.53" >/etc/resolv.conf
# IPv6 neighbour discovery the kernel does by itself on any interface is not an attempt.
tcpdump -i egress -nn -l 'not (icmp6 and dst net ff02::/16)' >"$egress_log" \
	2>/var/log/tcpdump.log &
tcpdump_pid=$!
sleep 1
kill -0 $tcpdump_pid 2>/dev/null || fail "could not watch for outbound traffic:
$(cat /var/log/tcpdump.log)"

echo "Starting a Docker daemon with no images"
DOCKER_TLS_CERTDIR="" dockerd-entrypoint.sh dockerd >/var/log/dockerd.log 2>&1 &
tries=0
until docker info >/dev/null 2>&1; do
	tries=$((tries + 1))
	[ $tries -lt 60 ] || fail "the Docker daemon didn't start:
$(tail -n 20 /var/log/dockerd.log)"
	sleep 1
done

seen=0
# Sets packets to the outbound packets captured since the last call.
new_packets() {
	sleep 2
	kill -0 $tcpdump_pid 2>/dev/null || fail "stopped watching for outbound traffic:
$(cat /var/log/tcpdump.log)"
	total=$(wc -l <"$egress_log")
	packets=$(tail -n +$((seen + 1)) "$egress_log" | head -n $((total - seen)))
	seen=$total
}

nothing_left() {
	[ -z "$1" ] || fail "outbound traffic $2 (zero phone-home, ADR 0003):
$(echo "$1" | head -n 50)"
}

export ARKANINE_HOME=/root/arkanine
sh /bundle/install.sh --signers /keys/allowed_signers /bundle
new_packets
nothing_left "$packets" "while installing or starting"

# Prove the capture works: a lookup and a direct connection from the stack's network must show.
. /bundle/bundle.env
echo "Checking that outbound traffic is caught"
docker run --rm --network arkanine_default --entrypoint python "arkanine/api:$ARKANINE_VERSION" \
	-c "
import socket
for address in [('canary.arkanine.invalid', 443), ('203.0.113.1', 443)]:
    try:
        socket.create_connection(address, timeout=3).close()
    except OSError:
        pass
" || fail "could not run the canary"
new_packets
echo "$packets" | grep -q 'canary\.arkanine\.invalid' &&
	echo "$packets" | grep -q '> 203\.0\.113\.1\.443:' ||
	fail "the canary's lookup and connection weren't caught, so a pass would prove nothing:
$packets"
# Anything else the stack sent meanwhile still counts.
nothing_left "$(echo "$packets" |
	grep -v -e 'canary\.arkanine\.invalid' -e '> 203\.0\.113\.1\.443:')" "after starting"

admin_password=$(sed -n 's/^ARKANINE_ADMIN_PASSWORD=//p' "$ARKANINE_HOME/.env")
echo "Running the API suite"
status=0
ARKANINE_API_URL=http://localhost:8000 \
	ARKANINE_FAKE_INFERENCE_URL=http://localhost:8080 \
	ARKANINE_ADMIN_PASSWORD=$admin_password \
	PYTHONDONTWRITEBYTECODE=1 \
	/opt/suite/bin/python -m pytest -p no:cacheprovider --rootdir /suite /suite/tests/api ||
	status=$?
new_packets
nothing_left "$packets" "while the API suite ran"
[ $status -eq 0 ] || fail "the API suite failed with networking disabled"
echo "Passed: the API suite passes with networking disabled, and nothing left the box."
