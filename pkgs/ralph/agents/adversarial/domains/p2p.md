P2P and resource-bounds profile: apply only to changed peer-controlled inputs,
relay, request tracking, admission policy, eviction, resource limits, and
repeated work. Report leads in the same discovery object.

## Protocol and keying

Trace peer-controlled size, order, timing, and repetition after negotiated
protocol limits; verify bytes are reachable over P2P. Separate `txid`, `wtxid`,
block-hash, and peer keying, and peer-local vs shared state, including shared
rejection filters where witness-malleated or feerate-dependent rejections could
suppress later valid variants.

## Mempool, orphanage, and relay resource bounds

Check orphan eviction and reconsideration, and package, RBF, TRUC,
ephemeral-anchor, or cluster pinning and eviction while holding major locks.
Distinguish offered fees from fees actually paid on confirmation, check shared
limits vs per-peer multiplication, and trace transient vs retained memory plus
disconnect cleanup. Count expensive operations and name the thread, queue, or
lock occupied; note when cost is an estimate rather than measured.

## Sync stalls and queues

Inspect transaction and block in-flight request tracking, compact-block partial
reconstruction (`cmpctblock`, `blocktxn`, short-id collisions), low-work header
presync checks, outbound send-queue buffer growth, and `inv`, `addr`, or
`getdata` rate limits. Check whether a peer can suppress or hold honest
requests, trigger honest-peer misbehavior or discouragement races, or stall
sync across timeout, disconnect, expiry, reannouncement, and reorg recovery.

## Topology and privacy

Check address-manager tried/new bucketing and inbound eviction protection for
eclipse regressions, and verify block-relay-only isolation with no tx or addr
relay. For proxy, Tor, I2P, CJDNS, and private-broadcast changes, check exact
contract exceptions for DNS leaks, self-announcement, and tx-origin timing
probes.
