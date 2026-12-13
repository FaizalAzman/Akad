"""Physical and code (non-blank, non-comment) lines of Python under the given folders."""
import sys
from pathlib import Path

def count(folder: Path):
    phys = code = files = 0
    for p in sorted(folder.rglob("*.py")):
        if any(part in {".venv", "__pycache__", "build", "dist"} for part in p.parts):
            continue
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        phys += len(lines)
        code += sum(1 for line in lines if line.strip() and not line.strip().startswith("#"))
        files += 1
    return files, phys, code

for name in sys.argv[1:]:
    print(name, *count(Path(name)))
