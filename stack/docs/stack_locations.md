# Where the Stack's Parts Live

Status: generated

A cluster is a place to run tests. The work is done in the repo, and nothing
exists only on a cluster, so that a move to another one starts from the repo.
This lists what a run needs, where each part has its home and what the
cluster holds of it. The commands are in [`stack/README.md`](../README.md).

| Part | Home | On the cluster |
|---|---|---|
| Stack code | This repo. | A copy synced for the run. Nothing is edited there: a fix is made in the repo and the copy is synced again. |
| VerInf | The fork's `vcf-integration` branch, cloned beside this repo wherever the repo is worked on. | A checkout of the commit the stack is tested with, set up as VerInf's README says. |
| Model weights | Hugging Face, as VerInf's README says. | A download. `IL_MODEL` names its path. |
| FPGA image | Built on the Hetzner box from the board's gateware branch, kept there with its checksum and build log. Beside it the second image that a restart of the board programs first. | A copy of each for programming. |
| Programming tool | The FlashPro Express of the Hetzner box's Libero install. It takes some libraries from the box's system. | A copy of it. Where the programmer node's system does not have one of those libraries, that library is copied from the box into the tool copy's `lib64/`: at Beta 2 `libxml2.so.2` and the two it loads, `libicuuc.so.70` and `libicudata.so.70`. |
| Python environment | `pyproject.toml`, unpinned as in VerInf: torch and vLLM have to match the location's GPUs. | Installed from it. `deploy/sites/<site>.freeze.txt` is the set a location was tested with, for reference. |
| Keys | None. | The start scripts generate the keys that are missing. The MAC key is the image's and comes with the board's settings in `deploy/tap.sh`. |
| The location's values | `deploy/sites/<site>.sh`, picked with `IL_SITE`: node names, partitions, the reservation, the programmer. | The ingress host and the logins are not in the repo; they come from the environment. |
| Run records | The Hetzner box, for a run's small records: logs, values, verdicts, anchor logs. | Packet logs, traces and proofs stay there and go with the cluster. A new run makes them again. |

## A new location

1. Write its `deploy/sites/<site>.sh`.
2. Install the stack and VerInf, download the model, copy the image and the
   programming tool.
3. Program the board and run the rehearsal: the pair with the mock engine,
   without a GPU.
