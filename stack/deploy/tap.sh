# Sourced by the job scripts and start.sh: the interlock board, as two nodes reach it through a tap device each.
# The board's port 0 is the client side, where the frontend runs; port 1 the server side, where compute runs.
# Every frame carries the board's fixed MAC pair of its direction (fabric_bridge's MAC_CLIENT and MAC_SERVER).
# One process per node may attach the tap (a second one gets EBUSY).
#
# The cabling is the site's (dirs.sh, the site file): TAP_CLIENT_NODE, whose tap reaches board port 0,
# TAP_SERVER_NODE, whose tap reaches port 1, and TAP_DEV, the tap device. To check which side a node is on: the
# client side receives the syncs with DIR 0x0000 and the certificates (the frontend's /health counts
# certificates, timing-send.sbatch reports them); the server side receives syncs with DIR 0xffff and no
# certificates.
#
# Sets TAP_SIDE (client, server, or empty on any other node) and TAP, the --interlock spec of this node's side,
# and the settings of the image on the board, which every side and the verifier must use alike (IL_BOARD holds
# them as flags for frontend and compute, all but MAC_KEY: the verifier's alone, exchange.sh writes it to mac.key).
# Each variable set before sourcing overrides.
: "${TAP_CLIENT_NODE:?tap.sh: no TAP_CLIENT_NODE, the node at port 0 of the board (the site file)}"
: "${TAP_SERVER_NODE:?tap.sh: no TAP_SERVER_NODE, the node at port 1 of the board (the site file)}"
: "${TAP_DEV:?tap.sh: no TAP_DEV, the tap device (the site file)}"
TAP_MAC_CLIENT="${TAP_MAC_CLIENT:-02:00:00:00:00:01}"
TAP_MAC_SERVER="${TAP_MAC_SERVER:-02:00:00:00:00:02}"
case "$(hostname -s)" in
  "$TAP_CLIENT_NODE") TAP_SIDE=client; TAP="tap:$TAP_DEV,dst=$TAP_MAC_SERVER,src=$TAP_MAC_CLIENT" ;;
  "$TAP_SERVER_NODE") TAP_SIDE=server; TAP="tap:$TAP_DEV,dst=$TAP_MAC_CLIENT,src=$TAP_MAC_SERVER" ;;
  *)                  TAP_SIDE=;       TAP= ;;
esac
BUCKET_MS="${BUCKET_MS:-1}"
BKT_NUM="${BKT_NUM:-1000}"
NUM_SLOT="${NUM_SLOT:-64}"
DEVICE="${DEVICE:-66}"                  # the image's device id, 0x42
DELTA_UNIT="${DELTA_UNIT:-1.25e-8}"     # the image's timer unit, the unit of a sync's DELTA (seconds)
MAC_KEY="${MAC_KEY:-$(printf '%064x' 99)}"   # the image's MAC key: the key fabric_bridge.sv gives the certificate builder
IL_BOARD="--bucket-ms $BUCKET_MS --bkt-num $BKT_NUM --num-slot $NUM_SLOT --device $DEVICE --delta-unit $DELTA_UNIT"
