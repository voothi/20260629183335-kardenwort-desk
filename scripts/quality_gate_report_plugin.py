"""External pytest plugin emitting finalized JSON collection/execution reports for the quality gate."""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _classify_report_outcome(report: Any) -> str:
    if hasattr(report, "wasxfail"):
        return "xpass" if report.passed else "xfail"
    if report.failed:
        return "failed"
    if report.skipped:
        return "skipped"
    return "passed"


def _atomic_write_json(target: Path, payload: dict[str, Any]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    tmp_path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp_path, target)


def _item_marker_names(item: Any) -> list[str]:
    return sorted({marker.name for marker in item.iter_markers()})


class _GateReportRecorder:
    def __init__(self, report_path: Path, run_id: str, mode: str) -> None:
        self.report_path = report_path
        self.run_id = run_id
        self.mode = mode
        self.collection_errors: list[str] = []
        self.internal_errors: list[str] = []
        self.deselected: list[str] = []
        self.selected: list[str] = []
        self.item_markers: dict[str, list[str]] = {}
        self.collected_files: set[str] = set()
        self.phases: dict[str, dict[str, list[str]]] = {}

    def pytest_collectreport(self, report: Any) -> None:
        if report.failed:
            self.collection_errors.append(f"{report.nodeid}: {report.longreprtext[:400]}")

    def pytest_deselected(self, items: list[Any]) -> None:
        self.deselected.extend(item.nodeid for item in items)

    def pytest_collection_finish(self, session: Any) -> None:
        for item in session.items:
            self.selected.append(item.nodeid)
            self.item_markers[item.nodeid] = _item_marker_names(item)
            self.collected_files.add(str(Path(str(item.path)).resolve()))

    def pytest_runtest_logreport(self, report: Any) -> None:
        outcome = _classify_report_outcome(report)
        node_phases = self.phases.setdefault(report.nodeid, {})
        node_phases.setdefault(report.when, []).append(outcome)

    def pytest_internalerror(self, excrepr: Any, excinfo: Any) -> None:
        self.internal_errors.append(str(excrepr)[:400])

    def pytest_sessionfinish(self, session: Any, exitstatus: int) -> None:
        payload = {
            "schema_version": 1,
            "run_id": self.run_id,
            "mode": self.mode,
            "finalized": True,
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "exitstatus": int(exitstatus),
            "collection_errors": list(self.collection_errors),
            "internal_errors": list(self.internal_errors),
            "collected_files": sorted(self.collected_files),
            "selected": list(self.selected),
            "deselected": list(self.deselected),
            "item_markers": dict(self.item_markers),
            "phases": dict(self.phases),
        }
        _atomic_write_json(self.report_path, payload)


def pytest_addoption(parser: Any) -> None:
    group = parser.getgroup("kardenwort-quality-gate")
    group.addoption("--kw-gate-report", action="store", default=None)
    group.addoption("--kw-gate-run-id", action="store", default="")
    group.addoption("--kw-gate-mode", action="store", default="execute")


def pytest_configure(config: Any) -> None:
    report_raw = config.getoption("--kw-gate-report")
    if not report_raw:
        return
    run_id = str(config.getoption("--kw-gate-run-id") or "")
    mode = str(config.getoption("--kw-gate-mode") or "execute")
    recorder = _GateReportRecorder(Path(str(report_raw)).resolve(), run_id, mode)
    config._kw_gate_recorder = recorder
    config.pluginmanager.register(recorder, name="kardenwort_gate_report_recorder")


def pytest_unconfigure(config: Any) -> None:
    recorder = getattr(config, "_kw_gate_recorder", None)
    if recorder is not None:
        config.pluginmanager.unregister(recorder)
        config._kw_gate_recorder = None
