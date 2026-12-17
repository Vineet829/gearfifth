"""Counts from task reports since a client opened the current session."""

from dataclasses import dataclass


@dataclass
class Usage:
    tasks: int = 0
    model_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    incomplete: bool = False  # some attempt reported no usage: counts are partial

    def record(self, report: dict) -> None:
        counts = report.get("usage") if isinstance(report.get("usage"), dict) else {}
        self.tasks += 1
        if type(report.get("model_calls")) is int:
            self.model_calls += report["model_calls"]
        for name in ("input_tokens", "output_tokens"):
            if type(counts.get(name)) is int:
                setattr(self, name, getattr(self, name) + counts[name])
            else:
                self.incomplete = True
        coverage = counts.get("coverage") if isinstance(counts.get("coverage"), dict) else {}
        if coverage.get("incomplete_attempts"):
            self.incomplete = True
