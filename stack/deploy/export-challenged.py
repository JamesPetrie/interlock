"""The entries of every response packet a verify run challenged, for the U-only job (verinf/zkp-positions.py) or the
prover: verify's output (`ilstack verify` in the output direction, without --zkp-verify) read for its challenges that
opened a packet (`challenge I: bucket B slot S: packet ... -> ...: ...`), each exported from the frontend's log as
`ilstack export` exports one, the log opened once:

    export-challenged.py VERIFY_OUT LOG_DIR OUT_DIR

Left out: empty slots, tunnel packets (no proof covers them, the export refuses them), the challenges verify sent
nowhere (NO CERTIFICATE, NOT OPENED, FAILED without an opening), and a position drawn again (exported for its first
challenge). Written: OUT_DIR/c<I>-b<B>-s<S>.json, its first entry, and c<I>-b<B>-s<S>.before.json for a later packet
of a response (its second: the response before the packet); OUT_DIR/entries.txt, the entries' paths, one a line, in
the challenges' order, for zkp-positions.py. Standard output: a line for each challenge (its packet's place in the
response, the request's packets and tokens, the response tokens, the files; nothing of the entries' content: they
hold key material, and are their owner's only), then the count and the time taken. Run it only on a log no frontend
is writing any more: opening a log cuts off a record cut short at its end (`FileLog`). Exit status 0 when every one
was exported, 1 when one was not or nothing could be read, 3 when the challenges opened no response packet.
"""
import os
import re
import sys
import time

from ilstack.export import ExportError, export_entries, write_entry
from ilstack.log import FileLog, LogError

OPENED = re.compile(r"challenge (\d+): bucket (\d+) slot (\d+): packet .+? -> .+?: (VERIFIED|FAILED)")


def challenged(path: str) -> list[tuple[int, int, int, str]]:
    """verify's challenges that opened a packet other than a tunnel one, a position once: (I, bucket, slot, what the
    opening's check said). ValueError for an output of the input direction."""
    found: dict[tuple[int, int], tuple[int, int, int, str]] = {}
    with open(path) as f:
        for line in f:
            if line.startswith("slot charges: none, an inbound slot"):
                raise ValueError(f"{path}: challenges in the input direction, where no response packet is")
            m = OPENED.match(line)
            if m is None or "a tunnel packet" in line:
                continue
            i, bucket, slot = (int(g) for g in m.groups()[:3])
            found.setdefault((bucket, slot), (i, bucket, slot, m.group(4)))
    return sorted(found.values())


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print("usage: export-challenged.py VERIFY_OUT LOG_DIR OUT_DIR", file=sys.stderr)
        return 1
    verify_out, log_dir, out_dir = argv
    try:
        todo = challenged(verify_out)
    except (OSError, ValueError) as e:
        print(f"export-challenged: {e}", file=sys.stderr)
        return 1
    if not todo:
        print(f"export-challenged: no response packet among the challenges of {verify_out}: nothing exported")
        return 3
    if not os.path.isfile(os.path.join(log_dir, "packets.bin")):
        print(f"export-challenged: {log_dir}: not a frontend log directory (no packets.bin)", file=sys.stderr)
        return 1
    os.makedirs(out_dir, exist_ok=True)
    t = time.monotonic()
    try:
        store = FileLog(log_dir)
    except LogError as e:
        print(f"export-challenged: {e}", file=sys.stderr)
        return 1
    opened = time.monotonic() - t
    paths, missed = [], 0
    try:
        for i, bucket, slot, said in todo:
            where = f"challenge {i}: bucket {bucket} slot {slot} ({said})"
            try:
                made = export_entries(store, bucket, slot)
            except ExportError as e:
                print(f"{where}: not exported: {e}")
                missed += 1
                continue
            if made is None:
                print(f"{where}: no packet at this position in the log, nothing exported")
                missed += 1
                continue
            name = os.path.join(out_dir, f"c{i}-b{bucket}-s{slot}")
            files = [name + ".json", name + ".before.json"][:len(made)]
            for path, entry in zip(files, made):
                write_entry(path, entry)
            paths += files
            e = made[0]
            print(f"{where}: packet {len(e['ids_out'])} of its response, request of {len(e['ids_in'])} packets "
                  f"({len(e['tokens_in'])} tokens), {len(e['tokens_out'])} response tokens"
                  + (f" with the packet, {len(made[1]['tokens_out'])} before it" if len(made) > 1 else "")
                  + ": " + " ".join(files))
    finally:
        store.close()
    with open(os.path.join(out_dir, "entries.txt"), "w") as f:
        f.write("".join(p + "\n" for p in paths))
    print(f"export-challenged: {len(todo) - missed} of {len(todo)} challenged response packets exported, "
          f"{len(paths)} entries, in {time.monotonic() - t:.1f} s (the log opened in {opened:.1f} s); their paths in "
          f"{os.path.join(out_dir, 'entries.txt')}")
    return 1 if missed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
