"""Called by check.py of a session folder: python sessions/step.py <session> run|draft|gate|final [--only RI-xx,...]"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from akadbench.authoring import main  # noqa: E402

sys.argv.insert(1, "step")
raise SystemExit(main())
