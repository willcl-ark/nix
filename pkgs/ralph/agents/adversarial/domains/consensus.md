Consensus and validation profile: apply only to changed consensus, validation,
script, serialization, chainstate, coins, kernel, or related helper paths.
Report leads in the same adversarial discovery object.

## Validation stages and divergence

Separate header acceptance, mempool admission, block validation, and activation
of the most-work valid chain. Compare base vs head under the same parent chain
and active rules; name the diverging block or tx and rule, or trace the UTXO
set and chain tip delta.

## State, caches, and undo symmetry

- Check whether a witness-malleated or mutated block can poison block failure
  status for a valid block hash or its descendants.
- Check signature and script validation cache keys over txid or sighash,
  pubkey, signature, verification flags, and chain context; cache hits must
  satisfy every check the caller requires.
- Trace UTXO cache dirty and fresh entry transitions for overwrite or erase
  bugs that drop or resurrect coins, double spends, and amount or fee bounds.
- Verify block disconnect and reconnect undo symmetry for spent coins, heights,
  and coinbase flags.

## Determinism and activation

Fully validated results must match across cache warmth, restarts, reorgs, and
platforms; guard against undefined behavior in `int` width, signed overflow or
shift, `char` signedness, non-strict-weak-order comparators, and floating point.
Check height, MTP, BIP30/BIP34, coinbase maturity, deployment boundaries, and
skipped or deferred checks in assumevalid or snapshot chainstate paths,
including background validation completion and reorgs. Verify block weight,
sigop cost limits, Merkle duplicate-tail malleability, and serialization limits.

## Block construction

Trace block template construction through final assembly: dependency, cluster,
and ancestor-descendant ordering, weight and sigop accounting, locktime cutoffs
across MTP vs height, witness commitments and reserved weight, and coinbase
subsidy plus fees overflow or exactness. Establish a reachable invalid template,
stall, or lost fees; transaction reordering alone proves none.
