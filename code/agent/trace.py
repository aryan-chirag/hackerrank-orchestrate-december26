"""Per-case agent trace: every retrieval/tool step, the records it returned, and each
decision with its reasons. Written as one JSON object per case under code/traces/."""
from __future__ import annotations

import json
from pathlib import Path


class Trace:
    def __init__(self, case_id: str):
        self.case_id = case_id
        self.steps = []

    def step(self, name: str, payload):
        self.steps.append({"step": len(self.steps) + 1, "tool": name, "result": payload})

    def to_dict(self):
        return {"case_id": self.case_id, "steps": self.steps}

    def write(self, out_dir: Path):
        out_dir.mkdir(parents=True, exist_ok=True)
        with open(out_dir / f"{self.case_id}.json", "w", encoding="utf-8", newline="\n") as fh:
            json.dump(self.to_dict(), fh, ensure_ascii=False, indent=1, default=str)
