"""The oracle must give the same violated set on a batch read back from disk."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from akadbench import batchio, oracle
bad = 0
folders = sorted(p for p in (Path("runs") / "batches").iterdir() if p.is_dir())
pick = [f for f in folders if f.name.endswith(("-0", "2024-12"))]
for f in pick:
    got = oracle.violated(batchio.read(f))
    want = batchio.meta(f)["violated"]
    if got != want:
        bad += 1
        print(f.name, "DIFF", {k: (want.get(k), got.get(k)) for k in set(want) | set(got) if want.get(k) != got.get(k)})
print(len(pick), "batches checked,", bad, "differ")
