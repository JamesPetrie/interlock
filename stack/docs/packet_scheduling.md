# Packet scheduling: how a packet gets into its bucket

Status: reviewed

The interlock accepts a packet only if the bucket named in its header is the interlock's current bucket when the header is checked. It drops anything else and does not say so. This document describes the sender's side of that rule.

Both nodes are senders, the frontend in the request direction and compute in the response direction. Everything below holds for each, except where a direction is named.

Packet formats are in [verification-protocol.md](../../docs/verification-protocol.md).

## Buckets and slots

- A bucket lasts `--bucket-ms`. In each bucket a direction has `--num-slot` slots. A sender fills slots from 0 upwards, and the interlock takes a direction's packets in increasing slot order only.
- The `dispatcher` stamps bucket and slot into a packet. A built bucket is final: the frontend's log has to hold exactly what the interlock hashes, so a packet is never restamped. A packet that cannot make its bucket is dropped, and its message is sent again.
- So a packet has to arrive inside the bucket it names, path delay included. Early is as fatal as late.
- **Send window.** Within a bucket the sender aims the first packet at `--target` (a fraction of the bucket) and sends nothing that would land in the guard at the bucket's end (`GUARD`). The packets go back to back in between.
- **Packets per bucket.** The dispatcher puts at most `--num-slot` packets into a bucket.

## The bucket clock

`SyncClock` maps the interlock's buckets onto the sender's monotonic clock. It runs in the pacer process.

**The lock.** A sync for bucket `b` names the first slot `s` the interlock accepted in `b` and DELTA, how far into `b` that packet was checked. The sender knows when it sent `(b, s)` and can adjust the pacing if needed.

**The start-up sweep.** The clock finds the path delay by trial and error. It sends from an assumed delay, which starts at zero. Each try that fails raises the assumed delay by one step (a fraction of a bucket), up to a fixed threshold. The first packet accepted in its bucket gives a lock a sample and ends the sweep. Until then the pacer sends only the first packet of each bucket and reports the rest as dropped.

<a id="drift"></a>**Drift.** The two clocks drift apart, so only recent samples count. A lock that got no new sample for a long time is dropped. The sender is then back to the sweep. Under traffic the lock renews every bucket.

## Target and the guard

A bucket has a buffer at each end.

`target` is where the first packet of a bucket is aimed at. A larger `target` leaves fewer packets per bucket.

`guard` is the part at the bucket's end that the pacer sends nothing into. It applies to every packet: one that would land in the guard is dropped before it leaves.

**What the guard does to a late bucket.** A bucket that starts on time ends well before the guard. The guard matters when a bucket starts late, a stall for example, and how much of it goes depends on how late:

- a little late, by less than the room the bucket had left: all of it goes;
- later: the packets that still land before the guard go, the rest are dropped and reported;
- so late that the first packet would land in the guard: the whole bucket is dropped.

## The dispatcher and the pacer process

A node runs two processes, the main process and the pacer process.

The main process does many things, any of which can hold it for a millisecond. The pacer does one, on a core of its own.

The two talk over a socketpair in framed messages, listed in `ilstack/pacer.py`. The main process hands over buckets to send. The pacer reports back the packets it dropped (`D`), the suspects (`S`: packets whose send returned after their bucket closed). It also reads the link: it passes on the packets and certificates that arrive (`R`), and each sync together with the next bucket and its instant (`Y`).

**Building.** Nothing is built before the first sync. From then on the dispatcher builds into the first bucket whose instant lies at least a fixed number of buckets after the moment it picks the bucket. That lead covers the build, the hand-over, and potential preemptions of the build process. It is counted from the next bucket, based on the syncs. Messages are placed first in, first out. A bucket takes further messages until the pick moves past it; a packet handed over too late for its bucket is dropped by the pacer and reported. A response's first packet goes into a bucket after the one of the request packet it references.

**Sending.** The pacer sleeps until `--spin-us` before a bucket's instant, busy-waits for the rest, and hands the bucket's packets to the link back to back. The pacer may also drop packets from a late bucket, see [Target and the guard](#target-and-the-guard). Where a packet lands is counted from the wire time.

Between buckets the pacer does its housekeeping (e.g. taking buckets from the main process) only while the next instant is at least `ROOM` away, and in bounded pieces.

**What the pacer needs, and why.**

| Need | Why |
|---|---|
| A core of its own | Anything else on that core delays a send. |
| Real-time priority | A normal-priority process can be preempted for a scheduler slice, which is most of a bucket. |
| A duty cycle under the kernel's real-time budget | The kernel parks a real-time task that runs through more than its share of each second. |
| No pauses of its own | Python's garbage collector, page faults and heap trimming each pause a process. |
| Housekeeping that cannot run into a send | Taking a backlog of buckets from the main process, or a burst of syncs, can take longer than the gap between two buckets. |
| The next buckets already in hand | A bucket that reaches the pacer after its instant is lost. |

## How a loss is noticed and reissued

The main logs are kept on the frontend side. The compute node only logs responses temporarily for a potential reschedule of dropped packets.

### Request direction

- **The pacer's drop report (`D`).** The packets the pacer dropped instead of sending ([Target and the guard](#target-and-the-guard)).
- **The sync.** It names the first slot the interlock accepted in a bucket, so it shows a bucket in which nothing was accepted and the slots lost before the first accepted one. It does not show a loss after that slot.
- **Suspects (`S`).** Packets that were sent and may or may not have been accepted: the send returned after the bucket closed. A suspect stays in the log until the sync or the audit settles it.
- **The certificate audit.** The frontend compares the log with each certificate. On a mismatch it tries again without a bucket's last suspects until the certificate matches; the suspects left out are lost. An interval that never matches cannot be opened.

A dropped request packet leaves the log, and is sent again under a new ID.

### Response direction

- **Suspects.** Packets that were scheduled and did not reach the frontend. They may or may not have been in the certificate: one never sent or lost before the interlock is not in the certificate, one lost after it is. The packets are flagged as suspects, until a successful audit settles it.
- **The certificate audit.** The frontend compares the log with each certificate. On a mismatch it later retries with a bucket's suspects, their payloads taken from the rescheduled responses, until the certificate matches. The suspects that were needed enter the log. An interval that never matches cannot be opened.
