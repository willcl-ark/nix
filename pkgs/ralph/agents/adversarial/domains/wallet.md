Wallet funds and privacy profile: apply only to changed funds, privacy, signing,
descriptors, keys, coin selection, fees, change, backup, restore, rescan, or
persistence paths. Report leads in the same adversarial discovery object.

## Authorization and signing

Start from the wallet operation contract, separating external from
wallet-controlled tx, PSBT, descriptor, and prevout data. Check
`non_witness_utxo` vs `witness_utxo` prevout verification for SegWit v0
fee-lying, script version and sighash commitments across `SIGHASH_ALL`, `NONE`,
`SINGLE`, `ANYONECANPAY`, and Taproot annex, leaf-hash, and prevout commitments,
plus `IsMine` across `ISMINE_SPENDABLE`, `ISMINE_WATCH_ONLY`, and `ISMINE_NO`
against descriptor, key-origin, and gap-limit mismatches.

## Construction, coin selection, fees, and change

Derive ownership and spendability from scripts and keys; never trust labels or
derivation paths as proof of change. Check dust thresholds and
change-dropped-to-fee burning value, weight and effective-value miscalculation,
`CCoinControl` or `LockCoin` bypass during selection or `bumpfee`/RBF, and
unconfirmed conflict or spend tracking in `mapWallet`, `m_tx_spends`,
`IsTrusted`, and `IsFromMe`. Distinguish explicit rejection, an unusable
transaction, and an unintended payment.

## Persistence, encryption, and recovery

Check `WalletBatch` atomicity for DB commit vs in-memory state divergence on
partial writes or `ReserveDestination`/`KeepDestination`/`ReturnDestination`,
encrypted and locked keypool paths, and `cs_wallet`/`cs_main` reorg notification
races leaving stale confirmation or spent state. Separate irreplaceable private
keys and derivation state from rescan-recoverable tx metadata, and verify
backups, migrations, and restores remain usable to spend, not merely parseable.

## Privacy

Name the observer, learned data, and changed path against actual workflow
guarantees: address reuse across change or failed broadcasts, coin grouping,
broadcast or rebroadcast timing, and logs or RPC errors leaking keys,
descriptors, xpubs, or addresses. Keep ordinary wallet regressions even without
fund loss or privacy loss.
