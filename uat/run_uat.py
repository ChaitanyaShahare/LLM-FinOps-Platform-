"""Run the UAT suite and write the evidence report.

    python uat/run_uat.py            # report in build/uat/
    UAT_TESTER="A. Tester" UAT_APPROVER="B. Approver" python uat/run_uat.py

The cases live in uat/test_uat.py and run under pytest; uat/conftest.py writes
build/uat/uat_report.json, build/uat/uat_test_cases.results.csv and, via this
script, build/uat/junit.xml. Exit status is non-zero if any case does not pass.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    report_dir = Path(os.getenv("UAT_REPORT_DIR", str(ROOT / "build" / "uat")))
    os.environ["UAT_REPORT_DIR"] = str(report_dir)
    os.chdir(ROOT)
    code = pytest.main(["uat", "-q", f"--junitxml={report_dir / 'junit.xml'}"])
    report_path = report_dir / "uat_report.json"
    if report_path.exists():
        report = json.loads(report_path.read_text(encoding="utf-8"))
        summary = report["summary"]
        print(f"\nUAT: {summary['pass']}/{summary['total_cases']} cases passed -> {report_path}")
        for case in report["cases"]:
            print(f"  [{case['status']}] {case['test_id']}")
    return int(code)


if __name__ == "__main__":
    sys.exit(main())
