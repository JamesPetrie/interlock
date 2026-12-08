# Stack verifier: what a run checks and what time it covers

Status: generated

The stack's verifier is two commands. `ilstack anchor` ties the interlock's
certificates to real time with anchors, decides which certificates belong to
one stream of the device, and charges the time outside an anchored stream.
`ilstack verify` challenges positions in a period between two anchors. This
document describes what each of them does (`cli.py`, `verifier.py`) and the
reasoning behind the anchors.

It ends where a position has been drawn and opened. What the slot is then
charged, and how its payload is proven, is in
[zkp_draft.md](zkp_draft.md). Terms are defined in
[packets_draft.md](packets_draft.md#terms); certificates and
nonce packets are laid out in
[verification-protocol.md](../../docs/verification-protocol.md#control-packets). What
is not built yet is in
[stack_milestones.md](stack_milestones.md#not-built-yet).

## The verifier

The verifier is two commands. `ilstack anchor` makes the anchors: one a
run, or, as a standing process, one each anchoring interval
(`--anchoring-interval`). `ilstack verify` is run on demand. Both hold
`mac.key`, reach the frontend's verifier endpoints with the API key, and use
one file of the verifier's own, the anchor log (`--anchor-log`): `anchor`
writes it, `verify` only reads it. Both begin by
comparing the verifier's own settings of the interlock (`--num-slot`,
`--bkt-num`, `--bucket-ms`, `--device`) with what the frontend reports, and
stop when they differ.

`ilstack anchor` challenges nothing. For each anchor it:

1. notes a fresh nonce in the anchor log and sends it. The frontend passes
   it to the interlock as a nonce packet at once, and the verifier checks
   the certificate that echoes it: its tag, device and version, the nonce,
   and its interval length against `--bkt-num`;
2. decides whether the anchor continues the stream of the anchor before it
   or begins a new stream, and checks a new stream's start
   ([below](#anchors-where-a-stream-starts-and-ends));
3. writes the anchor to the anchor log, where its place among the anchors
   is its number;
4. prints the time outside an anchored stream with its charge at the link's
   full rate (`--link-mbps`): a stream that ended, a start check that
   failed, or a run that gets no anchor.

As a standing process it makes an anchor at once and then one each
anchoring interval, at fixed instants counted from its start, until it is
stopped. A round that gets no anchor says why and the process goes on. The
anchor log is all that one round hands to the next, so a process started
again goes on from the log.

`ilstack verify` makes no anchor. It challenges an anchored period: the buckets
between two anchors of one stream, from the bucket after the first anchor's
interval to the end of the second's. The two anchors are named by their
numbers (`--between`); without that they are the last two of the anchor
log. It:

1. finds the stream's certificates for the period among those the frontend
   holds;
2. draws `-n` positions, each a bucket and a slot, uniformly from the
   period's buckets and a bucket's slots, whether or not the stream's
   certificate for the bucket is held;
3. fetches an opening for each position whose bucket has a certificate of
   the stream ([The opening](zkp_draft.md#the-opening)) and checks
   each opened packet against the stream's certificate for its bucket. A
   position whose bucket has none is not asked for;
4. prints each slot's charge in bits, a slot without a certificate at the
   most a slot can carry.

A period can be challenged at any time after its second anchor, and by more
than one run. Traffic after the newest anchor is in no period until an
anchor is made after it, and a stream with one anchor has no period yet.

With `--zkp-verify`, `verify` asks for a proof of each challenged response
packet as well. The opening, the charge and the proof flow are in
[zkp_draft.md](zkp_draft.md).

| Choice | Reason | Cost or assumption |
|---|---|---|
| The verifier takes the interlock's settings from its own arguments and checks against nothing the frontend reports. | The interlock is the verifier's device, and its configuration is the verifier's to know. A frontend that reported fewer slots would keep the higher ones out of every draw, and a device ID taken from the prover checks nothing. | The verifier has to be given the four values. The comparison both commands begin with only tells a deployment set up differently before the first challenge. |
| The period of a challenge comes from the verifier's own anchors, not from the certificates the frontend lists. | A frontend that listed only its recent certificates would keep older buckets out of every draw at no charge. | The verifier has to keep the anchor log. Without it the next anchor counts as a stream's first, and the start check applies to everything before it. |
| Anchoring and challenging are separate. `verify` draws from a period between two anchors that the verifier picks from its anchor log. | An anchor ties the stream to time at the moment it is made, so a stream needs its anchors as it runs: before the first request, regularly after that, and close to its end. A challenge can come later, and more than one run can challenge the same period. A period has an anchor at each end, so every bucket in it lies in a stream that was checked before and after it. | The protocol text makes an anchor at every challenge and draws from the last `window` buckets before it. Its challenge window is also how long the prover keeps its log, and here it is only that: how far back a period can still be opened. When to anchor, which periods to challenge and how often are the verifier's policy, and none of it is built: `anchor` makes one anchor a call, `verify` challenges the period it is given, and a period nobody challenges is charged nothing. |
| A nonce is written to the anchor log before it is sent. | The device keeps a nonce it took even when its certificate never reaches the verifier, and later checks have to know that nonce as the verifier's own. | |

## Anchors: where a stream starts and ends

An anchor ties the certificate stream to real time. The certificate that
echoes a nonce was built after the verifier sent the nonce and arrived
before the verifier noted its receipt, so the end of its interval lies
between those two moments on the verifier's clock.

Certificates from before the first anchor have no such tie: the verifier
cannot tell when their buckets happened. The rule is therefore that
**nothing passes the interlock before the first anchor**. Every certificate
from the device's start up to and including the first anchor's must be
empty, and challenges are drawn from the buckets after it.

The verifier checks this with its own key. From the prover it uses only the
certificates the prover holds:

- An empty certificate is determined by what came before it. The stream
  starts at bucket zero, a bucket without packets has a constant digest,
  each certificate carries the tag of the one before it (the field CHAIN,
  zero for the first), and its nonce is the one the device took last (zero
  until the first).
- The verifier walks from bucket zero to the anchor. A certificate the
  prover holds is taken where its CHAIN fits. It has to be empty, and its
  nonce has to be that of the certificate before it or one the verifier
  sent. A certificate the prover does not hold is computed as empty with
  the MAC key.
- The walk has to arrive at CHAIN in the anchor's certificate, and that
  certificate has to be empty as well.
- A packet accepted before the first anchor changes a digest and with it
  every later tag, so the walk does not arrive.

| Choice | Reason | Cost or assumption |
|---|---|---|
| Traffic before the first anchor fails the check. Nothing in it is challenged: the stream's whole time before the anchor is charged at the link's full rate. | Its time is unknown, so no challenge into it could be judged. | The first anchor has to be made before the first request. An idle node meets this without doing anything: it sends no packets of its own, and the interlock drops a nonce packet once it has kept the nonce, so the packet is in no digest. |
| The verifier computes the empty certificates the prover does not hold. | They are determined once the nonce is known. A frontend that started after the device never received them, and the interlock keeps no history to send them again. | One tag per certificate since the device's start. Where the device took a nonce inside a stretch the prover does not hold, the verifier cannot tell in which certificate, and the check fails. |
| The device's start is taken as the start of the stream. | The chain's first link is fixed, so a stream cannot be entered half way. | Assumes a device cannot start a second stream under the same MAC key. The prototype board can (below). |

**Between anchors.** The verifier keeps its anchors in the anchor log, and
`ilstack anchor` compares each new anchor with the one before. The two are
in the same stream when both of these hold:

- the bucket counter has moved forward, at the bucket rate by the
  verifier's clock (`Verifier.counter`). The counter gives the interlock's
  elapsed time between the two anchors exactly. The verifier's own is a
  range, as an anchor's interval ends somewhere between sending the nonce
  and receiving its certificate. The interlock takes a nonce into a
  certificate until that interval's digests are complete, shortly after
  the interval's end, so the range starts that much earlier
  (`NONCE_LAG`). The counter has to fall in the range, widened only by
  the drift allowed between the two clocks (`DRIFT`);
- every CHAIN link between the two certificates of which the prover holds
  both ends is intact (`Verifier.links`).

Otherwise a new stream has begun. The old one has ended (below), and the new
anchor is checked as a stream's first.

`ilstack verify` draws from a period between two anchors of the stream. For
each certificate interval of the period it picks the stream's certificate
out of those the prover holds (`Verifier.coverage`): an anchor's interval
has the anchor's certificate, and for the others it follows CHAIN forward
from the period's first anchor and back from its second. Where missing
certificates cut an interval off from both, a certificate counts only if it
is the single one held for that interval and carries a nonce the verifier
sent in this stream. An
interval without a certificate of the stream stays in the draw: a position
drawn in it has nothing to be opened against and is charged the most its
slot can carry
([A challenge that does not pass](zkp_draft.md#a-challenge-that-does-not-pass)).

Every packet the verifier opens counts only under the stream's certificate
for its bucket: the challenged packet, the packet it references, and the
packets of the two lists that come with a proof
([zkp_draft.md](zkp_draft.md#the-packet-lists)). A referenced packet can lie
before the period. The verifier then finds the stream's certificate for its
interval the same way, by CHAIN between the two anchors of the stream around
it (`StreamCertificates`). A reference into an interval without a
certificate of the stream fails the challenge, and so does one to a bucket
at or before the stream's first anchor.

| Choice | Reason | Cost or assumption |
|---|---|---|
| A link is checked only where the prover holds both of its ends. | A missing certificate does not by itself end the stream: its interval stays in the draw. | Across a gap the stream is known by the bucket counter and the nonce alone. On the prototype board neither is proof (below). |
| The bucket counter may differ from the verifier's clock by the anchors' own reply times, `NONCE_LAG` and `DRIFT`, nothing more. | On the prototype board the counter alone shows a device that was restarted and led through its old stream again (below). Any wider tolerance is that much traffic replaced unseen. | A verifier whose clock steps, or runs off by more than `DRIFT`, takes a continuing stream for a new one, which then fails the start check. `DRIFT` is set well above the rate difference measured on the cluster (`stack_measurements.md`, Timing). |
| An anchor's reply time is allowed for, not charged. | An anchor cannot be exact. The certificate goes out when its interval ends, and the nonce and the certificate each take a trip and some processing. Charged at the link's full rate, every anchor would carry up to a certificate interval's worth. | The allowance is each anchor's own measured reply time, capped only by how long `anchor` waits for the reply (`--http-timeout`). A prover that answers slowly widens the range by its delay: on the prototype board that can hide a restart of a stream younger than the delay, on a device that closes restarts (below) it buys nothing. When a stream ends, the reply times lie inside the span that is charged. |

**A device that starts again.** A second stream under the same key would
hide the traffic of the first: serve it, restart the device, and let the
verifier anchor on a new, empty stream. Either of two properties of the
device closes this:

- **The key does not survive a restart** (held in flip-flops, say). A
  restarted device certifies nothing until the verifier has set it up again
  with a new key. This is the protocol text's choice (key and bucket counter
  share one volatile domain) and the paper's ("The key k is held only in
  volatile memory, so a reset erases it, and the certifier cannot issue
  further certificates").
- **A session counter in non-volatile memory** that enters every
  certificate. The certificates of two sessions then differ even when they
  are empty, the verifier sees at its next anchor which session it is in,
  and it knows when more sessions were used than it was shown.

The prototype board has neither. Its MAC key is part of the image, and a
restart begins a new stream from bucket zero. The new stream can repeat the
old one up to its first anchor, tag for tag: the same empty buckets, and the
same nonce sent again at the same bucket. CHAIN and the nonce therefore do
not tell the two apart. The bucket counter does: after a restart it is
behind the verifier's clock by the age the stream had reached, and the
verifier sees that at its next anchor when the lag is larger than what its
counter check tolerates: the anchors' own reply times and the clocks' drift.
A restart before the first anchor it cannot see.
Which of the two properties the device gets is open, and nothing changes
for the bring-up.

**A stream that ends.** After its last anchor a stream can go on for a while
before the device goes down, and the prover could then show it only up to a
point of its choosing. The verifier does not try to find out what passed
there. One rule holds for every stretch of time outside an anchored stream:
**it counts as covert traffic at the link's full rate, for as long as the
link was physically connected.** That is the time from the last anchor of
one stream to the first anchor of the next, a session the verifier was never
shown, and the time since the last anchor when `ilstack anchor` gets no
anchor at all.

A certificate that is missing between two anchors of a stream is not such a
stretch. The device ran on through its interval, so nothing passed except in
its slots, and those stay in the draw: a challenge that lands on one is
charged the most a slot can carry. The paper has the same rule: "If a
certificate that a predictor needs is missing, that term is charged its
floor (for the payload, the verbatim fallback from the Bounding section).
Withholding certificates therefore never reduces the charge".

`ilstack anchor` prints these charges where it finds them (step 4 of
[The verifier](#the-verifier)). Nothing adds them up from run to run, and
runs that get no anchor one after the other each count from the same last
anchor.

| Choice | Reason | Cost or assumption |
|---|---|---|
| Time outside an anchored stream is charged at the full rate, and nothing in it is challenged. | Nothing proves where a stream really ended, and a device that is down certifies nothing while the link can still carry traffic. | An honest outage costs the same. Keeping the charged time short is the prover's business: it cuts the link physically whenever the link is not in use, and anchors again at once in a new session. The prover therefore has to be able to ask for an anchor. |
| Only the time the link was connected counts. | A cut link carries nothing. | Assumes the verifier can establish when the link was cut (cameras, say). How it does is outside the stack. |
| A session the verifier was never shown needs no rule of its own. | It lies between the anchors of two streams, inside the charged time. | Before the very first anchor there is no earlier anchor to count from. There the start check and the device's property above carry the weight. |
| A certificate missing inside a stream gets no charge of its own. Its interval stays in the draw, and a challenge there is charged the most its slot can carry. | Between two anchors of a stream the device kept running, so its slots are all that passed, and a slot that cannot be opened is charged the worst case like any other. The draw then counts a withheld interval at that rate, and the verifier keeps no account of what it has charged. | The charge reaches the prover through the draw alone: a run can miss a missing interval, and a period that is never challenged is charged nothing. It rests on the stream check, which on the prototype board is no proof across a gap (above). A certificate lost between two that are held need not stay missing. Each certificate carries the tag of the one before, so the verifier can compute the lost ones from the prover's log, and only an exact log leads to CHAIN in the next certificate held. Not built. |
| A referenced packet counts only under the stream's certificate for its bucket, like the challenged one. | A certificate of the same device from outside the stream has a valid tag. Accepted for a reference, it would tie a response to a request the stream never carried. | A response whose request lies before the stream's first anchor, or in an interval whose certificate is missing, fails when challenged. For a reference before the period the verifier fetches the certificates between the two anchors around it. |
| A certificate counts only at the runs it is shown to. | The draw does not depend on what the prover holds: a stretch shown once and withheld afterwards stays in every later draw and is charged the worst case there. | A certificate lost later costs the challenges drawn in its interval from then on. |

**Open: what an anchor's delay is worth.** An anchor places its interval
on the verifier's clock only to within its reply time, and the prover
decides how long that is. The drift allowed between the two clocks
(`DRIFT`) is slack of the same kind and belongs to the same question; its
value stays as it is until then. Two things are not settled:

- **How much a prover can win by answering late, or inside the drift
  allowance.** Known so far: inside a stream both widen the counter check,
  which on the prototype board hides a restart of a stream younger than the
  slack; where a stream ends, the delay lies inside the time that is
  charged anyway. Whether that is all the slack can buy has not been worked
  through.
- **An end-of-session marker.** The device could take a marker after which
  it lets no traffic through, and show in its certificates that it is
  closed. The certificates would then prove where a session ended, and a
  late anchor after that point could hide nothing. Today nothing proves an
  end, which is why the time after a stream's last anchor is charged in
  full and the prover cuts the link physically. Whether the device gets
  such a marker is open; it would be a change to the gateware and to the
  certificate.
