import time, collections
from akadbench import inject
hit = collections.Counter(); total = collections.Counter()
for fc in inject.FAULT_CLASSES:
    for sev in inject.SEVERITIES:
        for rep in range(5):
            t = time.time()
            try:
                b, meta = inject.mutant(fc, sev, rep)
            except Exception as e:
                import traceback; traceback.print_exc(); print("FAIL", fc, sev, rep, repr(e)[:200]); continue
            v = meta["violated"]
            for r in v: hit[(fc, r)] += 1
            total[fc] += 1
            if rep == 0:
                print(fc, sev, rep, meta["book"], meta["end_month"], "att", meta["attempt"], f"{time.time()-t:.1f}s",
                      {k: v[k] for k in sorted(v)})
print()
for fc in inject.FAULT_CLASSES:
    print(fc, total[fc], {r: n for (f, r), n in sorted(hit.items()) if f == fc})
