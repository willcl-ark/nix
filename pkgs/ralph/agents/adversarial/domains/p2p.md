P2P and resource-abuse profile: apply only to changed peer-controlled inputs,
relay, request tracking, admission policy, eviction, resource limits, and
repeated work. Report leads in the same adversarial discovery object.

## Protocol and keying

Trace peer-controlled size, order, timing, and repetition after negotiated
protocol limits; verify bytes are reachable over P2P. Separate txid, wtxid,
block-hash, and peer keying, and peer-local vs shared state, including
`m_recent_rejects` vs `m_recent_rejects_reconsiderable` witness-malleation or
feerate-rejection poisoning.

## Mempool, orphanage, and relay DoS

Check `TxOrphanage` eviction and reconsideration, and package, RBF, TRUC,
ephemeral-anchor, or cluster pinning and eviction under `cs_main`. Distinguish
offered from actually paid fees, check shared limits vs per-peer multiplication,
and trace transient vs retained memory plus `FinalizeNode` disconnect cleanup.
Count expensive operations and name the thread, queue, or lock occupied; note
when cost is an estimate rather than measured.

## Sync stalls and queues

Inspect `TxRequestTracker`, `mapBlocksInFlight`, compact-block partial
reconstruction via `cmpctblock`, `blocktxn`, and short-id collisions,
`HeadersSyncState` low-work presync bypasses, `vSendMsg`/`nSendSize` outbound
buffer bloat, and `inv`/`addr`/`getdata` rate limits. Check whether a peer can
suppress or hold honest requests, trigger honest-peer `Misbehaving` or
discourage races, or stall sync across timeout, disconnect, expiry,
reannouncement, and reorg recovery.

## Topology and privacy

Check `addrman` tried/new bucketing and `SelectNodeToEvict` for eclipse
regressions, and verify block-relay-only isolation with no tx or addr relay. For
proxy, Tor, I2P, CJDNS, and private-broadcast changes, check exact contract
exceptions for DNS leaks, `ADDR` self-announcement, and tx-origin timing probes.
