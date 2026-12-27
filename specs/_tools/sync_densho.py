#!/usr/bin/env python3
"""Sync YASB formal-verification audit-state.json status into densho over MCP stdio.

Never touches densho's SQLite database directly; speaks JSON-RPC to
`bun run C:/code/densho/src/main.ts mcp`.
"""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path
from typing import Any, cast

DEFAULT_REPO = Path("C:/code/yasb")
DEFAULT_DENSHO_MAIN = Path("C:/code/densho/src/main.ts")
DEFAULT_BUN = Path.home() / ".bun" / "bin" / "bun.exe"
DEFAULT_DASHBOARD_URL = "http://127.0.0.1:8765/audit-dashboard.html"


class DenshoMcpClient:
    def __init__(self, bun_exe: Path, densho_main: Path) -> None:
        self._proc = subprocess.Popen(
            [str(bun_exe), str(densho_main), "mcp"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        self._req_id = 0
        self._rpc(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "yasb-fv-sync", "version": "1.0"},
            },
        )
        assert self._proc.stdin is not None
        self._proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        self._proc.stdin.flush()

    def _rpc(self, method: str, params: dict[str, Any]) -> Any:
        assert self._proc.stdin is not None and self._proc.stdout is not None
        self._req_id += 1
        req = {"jsonrpc": "2.0", "id": self._req_id, "method": method, "params": params}
        self._proc.stdin.write(json.dumps(req) + "\n")
        self._proc.stdin.flush()
        line = self._proc.stdout.readline()
        if not line:
            err = self._proc.stderr.read() if self._proc.stderr else ""
            raise RuntimeError(f"densho mcp closed unexpectedly: {err}")
        resp = json.loads(line)
        if "error" in resp:
            raise RuntimeError(f"MCP error: {resp['error']}")
        return resp["result"]

    def call(self, name: str, arguments: dict[str, Any]) -> Any:
        res = self._rpc("tools/call", {"name": name, "arguments": arguments})
        text = res["content"][0]["text"]
        if res.get("isError"):
            raise RuntimeError(f"densho tool {name} failed: {text}")
        return json.loads(text)

    def close(self) -> None:
        if self._proc.stdin:
            self._proc.stdin.close()
        self._proc.wait(timeout=5)


