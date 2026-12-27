# Weekend tyre reconciliation

A barcode count can look right even with both rear tyres swapped. This offline Python tool checks each scanned corner against its allocation and shows which sets can support a simulated strategy.

![After a fresh scan three sets clear, one stays held and one is already used](stock.svg)

## Recheck the garage

Use Python 3.10 or later. The examples are synthetic and require no downloads.

```sh
python tyres.py allocation.csv practice.csv
python tyres.py allocation.csv recheck.csv --previous practice.csv
python -m unittest -v
```

In the first round, S1 has reversed rears, H1 has an unrecognised tag in place of 0007 and I1 has two scans of 0008. Look at the source lines in `duplicates` and the expected and actual locations in `misplaced`. The second scan clears these three sets. H2 still has a hold on its front right. S2 has already run four laps.

## Input contract

Keep the exact CSV headers and use UTF-8. Supply a complete allocation and **one independent scan round** per file. Keep permitted data under `local-data/`. Reconcile one event at a time. Input digests identify the exact files used.

- IDs are case-sensitive strings of 1–64 ASCII letters, digits, hyphens or underscores. Keep leading zeros. Car 07 and car 7 are distinct. Each barcode must be unique in the allocation.
- A set belongs to one car and needs exactly FL, FR, RL and RR with the same compound and age in completed laps (0–999). The allocation supplies each tyre's status as clear, hold or returned. Held or returned items block the whole set.
- A missing, misplaced or repeated tag blocks its allocated set. A wrong or extra tag at an allocated corner also blocks the receiving set. Unexpected tags in unallocated positions appear in the report without reducing unrelated stock. Review them separately.
- Rescan all sets for the next round. The comparison reports newly blocked, cleared and persistently blocked sets and changes to the missing, duplicate and unknown barcode lists. Never concatenate rounds.

## Try a strategy with real stock limits

Use a sibling checkout of the [simulator version with inventory support](https://github.com/YukiShinobi/Race-strategy-simulator/tree/2043b2815444bffd13baa22c710871e1117a6d1e) for these optional steps. Use a fresh output directory.

```sh
mkdir -p local-data
sim=../Race-strategy-simulator
python tyres.py allocation.csv recheck.csv --car 07 --scenario "$sim/synthetic-rain.json" > local-data/limited.json
python "$sim/scenario.py" local-data/limited.json > local-data/plans.json
python tyres.py allocation.csv recheck.csv --car 07 --plans local-data/plans.json
```

Check each command succeeds before continuing. Run the regular simulator with its full ledger. The first ranked strategy picks **S1 on lap 1 and I1 on lap 5**. The [public demo](https://yuki-motorsport-lab.vercel.app/#strategy) illustrates the weather assumption separately.

Compound names must match exactly. The export caps each model at its configured limit, three sets and available fresh inventory. A specified used start requires a matching age and contributes one additional eligible set within those caps. The simulator checks model feasibility. The pick list matches fitments to distinct eligible sets in set ID order, using the same scan round. It does not reserve stock, certify a tyre or approve a fitment.

## Recheck the actual sets at garage handover

```sh
python tyres.py allocation.csv recheck.csv --car 07 --dispatch synthetic-dispatch-plan.json > fitments.json
python tyres.py allocation.csv recheck.csv --verify-dispatch fitments.json
python tyres.py allocation.csv practice.csv --verify-dispatch fitments.json
```

The short synthetic plan uses S1 for lap 1 and H1 for lap 2. The final command simulates a failed handover using the practice scan as the incoming round. It returns exit 1, with swapped rear barcodes on S1 and the missing expected barcode 0007 on H1. The receipt records the original barcodes by corner. If the allocation is revised and a substitute set passes the latest scan, the original fitment still requires review. Changes to sets outside the receipt do not block handover.

The hashes identify exact input bytes. A change in scan content does not prove when the garage scanned it. Staff should supply an independent scan round for real handover practice. This synthetic workflow and receipt format were developed with AI assistance.
