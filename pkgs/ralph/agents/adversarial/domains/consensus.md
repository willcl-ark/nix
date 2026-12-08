Consensus and validation profile: apply only to changed consensus, validation,
script, serialization, chainstate, coins, kernel, or related helper paths.
Report leads in the same adversarial discovery object.

## Validation stages and divergence

Separate header checks via `CheckBlockHeader` and `ContextualCheckBlockHeader`,
mempool admission via `AcceptToMemoryPool`, block validation via `CheckBlock`,
`ContextualCheckBlock`, `ConnectBlock`, and `TestBlockValidity`, and
`ActivateBestChain`. Compare base vs head under the same parent chain and rules;
name the diverging block or tx and rule, or trace the UTXO set and tip delta.

## State, caches, and undo symmetry

- Check `CBlockIndex::nStatus`, `BLOCK_FAILED_VALID`, and `BLOCK_FAILED_CHILD`
  poisoning from witness-malleated or mutated blocks.
- Check `CSignatureCache` and script cache keys over txid/sighash, pubkey, sig,
  flags, and chain context; cache hits must satisfy every caller check.
- Trace `CCoinsViewCache` `DIRTY`/`FRESH` overwrite or erase bugs, double
  spends, and amount or fee range bounds.
- Verify `ConnectBlock`/`DisconnectBlock` `CTxUndo` symmetry for height,
  coinbase flag, and coin restoration.

## Determinism and activation

Results must match across cache warmth, restarts, reorgs, and platforms; guard
against undefined behavior in `int` width, signed overflow or shift, `char`
signedness, non-strict-weak-order comparators, and floating point. Check height,
MTP, BIP30/BIP34, coinbase maturity, deployment boundaries, and `assumevalid` or
`Assumeutxo` snapshot and background validation completion or reorg checks.
Verify block weight, `MAX_BLOCK_SIGOPS_COST`, Merkle duplicate-tail
malleability, and serialization limits.

## Block construction

Trace `BlockAssembler` through final assembly: dependency, cluster, and
ancestor-descendant ordering, weight and sigop accounting, `nLockTimeCutoff`
across MTP vs height, `GenerateCoinbaseCommitment` and reserved weight, and
coinbase subsidy plus fees overflow or exactness. Establish a reachable invalid
template, stall, or lost fees; reordering alone proves none.
