"""Atomic UTF-8 LF CSV writer for output.csv."""

from __future__ import annotations

import csv
import os
import tempfile
from pathlib import Path
from typing import Sequence

from code.contract import CSV_COLUMNS, CaseOutput


def write_output_csv(outputs: Sequence[CaseOutput], target_path: Path) -> None:
    target_path = Path(target_path)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=".output_", suffix=".csv.tmp", dir=str(target_path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(
                f, fieldnames=list(CSV_COLUMNS), lineterminator="\n"
            )
            writer.writeheader()
            for out in outputs:
                writer.writerow(out.to_csv_row())
        os.replace(tmp_name, target_path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
