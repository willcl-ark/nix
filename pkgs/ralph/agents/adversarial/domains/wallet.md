Wallet funds and privacy profile: apply only to changed funds, privacy, signing,
descriptors, keys, coin selection, fees, change, backup, restore, rescan, or
persistence paths. Report leads in the same adversarial discovery object.

## Authorization and signing

Start from the wallet operation contract, separating external from
wallet-controlled tx, PSBT, descriptor, and prevout data. Check
`non_witness_utxo` vs `witness_utxo` prevout verification for SegWit v0
fee-lying, script version and sighash commitments across `SIGHASH_ALL`, `NONE`,
`SINGLE`, `ANYONECANPAY`, and Taproot annex, leaf-hash, and prevout commitments,
plus spendable vs watch-only script classification against descriptor,
key-origin, and gap-limit mismatches.

## Construction, coin selection, fees, and change

Derive ownership and spendability from scripts and keys; never trust labels or
derivation paths as proof of change. Check dust thresholds and
change-dropped-to-fee burning value, weight and effective-value miscalculation,
coin-control lock bypasses during selection or fee bumping/RBF, and unconfirmed
conflict, trust, and spend tracking. Distinguish explicit rejection, an unusable
transaction, and an unintended payment.

## Persistence, encryption, and recovery

Check wallet database batch atomicity for DB commit vs in-memory state
divergence on partial writes or destination and keypool reservation/release,
encrypted and locked keypool paths, and wallet/chainstate reorg notification
races leaving stale confirmation or spent state. Separate irreplaceable private
keys and derivation state from rescan-recoverable tx metadata, and verify
backups, migrations, and restores remain usable to spend, not merely parseable.

## Privacy

Name the observer, learned data, and changed path against actual workflow
guarantees: address reuse across change or failed broadcasts, coin grouping,
broadcast or rebroadcast timing, and logs or RPC errors leaking keys,
descriptors, xpubs, or addresses. Keep ordinary wallet regressions even without
fund loss or privacy loss.
