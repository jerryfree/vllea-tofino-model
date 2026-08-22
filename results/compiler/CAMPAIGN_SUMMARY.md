# VLLEA V1 reference compiler campaign

This campaign uses a reconstructed program and does not establish the resource ceiling of the unavailable original VLLEA V1 source.

Source SHA-256: `8da5ced69f1d717f38f405f89d8974a592ebec31eb342a3c14ecbd197cc75124`

| Links | Build | Stages | SRAM | Map RAM | Meter ALU | PHV | Run |
|---:|:---:|---:|---:|---:|---:|---:|:---|
| 100 | success | 9 | 7.60% | 2.26% | 12.50% | 24.11% | `run-20260802T031753Z` |
| 1000 | success | 9 | 7.60% | 2.26% | 12.50% | 24.11% | `run-20260802T025923Z` |
| 10000 | success | 9 | 12.81% | 5.21% | 12.50% | 24.11% | `run-20260802T025923Z` |
| 20000 | success | 10 | 22.19% | 8.33% | 12.50% | 24.11% | `run-20260802T025923Z` |
| 22000 | success | 10 | 23.12% | 9.38% | 12.50% | 24.11% | `run-20260802T025923Z` |
| 24000 | success | 10 | 24.79% | 9.72% | 12.50% | 24.11% | `run-20260802T025923Z` |
| 24500 | success | 10 | 24.79% | 9.72% | 12.50% | 24.11% | `run-20260802T025923Z` |
| 24576 | success | 10 | 24.79% | 9.72% | 12.50% | 24.11% | `run-20260802T025923Z` |
| 24577 | failed | -- | -- | -- | -- | -- | `run-20260802T025923Z` |
| 24800 | failed | -- | -- | -- | -- | -- | `run-20260802T025923Z` |
| 30000 | failed | -- | -- | -- | -- | -- | `run-20260802T031123Z` |
| 40000 | failed | -- | -- | -- | -- | -- | `run-20260802T031123Z` |

Largest successful variant: **24576 links**.

Smallest failed variant: **24577 links**.

The first failing variant is rejected during placement of the table generated for the per-LinkID byte meter; aggregate SRAM and Map RAM are not exhausted at the largest successful point.