def build_handoff(state: dict[str, Any], dashboard_url: str) -> str:
    base_url = dashboard_url.rsplit("/", 1)[0]
    subs = state.get("subsystems", [])
    defects = state.get("defects", [])
    surface = state.get("stateful_surface", {}).get("items", [])
    qml_subs = [s for s in subs if s["id"].startswith("qml-")]
    qml_defects = [d for d in defects if d.get("origin") == "new_qml_e01ca820"]
    cross = next((s for s in subs if s["id"] == "CROSS_MODULE_AND_ESCALATION"), None)

    done_subs = sum(1 for s in subs if s.get("status") in ("VERIFIED", "FIXED_AND_VERIFIED"))
    fixed_defects = sum(1 for d in defects if d.get("status") == "FIXED_AND_VERIFIED")
    unclassified = sum(1 for i in surface if i.get("subsystem") in ("UNCLASSIFIED_PENDING", "OUT_OF_SCOPE"))

    lines = [
        "# tla-yasb handoff",
        "",
        "## Live dashboard & artifacts",
        "",
        f"- **Audit Dashboard:** [Open audit-dashboard.html]({dashboard_url})",
        f"- **Audit State JSON:** [audit-state.json]({base_url}/audit-state.json)",
        f"- **Repo Profile:** [repo-profile.json]({base_url}/specs/repo-profile.json)",
        "",
        "## Current status",
        "",
        f"- **Iteration:** {state.get('iteration')} (updated `{state.get('updated_at')}`)",
        f"- **Baseline commit:** `{state.get('baseline_commit')}`",
        f"- **Surface coverage:** {len(surface)} total items ({unclassified} unclassified)",
        f"- **Subsystems:** {done_subs}/{len(subs)} complete ({len(qml_subs)} QML subsystems)",
        f"- **Defects:** {fixed_defects}/{len(defects)} `FIXED_AND_VERIFIED` ({len(qml_defects)} QML defects)",
    ]
    if cross:
        tlc = cross.get("tlc", {})
        spec_rel = tlc.get("spec", "")
        lines.append(
            f"- **Cross-module & escalation:** `{cross.get('status')}` "
            f"([spec]({base_url}/{spec_rel}), {tlc.get('states_generated', 0):,} states / "
            f"{tlc.get('distinct_states', 0):,} distinct / {tlc.get('violations', 0)} violations)"
        )

    lines.extend(["", "## QML subsystems & TLA+ specs", ""])
    for s in qml_subs:
        tlc = s.get("tlc", {})
        spec_rel = tlc.get("spec", "")
        sub_defects = [d["id"] for d in qml_defects if d["subsystem"] == s["id"]]
        defect_str = ", ".join(sub_defects) if sub_defects else "none"
        lines.append(
            f"- **`{s['id']}`** (`{s['status']}`): "
            f"[{Path(spec_rel).name}]({base_url}/{spec_rel}) "
            f"({tlc.get('states_generated', 0):,} states / {tlc.get('distinct_states', 0):,} distinct) "
            f"| defects: {defect_str}"
        )

    lines.extend(
        [
            "",
            "## Sync command",
            "",
            "Run after regenerating `audit-dashboard.html`:",
            "",
            "```bash",
            f"PYTHONUTF8=1 python C:/code/yasb/specs/_tools/sync_densho.py --dashboard-url {dashboard_url}",
            "```",
            "",
            "## Notes for next session",
            "",
            "- Defect review tasks (`QMLBAR-001`..`QMLMON-002`) sit in `todo` for PR sign-off, each linked to its counterexample trace and TLA+ spec.",
            "- Before opening a PR, exclude evaluation artifacts (`audit-state.json`, `audit-dashboard.html`, `specs/`) from the PR diff.",
            "- Live PyQt6/QML suite (`tests/fv/test_qml_*_fv.py` + `tests/qml/`): 191 passed under `C:/code/yasb/.venv` (Python 3.15); `ruff check src` and `compileall` clean.",
        ]
    )
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync audit-state.json status to densho via MCP stdio")
    parser.add_argument("--repo", type=Path, default=DEFAULT_REPO)
    parser.add_argument("--project", default="tla-yasb")
    parser.add_argument("--dashboard-url", default=DEFAULT_DASHBOARD_URL)
    parser.add_argument("--bun", type=Path, default=DEFAULT_BUN)
    parser.add_argument("--densho-main", type=Path, default=DEFAULT_DENSHO_MAIN)
    parser.add_argument("--source", default="pi")
    parser.add_argument("--sync-defects", action="store_true", help="Create missing QML defect review tasks")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    state = json.loads((args.repo / "audit-state.json").read_text(encoding="utf-8"))
    handoff_body = build_handoff(state, args.dashboard_url)

    client = DenshoMcpClient(args.bun, args.densho_main)
    try:
        ctx = client.call("get_context", {"project": args.project, "notes": "none"})
        existing_tasks = client.call("list_tasks", {"project": args.project, "status": "all", "limit": 500})
        cur_handoff_raw = ctx.get("handoff")
        cur_handoff: dict[str, Any] = cast(dict[str, Any], cur_handoff_raw) if isinstance(cur_handoff_raw, dict) else {}
        expected_version = int(cur_handoff.get("version", 0))
        handoff_changed = str(cur_handoff.get("body", "")) != handoff_body

        to_create: list[dict[str, Any]] = []
        if args.sync_defects:
            base_url = args.dashboard_url.rsplit("/", 1)[0]
            titles = [t["title"] for t in existing_tasks]
            sev_prio = {"critical": 0, "high": 1, "medium": 2, "low": 3}
            for d in state.get("defects", []):
                if d.get("origin") != "new_qml_e01ca820":
                    continue
                did = d["id"]
                if any(did in title for title in titles):
                    continue
                trace_url = f"{base_url}/{d.get('trace_file', '')}"
                to_create.append(
                    {
                        "title": f"Review {did}: {d['title'][:72]}",
                        "body": (
                            f"Review & sign off fix for **{did}** (`{d.get('severity')}`, `{d.get('status')}`).\n\n"
                            f"- **Dashboard:** [Audit Dashboard]({args.dashboard_url})\n"
                            f"- **Trace:** [{Path(d.get('trace_file', '')).name}]({trace_url})\n"
                            f"- **Location:** `{d.get('file_line')}`\n"
                            f"- **Property violated:** `{d.get('property_violated')}`\n"
                            f"- **Root cause:** {d.get('root_cause')}\n"
                            f"- **Fix applied:** {d.get('minimal_fix')}"
                        ),
                        "priority": sev_prio.get(d.get("severity", "medium"), 2),
                        "tags": ["qml", "defect", d.get("severity", "medium"), d.get("subsystem", "")],
                    }
                )

        if args.dry_run:
            print(
                json.dumps(
                    {
                        "dry_run": True,
                        "project": args.project,
                        "expected_version": expected_version,
                        "handoff_changed": handoff_changed,
                        "missing_defect_tasks": len(to_create),
                    },
                    indent=2,
                )
            )
            return 0

        result: dict[str, Any] = {"project": args.project, "handoff_updated": False, "created_tasks": 0}
        if handoff_changed:
            wh = client.call(
                "write_handoff",
                {
                    "project": args.project,
                    "body": handoff_body,
                    "expected_version": expected_version,
                    "source": args.source,
                },
            )
            result["handoff_updated"] = True
            result["handoff_version"] = wh["version"]
        if to_create:
            ct = client.call("create_tasks", {"project": args.project, "tasks": to_create, "source": args.source})
            result["created_tasks"] = ct["created"]
        print(json.dumps(result, indent=2))
        return 0
    finally:
        client.close()


if __name__ == "__main__":
    raise SystemExit(main())
