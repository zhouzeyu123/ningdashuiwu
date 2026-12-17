"""Bounded-lifetime PDF worker, launched only by the authenticated report endpoint."""
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))
from main import build_task_report_pdf

if __name__ == "__main__":
    report = json.loads(sys.stdin.buffer.read(2 * 1024 * 1024 + 1))
    build_task_report_pdf(report, Path(sys.argv[1]))
