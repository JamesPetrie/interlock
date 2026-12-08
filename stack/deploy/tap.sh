# Sourced by the job scripts and start.sh: the interlock board, as two nodes reach it through a tap device each.
# The board's port 0 is the client side, where the frontend runs; port 1 the server side, where compute runs.
# Every frame carries the board's fixed MAC pair of its direction (fabric_bridge's MAC_CLIENT and MAC_SERVER).
# One process per node may attach the tap (a second one gets EBUSY).
#
# The node table below is the one place that knows the cabling. The cabling was swapped on 2026-12-04. To check
# which side a node is on: the client side receives the syncs with DIR 0x0000 and the certificates (the
# frontend's /health counts certificates, timing-send.sbatch reports them); the server side receives syncs with
# DIR 0xffff and no certificates.
#
# Sets TAP_SIDE (client, server, or empty on any other node) and TAP, the --interlock spec of this node's side,
# and the settings of the image on the board, which every side and the verifier must use alike (IL_BOARD holds
# them as flags for frontend and compute). Each variable set before sourcing overrides.
TAP_CLIENT_NODE="${TAP_CLIENT_NODE:-fpga-net-1}"        # its tap -> board port 0
TAP_SERVER_NODE="${TAP_SERVER_NODE:-fpga-net-2}"        # its tap -> board port 1
TAP_DEV="${TAP_DEV:-fpga0}"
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
IL_BOARD="--bucket-ms $BUCKET_MS --bkt-num $BKT_NUM --num-slot $NUM_SLOT --device $DEVICE --delta-unit $DELTA_UNIT"
