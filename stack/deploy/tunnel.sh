#!/usr/bin/env bash
# An SSH tunnel between a port here and a port on the ingress box's loopback.
#
#   tunnel.sh <user@ingress-host> <ingress-port> <host:port> [-R|-L]
#
# -R (default): the box listens on its port and what connects there reaches
# host:port here. The frontend's HTTP port, which the reverse proxy on the box
# forwards to; the engine's port (eng.sbatch).
# -L: host:port here listens and what connects there reaches the box's port.
# How a compute node elsewhere reaches the engine's port (eng.sbatch).
#
# Reconnects forever; run it in the background from the job so the tunnel
# lives and dies with it (ending this script ends its ssh). The key
# $IL_TUNNEL_KEY (default ~/.ssh/iltunnel) is authorized on the box with
# restrict,port-forwarding and the one forward it may make: permitlisten for
# -R, permitopen for -L.
set -u
target=$1; rport=$2; local=$3
key=${IL_TUNNEL_KEY:-$HOME/.ssh/iltunnel}
case "${4:--R}" in
    -R) forward="-R 127.0.0.1:$rport:$local" ;;
    -L) forward="-L $local:127.0.0.1:$rport" ;;
    *)  echo "tunnel: -R or -L, not $4" >&2; exit 2 ;;
esac
pid=
trap '[ -n "$pid" ] && kill "$pid" 2>/dev/null; exit 0' INT TERM
while true; do
    ssh -N -i "$key" -o BatchMode=yes -o ExitOnForwardFailure=yes \
        -o ServerAliveInterval=15 -o ServerAliveCountMax=3 \
        $forward "$target" &
    pid=$!
    wait "$pid"
    echo "tunnel: ssh exited ($?), reconnecting in 5 s" >&2
    sleep 5 &
    wait $!
done
