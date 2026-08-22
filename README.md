# VLLEA Tofino Model reference implementation

This repository packages the TNA/P4_16 data-plane reconstruction, Tofino Model
test harness, independent memory endpoint, and compact validation evidence for
the paper **“Programmable Data Plane-Based Link Emulation for Constellation
Networks.”**

> [!IMPORTANT]
> The original approximately 3,100-line VLLEA V1 source and its original build
> environment are unavailable. This repository is a compile-oriented
> reconstruction from the paper text and figures. It is not the original
> prototype and must not be cited as bit-for-bit-equivalent source or as an
> independent reproduction of the original resource percentages.

## What is included

| Path | Purpose |
|---|---|
| `src/` | TNA/P4_16 data plane and protocol headers |
| `runtime/test.py` | BF-RT/PTF packet-visible regression test |
| `runtime/endpoint/` | Dependency-free AF_PACKET memory endpoint and 16 unit tests |
| `scripts/` | Compiler campaign and Tofino Model lifecycle scripts |
| `rdma_verbs/` | Complementary Linux Soft-RoCE/`libibverbs` self-test |
| `results/` | Curated compiler, model, endpoint, and Soft-RoCE evidence |

The P4 program reconstructs flow-to-LinkID classification, per-link delay/rate/
loss state, a shared calendar queue, random-loss and log/log/exp LUT paths, and
a project-specific RoCEv1-style external-memory exchange. The executable V1.1
profile uses 65,536 wheel slots, 32 records per slot, and a 2-KiB record stride.

## Quick local check

The endpoint unit suite and syntax checks use only Python 3 and Bash:

```bash
make test
```

This does not require Intel P4 Studio, the Tofino Model, Docker, RDMA hardware,
or root privileges.

## Compile the P4 program

Full compilation requires an x86_64 Linux host, Docker, and a legally obtained
Intel P4 Studio/Tofino SDE tree containing `bf-p4c`. The compiler and Tofino
Model are proprietary dependencies and are not included in this repository.

```bash
export OPEN_P4STUDIO_ROOT=/path/to/open-p4studio
export OPEN_P4STUDIO_IMAGE=your-compatible-build-image
scripts/compile_remote.sh 100 1000 10000
```

`OPEN_P4STUDIO_IMAGE` defaults to the pinned image name used in our archived
experiment. You must provide that image locally or override the variable. Each
run records toolchain identity, source snapshots, compiler logs, BF-RT schema
checks, and resource summaries under `results/run-*`.

## Run the Tofino Model regression

The model topology is:

```text
source/PTF (port 0) -> Tofino Model -> AF_PACKET memory endpoint (port 2)
                                      -> destination/PTF (port 1)
```

On an isolated Linux experiment host with the required SDE and hugepages:

```bash
export OPEN_P4STUDIO_ROOT=/path/to/open-p4studio
export OPEN_P4STUDIO_IMAGE=your-compatible-runtime-image
sudo -E scripts/start_model_runtime.sh
sudo -E scripts/run_model_packet_test.sh
sudo -E scripts/stop_model_runtime.sh
```

The startup script creates a privileged, network-isolated Docker container,
stages compiled artifacts into the selected SDE tree, and may increase the
host hugepage allocation. Review the script and use a dedicated test host.

The final archived model run covers forwarding and saved-drop round trips,
same-slot FIFO order, unshimmed flow classification, inactive-link rejection,
wrong-ingress rejection, and byte-exact 64- and 1,500-byte frames. The software
endpoint accepted seven WRITEs and seven READs and finished with no pending
records. See [`results/tofino-model`](results/tofino-model).

## Optional Soft-RoCE self-test

`rdma_verbs/` exercises real Linux RXE and `libibverbs` PD/CQ/RC-QP/MR WRITE
and READ semantics, including invalid RKey and out-of-bounds rejection. It does
not claim direct wire interoperability with the P4 profile.

```bash
cd rdma_verbs
sudo ./run_soft_roce.sh
```

This test changes host networking and loads/configures RXE; run it only on a
disposable or dedicated Linux test host. Use `cleanup_rxe.sh` for its named
interfaces and namespaces.

## Reproduced evidence and limitations

The archived reconstruction compiled through 24,576 configured links and
failed at 24,577 because of a stage-local meter placement constraint. After the
V1.1 protocol corrections, final 1K and 10K builds also succeeded. These are
properties of this reconstruction, not a measured ceiling of the unavailable
original program. See the [compiler campaign summary](results/compiler/CAMPAIGN_SUMMARY.md).

The Tofino Model endpoint validates packet fields, byte-array memory state, and
READ responses. It does not establish ICRC, ACK/retry, PFC, direct RNIC wire
interoperability, hardware DMA performance, or line rate. The Soft-RoCE test is
separate server-semantic evidence.

## Citation

GitHub renders the repository's [`CITATION.cff`](CITATION.cff) through the
“Cite this repository” control. For an IEEE-style paper reference, use:

```bibtex
@software{jiang2026vllea_tofino_model,
  author  = {Wei Jiang and Hao Li and Jing Wu and Mengyao Cheng and Weiwei Bie and Gang Wu},
  title   = {VLLEA Tofino Model Reference Implementation},
  year    = {2026},
  version = {1.0.0},
  note    = {Software artifact; reconstructed reference implementation},
  url     = {https://github.com/jerryfree/vllea-tofino-model}
}
```

## License

No reuse license has been granted yet. Copyright remains with the authors.
Add an explicit license only after all rights holders approve the intended
terms.
