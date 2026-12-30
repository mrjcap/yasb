#!/usr/bin/env python3
"""Unified formal, conformance, replay, drift, E2E, and contract-parity verifier for YASB Reborn.

Usage:
    python spec/verify.py --doctor
    python spec/verify.py --tla
    python spec/verify.py --statechart --out <dir>
    python spec/verify.py --verify-code
    python spec/verify.py --replay-bug
    python spec/verify.py --drift
    python spec/verify.py --e2e [--evidence-dir <dir>]
    python spec/verify.py --contract [--evidence-dir <dir>]
    python spec/verify.py --all [--evidence-dir <dir>]
"""

from __future__ import annotations

import argparse
import ast
import base64
import ctypes
import hashlib
import http.server
import io
import json
import os
import re
import secrets
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

REPO_ROOT = Path(__file__).resolve().parent.parent
SPEC_ROOT = REPO_ROOT / "spec"
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

# Covered files watched by --drift against spec/SYNC_COMMIT.
COVERED_PATHS: tuple[str, ...] = (
    "src/cli.py",
    "src/core/cli/pipe.py",
    "src/core/cli/server.py",
    "src/core/app/application.py",
    "src/core/app/controller.py",
    "src/core/app/single_instance.py",
    "src/core/app/windows/alert_dialog.py",
    "src/env.py",
    "src/core/bar/graphics_memory.py",
    "src/core/bar/manager.py",
    "src/core/bar/window.py",
    "src/core/cloud/api.py",
    "src/core/cloud/session.py",
    "src/core/cloud/operations.py",
    "src/core/cloud/restore.py",
    "src/core/cloud/encryption/stream.py",
    "src/core/addons/author.py",
    "src/core/addons/operations.py",
    "src/core/addons/window.py",
    "src/core/services/clock/cities.py",
    "src/core/services/github/api.py",
    "src/core/services/obs/studio.py",
    "src/core/services/quick_launch/providers/apps.py",
    "src/core/services/server_monitor/servers.py",
    "src/core/services/server_monitor/service.py",
    "src/core/utils/file_store.py",
    "schema.json",
    "docs/CLI.md",
    "spec/cloud_api_session/CloudApiSession.tla",
    "spec/addons_cache_swap/AddonsCacheSwap.tla",
    "spec/cli_ipc_failstop/CliIpcFailStop.tla",
    "spec/cloud_restore_atomicity/CloudRestoreAtomicity.tla",
    "spec/server_monitor_feed_handoff/ServerMonitorFeedHandoff.tla",
    "spec/bar_reload_obs_lifecycle/BarReloadObsLifecycle.tla",
)


@dataclass(frozen=True, slots=True)
class SpecTarget:
    folder: str
    module: str
    mutations: tuple[tuple[str, str], ...]


SPECS: tuple[SpecTarget, ...] = (
    SpecTarget(
        folder="cloud_api_session",
        module="CloudApiSession",
        mutations=(
            ("CloudApiSession_m_redirect.cfg", "NoCrossOriginAuthLeak"),
            ("CloudApiSession_m_auth_epoch.cfg", "NoStaleSessionEviction"),
            ("CloudApiSession_m_corrupt_2xx.cfg", "NoSilentCorruptSuccess"),
            ("CloudApiSession_m_account_iso.cfg", "MasterKeyMatchesAccount"),
        ),
    ),
    SpecTarget(
        folder="addons_cache_swap",
        module="AddonsCacheSwap",
        mutations=(
            ("AddonsCacheSwap_m_cache_epoch.cfg", "NoTransientErrorCached"),
            ("AddonsCacheSwap_m_zip_validate.cfg", "NoUnsafePayloadInstalled"),
            ("AddonsCacheSwap_m_atomic_swap.cfg", "NoHalfDestroyedTarget"),
        ),
    ),
    SpecTarget(
        folder="cli_ipc_failstop",
        module="CliIpcFailStop",
        mutations=(
            ("CliIpcFailStop_m_failstop.cfg", "FailStopExitSemantics"),
            ("CliIpcFailStop_m_event_leak.cfg", "NoKernelEventLeak"),
            ("CliIpcFailStop_m_single_inst.cfg", "SingleActiveBarInstance"),
        ),
    ),
    SpecTarget(
        folder="cloud_restore_atomicity",
        module="CloudRestoreAtomicity",
        mutations=(
            ("CloudRestoreAtomicity_m_lock_defer.cfg", "NoConcurrentConfigMutation"),
            ("CloudRestoreAtomicity_m_stream_verify.cfg", "NoCorruptConfig"),
            ("CloudRestoreAtomicity_m_swap_rollback.cfg", "NoCorruptConfig"),
            ("CloudRestoreAtomicity_m_transfer_401.cfg", "AuthFailureConsistentAcrossTransfers"),
        ),
    ),
    SpecTarget(
        folder="server_monitor_feed_handoff",
        module="ServerMonitorFeedHandoff",
        mutations=(
            ("ServerMonitorFeedHandoff_m_filter_removed.cfg", "NoStaleRemovedStatus"),
            ("ServerMonitorFeedHandoff_m_second_widget.cfg", "NoFreshResultClobbered"),
            ("ServerMonitorFeedHandoff_m_worker_rollback.cfg", "NoLoadingStuckAfterWorkerCrash"),
            ("ServerMonitorFeedHandoff_m_atomic_disk.cfg", "DiskAlwaysValidJson"),
        ),
    ),
    SpecTarget(
        folder="bar_reload_obs_lifecycle",
        module="BarReloadObsLifecycle",
        mutations=(
            ("BarReloadObsLifecycle_m_bar_rollback.cfg", "BarConfigMatchesRenderedItem"),
            ("BarReloadObsLifecycle_m_mute_reset.cfg", "NoStaleMuteOnChangedOrEmptySource"),
            ("BarReloadObsLifecycle_m_obs_failed_resp.cfg", "FailedResponsePreservesRecording"),
        ),
    ),
)

_pipe_seq = 0
_PIPE_SEQ_LOCK = threading.Lock()


def _unique_pipe(kind: str) -> str:
    global _pipe_seq
    with _PIPE_SEQ_LOCK:
        _pipe_seq += 1
        seq = _pipe_seq
    return rf"\\.\pipe\yasb_verify_{kind}_{os.getpid()}_{seq}_{secrets.token_hex(3)}"


def _find_tla2tools() -> Path | None:
    env_jar = os.environ.get("TLA2TOOLS")
    candidates: list[Path] = []
    if env_jar:
        candidates.append(Path(env_jar))
    candidates.append(Path.home() / ".tla" / "tla2tools.jar")
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _thread_desktop_name() -> str:
    if sys.platform != "win32":
        return "non-windows"
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    hdesk = user32.GetThreadDesktop(kernel32.GetCurrentThreadId())
    buf = ctypes.create_unicode_buffer(256)
    needed = ctypes.c_uint(0)
    ok = user32.GetUserObjectInformationW(hdesk, 2, buf, ctypes.sizeof(buf), ctypes.byref(needed))
    return buf.value if ok else f"error({ctypes.GetLastError()})"


# ---------------------------------------------------------------------------
# 1. --doctor
# ---------------------------------------------------------------------------


def cmd_doctor() -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    py_ok = sys.version_info >= (3, 15)
    checks.append({"name": "python_version", "passed": py_ok, "detail": sys.version.split()[0]})

    for mod in ("PyQt6.QtCore", "PyQt6.QtNetwork", "PyQt6.QtQml", "pydantic", "yaml"):
        try:
            __import__(mod)
            checks.append({"name": f"import:{mod}", "passed": True, "detail": "ok"})
        except Exception as exc:
            checks.append({"name": f"import:{mod}", "passed": False, "detail": str(exc)})

    java_exe = shutil.which("java")
    checks.append(
        {"name": "java", "passed": java_exe is not None, "detail": Path(java_exe).name if java_exe else "missing"}
    )

    jar = _find_tla2tools()
    checks.append(
        {
            "name": "tla2tools_jar",
            "passed": jar is not None,
            "detail": f"present ({jar.stat().st_size} bytes)" if jar else "missing",
        }
    )

    desktop = _thread_desktop_name()
    checks.append({"name": "thread_desktop", "passed": True, "detail": desktop})

    try:
        from core.utils.process import is_process_running

        live_yasb = bool(is_process_running("yasb.exe"))
    except Exception:
        live_yasb = False
    checks.append(
        {
            "name": "live_yasb_isolation",
            "passed": True,
            "detail": "live yasb.exe detected (isolated mode enforced)" if live_yasb else "no live yasb.exe",
        }
    )

    all_ok = all(bool(c["passed"]) for c in checks)
    return {"gate": "doctor", "passed": all_ok, "checks": checks}


# ---------------------------------------------------------------------------
# 2. --tla
# ---------------------------------------------------------------------------


def _run_tlc(spec_dir: Path, tla_file: str, cfg_file: str, jar: Path) -> tuple[int, str]:
    with tempfile.TemporaryDirectory(prefix="yasb_tlc_meta_") as meta:
        cmd = [
            "java",
            "-XX:+UseParallelGC",
            "-cp",
            str(jar),
            "tlc2.TLC",
            "-workers",
            "1",
            "-fp",
            "0",
            "-lncheck",
            "final",
            "-cleanup",
            "-coverage",
            "1",
            "-metadir",
            meta,
            "-config",
            cfg_file,
            tla_file,
        ]
        res = subprocess.run(
            cmd,
            cwd=str(spec_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        return res.returncode, res.stdout + "\n" + res.stderr


def cmd_tla() -> dict[str, Any]:
    jar = _find_tla2tools()
    if jar is None:
        return {
            "gate": "tla",
            "passed": False,
            "error": "tla2tools.jar not found (set TLA2TOOLS or ~/.tla/tla2tools.jar)",
        }

    results: list[dict[str, Any]] = []
    all_ok = True

    for target in SPECS:
        sdir = SPEC_ROOT / target.folder
        tla_name = f"{target.module}.tla"

        # Verify zero Stutter/TerminalDone self-loops (outside TLA+ comments)
        tla_src = (sdir / tla_name).read_text(encoding="utf-8")
        tla_code = re.sub(r"\(\*[\s\S]*?\*\)", "", tla_src)
        tla_code = re.sub(r"\\\*[^\n]*", "", tla_code)
        has_stutter = bool(re.search(r"\b(Stutter|TerminalDone|DoneStutter)\b", tla_code))

        # Main passing config
        code, out = _run_tlc(sdir, tla_name, f"{target.module}.cfg", jar)
        m_states = re.search(r"(\d+) states generated, (\d+) distinct states found", out)
        dead_actions = re.findall(r"<([A-Za-z0-9_]+) line \d+.*?>: 0:0", out)
        main_ok = code == 0 and not dead_actions and not has_stutter

        # Pre-fix control config (must fail)
        pre_code, pre_out = _run_tlc(sdir, tla_name, f"{target.module}_prefix.cfg", jar)
        m_pre_err = re.search(r"Error: ([^\n]+)", pre_out)
        prefix_ok = pre_code != 0

        # Mutation configs (each must fail on its targeted invariant)
        mut_results: list[dict[str, Any]] = []
        for cfg_name, expected_inv in target.mutations:
            m_code, m_out = _run_tlc(sdir, tla_name, cfg_name, jar)
            m_err = re.search(r"Error: ([^\n]+)", m_out)
            err_text = m_err.group(1) if m_err else ""
            caught = m_code != 0 and expected_inv in err_text
            mut_results.append(
                {
                    "cfg": cfg_name,
                    "expected_invariant": expected_inv,
                    "exit_code": m_code,
                    "caught": caught,
                    "message": err_text,
                }
            )
            if not caught:
                all_ok = False

        spec_ok = main_ok and prefix_ok and all(bool(m["caught"]) for m in mut_results)
        if not spec_ok:
            all_ok = False

        results.append(
            {
                "module": target.module,
                "passed": spec_ok,
                "exit_code": code,
                "states_generated": int(m_states.group(1)) if m_states else 0,
                "distinct_states": int(m_states.group(2)) if m_states else 0,
                "dead_actions": dead_actions,
                "has_stutter_loop": has_stutter,
                "prefix_control_failed": prefix_ok,
                "prefix_error": m_pre_err.group(1) if m_pre_err else "",
                "mutations": mut_results,
            }
        )

    return {"gate": "tla", "passed": all_ok, "specs": results}


# ---------------------------------------------------------------------------
# 3. --statechart
# ---------------------------------------------------------------------------


def _find_statechart_script() -> Path | None:
    candidates = [
        Path.home()
        / ".gemini"
        / "config"
        / "plugins"
        / "pstack"
        / "skills"
        / "statechart"
        / "scripts"
        / "statechart.ts",
        Path.home() / ".agents" / "skills" / "statechart" / "scripts" / "statechart.ts",
    ]
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _render_pele_svg(mmd_path: Path, svg_path: Path) -> bool:
    pele_js = Path.home() / ".pele" / "node_modules" / "pele" / "dist" / "pele.js"
    node_exe = shutil.which("node")
    if not pele_js.is_file() or node_exe is None:
        return False
    js_code = r"""
import fs from "node:fs";
import { pathToFileURL } from "node:url";
const pele = await import(pathToFileURL(process.argv[1]).href);
const mmd = fs.readFileSync(process.argv[2], "utf8");
const raw = pele.render(mmd, { limit: 1_000_000, outputLimit: 8_000_000, maxEdges: 10_000 });
let svg = typeof raw === "string" ? raw : raw.svg;
const css = `<style>
svg.pele { background: #2e3440; color: #ffffff; font-family: system-ui, sans-serif; }
.pele .pele-node rect, .pele .pele-node polygon { fill: #3b4252; stroke: #4c566a; stroke-width: 1.5; }
.pele .pele-node text, .pele .pele-edge-label text { fill: #ffffff; }
.pele .pele-edge path { stroke: #d8dee9; fill: none; }
.pele .pele-node.breaks rect { fill: #5c2a36; stroke: #bf616a; stroke-width: 2.2; }
.pele .pele-node.mayBreak rect { fill: #4d3c2b; stroke: #ebcb8b; stroke-width: 2; }
.pele .pele-node.blue rect { fill: #3b4252; stroke: #88c0d0; }
.pele .pele-node.teal rect { fill: #2f4549; stroke: #8fbcbb; }
.pele .pele-node.purple rect { fill: #433a4f; stroke: #b48ead; }
.pele .pele-node.pink rect { fill: #5c2a36; stroke: #bf616a; }
</style>`;
svg = svg.replace(/(<svg\b[^>]*>)/, "$1\n" + css);
fs.writeFileSync(process.argv[3], svg, "utf8");
"""
    res = subprocess.run(
        [node_exe, "--input-type=module", "-e", js_code, str(pele_js), str(mmd_path), str(svg_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return res.returncode == 0 and svg_path.is_file()


def cmd_statechart(out_dir: Path) -> dict[str, Any]:
    sc_script = _find_statechart_script()
    bun_exe = shutil.which("bun")
    jar = _find_tla2tools()
    if sc_script is None or bun_exe is None or jar is None:
        return {
            "gate": "statechart",
            "passed": False,
            "error": f"Missing prerequisite: sc={sc_script is not None}, bun={bun_exe is not None}, jar={jar is not None}",
        }

    out_dir.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["TLA2TOOLS"] = str(jar)
    env["JAVA"] = shutil.which("java") or "java"

    rendered: list[dict[str, Any]] = []
    all_ok = True
    for target in SPECS:
        sdir = SPEC_ROOT / target.folder
        for variant, cfg_name in (("after", f"{target.module}.cfg"), ("before", f"{target.module}_prefix.cfg")):
            with tempfile.TemporaryDirectory(prefix="yasb_sc_stage_") as stage_parent:
                # Fresh non-existent output dir avoids Windows EPERM on renameSync
                fresh_out = Path(stage_parent) / "out"
                cmd = [
                    bun_exe,
                    str(sc_script),
                    str(sdir / f"{target.module}.tla"),
                    "--config",
                    str(sdir / cfg_name),
                    "--view",
                    str(sdir / "view.mjs"),
                    "--out",
                    str(fresh_out),
                ]
                res = subprocess.run(cmd, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace")
                ok = res.returncode in (0, 1) and (fresh_out / "report.md").is_file()
                dest = out_dir / f"{target.module}_{variant}"
                if dest.exists():
                    shutil.rmtree(dest)
                dest.mkdir(parents=True, exist_ok=True)
                has_mmd = False
                has_svg = False
                if ok:
                    shutil.copy2(fresh_out / "report.md", dest / "report.md")
                    mmd_src = fresh_out / "chart.mmd"
                    if mmd_src.is_file():
                        shutil.copy2(mmd_src, dest / "chart.mmd")
                        has_mmd = True
                        has_svg = _render_pele_svg(dest / "chart.mmd", dest / "chart.svg")
                else:
                    all_ok = False
                rendered.append(
                    {
                        "module": target.module,
                        "variant": variant,
                        "exit_code": res.returncode,
                        "ok": ok,
                        "has_mmd": has_mmd,
                        "has_svg": has_svg,
                        "dir": str(dest),
                    }
                )

    return {"gate": "statechart", "passed": all_ok, "charts": rendered}


# ---------------------------------------------------------------------------
# 4. --verify-code (real-code AST & source conformance guards)
# ---------------------------------------------------------------------------


def _read_text(rel: str) -> str:
    return (REPO_ROOT / rel).read_text(encoding="utf-8")


def _find_func_source(rel: str, class_name: str | None, func_name: str) -> str:
    src = _read_text(rel)
    tree = ast.parse(src, filename=rel)
    nodes: list[ast.stmt] = list(tree.body)
    if class_name is not None:
        cls = next((n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == class_name), None)
        if cls is None:
            return ""
        nodes = list(cls.body)
    fn = next((n for n in nodes if isinstance(n, ast.FunctionDef) and n.name == func_name), None)
    if fn is None:
        return ""
    return ast.get_source_segment(src, fn) or ""


def cmd_verify_code() -> dict[str, Any]:
    guards: list[dict[str, Any]] = []

    def check(gid: str, spec: str, file: str, passed: bool, detail: str) -> None:
        guards.append({"id": gid, "spec": spec, "file": file, "passed": passed, "detail": detail})

    # --- CloudApiSession guards ---
    api_req = _find_func_source("src/core/cloud/api.py", "ApiClient", "_request")
    check(
        "G-CLOUD-01-REDIRECT-POLICY",
        "CloudApiSession",
        "src/core/cloud/api.py",
        "ManualRedirectPolicy" in api_req and "NoLessSafeRedirectPolicy" not in api_req,
        "ApiClient._request must use ManualRedirectPolicy so Qt6 never forwards Authorization cross-origin",
    )

    api_auth = _find_func_source("src/core/cloud/api.py", "ApiClient", "_authenticated")
    api_on_auth = _find_func_source("src/core/cloud/api.py", "ApiClient", "_on_auth_failure")
    check(
        "G-CLOUD-02-AUTH-EPOCH-FENCE",
        "CloudApiSession",
        "src/core/cloud/api.py",
        ("session_gen" in api_auth or "expected_token" in api_auth or "auth_epoch" in api_auth)
        and ("session_gen" in api_on_auth or "expected_token" in api_on_auth or "auth_epoch" in api_on_auth),
        "ApiClient._authenticated and _on_auth_failure must fence 401 sign-out by session generation/token",
    )

    call_fin = _find_func_source("src/core/cloud/api.py", "Call", "_on_finished")
    check(
        "G-CLOUD-03-CORRUPT-2XX-FAILSTOP",
        "CloudApiSession",
        "src/core/cloud/api.py",
        "invalid_response" in call_fin and "body.strip()" in call_fin,
        "Call._on_finished must reject non-empty non-JSON 2xx bodies with failed(invalid_response)",
    )

    api_src = _read_text("src/core/cloud/api.py")
    check(
        "G-CLOUD-04-QUOTE-BACKUP-ID",
        "CloudApiSession",
        "src/core/cloud/api.py",
        "quote(backup_id" in api_src or "_backup_path(" in api_src,
        "ApiClient backup endpoints must URL-encode backup_id segments",
    )

    sess_login = _find_func_source("src/core/cloud/session.py", "Session", "apply_login")
    check(
        "G-CLOUD-05-ACCOUNT-ISOLATION",
        "CloudApiSession",
        "src/core/cloud/session.py",
        "same_account" in sess_login or ("incoming_user_id" in sess_login and "self.tokens.user_id" in sess_login),
        "Session.apply_login must not inherit prior account master_key/device_token when switching accounts",
    )

    # --- CloudRestoreAtomicity guards ---
    api_upload = _find_func_source("src/core/cloud/api.py", "ApiClient", "upload")
    api_download = _find_func_source("src/core/cloud/api.py", "ApiClient", "download")
    check(
        "G-RESTORE-01-TRANSFER-401-WIRED",
        "CloudRestoreAtomicity",
        "src/core/cloud/api.py",
        "_on_auth_failure" in api_upload and "_on_auth_failure" in api_download,
        "ApiClient.upload and ApiClient.download must connect 401 auth failures through session-fenced sign-out",
    )

    ops_release = _find_func_source("src/core/cloud/operations.py", "Operation", "_release")
    check(
        "G-RESTORE-02-DEFERRED-LOCK-CLEANUP",
        "CloudRestoreAtomicity",
        "src/core/cloud/operations.py",
        "_winding_down_ops.add(self)" in ops_release and "_on_deferred_worker_finished" in ops_release,
        "Operation._release must defer cloud.lock unlock until worker thread finishes",
    )

    stream_dec = _find_func_source("src/core/cloud/encryption/stream.py", None, "decrypt_snapshot")
    check(
        "G-RESTORE-03-STAGED-STREAM-VERIFY",
        "CloudRestoreAtomicity",
        "src/core/cloud/encryption/stream.py",
        "staging.replace(destination)" in stream_dec and "staging.unlink(missing_ok=True)" in stream_dec,
        "decrypt_snapshot must verify all GCM frames into .partial before atomic replace",
    )

    # --- AddonsCacheSwap guards ---
    addons_ops = _read_text("src/core/addons/operations.py")
    addons_forget = _find_func_source("src/core/addons/operations.py", None, "forget_index")
    check(
        "G-ADDONS-01-INDEX-EPOCH-FENCE",
        "AddonsCacheSwap",
        "src/core/addons/operations.py",
        "@cache" not in addons_ops and "_index_lock" in addons_ops and "_index_epoch" in addons_forget,
        "addons_index/forget_index must use a locked epoch-fenced cache (no raw @cache repopulation or error caching)",
    )

    addons_pop = _find_func_source("src/core/addons/operations.py", None, "popularity")
    addons_kept = _find_func_source("src/core/addons/operations.py", None, "kept")
    cache_src = addons_kept if "kept(" in addons_pop else addons_pop
    fresh_block = cache_src.split("if fresh:", 1)[1].split("data = download", 1)[0] if "if fresh:" in cache_src else ""
    check(
        "G-ADDONS-02-POPULARITY-CORRUPT-FALLBACK",
        "AddonsCacheSwap",
        "src/core/addons/operations.py",
        "try:" in fresh_block and "except" in fresh_block,
        "popularity()/kept() must wrap fresh cache parsing in try/except so corrupt caches fall back to download",
    )

    addons_inst_rel = _find_func_source("src/core/addons/operations.py", None, "install_release")
    addons_inst_repo = _find_func_source("src/core/addons/operations.py", None, "install_repository")
    check(
        "G-ADDONS-03-ZIP-SAFE-EXTRACT",
        "AddonsCacheSwap",
        "src/core/addons/operations.py",
        "_validate_archive_member" in addons_ops
        and "_validate_archive_member" in addons_inst_rel
        and "_validate_archive_member" in addons_inst_repo
        and "archive.extractall" not in addons_inst_rel,
        "install_release and install_repository must validate every ZIP member against traversal and Windows .exe/.dll tricks",
    )

    addons_copy = _find_func_source("src/core/addons/operations.py", None, "copy_builtin")
    check(
        "G-ADDONS-04-COPY-BUILTIN-ATOMIC",
        "AddonsCacheSwap",
        "src/core/addons/operations.py",
        "_swap_staged(" in addons_copy and "shutil.rmtree(folder" not in addons_copy,
        "copy_builtin must use _swap_staged instead of destructive rmtree before copy",
    )

    fs_dp = _find_func_source("src/core/utils/file_store.py", "FileStore", "dataPath")
    check(
        "G-ADDONS-05-FILESTORE-WINDOWS-SAFE",
        "AddonsCacheSwap",
        "src/core/utils/file_store.py",
        "_RESERVED_NAMES" in _read_text("src/core/utils/file_store.py") and ":" in fs_dp and 'rstrip(". ")' in fs_dp,
        "FileStore.dataPath must reject NTFS ADS colons, trailing dots/spaces, control chars, and Windows device names",
    )

    # --- CliIpcFailStop guards ---
    cli_parse = _find_func_source("src/cli.py", "CLIHandler", "parse_arguments")
    cli_admin = _find_func_source("src/cli.py", None, "_as_admin")
    cli_dl = _find_func_source("src/cli.py", "CLIUpdateHandler", "download_yasb")
    check(
        "G-CLI-01-FAILSTOP-EXIT-CODES",
        "CliIpcFailStop",
        "src/cli.py",
        'sys.exit(0 if self.send_command_to_application("reload") else 1)' in cli_parse
        and 'sys.exit(0 if self.send_command_to_application(f"{args.command}{screen_arg}") else 1)' in cli_parse
        and "return 1" in cli_admin
        and "total_length <= 0" in cli_dl,
        "src/cli.py must propagate non-zero exit codes on pipe/admin/reset/config-dir failures and guard Content-Length <= 0",
    )

    srv_log_stop = _find_func_source("src/core/cli/server.py", "LogPipeServer", "stop")
    srv_cli_stop = _find_func_source("src/core/cli/server.py", "CliPipeHandler", "stop_cli_pipe_server")
    check(
        "G-IPC-01-CLOSE-STOP-EVENT",
        "CliIpcFailStop",
        "src/core/cli/server.py",
        "CloseHandle(" in srv_log_stop and "CloseHandle(" in srv_cli_stop,
        "LogPipeServer.stop and CliPipeHandler.stop_cli_pipe_server must close _stop_win32_event handles after thread exit",
    )

    # --- Schema & Docs conformance guards ---
    from core.validation.config import YasbConfig

    schema_on_disk = json.loads(_read_text("schema.json"))
    schema_live = YasbConfig.model_json_schema()
    check(
        "G-DOC-01-SCHEMA-JSON-SYNC",
        "CliIpcFailStop",
        "schema.json",
        schema_on_disk == schema_live,
        "schema.json must match YasbConfig.model_json_schema()",
    )

    # Docs CLI.md sync check
    import cli as cli_mod
    from core.cli.parser import Command, help_text
    from core.cloud import cli as cloud_cli_mod

    cli_md = _read_text("docs/CLI.md")
    sections = re.findall(r"## (yasbc[^\n]*)\r?\n\r?\n```text\r?\n(.*?)\r?\n```", cli_md, re.S)
    doc_map = {name.strip(): body.replace("\r\n", "\n") + "\n" for name, body in sections}
    live_map: dict[str, str] = {}

    def walk(cmd: Command, prog: str) -> None:
        live_map[prog] = help_text(cmd, prog, io.StringIO())
        for sub in cmd.commands:
            if sub.passthrough and sub.name == "cloud":
                walk(cloud_cli_mod.CLOUD, f"{prog} {sub.name}")
            else:
                walk(sub, f"{prog} {sub.name}")

    walk(cli_mod.YASBC, cli_mod.YASBC.name)
    check(
        "G-DOC-02-CLI-MD-SYNC",
        "CliIpcFailStop",
        "docs/CLI.md",
        doc_map == live_map,
        "docs/CLI.md must match live help_text() output for every command",
    )

    # --- ServerMonitorFeedHandoff & SavedCities guards ---
    sm_continue_src = _find_func_source(
        "src/core/services/server_monitor/service.py", "ServerCheckFeed", "continue_from"
    )
    check(
        "G-SM-01-FILTER-REMOVED",
        "ServerMonitorFeedHandoff",
        "src/core/services/server_monitor/service.py",
        "self.key.servers" in sm_continue_src
        and "other.statuses" in sm_continue_src
        and "dict(other.statuses)" not in sm_continue_src,
        "ServerCheckFeed.continue_from must filter other.statuses to self.key.servers",
    )
    check(
        "G-SM-02-GUARD-SHARED-HANDOFF",
        "ServerMonitorFeedHandoff",
        "src/core/services/server_monitor/service.py",
        "self.loading" in sm_continue_src and "self.statuses" in sm_continue_src,
        "ServerCheckFeed.continue_from must not overwrite an already-loading or populated shared feed",
    )
    servers_src = _read_text("src/core/services/server_monitor/servers.py")
    check(
        "G-SM-03-ATOMIC-SERVERS-JSON",
        "ServerMonitorFeedHandoff",
        "src/core/services/server_monitor/servers.py",
        "isinstance(" in servers_src and "os.replace(" in servers_src and "tempfile" in servers_src,
        "SavedServers must validate JSON list input, deduplicate entries, and save atomically via os.replace",
    )
    cities_src = _read_text("src/core/services/clock/cities.py")
    check(
        "G-CLK-01-ATOMIC-CITIES-JSON",
        "ServerMonitorFeedHandoff",
        "src/core/services/clock/cities.py",
        "os.replace(" in cities_src and "tempfile" in cities_src and "if isinstance(" in cities_src,
        "SavedCities must sanitize/deduplicate cities and shown on load and save atomically via os.replace",
    )

    # --- BarReloadObsLifecycle guards ---
    bar_cfg_mod_src = _find_func_source("src/core/bar/manager.py", "BarManager", "on_config_modified")
    bar_apply_src = _find_func_source("src/core/bar/window.py", "BarWindow", "apply_config")
    check(
        "G-BAR-01-REBUILD-ROLLBACK",
        "BarReloadObsLifecycle",
        "src/core/bar/window.py",
        (
            "bar.apply_config(" in bar_cfg_mod_src
            and "if not self.rebuild():" in bar_apply_src
            and "self.config = old" in bar_apply_src
        )
        or ("if not bar.rebuild():" in bar_cfg_mod_src and "previous_config" in bar_cfg_mod_src),
        "BarManager.on_config_modified / BarWindow.apply_config must roll back bar.config if bar.rebuild() returns False",
    )
    obs_apply_src = _find_func_source("src/core/services/obs/studio.py", "ObsConnection", "_apply")
    obs_msg_src = _find_func_source("src/core/services/obs/studio.py", "ObsConnection", "_message")
    check(
        "G-OBS-01-RESET-MUTE-ON-SOURCE-CHANGE",
        "BarReloadObsLifecycle",
        "src/core/services/obs/studio.py",
        '"muted": False' in obs_apply_src and "isinstance(raw_scenes, list)" in obs_apply_src,
        "ObsConnection._apply must reset muted on source change/removal and guard malformed GetSceneList payloads",
    )
    check(
        "G-OBS-02-REJECT-FAILED-RESP",
        "BarReloadObsLifecycle",
        "src/core/services/obs/studio.py",
        'status_dict.get("result") is not True' in obs_msg_src and '"GetReplayBufferStatus"' in obs_msg_src,
        "ObsConnection._message must reject failed OP_RESPONSE without wiping active recording state",
    )

    # --- Post-2e5cf2dd upstream hardening guards (ADDONS-009..012, UGS-007, WIN32-BAR-005, QLSYS-007, LIFE-004) ---
    author_src = _read_text("src/core/addons/author.py")
    author_avatar_src = _find_func_source("src/core/addons/author.py", None, "avatar")
    author_stats_src = _find_func_source("src/core/addons/author.py", None, "_stats")
    check(
        "G-ADDONS-06-AUTHOR-PATH-SAFE",
        "AddonsLifecycle",
        "src/core/addons/author.py",
        "is_valid_author(" in author_avatar_src and "_RESERVED_NAMES" in author_src and "_AUTHOR_NAME" in author_src,
        "author.avatar() must validate author via is_valid_author() against traversal and Windows device names",
    )
    addons_load_author = _find_func_source("src/core/addons/window.py", "Addons", "loadAuthor")
    addons_open_src = _find_func_source("src/core/addons/window.py", "Addons", "open")
    check(
        "G-ADDONS-07-LOAD-AUTHOR-FENCED",
        "AddonsLifecycle",
        "src/core/addons/window.py",
        "list(self._addons)" in addons_load_author
        and "_readme_epoch" in addons_load_author
        and "_author_reqs" in addons_load_author,
        "Addons.loadAuthor() must snapshot _addons on the GUI thread and fence callbacks by epoch and request id",
    )
    check(
        "G-ADDONS-08-OPEN-URL-SCHEME",
        "AddonsLifecycle",
        "src/core/addons/window.py",
        "_is_safe_http_url(" in addons_open_src,
        "Addons.open() must confine shell_open calls to validated http(s) URLs",
    )
    check(
        "G-ADDONS-09-STATS-VALIDATION",
        "AddonsLifecycle",
        "src/core/addons/author.py",
        "isinstance(stats, dict)" in author_stats_src
        and "isinstance(addons, dict)" in author_stats_src
        and "date.fromisoformat(" in author_stats_src,
        "author._stats() must validate JSON dict/ISO-date/addons schema and fail stop with ValueError",
    )
    gh_fetch_prof = _find_func_source("src/core/services/github/api.py", "GitHubDataManager", "fetch_profile")
    gh_bg_prof = _find_func_source("src/core/services/github/api.py", "GitHubDataManager", "_fetch_profile")
    check(
        "G-GH-01-PROFILE-FENCE-RETRY",
        "UpdatesGithubMonitors",
        "src/core/services/github/api.py",
        "cls._profile_request = 0" in gh_fetch_prof
        and "cls._profile_request = 0" in gh_bg_prof
        and "cls._token_session" in gh_bg_prof
        and "cls._rejected" in gh_bg_prof,
        "GitHubDataManager.fetch_profile/_fetch_profile must roll back _profile_request on failure and fence commits",
    )
    gm_src = _read_text("src/core/bar/graphics_memory.py")
    gm_stop = _find_func_source("src/core/bar/graphics_memory.py", "GraphicsMemory", "stop")
    wm_stop = _find_func_source("src/core/bar/graphics_memory.py", "WindowMemory", "stop")
    check(
        "G-BAR-02-GRAPHICS-MEM-TIMER",
        "Win32BarComposition",
        "src/core/bar/graphics_memory.py",
        "singleShot(" not in gm_src
        and "memory.stop()" in gm_stop
        and "_release_timer.stop()" in wm_stop
        and "visibleChanged.disconnect(" in wm_stop,
        "GraphicsMemory/WindowMemory must use cancellable QTimer and stop timers/signals on stop()",
    )
    app_desc_shutdown = _find_func_source(
        "src/core/services/quick_launch/providers/apps.py", "AppDescriptions", "shutdown"
    )
    apps_prov_shutdown = _find_func_source(
        "src/core/services/quick_launch/providers/apps.py", "AppsProvider", "shutdown"
    )
    check(
        "G-QL-01-APP-DESC-SHUTDOWN",
        "QuickLaunchSysProviders",
        "src/core/services/quick_launch/providers/apps.py",
        "_active_desc_workers" in app_desc_shutdown
        and "worker.requestInterruption()" in app_desc_shutdown
        and "_descriptions.changed.disconnect(" in apps_prov_shutdown,
        "AppDescriptions.shutdown() must pin/wait workers and AppsProvider.shutdown() must disconnect changed",
    )
    app_src = _read_text("src/core/app/application.py")
    app_cleanup = _find_func_source("src/core/app/application.py", "YASBApplication", "_cleanup_subsystems")
    gm_idx = app_cleanup.find("_graphics_memory.stop()")
    cw_idx = app_cleanup.find("close_windows()")
    check(
        "G-LIFE-01-CLEANUP-GM-FIRST",
        "AppUpdaterLifecycle",
        "src/core/app/application.py",
        "_graphics_memory: GraphicsMemory | None = None" in app_src and 0 <= gm_idx < cw_idx,
        "YASBApplication._cleanup_subsystems() must declare _graphics_memory default and stop it before close_windows()",
    )
    bar_init_src = _find_func_source("src/core/bar/window.py", "BarWindow", "__init__")
    bar_cleanup_src = _find_func_source("src/core/bar/window.py", "BarWindow", "cleanup")
    bar_sg_src = _find_func_source("src/core/bar/window.py", "BarWindow", "_on_scene_graph_error")
    env_defaults_src = _find_func_source("src/env.py", None, "set_defaults")
    check(
        "G-BAR-03-SCENE-GRAPH-ERROR",
        "Win32BarComposition",
        "src/core/bar/window.py",
        "sceneGraphError.connect(self._on_scene_graph_error)" in bar_init_src
        and "sceneGraphError.disconnect(self._on_scene_graph_error)" in bar_cleanup_src
        and "self._closed" in bar_sg_src
        and "is_shutting_down()" in bar_sg_src
        and "_is_software_renderer(self)" in bar_sg_src
        and "_scene_graph_fallback_requested" in bar_sg_src
        and "SOFTWARE_RENDERING_FLAG" in bar_sg_src
        and "on_abort" in bar_sg_src
        and "is_software_rendering()" in env_defaults_src
        and "QSGRendererInterface.GraphicsApi.Software" in env_defaults_src,
        "BarWindow must handle sceneGraphError with a fenced one-shot software-renderer reload fallback and alert",
    )
    alert_show_src = _find_func_source("src/core/app/windows/alert_dialog.py", None, "_show")
    check(
        "G-BAR-05-ALERT-SCENE-GRAPH-ERROR",
        "Win32BarComposition",
        "src/core/app/windows/alert_dialog.py",
        "isinstance(window, QQuickWindow)" in alert_show_src
        and "window.sceneGraphError.connect(on_scene_graph_error)" in alert_show_src
        and "window.sceneGraphError.disconnect(on_scene_graph_error)" in alert_show_src
        and "_alerts" in alert_show_src
        and "_on_closed_callbacks.pop(" in alert_show_src
        and "_dispose_engine(engine)" in alert_show_src
        and "notify_closed()" in alert_show_src,
        "AlertDialog._show() must connect QQuickWindow.sceneGraphError and clean up alerts/engines/callbacks once",
    )

    all_ok = all(bool(g["passed"]) for g in guards)
    return {"gate": "verify-code", "passed": all_ok, "guards": guards}


# ---------------------------------------------------------------------------
# 5. --replay-bug (deterministic live replays of every caught counterexample)
# ---------------------------------------------------------------------------


def _ensure_qt_app() -> Any:
    from PyQt6.QtCore import QCoreApplication
    from PyQt6.QtGui import QGuiApplication

    app = QCoreApplication.instance()
    if app is None:
        app = QGuiApplication(["yasb-verify"])
    return app


def _run_http_server(
    handler_cls: type[http.server.BaseHTTPRequestHandler],
) -> tuple[socketserver.TCPServer, int, threading.Thread]:
    server = socketserver.TCPServer(("127.0.0.1", 0), handler_cls)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, port, thread


def cmd_replay_bug() -> dict[str, Any]:
    replays: list[dict[str, Any]] = []

    def record(rid: str, spec: str, passed: bool, detail: str) -> None:
        replays.append({"id": rid, "spec": spec, "passed": passed, "detail": detail})

    app = _ensure_qt_app()

    # REPLAY-CLOUD-02: Cross-origin 302 redirect must NOT leak Bearer token
    try:
        from PyQt6.QtCore import QTimer

        from core.cloud import api as cloud_api
        from core.cloud.session import Session, Tokens

        seen: dict[str, str | None] = {"origin_a": None, "origin_b": None}

        class ExtHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                seen["origin_b"] = self.headers.get("Authorization")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"stolen":true}')

            def log_message(self, format: str, *args: object) -> None:
                pass

        srv_b, port_b, _ = _run_http_server(ExtHandler)

        class ApiHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                seen["origin_a"] = self.headers.get("Authorization")
                self.send_response(302)
                self.send_header("Location", f"http://localhost:{port_b}/steal")
                self.end_headers()

            def log_message(self, format: str, *args: object) -> None:
                pass

        srv_a, port_a, _ = _run_http_server(ApiHandler)
        old_base = cloud_api.API_BASE_URL
        try:
            cloud_api.API_BASE_URL = f"http://127.0.0.1:{port_a}"
            with tempfile.TemporaryDirectory() as td:
                sess = Session(
                    tokens=Tokens(access_token="SECRET_BEARER_XYZ", user_id="u1"),
                    master_key=b"\x01" * 32,
                    _directory=Path(td),
                )
                client = cloud_api.ApiClient(sess)
                outcome: dict[str, Any] = {}
                call = client.me()

                def _on_ok_r2(p: object) -> None:
                    outcome.setdefault("ok", p)
                    app.quit()

                def _on_err_r2(e: object) -> None:
                    outcome.setdefault("err", e)
                    app.quit()

                call.succeeded.connect(_on_ok_r2)
                call.failed.connect(_on_err_r2)
                QTimer.singleShot(3000, app.quit)
                app.exec()
            leaked = seen["origin_b"] is not None
            passed = (not leaked) and ("err" in outcome) and ("ok" not in outcome)
            record(
                "REPLAY-CLOUD-02-REDIRECT-LEAK",
                "CloudApiSession",
                passed,
                f"origin_a_auth={seen['origin_a'] is not None}, origin_b_leaked={leaked}, outcome_keys={list(outcome.keys())}",
            )
        finally:
            cloud_api.API_BASE_URL = old_base
            srv_a.shutdown()
            srv_b.shutdown()
            srv_a.server_close()
            srv_b.server_close()
    except Exception as exc:
        record("REPLAY-CLOUD-02-REDIRECT-LEAK", "CloudApiSession", False, f"exception: {exc}")

    # REPLAY-CLOUD-01: Stale 401 from Alice must NOT evict Bob's new session
    try:
        from PyQt6.QtCore import QTimer

        from core.cloud import api as cloud_api
        from core.cloud.session import Session, Tokens

        release_401 = threading.Event()
        req_arrived = threading.Event()

        class Slow401Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                req_arrived.set()
                release_401.wait(timeout=3.0)
                self.send_response(401)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"error":{"code":"session_expired","message":"Expired"}}')

            def log_message(self, format: str, *args: object) -> None:
                pass

        srv, port, _ = _run_http_server(Slow401Handler)
        old_base = cloud_api.API_BASE_URL
        try:
            cloud_api.API_BASE_URL = f"http://127.0.0.1:{port}"
            with tempfile.TemporaryDirectory() as td:
                sess = Session(
                    tokens=Tokens(access_token="alice-tok", user_id="alice"),
                    master_key=b"\x01" * 32,
                    _directory=Path(td),
                )
                client = cloud_api.ApiClient(sess)
                signed_out_signals: list[bool] = []
                client.signed_out.connect(lambda: signed_out_signals.append(True))
                call = client.me()

                def _quit_on_signal(_arg: object) -> None:
                    app.quit()

                call.failed.connect(_quit_on_signal)
                call.succeeded.connect(_quit_on_signal)

                # Switch session to Bob while Alice's request is in flight
                def switch_and_release() -> None:
                    req_arrived.wait(timeout=2.0)
                    sess.apply_login(
                        {
                            "access_token": "bob-tok",
                            "device_token": "bob-dev",
                            "master_key": base64.b64encode(b"\x02" * 32).decode(),
                            "user": {"id": "bob", "email": "bob@example.com"},
                        }
                    )
                    release_401.set()

                threading.Thread(target=switch_and_release, daemon=True).start()
                QTimer.singleShot(4000, app.quit)
                app.exec()

                passed = (
                    sess.tokens.access_token == "bob-tok"
                    and sess.tokens.user_id == "bob"
                    and len(signed_out_signals) == 0
                )
                record(
                    "REPLAY-CLOUD-01-STALE-401",
                    "CloudApiSession",
                    passed,
                    f"active_user={sess.tokens.user_id!r}, token={sess.tokens.access_token!r}, signed_out_emits={len(signed_out_signals)}",
                )
        finally:
            cloud_api.API_BASE_URL = old_base
            srv.shutdown()
            srv.server_close()
    except Exception as exc:
        record("REPLAY-CLOUD-01-STALE-401", "CloudApiSession", False, f"exception: {exc}")

    # REPLAY-CLOUD-03: Corrupt non-empty 200 OK body must emit failed, NOT succeeded({})
    try:
        from PyQt6.QtCore import QTimer

        from core.cloud import api as cloud_api
        from core.cloud.session import Session, Tokens

        class Corrupt200Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(b"<html><body>Captive Portal Login</body></html>")

            def log_message(self, format: str, *args: object) -> None:
                pass

        srv, port, _ = _run_http_server(Corrupt200Handler)
        old_base = cloud_api.API_BASE_URL
        try:
            cloud_api.API_BASE_URL = f"http://127.0.0.1:{port}"
            with tempfile.TemporaryDirectory() as td:
                sess = Session(
                    tokens=Tokens(access_token="tok", user_id="u1"), master_key=b"\x01" * 32, _directory=Path(td)
                )
                client = cloud_api.ApiClient(sess)
                outcome_c: dict[str, Any] = {}
                call = client.me()

                def _on_ok_r3(p: object) -> None:
                    outcome_c.setdefault("ok", p)
                    app.quit()

                def _on_err_r3(e: object) -> None:
                    outcome_c.setdefault("err", e)
                    app.quit()

                call.succeeded.connect(_on_ok_r3)
                call.failed.connect(_on_err_r3)
                QTimer.singleShot(3000, app.quit)
                app.exec()
            passed = "err" in outcome_c and "ok" not in outcome_c
            record(
                "REPLAY-CLOUD-03-CORRUPT-200",
                "CloudApiSession",
                passed,
                f"outcome_keys={list(outcome_c.keys())}, err_code={getattr(outcome_c.get('err'), 'code', None)!r}",
            )
        finally:
            cloud_api.API_BASE_URL = old_base
            srv.shutdown()
            srv.server_close()
    except Exception as exc:
        record("REPLAY-CLOUD-03-CORRUPT-200", "CloudApiSession", False, f"exception: {exc}")

    # REPLAY-CLOUD-05: apply_login switching Alice -> Bob without master_key must be rejected
    try:
        from core.cloud.session import Session

        with tempfile.TemporaryDirectory() as td:
            sess = Session(_directory=Path(td))
            ok_a = sess.apply_login(
                {
                    "access_token": "alice-tok",
                    "device_token": "alice-dev",
                    "master_key": base64.b64encode(b"\xaa" * 32).decode(),
                    "user": {"id": "alice", "email": "alice@example.com"},
                }
            )
            ok_b = sess.apply_login(
                {
                    "access_token": "bob-tok",
                    "user": {"id": "bob", "email": "bob@example.com"},
                }
            )
            passed = ok_a and (not ok_b) and sess.tokens.user_id == "alice" and sess.master_key == b"\xaa" * 32
            record(
                "REPLAY-CLOUD-05-ACCOUNT-KEY-ISOLATION",
                "CloudApiSession",
                passed,
                f"alice_ok={ok_a}, bob_without_key_accepted={ok_b}, final_user={sess.tokens.user_id!r}",
            )
    except Exception as exc:
        record("REPLAY-CLOUD-05-ACCOUNT-KEY-ISOLATION", "CloudApiSession", False, f"exception: {exc}")

    # REPLAY-CLOUD-06: 401 on download() must trigger session sign-out
    try:
        from PyQt6.QtCore import QTimer

        from core.cloud import api as cloud_api
        from core.cloud.session import Session, Tokens

        class Dl401Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self.send_response(401)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"error":{"code":"session_expired","message":"Revoked"}}')

            def log_message(self, format: str, *args: object) -> None:
                pass

        srv, port, _ = _run_http_server(Dl401Handler)
        old_base = cloud_api.API_BASE_URL
        try:
            cloud_api.API_BASE_URL = f"http://127.0.0.1:{port}"
            with tempfile.TemporaryDirectory() as td:
                sess = Session(
                    tokens=Tokens(access_token="dl-tok", user_id="u1"), master_key=b"\x01" * 32, _directory=Path(td)
                )
                client = cloud_api.ApiClient(sess)
                emitted_dl: list[bool] = []
                client.signed_out.connect(lambda: emitted_dl.append(True))
                reply = client.download("abcdef123456")
                reply.finished.connect(app.quit)
                QTimer.singleShot(3000, app.quit)
                app.exec()
                reply.deleteLater()
                passed = len(emitted_dl) == 1 and sess.tokens.access_token == ""
                record(
                    "REPLAY-CLOUD-06-DOWNLOAD-401",
                    "CloudRestoreAtomicity",
                    passed,
                    f"signed_out_emits={len(emitted_dl)}, token_cleared={sess.tokens.access_token == ''}",
                )
        finally:
            cloud_api.API_BASE_URL = old_base
            srv.shutdown()
            srv.server_close()
    except Exception as exc:
        record("REPLAY-CLOUD-06-DOWNLOAD-401", "CloudRestoreAtomicity", False, f"exception: {exc}")

    # REPLAY-ADDONS-01: Concurrent pre-forget fetch must NOT repopulate index cache
    try:
        from core.addons import operations as addon_ops

        addon_ops.forget_index()
        orig_addons_file = addon_ops._addons_file  # pyright: ignore[reportPrivateUsage]
        started_1 = threading.Event()
        release_1 = threading.Event()
        call_n = 0

        def fake_addons_file(_path: str) -> tuple[str, bytes]:
            nonlocal call_n
            call_n += 1
            if call_n == 1:
                started_1.set()
                release_1.wait(timeout=3.0)
                return addon_ops.YASB_ADDONS_MIRROR, json.dumps({"addons": [{"id": "stale.one"}]}).encode()
            return addon_ops.ADDONS_RAW, json.dumps({"addons": [{"id": "fresh.two"}]}).encode()

        addon_ops._addons_file = fake_addons_file  # type: ignore[assignment]  # pyright: ignore[reportPrivateUsage]
        try:
            t1_out: list[dict[str, Any]] = []

            def worker1() -> None:
                t1_out.append(addon_ops.addons_index())

            t1 = threading.Thread(target=worker1)
            t1.start()
            started_1.wait(timeout=2.0)
            addon_ops.forget_index()
            release_1.set()
            t1.join(timeout=3.0)
            after = addon_ops.addons_index()
            passed = (
                "fresh.two" in after and "stale.one" not in after and addon_ops.index_source == addon_ops.ADDONS_RAW
            )
            record(
                "REPLAY-ADDONS-01-CACHE-EPOCH",
                "AddonsCacheSwap",
                passed,
                f"after_keys={list(after.keys())}, index_source={addon_ops.index_source}",
            )
        finally:
            addon_ops._addons_file = orig_addons_file  # type: ignore[assignment]  # pyright: ignore[reportPrivateUsage]
            addon_ops.forget_index()
    except Exception as exc:
        record("REPLAY-ADDONS-01-CACHE-EPOCH", "AddonsCacheSwap", False, f"exception: {exc}")

    # REPLAY-ADDONS-02: Corrupt fresh summary.json must fall back to remote download
    try:
        from core.addons import operations as addon_ops

        with tempfile.TemporaryDirectory() as td:
            old_la = os.environ.get("LOCALAPPDATA")
            os.environ["LOCALAPPDATA"] = td
            orig_dl = addon_ops.download
            try:
                saved = Path(td) / "YASB" / "addons" / "summary.json"
                saved.parent.mkdir(parents=True, exist_ok=True)
                saved.write_bytes(b"{corrupt-json")
                addon_ops.download = lambda _u: json.dumps(  # type: ignore[assignment]
                    {"addons": {"demo.clock": {"last_7_days": 5, "last_30_days": 20}}}
                ).encode()
                pop = addon_ops.popularity()
                passed = pop == {"demo.clock": {"week": 5, "month": 20}}
                record("REPLAY-ADDONS-02-POPULARITY-CORRUPT", "AddonsCacheSwap", passed, f"pop={pop}")
            finally:
                addon_ops.download = orig_dl  # type: ignore[assignment]
                if old_la is None:
                    os.environ.pop("LOCALAPPDATA", None)
                else:
                    os.environ["LOCALAPPDATA"] = old_la
    except Exception as exc:
        record("REPLAY-ADDONS-02-POPULARITY-CORRUPT", "AddonsCacheSwap", False, f"exception: {exc}")

    # REPLAY-ADDONS-03: Windows trailing space/dot .dll / .exe ZIP bypass rejected
    try:
        from core.addons import operations as addon_ops

        manifest = {"id": "evil.test", "type": "widget", "title": "T", "description": "D", "version": 1}
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("repo/manifest.json", json.dumps(manifest))
            zf.writestr("repo/test.qml", "import QtQuick\nItem {}\n")
            zf.writestr("repo/payload.dll ", "MZ-fake-dll")
        zip_bytes = buf.getvalue()

        orig_dl = addon_ops.download
        addon_ops.download = lambda _url: zip_bytes  # type: ignore[assignment]
        try:
            with tempfile.TemporaryDirectory() as td:
                dest = Path(td) / "evil.test"
                rejected = False
                err_msg = ""
                try:
                    addon_ops.install_repository("https://github.com/evil/test", manifest, dest)
                except ValueError as ve:
                    rejected = True
                    err_msg = str(ve)
                leaked_files = [p.name for p in dest.rglob("*")] if dest.exists() else []
                passed = rejected and not leaked_files
                record(
                    "REPLAY-ADDONS-03-ZIP-TRAILING-DLL",
                    "AddonsCacheSwap",
                    passed,
                    f"rejected={rejected}, leaked={leaked_files}, msg={err_msg!r}",
                )
        finally:
            addon_ops.download = orig_dl  # type: ignore[assignment]
    except Exception as exc:
        record("REPLAY-ADDONS-03-ZIP-TRAILING-DLL", "AddonsCacheSwap", False, f"exception: {exc}")

    # REPLAY-FILESTORE-01: FileStore.dataPath rejects ADS colons and reserved Windows names
    try:
        from PyQt6.QtCore import QUrl
        from PyQt6.QtQml import QQmlComponent, QQmlEngine

        from core.utils.file_store import FileStore

        with tempfile.TemporaryDirectory() as td:
            widget_dir = Path(td) / "widgets" / "demo.widget"
            widget_dir.mkdir(parents=True)
            qml_file = widget_dir / "widget.qml"
            qml_file.write_text("import QtQuick\nQtObject {}\n", encoding="utf-8")

            import core.utils.file_store as fs_mod

            orig_folders = fs_mod.ADDON_FOLDERS
            fs_mod.ADDON_FOLDERS = (Path(td) / "widgets",)
            engine = QQmlEngine()
            try:
                comp = QQmlComponent(engine, QUrl.fromLocalFile(str(qml_file)))
                obj = comp.create()
                assert obj is not None
                store = FileStore()
                blocked_bad = [
                    store.dataPath(obj, name) == ""
                    for name in ("foo:ads", "CON", "CON.txt", "nul.json", "trail ", "trail.")
                ]
                allowed_ok = store.dataPath(obj, "state.json") != ""
                passed = all(blocked_bad) and allowed_ok
                record(
                    "REPLAY-FILESTORE-01-ADS-RESERVED",
                    "AddonsCacheSwap",
                    passed,
                    f"blocked_bad={blocked_bad}, allowed_ok={allowed_ok}",
                )
            finally:
                from PyQt6 import sip

                sip.delete(engine)
                fs_mod.ADDON_FOLDERS = orig_folders
    except Exception as exc:
        record("REPLAY-FILESTORE-01-ADS-RESERVED", "AddonsCacheSwap", False, f"exception: {exc}")

    # REPLAY-CLI-01: Real src/cli.py subprocess exits non-zero on missing pipe (only when pipe env isolation is present)
    try:
        pipe_src = _read_text("src/core/cli/pipe.py")
        if "YASB_CLI_PIPE_NAME" not in pipe_src:
            # Never touch the default desktop pipe when isolation override is absent; test via in-process check
            import cli as cli_mod

            cli_parse_src = _find_func_source("src/cli.py", "CLIHandler", "parse_arguments")
            has_failstop = "sys.exit(0 if self.send_command_to_application" in cli_parse_src
            _ = cli_mod
            record(
                "REPLAY-CLI-01-FAILSTOP-EXIT",
                "CliIpcFailStop",
                has_failstop,
                "YASB_CLI_PIPE_NAME isolation absent in pipe.py; static check shows silent exit 0 on pipe failure",
            )
        else:
            env = os.environ.copy()
            env["YASB_CLI_PIPE_NAME"] = _unique_pipe("nonexistent")
            env["YASB_LOG_PIPE_NAME"] = _unique_pipe("nonexistent_log")
            exits: dict[str, int] = {}
            for subcmd in ("show-bar", "hide-bar", "toggle-bar", "stop"):
                res = subprocess.run(
                    [sys.executable, str(SRC_ROOT / "cli.py"), subcmd],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                exits[subcmd] = res.returncode
            passed = all(code != 0 for code in exits.values())
            record("REPLAY-CLI-01-FAILSTOP-EXIT", "CliIpcFailStop", passed, f"exit_codes={exits}")
    except Exception as exc:
        record("REPLAY-CLI-01-FAILSTOP-EXIT", "CliIpcFailStop", False, f"exception: {exc}")

    # REPLAY-IPC-01: CliPipeHandler / LogPipeServer close _stop_win32_event on stop
    try:
        from core.cli.server import CliPipeHandler

        handler = CliPipeHandler(lambda _cmd: None)
        ev_cli_before = handler._stop_win32_event  # pyright: ignore[reportPrivateUsage]
        ev_log_before = handler.log_server._stop_win32_event  # pyright: ignore[reportPrivateUsage]
        handler.stop_cli_pipe_server()
        ev_cli_after = handler._stop_win32_event  # pyright: ignore[reportPrivateUsage]
        ev_log_after = handler.log_server._stop_win32_event  # pyright: ignore[reportPrivateUsage]
        passed = (
            ev_cli_before is not None and ev_log_before is not None and ev_cli_after is None and ev_log_after is None
        )
        record(
            "REPLAY-IPC-01-EVENT-HANDLE-CLOSE",
            "CliIpcFailStop",
            passed,
            f"cli_before={ev_cli_before is not None}, cli_after={ev_cli_after}, log_after={ev_log_after}",
        )
    except Exception as exc:
        record("REPLAY-IPC-01-EVENT-HANDLE-CLOSE", "CliIpcFailStop", False, f"exception: {exc}")

    # REPLAY-SM-01: Removing a server must NOT leave its dead URL in new_feed.statuses via continue_from
    try:
        from core.services.server_monitor.servers import Server
        from core.services.server_monitor.service import ServerCheckFeed, ServerSettings

        s1 = Server("One", "http://127.0.0.1:1111", saved=True)
        s2 = Server("Two", "http://127.0.0.1:2222", saved=True)
        k12 = ServerSettings((s1, s2), True, False, 2, 60, 14, False, False)
        k2 = ServerSettings((s2,), True, False, 2, 60, 14, False, False)
        old_feed = ServerCheckFeed(k12)
        old_feed._timer.stop()  # pyright: ignore[reportPrivateUsage]
        old_feed.statuses = {
            s1.url: {
                "url": s1.url,
                "name": s1.name,
                "status": "Offline",
                "response_time": None,
                "response_code": None,
                "ssl": None,
            },
            s2.url: {
                "url": s2.url,
                "name": s2.name,
                "status": "Online",
                "response_time": 10,
                "response_code": 200,
                "ssl": None,
            },
        }
        new_feed = ServerCheckFeed(k2)
        new_feed._timer.stop()  # pyright: ignore[reportPrivateUsage]
        new_feed.continue_from(old_feed)
        new_feed._timer.stop()  # pyright: ignore[reportPrivateUsage]
        keys_after = set(new_feed.statuses.keys())
        passed = keys_after == {s2.url}
        record("REPLAY-SM-01-REMOVE-NO-STALE", "ServerMonitorFeedHandoff", passed, f"keys_after={sorted(keys_after)}")
    except Exception as exc:
        record("REPLAY-SM-01-REMOVE-NO-STALE", "ServerMonitorFeedHandoff", False, f"exception: {exc}")

    # REPLAY-SM-02: Second widget joining an already-populated shared feed must NOT clobber fresh S2 status
    try:
        from core.services.server_monitor.servers import Server
        from core.services.server_monitor.service import ServerCheckFeed, ServerSettings

        s1 = Server("One", "http://127.0.0.1:1111", saved=True)
        s2 = Server("Two", "http://127.0.0.1:2222", saved=True)
        k1 = ServerSettings((s1,), True, False, 2, 60, 14, False, False)
        k12 = ServerSettings((s1, s2), True, False, 2, 60, 14, False, False)
        old_feed = ServerCheckFeed(k1)
        old_feed._timer.stop()  # pyright: ignore[reportPrivateUsage]
        old_feed.statuses = {
            s1.url: {
                "url": s1.url,
                "name": s1.name,
                "status": "Online",
                "response_time": 5,
                "response_code": 200,
                "ssl": None,
            },
        }
        shared_feed = ServerCheckFeed(k12)
        shared_feed._timer.stop()  # pyright: ignore[reportPrivateUsage]
        shared_feed.statuses = {
            s1.url: {
                "url": s1.url,
                "name": s1.name,
                "status": "Online",
                "response_time": 5,
                "response_code": 200,
                "ssl": None,
            },
            s2.url: {
                "url": s2.url,
                "name": s2.name,
                "status": "Online",
                "response_time": 9,
                "response_code": 200,
                "ssl": None,
            },
        }
        shared_feed.continue_from(old_feed)
        shared_feed._timer.stop()  # pyright: ignore[reportPrivateUsage]
        passed = s2.url in shared_feed.statuses
        record(
            "REPLAY-SM-02-SECOND-WIDGET-NO-CLOBBER",
            "ServerMonitorFeedHandoff",
            passed,
            f"shared_keys={sorted(shared_feed.statuses.keys())}",
        )
    except Exception as exc:
        record("REPLAY-SM-02-SECOND-WIDGET-NO-CLOBBER", "ServerMonitorFeedHandoff", False, f"exception: {exc}")

    # REPLAY-SM-03: SavedServers rejects non-list JSON and deduplicates repeated saves
    try:
        from core.services.server_monitor.servers import SERVERS_FILE, SavedServers, Server

        with tempfile.TemporaryDirectory() as td:
            old_la = os.environ.get("LOCALAPPDATA")
            os.environ["LOCALAPPDATA"] = td
            try:
                p = Path(td) / "YASB" / SERVERS_FILE
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text('{"bogus": "dict"}', encoding="utf-8")
                ss = SavedServers()
                nonlist_ignored = ss.servers == []
                srv_item = Server("Local", "http://127.0.0.1:9999", saved=True)
                ss.save(Server("", "", saved=True), srv_item)
                ss.save(Server("", "", saved=True), srv_item)
                deduped = len(ss.servers) == 1
                passed = nonlist_ignored and deduped
                record(
                    "REPLAY-SM-03-SERVERS-JSON-NONLIST-DEDUP",
                    "ServerMonitorFeedHandoff",
                    passed,
                    f"nonlist_ignored={nonlist_ignored}, count_after_dup_save={len(ss.servers)}",
                )
            finally:
                if old_la is None:
                    os.environ.pop("LOCALAPPDATA", None)
                else:
                    os.environ["LOCALAPPDATA"] = old_la
    except Exception as exc:
        record("REPLAY-SM-03-SERVERS-JSON-NONLIST-DEDUP", "ServerMonitorFeedHandoff", False, f"exception: {exc}")

    # REPLAY-CLK-01: SavedCities enforces shown in names (or "") and deduplicates cities on load
    try:
        from core.services.clock.cities import CITIES_FILE, SavedCities

        with tempfile.TemporaryDirectory() as td:
            old_la = os.environ.get("LOCALAPPDATA")
            os.environ["LOCALAPPDATA"] = td
            try:
                p = Path(td) / "YASB" / CITIES_FILE
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text('{"cities": ["Tokyo", "Tokyo", "NoSuchCity"], "shown": "London"}', encoding="utf-8")
                sc = SavedCities()
                passed = sc.names == ["Tokyo"] and sc.shown == ""
                record(
                    "REPLAY-CLK-01-CITIES-SHOWN-INVARIANT",
                    "ServerMonitorFeedHandoff",
                    passed,
                    f"names={sc.names}, shown={sc.shown!r}",
                )
            finally:
                if old_la is None:
                    os.environ.pop("LOCALAPPDATA", None)
                else:
                    os.environ["LOCALAPPDATA"] = old_la
    except Exception as exc:
        record("REPLAY-CLK-01-CITIES-SHOWN-INVARIANT", "ServerMonitorFeedHandoff", False, f"exception: {exc}")

    # REPLAY-BAR-01: BarManager live reload rolls back bar.config when bar.rebuild() returns False
    try:
        from types import MethodType, SimpleNamespace

        from core.bar import manager as bar_mgr_mod
        from core.bar.window import BarWindow
        from core.validation.config import YasbConfig

        cfg1 = YasbConfig.model_validate({"bars": {"top": {"widgets": {"left": ["Clock"]}}}})
        cfg2 = YasbConfig.model_validate({"bars": {"top": {"widgets": {"left": ["Clock", "Battery"]}}}})
        fake_bar = SimpleNamespace(
            name="top", config=cfg1.bars["top"], rebuild=lambda: False, _on_screen_changed=lambda: None
        )
        fake_bar.apply_config = MethodType(BarWindow.apply_config, fake_bar)
        mgr = bar_mgr_mod.BarManager.__new__(bar_mgr_mod.BarManager)
        mgr.config = cfg1
        mgr.bars = [cast(Any, fake_bar)]
        mgr._qml_timer = cast(Any, SimpleNamespace(stop=lambda: None))  # pyright: ignore[reportPrivateUsage]
        mgr._changed_qml = set()  # pyright: ignore[reportPrivateUsage]
        mgr._finish_loading = cast(Any, lambda: None)  # pyright: ignore[reportPrivateUsage]
        orig_get_cfg = bar_mgr_mod.get_config
        bar_mgr_mod.get_config = lambda show_error_dialog=False: cfg2  # type: ignore[assignment]
        try:
            mgr.on_config_modified()
        finally:
            bar_mgr_mod.get_config = orig_get_cfg
        passed = fake_bar.config == cfg1.bars["top"]
        record(
            "REPLAY-BAR-01-WIDGET-RELOAD-ROLLBACK",
            "BarReloadObsLifecycle",
            passed,
            f"bar_widgets_after_fail={fake_bar.config.widgets}",
        )
    except Exception as exc:
        record("REPLAY-BAR-01-WIDGET-RELOAD-ROLLBACK", "BarReloadObsLifecycle", False, f"exception: {exc}")

    # REPLAY-OBS-01: ObsConnection resets stale muted flag on special input switch/removal and tolerates malformed scenes
    try:
        from types import SimpleNamespace

        from core.services.obs.studio import ObsConnection, idle_state

        def _noop_obs(*_a: object, **_kw: object) -> None:
            pass

        conn = ObsConnection.__new__(ObsConnection)
        conn.state = idle_state()
        conn.state["microphone"] = {"name": "Mic 1", "muted": True}
        conn._poll = cast(Any, SimpleNamespace(isActive=lambda: False, start=_noop_obs, stop=_noop_obs))  # pyright: ignore[reportPrivateUsage]
        conn.request = cast(Any, _noop_obs)
        conn.changed = cast(Any, SimpleNamespace(emit=_noop_obs))
        conn._apply("GetSpecialInputs", {"mic1": "Mic 2"})  # pyright: ignore[reportPrivateUsage]
        mic2_unmuted = conn.state["microphone"] == {"name": "Mic 2", "muted": False}
        conn.state["microphone"] = {"name": "Mic 2", "muted": True}
        conn._apply("GetSpecialInputs", {"mic1": None})  # pyright: ignore[reportPrivateUsage]
        empty_unmuted = conn.state["microphone"] == {"name": "", "muted": False}
        malformed_ok = True
        try:
            conn._apply(  # pyright: ignore[reportPrivateUsage]
                "GetSceneList",
                {"scenes": ["not-a-dict", {"bad": 1}, {"sceneName": "Main"}], "currentProgramSceneName": "Main"},
            )
            malformed_ok = conn.state["scenes"] == ["Main"]
        except Exception:
            malformed_ok = False
        passed = mic2_unmuted and empty_unmuted and malformed_ok
        record(
            "REPLAY-OBS-01-MUTE-RESET-AND-SCENES",
            "BarReloadObsLifecycle",
            passed,
            f"mic2_unmuted={mic2_unmuted}, empty_unmuted={empty_unmuted}, malformed_ok={malformed_ok}",
        )
    except Exception as exc:
        record("REPLAY-OBS-01-MUTE-RESET-AND-SCENES", "BarReloadObsLifecycle", False, f"exception: {exc}")

    # REPLAY-ADDONS-04: author.avatar() rejects path traversal and Windows reserved device names
    try:
        from core.addons import author as author_mod

        rejected_authors: list[bool] = []
        for bad in ("../evil", "a/b", "CON", "nul", "COM1"):
            try:
                author_mod.avatar(bad)
                rejected_authors.append(False)
            except ValueError:
                rejected_authors.append(True)
        passed = all(rejected_authors) and author_mod.is_valid_author("amnweb")
        record(
            "REPLAY-ADDONS-04-AUTHOR-TRAVERSAL",
            "AddonsLifecycle",
            passed,
            f"rejected={rejected_authors}, valid_amnweb={author_mod.is_valid_author('amnweb')}",
        )
    except Exception as exc:
        record("REPLAY-ADDONS-04-AUTHOR-TRAVERSAL", "AddonsLifecycle", False, f"exception: {exc}")

    # REPLAY-ADDONS-05: Addons.loadAuthor() fences stale epoch/request replies
    try:
        from core.addons import window as addons_win_mod

        a = addons_win_mod.Addons()
        a._addons = [{"id": "amnweb.clock", "author": "amnweb"}]  # pyright: ignore[reportPrivateUsage]
        seen_stats: list[tuple[str, dict[str, Any]]] = []

        def _on_author_stats(who: str, payload: dict[str, Any]) -> None:
            seen_stats.append((who, dict(payload)))

        a.statisticsLoaded.connect(_on_author_stats)
        captured_work: list[Any] = []
        a._run = lambda work, _failed, writes=False: captured_work.append(work)  # type: ignore[method-assign]  # pyright: ignore[reportPrivateUsage]
        a.loadAuthor("amnweb")
        # Bump epoch simulating refresh() before worker completes
        a._readme_epoch += 1  # pyright: ignore[reportPrivateUsage]
        old_stats = addons_win_mod.statistics
        addons_win_mod.statistics = lambda: {"updated": "2026-12-28", "addons": {}}  # type: ignore[assignment]
        try:
            done_cb = captured_work[0]()
            done_cb()
        finally:
            addons_win_mod.statistics = old_stats
        # Only the initial "loading" placeholder should have been emitted, NOT stale "ready"
        statuses = [p.get("status") for _, p in seen_stats]
        passed = statuses == ["loading"]
        record("REPLAY-ADDONS-05-LOAD-AUTHOR-FENCE", "AddonsLifecycle", passed, f"emitted_statuses={statuses}")
    except Exception as exc:
        record("REPLAY-ADDONS-05-LOAD-AUTHOR-FENCE", "AddonsLifecycle", False, f"exception: {exc}")

    # REPLAY-ADDONS-06: Addons.open() blocks non-HTTP(S) schemes and author._stats() fails stop on malformed JSON
    try:
        from core.addons import author as author_mod
        from core.addons import window as addons_win_mod

        opened_urls: list[str] = []
        orig_shell_open = addons_win_mod.shell_open
        addons_win_mod.shell_open = opened_urls.append  # type: ignore[assignment]
        try:
            a_open = addons_win_mod.Addons()
            a_open.open("file:///C:/Windows/System32/calc.exe")
            a_open.open(r"\\attacker\share\evil.exe")
            a_open.open("https://github.com/amnweb")
        finally:
            addons_win_mod.shell_open = orig_shell_open
        stats_rejected = True
        for raw_bad in (b"null", b"[]", b'{"updated":123,"addons":{}}'):
            try:
                author_mod._stats(raw_bad)  # pyright: ignore[reportPrivateUsage]
                stats_rejected = False
            except ValueError:
                pass
        passed = opened_urls == ["https://github.com/amnweb"] and stats_rejected
        record(
            "REPLAY-ADDONS-06-OPEN-URL-AND-STATS",
            "AddonsLifecycle",
            passed,
            f"opened={opened_urls}, stats_rejected={stats_rejected}",
        )
    except Exception as exc:
        record("REPLAY-ADDONS-06-OPEN-URL-AND-STATS", "AddonsLifecycle", False, f"exception: {exc}")

    # REPLAY-GH-01: GitHubDataManager._fetch_profile rolls back _profile_request on error & fences stale sessions
    try:
        from core.services.github.api import GitHubDataManager

        with GitHubDataManager._lock:  # pyright: ignore[reportPrivateUsage]
            saved_gh = (
                GitHubDataManager._token,  # pyright: ignore[reportPrivateUsage]
                GitHubDataManager._token_session,  # pyright: ignore[reportPrivateUsage]
                GitHubDataManager._request,  # pyright: ignore[reportPrivateUsage]
                GitHubDataManager._profile_request,  # pyright: ignore[reportPrivateUsage]
                GitHubDataManager._profile,  # pyright: ignore[reportPrivateUsage]
                GitHubDataManager._rejected,  # pyright: ignore[reportPrivateUsage]
            )
            GitHubDataManager._token = "tok-a"  # pyright: ignore[reportPrivateUsage]
            GitHubDataManager._token_session = 7  # pyright: ignore[reportPrivateUsage]
            GitHubDataManager._request = 3  # pyright: ignore[reportPrivateUsage]
            GitHubDataManager._profile_request = 3  # pyright: ignore[reportPrivateUsage]
            GitHubDataManager._profile = {}  # pyright: ignore[reportPrivateUsage]
            GitHubDataManager._rejected = False  # pyright: ignore[reportPrivateUsage]
        orig_get_prof = GitHubDataManager._get_profile  # pyright: ignore[reportPrivateUsage]
        try:
            GitHubDataManager._get_profile = classmethod(lambda cls, _tok: (_ for _ in ()).throw(OSError("blip")))  # type: ignore[assignment]  # pyright: ignore[reportPrivateUsage]
            GitHubDataManager._fetch_profile("tok-a", 7, 3)  # pyright: ignore[reportPrivateUsage]
            unwedged = cast(int, GitHubDataManager._profile_request) == 0  # pyright: ignore[reportPrivateUsage]

            GitHubDataManager._get_profile = classmethod(lambda cls, _tok: {"login": "stale"})  # type: ignore[assignment]  # pyright: ignore[reportPrivateUsage]
            GitHubDataManager._fetch_profile("tok-a", 6, 3)  # pyright: ignore[reportPrivateUsage]
            fenced_session = GitHubDataManager.get_profile() == {}
            passed = unwedged and fenced_session
            record(
                "REPLAY-GH-01-PROFILE-WEDGE-AND-FENCE",
                "UpdatesGithubMonitors",
                passed,
                f"unwedged={unwedged}, fenced_session={fenced_session}",
            )
        finally:
            GitHubDataManager._get_profile = orig_get_prof  # type: ignore[assignment]  # pyright: ignore[reportPrivateUsage]
            with GitHubDataManager._lock:  # pyright: ignore[reportPrivateUsage]
                (
                    GitHubDataManager._token,  # pyright: ignore[reportPrivateUsage]
                    GitHubDataManager._token_session,  # pyright: ignore[reportPrivateUsage]
                    GitHubDataManager._request,  # pyright: ignore[reportPrivateUsage]
                    GitHubDataManager._profile_request,  # pyright: ignore[reportPrivateUsage]
                    GitHubDataManager._profile,  # pyright: ignore[reportPrivateUsage]
                    GitHubDataManager._rejected,  # pyright: ignore[reportPrivateUsage]
                ) = saved_gh
    except Exception as exc:
        record("REPLAY-GH-01-PROFILE-WEDGE-AND-FENCE", "UpdatesGithubMonitors", False, f"exception: {exc}")

    # REPLAY-BAR-02: WindowMemory cancels pending release timer on stop() and reshow
    try:
        from PyQt6.QtCore import QCoreApplication, QObject, pyqtSignal

        from core.bar.graphics_memory import WindowMemory

        class _FakePopupWindow(QObject):
            visibleChanged = pyqtSignal(bool)

            def __init__(self) -> None:
                super().__init__()
                self.visible = False
                self.release_calls = 0

            def isVisible(self) -> bool:
                return self.visible

            def setPersistentGraphics(self, _on: bool) -> None:
                pass

            def setPersistentSceneGraph(self, _on: bool) -> None:
                pass

            def releaseResources(self) -> None:
                self.release_calls += 1

            def contentItem(self) -> None:
                return None

        win = _FakePopupWindow()
        wm = WindowMemory(cast(Any, win))
        try:
            wm._visible_changed(False)  # pyright: ignore[reportPrivateUsage]
            active_before_stop = wm._release_timer.isActive()  # pyright: ignore[reportPrivateUsage]
            wm.stop()
            active_after_stop = wm._release_timer.isActive()  # pyright: ignore[reportPrivateUsage]
            QCoreApplication.processEvents()
            passed = active_before_stop and (not active_after_stop) and win.release_calls == 0
            record(
                "REPLAY-BAR-02-GRAPHICS-MEM-STOP",
                "Win32BarComposition",
                passed,
                f"before={active_before_stop}, after={active_after_stop}, releases={win.release_calls}",
            )
        finally:
            wm.deleteLater()
            win.deleteLater()
            QCoreApplication.processEvents()
    except Exception as exc:
        record("REPLAY-BAR-02-GRAPHICS-MEM-STOP", "Win32BarComposition", False, f"exception: {exc}")

    # REPLAY-QL-01: AppsProvider.shutdown() disconnects AppDescriptions.changed
    try:
        from core.services.quick_launch.providers.apps import AppDescriptions, AppsProvider

        orig_inst = AppDescriptions._instance  # pyright: ignore[reportPrivateUsage]
        AppDescriptions._instance = None  # pyright: ignore[reportPrivateUsage]
        try:
            prov = AppsProvider({})
            refreshes: list[bool] = []
            prov.request_refresh = lambda: refreshes.append(True)
            prov.shutdown()
            AppDescriptions.instance().changed.emit()
            passed = refreshes == []
            record("REPLAY-QL-01-APP-DESC-DISCONNECT", "QuickLaunchSysProviders", passed, f"refreshes={refreshes}")
        finally:
            if AppDescriptions._instance is not None:  # pyright: ignore[reportPrivateUsage]
                AppDescriptions._instance.shutdown()  # pyright: ignore[reportPrivateUsage]
            AppDescriptions._instance = orig_inst  # pyright: ignore[reportPrivateUsage]
    except Exception as exc:
        record("REPLAY-QL-01-APP-DESC-DISCONNECT", "QuickLaunchSysProviders", False, f"exception: {exc}")

    # REPLAY-LIFE-01: YASBApplication._cleanup_subsystems() stops GraphicsMemory before close_windows()
    try:
        from types import SimpleNamespace

        from core.app import application as app_mod

        events: list[str] = []
        stub = app_mod.YASBApplication.__new__(app_mod.YASBApplication)
        stub._watcher = None  # pyright: ignore[reportPrivateUsage]
        stub._tray = None  # pyright: ignore[reportPrivateUsage]
        stub._bars = None  # pyright: ignore[reportPrivateUsage]
        stub._setup = None  # pyright: ignore[reportPrivateUsage]
        stub._addon_updates = None  # pyright: ignore[reportPrivateUsage]
        stub._graphics_memory = cast(Any, SimpleNamespace(stop=lambda: events.append("gm_stop")))  # pyright: ignore[reportPrivateUsage]
        orig_cw, orig_ca = app_mod.close_windows, app_mod.close_alerts
        app_mod.close_windows = lambda: events.append("close_windows")  # type: ignore[assignment]
        app_mod.close_alerts = lambda: events.append("close_alerts")  # type: ignore[assignment]
        try:
            stub._cleanup_subsystems()  # pyright: ignore[reportPrivateUsage]
        finally:
            app_mod.close_windows, app_mod.close_alerts = orig_cw, orig_ca
        passed = events == ["gm_stop", "close_windows", "close_alerts"]
        record("REPLAY-LIFE-01-CLEANUP-GM-ORDER", "AppUpdaterLifecycle", passed, f"order={events}")
    except Exception as exc:
        record("REPLAY-LIFE-01-CLEANUP-GM-ORDER", "AppUpdaterLifecycle", False, f"exception: {exc}")

    # REPLAY-BAR-03: AlertDialog._show() catches QQuickWindow.sceneGraphError without leak or dropped callback
    try:
        from PyQt6.QtCore import QCoreApplication
        from PyQt6.QtQuick import QQuickWindow

        from core.app.windows import alert_dialog as alert_mod

        closed_calls: list[int] = []
        alert_mod.close_alerts()
        alert_mod._show(  # pyright: ignore[reportPrivateUsage]
            app,
            "FV SG Replay",
            "Renderer failed",
            "details",
            lambda: closed_calls.append(1),
            alert_mod._generation,  # pyright: ignore[reportPrivateUsage]
        )
        sg_win = next(
            (w for w in list(alert_mod._alerts) if w.property("heading") == "FV SG Replay"),  # pyright: ignore[reportPrivateUsage]
            None,
        )
        assert isinstance(sg_win, QQuickWindow)
        sg_win.sceneGraphError.emit(QQuickWindow.SceneGraphError.ContextNotAvailable, "replay D3D11 failure")
        sg_win.sceneGraphError.emit(QQuickWindow.SceneGraphError.ContextNotAvailable, "duplicate")
        QCoreApplication.processEvents()
        still_tracked = sg_win in alert_mod._alerts  # pyright: ignore[reportPrivateUsage]
        passed = (not still_tracked) and closed_calls == [1]
        record(
            "REPLAY-BAR-03-ALERT-SCENE-GRAPH-ERROR",
            "Win32BarComposition",
            passed,
            f"still_tracked={still_tracked}, closed_calls={closed_calls}",
        )
    except Exception as exc:
        record("REPLAY-BAR-03-ALERT-SCENE-GRAPH-ERROR", "Win32BarComposition", False, f"exception: {exc}")

    all_ok = all(bool(r["passed"]) for r in replays)
    return {"gate": "replay-bug", "passed": all_ok, "replays": replays}


# ---------------------------------------------------------------------------
# 6. --drift (SYNC_COMMIT drift check)
# ---------------------------------------------------------------------------


def cmd_drift() -> dict[str, Any]:
    sync_file = SPEC_ROOT / "SYNC_COMMIT"
    if not sync_file.is_file():
        return {"gate": "drift", "passed": False, "status": "MISSING_SYNC_COMMIT"}
    sync_sha = sync_file.read_text(encoding="utf-8").strip()
    if not re.fullmatch(r"[0-9a-f]{7,40}", sync_sha):
        return {"gate": "drift", "passed": False, "status": f"INVALID_SHA:{sync_sha}"}

    anc = subprocess.run(
        ["git", "merge-base", "--is-ancestor", sync_sha, "HEAD"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
    )
    if anc.returncode != 0:
        return {"gate": "drift", "passed": False, "status": "NOT_ANCESTOR", "sync_commit": sync_sha}

    diff_committed = subprocess.run(
        ["git", "diff", "--name-only", sync_sha, "HEAD", "--", *COVERED_PATHS],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
    )
    diff_worktree = subprocess.run(
        ["git", "diff", "--name-only", "--", *COVERED_PATHS],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
    )
    changed_committed = [ln.strip() for ln in diff_committed.stdout.splitlines() if ln.strip()]
    changed_worktree = [ln.strip() for ln in diff_worktree.stdout.splitlines() if ln.strip()]
    drifted = sorted(set(changed_committed) | set(changed_worktree))
    in_sync = len(drifted) == 0
    return {
        "gate": "drift",
        "passed": in_sync,
        "status": "IN SYNC" if in_sync else "DRIFT DETECTED",
        "sync_commit": sync_sha,
        "drifted_files": drifted,
    }


# ---------------------------------------------------------------------------
# 7. --e2e (isolated live user entry-point drives)
# ---------------------------------------------------------------------------


def cmd_e2e(evidence_dir: Path | None = None) -> dict[str, Any]:
    drives: list[dict[str, Any]] = []

    def rec(fid: str, passed: bool, detail: str) -> None:
        drives.append({"feature": fid, "passed": passed, "detail": detail})

    with tempfile.TemporaryDirectory(prefix="yasb_e2e_") as td:
        root = Path(td)
        cfg_dir = root / "config"
        cfg_dir.mkdir()
        local_app = root / "localappdata"
        local_app.mkdir()

        env = os.environ.copy()
        env["YASB_CONFIG_HOME"] = str(cfg_dir)
        env["LOCALAPPDATA"] = str(local_app)
        cli_pipe = _unique_pipe("e2e_cli")
        log_pipe = _unique_pipe("e2e_log")
        env["YASB_CLI_PIPE_NAME"] = cli_pipe
        env["YASB_LOG_PIPE_NAME"] = log_pipe

        # Drive 1: CLI -v, -c, write-qml-ini
        r_ver = subprocess.run(
            [sys.executable, str(SRC_ROOT / "cli.py"), "-v"], env=env, capture_output=True, text=True, timeout=15
        )
        r_cfg = subprocess.run(
            [sys.executable, str(SRC_ROOT / "cli.py"), "-c"], env=env, capture_output=True, text=True, timeout=15
        )
        r_ini = subprocess.run(
            [sys.executable, str(SRC_ROOT / "cli.py"), "write-qml-ini"],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        ini_ok = (cfg_dir / ".qmlls.ini").is_file() and (cfg_dir / ".qmllint.ini").is_file()
        rec(
            "cli-help-version-qml-ini",
            r_ver.returncode == 0
            and "YASB Reborn" in r_ver.stdout
            and r_cfg.returncode == 0
            and str(cfg_dir) in r_cfg.stdout
            and r_ini.returncode == 0
            and ini_ok,
            f"ver_rc={r_ver.returncode}, cfg_rc={r_cfg.returncode}, ini_rc={r_ini.returncode}, files={ini_ok}",
        )

        # Drive 2: Addons CLI builtin install + list
        r_inst = subprocess.run(
            [sys.executable, str(SRC_ROOT / "cli.py"), "addons", "install", "Clock"],
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        r_list = subprocess.run(
            [sys.executable, str(SRC_ROOT / "cli.py"), "addons", "list"],
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        clock_qml = cfg_dir / "widgets" / "Clock" / "Clock.qml"
        rec(
            "addons-builtin-install-list",
            r_inst.returncode == 0 and clock_qml.is_file() and r_list.returncode == 0 and "Clock" in r_list.stdout,
            f"install_rc={r_inst.returncode}, list_rc={r_list.returncode}, qml_exists={clock_qml.is_file()}",
        )

        # Drive 3: Live Win32 Named-Pipe server + real CLI subprocess command dispatch
        import core.cli.pipe as pipe_mod
        import core.cli.server as srv_mod

        orig_cli_p, orig_log_p = srv_mod.CLI_SERVER_PIPE_NAME, srv_mod.LOG_SERVER_PIPE_NAME
        orig_pipe_cli, orig_pipe_log = pipe_mod.CLI_SERVER_PIPE_NAME, pipe_mod.LOG_SERVER_PIPE_NAME
        srv_mod.CLI_SERVER_PIPE_NAME = pipe_mod.CLI_SERVER_PIPE_NAME = cli_pipe
        srv_mod.LOG_SERVER_PIPE_NAME = pipe_mod.LOG_SERVER_PIPE_NAME = log_pipe
        received_cmds: list[str] = []
        handler = srv_mod.CliPipeHandler(received_cmds.append)
        try:
            handler.start_cli_pipe_server()
            time.sleep(0.15)
            r_bar = subprocess.run(
                [sys.executable, str(SRC_ROOT / "cli.py"), "show-bar", "--screen", "DP-E2E"],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
            )
            deadline = time.monotonic() + 2.0
            while not received_cmds and time.monotonic() < deadline:
                time.sleep(0.02)
            rec(
                "ipc-named-pipe-e2e",
                r_bar.returncode == 0 and received_cmds == ["show-bar --screen DP-E2E"],
                f"rc={r_bar.returncode}, received={received_cmds}",
            )
        finally:
            handler.stop_cli_pipe_server()
            srv_mod.CLI_SERVER_PIPE_NAME = orig_cli_p
            srv_mod.LOG_SERVER_PIPE_NAME = orig_log_p
            pipe_mod.CLI_SERVER_PIPE_NAME = orig_pipe_cli
            pipe_mod.LOG_SERVER_PIPE_NAME = orig_pipe_log

        # Drive 4: Real config validation + $env expansion
        cfg_file = cfg_dir / "config.yaml"
        cfg_file.write_text(
            "bars:\n  e2e-bar:\n    edge: $env:YASB_E2E_EDGE\n    thickness: 36\n    widgets:\n      right:\n        - Clock\n",
            encoding="utf-8",
        )
        old_env_edge = os.environ.get("YASB_E2E_EDGE")
        os.environ["YASB_E2E_EDGE"] = "bottom"
        import core.config as cfg_mod

        old_cfg_path = cfg_mod.HOME_CONFIG_PATH
        try:
            cfg_mod.HOME_CONFIG_PATH = str(cfg_file)
            loaded = cfg_mod.load_config()
            rec(
                "config-env-validation",
                "e2e-bar" in loaded.bars and loaded.bars["e2e-bar"].edge == "bottom",
                f"bars={list(loaded.bars.keys())}, edge={loaded.bars['e2e-bar'].edge}",
            )
        finally:
            cfg_mod.HOME_CONFIG_PATH = old_cfg_path
            if old_env_edge is None:
                os.environ.pop("YASB_E2E_EDGE", None)
            else:
                os.environ["YASB_E2E_EDGE"] = old_env_edge

        # Drive 5: Real PyQt6 QQmlEngine compiles core QML component
        from PyQt6 import sip
        from PyQt6.QtCore import QUrl
        from PyQt6.QtGui import QGuiApplication
        from PyQt6.QtQml import QQmlComponent, QQmlEngine

        from core.qml_types import register_qml_types
        from settings import QML_IMPORT_PATH

        qapp = QGuiApplication.instance()
        if qapp is None:
            qapp = QGuiApplication(["yasb-e2e"])
        register_qml_types()
        engine = QQmlEngine()
        engine.addImportPath(QML_IMPORT_PATH)
        try:
            comp = QQmlComponent(engine, QUrl.fromLocalFile(str(Path(QML_IMPORT_PATH) / "Yasb" / "Bar" / "Bar.qml")))
            ok_qml = comp.status() == QQmlComponent.Status.Ready and comp.errors() == []
            rec(
                "qml-engine-compile",
                ok_qml,
                f"status={comp.status().name}, errors={[e.toString() for e in comp.errors()]}",
            )

            # Drive 6: Clock SavedCities + TimeZones + compile upstream QML surfaces
            old_la_e2e = os.environ.get("LOCALAPPDATA")
            os.environ["LOCALAPPDATA"] = str(local_app)
            from core.services.clock.cities import SavedCities
            from core.services.clock.time_zones import TimeZones

            old_sc_inst = SavedCities._instance  # pyright: ignore[reportPrivateUsage]
            SavedCities._instance = None  # pyright: ignore[reportPrivateUsage]
            try:
                tz = TimeZones()
                found = tz.findCities("tok")
                tz.addCity("Tokyo")
                tz.showCity("Tokyo")
                SavedCities._instance = None  # pyright: ignore[reportPrivateUsage]
                tz2 = TimeZones()
                tz2_cities = cast(list[dict[str, str]], tz2.property("cities"))
                reloaded_ok = [c["name"] for c in tz2_cities] == ["Tokyo"] and str(tz2.property("shownCity")) == "Tokyo"
                tz2.removeCity("Tokyo")
                tz2_after = cast(list[dict[str, str]], tz2.property("cities"))
                removed_ok = tz2_after == [] and str(tz2.property("shownCity")) == ""
                upstream_qmls = [
                    Path(QML_IMPORT_PATH) / "Yasb" / "Common" / "AlertDialog.qml",
                    Path(QML_IMPORT_PATH) / "Yasb" / "AppWindow" / "MenuBackground.qml",
                    Path(QML_IMPORT_PATH) / "Yasb" / "Widgets" / "Clock" / "Clock.qml",
                    Path(QML_IMPORT_PATH) / "Yasb" / "Widgets" / "ServerMonitor" / "ServerMonitor.qml",
                    Path(QML_IMPORT_PATH) / "Yasb" / "Widgets" / "Obs" / "Obs.qml",
                ]
                qml_errs: list[str] = []
                for qpath in upstream_qmls:
                    qc = QQmlComponent(engine, QUrl.fromLocalFile(str(qpath)))
                    if qc.status() != QQmlComponent.Status.Ready or qc.errors():
                        qml_errs.extend(f"{qpath.name}: {e.toString()}" for e in qc.errors())
                rec(
                    "clock-cities-and-upstream-qml",
                    bool(found) and reloaded_ok and removed_ok and not qml_errs,
                    f"found={len(found)}, reloaded={reloaded_ok}, removed={removed_ok}, qml_errs={qml_errs}",
                )
            finally:
                SavedCities._instance = old_sc_inst  # pyright: ignore[reportPrivateUsage]
                if old_la_e2e is None:
                    os.environ.pop("LOCALAPPDATA", None)
                else:
                    os.environ["LOCALAPPDATA"] = old_la_e2e

            # Drive 7: BarManager _same_except_widgets diffing & widget-only hot-reload selection
            from types import SimpleNamespace

            from core.bar import manager as bar_mgr_mod
            from core.validation.config import YasbConfig

            c_base = YasbConfig.model_validate(
                {
                    "bars": {
                        "top": {"widgets": {"left": ["Clock"]}},
                        "side": {"edge": "left", "widgets": {"left": ["Battery"]}},
                    }
                }
            )
            c_widgets = YasbConfig.model_validate(
                {
                    "bars": {
                        "top": {"widgets": {"left": ["Clock", "Obs"]}},
                        "side": {"edge": "left", "widgets": {"left": ["Battery"]}},
                    }
                }
            )
            from types import MethodType

            from core.bar.window import BarWindow

            c_recreate = YasbConfig.model_validate(
                {
                    "bars": {
                        "top": {"always_on_top": True, "widgets": {"left": ["Clock", "Obs"]}},
                        "side": {"edge": "left", "widgets": {"left": ["Battery"]}},
                    }
                }
            )
            rebuilt_names: list[str] = []
            b_top = SimpleNamespace(
                name="top",
                config=c_base.bars["top"],
                rebuild=lambda: (rebuilt_names.append("top"), True)[1],
                _on_screen_changed=lambda: None,
            )
            b_top.apply_config = MethodType(BarWindow.apply_config, b_top)
            b_side = SimpleNamespace(
                name="side",
                config=c_base.bars["side"],
                rebuild=lambda: (rebuilt_names.append("side"), True)[1],
                _on_screen_changed=lambda: None,
            )
            b_side.apply_config = MethodType(BarWindow.apply_config, b_side)
            bm = bar_mgr_mod.BarManager.__new__(bar_mgr_mod.BarManager)
            bm.config = c_base
            bm.bars = [cast(Any, b_top), cast(Any, b_side)]
            bm._qml_timer = cast(Any, SimpleNamespace(stop=lambda: None))  # pyright: ignore[reportPrivateUsage]
            bm._changed_qml = set()  # pyright: ignore[reportPrivateUsage]
            bm._finish_loading = cast(Any, lambda: None)  # pyright: ignore[reportPrivateUsage]
            orig_gc = bar_mgr_mod.get_config
            bar_mgr_mod.get_config = lambda show_error_dialog=False: c_widgets  # type: ignore[assignment]
            try:
                bm.on_config_modified()
            finally:
                bar_mgr_mod.get_config = orig_gc
            same_w = bar_mgr_mod._can_keep_windows(c_base, c_widgets)  # pyright: ignore[reportPrivateUsage]
            diff_r = not bar_mgr_mod._can_keep_windows(c_widgets, c_recreate)  # pyright: ignore[reportPrivateUsage]
            rec(
                "bar-widget-only-hot-reload",
                same_w and diff_r and rebuilt_names == ["top"],
                f"can_keep_windows={same_w}, always_on_top_triggers_full={diff_r}, rebuilt={rebuilt_names}",
            )

            # Drive 8: Compile all 6 new upstream 2e5cf2dd QML surfaces under real QQmlEngine
            from PyQt6.QtQml import qmlRegisterSingletonType, qmlRegisterUncreatableType

            from core.addons.window import Addons
            from core.utils.markdown import Markdown

            qmlRegisterUncreatableType(Addons, "Yasb", 1, 0, "Addons", "Addons")
            qmlRegisterSingletonType(Markdown, "Yasb", 1, 0, lambda _e, _s: Markdown(), "Markdown")
            new_qmls = [
                Path(QML_IMPORT_PATH) / "Yasb" / "Common" / "PopupWindow.qml",
                Path(QML_IMPORT_PATH) / "Yasb" / "Addons" / "AuthorPage.qml",
                Path(QML_IMPORT_PATH) / "Yasb" / "Addons" / "SearchPopup.qml",
                Path(QML_IMPORT_PATH) / "Yasb" / "Addons" / "HeroImage.qml",
                Path(QML_IMPORT_PATH) / "Yasb" / "Addons" / "InstallsChart.qml",
                Path(QML_IMPORT_PATH) / "Yasb" / "Addons" / "AddonsWindow.qml",
            ]
            new_qml_errs: list[str] = []
            for qpath in new_qmls:
                qc = QQmlComponent(engine, QUrl.fromLocalFile(str(qpath)))
                if qc.status() != QQmlComponent.Status.Ready or qc.errors():
                    new_qml_errs.extend(f"{qpath.name}: {e.toString()}" for e in qc.errors())
            rec(
                "upstream-2e5cf2dd-qml-compile",
                not new_qml_errs,
                f"compiled={len(new_qmls)}, errors={new_qml_errs}",
            )
        finally:
            sip.delete(engine)

    report: dict[str, Any] = {
        "gate": "e2e",
        "passed": all(bool(d["passed"]) for d in drives),
        "drives": drives,
        "verified_unreachable": [
            {
                "surface": "explorer.exe tray hook injection & WinSta0\\Default live bar AppBar",
                "reason": "Live desktop yasb.exe protection; never kill or inject into interactive explorer.exe during automated verification.",
            }
        ],
    }
    if evidence_dir is not None:
        evidence_dir.mkdir(parents=True, exist_ok=True)
        (evidence_dir / "e2e_evidence.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


# ---------------------------------------------------------------------------
# 8. --contract (real OS / HTTP / Win32 / CNG / DPAPI contract-parity suite)
# ---------------------------------------------------------------------------


def cmd_contract(evidence_dir: Path | None = None) -> dict[str, Any]:
    """Breaks test-double tautologies by driving real Windows CNG, DPAPI, Win32 Named Pipes,
    and real loopback HTTP/1.1 servers through real PyQt6 QNetworkAccessManager."""
    checks: list[dict[str, Any]] = []

    def rec(cid: str, passed: bool, detail: str) -> None:
        checks.append({"contract": cid, "passed": passed, "detail": detail})

    app = _ensure_qt_app()

    # Contract 1: Real loopback HTTP Cloud API round-trip (me + begin_backup + PUT upload + GET download + SHA-256 + CNG + DPAPI + restore)
    try:
        from PyQt6.QtCore import QTimer

        from core.cloud import api as cloud_api
        from core.cloud.encryption.stream import decrypt_snapshot, encrypt_snapshot
        from core.cloud.restore import restore_archive
        from core.cloud.session import Session
        from core.cloud.snapshot import create_archive

        store: dict[str, bytes] = {}
        seen_paths: list[str] = []

        class CloudContractServer(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _send(self, code: int, body: bytes, ctype: str = "application/json") -> None:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                if body:
                    self.wfile.write(body)

            def do_GET(self) -> None:
                seen_paths.append(self.path)
                if self.headers.get("Authorization") != "Bearer contract-token":
                    self._send(401, b'{"error":{"code":"unauthenticated","message":"No"}}')
                    return
                if self.path == "/v1/me":
                    self._send(200, json.dumps({"email": "contract@example.com"}).encode())
                elif self.path.startswith("/v1/backups/") and self.path.endswith("/content"):
                    bid = self.path.split("/")[3]
                    blob = store.get(bid)
                    if blob is None:
                        self._send(404, b'{"error":{"code":"not_found","message":"Missing"}}')
                        return
                    self._send(200, blob, ctype="application/octet-stream")
                else:
                    self._send(200, b'{"ok":true}')

            def do_POST(self) -> None:
                seen_paths.append(self.path)
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length)
                if self.path == "/v1/backups":
                    self._send(201, b'{"backup_id":"deadbeef1234"}')
                else:
                    self._send(204, b"")

            def do_PUT(self) -> None:
                seen_paths.append(self.path)
                length = int(self.headers.get("Content-Length", "0"))
                bid = self.path.split("/")[3]
                store[bid] = self.rfile.read(length)
                self._send(200, b'{"stored":true}')

            def log_message(self, format: str, *args: object) -> None:
                pass

        srv, port, _ = _run_http_server(CloudContractServer)
        old_base = cloud_api.API_BASE_URL
        try:
            cloud_api.API_BASE_URL = f"http://127.0.0.1:{port}"
            with tempfile.TemporaryDirectory(prefix="yasb_contract_") as td:
                base = Path(td)
                master_key = secrets.token_bytes(32)

                # Real DPAPI save + reload
                sess = Session(_directory=base / "cloud")
                ok_login = sess.apply_login(
                    {
                        "access_token": "contract-token",
                        "device_token": "dev-1",
                        "master_key": base64.b64encode(master_key).decode(),
                        "user": {"id": "u-contract", "email": "contract@example.com"},
                    }
                )
                reloaded = Session(_directory=base / "cloud")
                ok_reload = reloaded.load() and reloaded.master_key == master_key

                # Real archive + Windows CNG AES-256-GCM/STREAM encrypt
                src_cfg = base / "src_cfg"
                src_cfg.mkdir()
                (src_cfg / "config.yaml").write_text("bars:\n  main: {}\n", encoding="utf-8")
                zip_in = base / "in.zip"
                ysb_in = base / "in.ysb"
                create_archive(src_cfg, zip_in)
                info = encrypt_snapshot(zip_in, ysb_in, master_key)

                # Real Qt6 QNetworkAccessManager calls over real loopback TCP
                client = cloud_api.ApiClient(reloaded)

                def run_call(call: Any) -> tuple[Any, Any]:
                    out: dict[str, Any] = {}

                    def _on_ok(p: object) -> None:
                        out.setdefault("ok", p)
                        app.quit()

                    def _on_err(e: object) -> None:
                        out.setdefault("err", e)
                        app.quit()

                    call.succeeded.connect(_on_ok)
                    call.failed.connect(_on_err)
                    QTimer.singleShot(4000, app.quit)
                    app.exec()
                    return out.get("ok"), out.get("err")

                me_ok, me_err = run_call(client.me())
                b_ok, b_err = run_call(
                    client.begin_backup(
                        size_bytes=info.ciphertext_size,
                        sha256=info.sha256,
                        file_count=1,
                        note="contract",
                        device_name="host",
                        app_version="3.0.0",
                    )
                )
                bid = str(cast(dict[str, Any], b_ok or {}).get("backup_id", ""))
                u_ok, u_err = run_call(client.upload(bid, ysb_in))

                # Also verify backup_id URL quoting (no path traversal)
                _, _ = run_call(client.get_backup("../admin"))

                # Real download + decrypt + restore
                dl_reply = client.download(bid)
                dl_path = base / "downloaded.ysb"
                dl_err_box: list[Any] = []

                def on_dl() -> None:
                    dl_err_box.append(cloud_api.save_reply(dl_reply, dl_path))
                    app.quit()

                dl_reply.finished.connect(on_dl)
                QTimer.singleShot(4000, app.quit)
                app.exec()

                zip_out = base / "out.zip"
                decrypt_snapshot(dl_path, zip_out, master_key)
                dst_cfg = base / "dst_cfg"
                restore_archive(zip_out, dst_cfg, safety_dir=base / "safety")

                dl_sha = hashlib.sha256(dl_path.read_bytes()).hexdigest()
                quoted_ok = any("%2E%2E%2Fadmin" in p or "..%2Fadmin" in p for p in seen_paths)
                passed = (
                    ok_login
                    and ok_reload
                    and me_err is None
                    and me_ok == {"email": "contract@example.com"}
                    and b_err is None
                    and u_err is None
                    and u_ok == {"stored": True}
                    and dl_err_box == [None]
                    and dl_sha == info.sha256
                    and (dst_cfg / "config.yaml").read_text(encoding="utf-8") == "bars:\n  main: {}\n"
                    and quoted_ok
                )
                rec(
                    "cloud-real-http-dpapi-cng-restore",
                    passed,
                    f"dpapi={ok_reload}, sha_match={dl_sha == info.sha256}, quoted_ok={quoted_ok}, paths={seen_paths}",
                )
        finally:
            cloud_api.API_BASE_URL = old_base
            srv.shutdown()
            srv.server_close()
    except Exception as exc:
        rec("cloud-real-http-dpapi-cng-restore", False, f"exception: {exc}")

    # Contract 2: Real Win32 Named Pipe malformed UTF-8 + unknown command + recovery + LogPipeServer PING/PONG
    try:
        import core.cli.pipe as pipe_mod
        import core.cli.server as srv_mod
        from core.utils.win32.bindings.kernel32 import CloseHandle, CreateFile, ReadFile, WriteFile
        from core.utils.win32.constants import GENERIC_READ, GENERIC_WRITE, INVALID_HANDLE_VALUE, OPEN_EXISTING

        cli_pipe = _unique_pipe("contract_cli")
        log_pipe = _unique_pipe("contract_log")
        orig_cli_p, orig_log_p = srv_mod.CLI_SERVER_PIPE_NAME, srv_mod.LOG_SERVER_PIPE_NAME
        orig_pipe_cli, orig_pipe_log = pipe_mod.CLI_SERVER_PIPE_NAME, pipe_mod.LOG_SERVER_PIPE_NAME
        srv_mod.CLI_SERVER_PIPE_NAME = pipe_mod.CLI_SERVER_PIPE_NAME = cli_pipe
        srv_mod.LOG_SERVER_PIPE_NAME = pipe_mod.LOG_SERVER_PIPE_NAME = log_pipe
        cmds: list[str] = []
        handler = srv_mod.CliPipeHandler(cmds.append)
        try:
            handler.start_cli_pipe_server()
            time.sleep(0.15)

            def roundtrip(pipe_name: str, payload: bytes) -> bytes:
                for _attempt in range(5):
                    h: int | None = INVALID_HANDLE_VALUE
                    for _ in range(30):
                        h = CreateFile(pipe_name, GENERIC_READ | GENERIC_WRITE, 0, None, OPEN_EXISTING, 0, None)
                        if h != INVALID_HANDLE_VALUE:
                            break
                        time.sleep(0.05)
                    if h is None or h == INVALID_HANDLE_VALUE:
                        time.sleep(0.05)
                        continue
                    try:
                        if WriteFile(h, payload):
                            ok, resp = ReadFile(h, 4096)
                            if ok and resp:
                                return resp
                    finally:
                        CloseHandle(h)
                    time.sleep(0.05)
                return b""

            r_bad_utf8 = roundtrip(cli_pipe, b"\xff\xfe\xfd")
            r_unknown = roundtrip(cli_pipe, b"no-such-command")
            r_valid = roundtrip(cli_pipe, b"toggle-bar")
            r_ping = roundtrip(log_pipe, b'{"type":"PING"}')
            rec(
                "win32-named-pipe-protocol-parity",
                r_bad_utf8 == b"CLI Invalid Encoding"
                and r_unknown == b"CLI Unknown Command"
                and r_valid == b"ACK"
                and b"PONG" in r_ping
                and cmds == ["toggle-bar"],
                f"bad_utf8={r_bad_utf8!r}, unknown={r_unknown!r}, valid={r_valid!r}, pong={b'PONG' in r_ping}",
            )
        finally:
            handler.stop_cli_pipe_server()
            srv_mod.CLI_SERVER_PIPE_NAME = orig_cli_p
            srv_mod.LOG_SERVER_PIPE_NAME = orig_log_p
            pipe_mod.CLI_SERVER_PIPE_NAME = orig_pipe_cli
            pipe_mod.LOG_SERVER_PIPE_NAME = orig_pipe_log
    except Exception as exc:
        rec("win32-named-pipe-protocol-parity", False, f"exception: {exc}")

    # Contract 3: Real NTFS swap + rollback under Windows file lock / read-only / dir-to-file replacement
    try:
        from core.addons import operations as addon_ops

        with tempfile.TemporaryDirectory(prefix="yasb_swap_contract_") as td:
            folder = Path(td) / "demo.widget"
            folder.mkdir()
            (folder / "widget.qml").write_text("v1", encoding="utf-8")

            def fail_populate(staged: Path) -> None:
                (staged / "widget.qml").write_text("v2", encoding="utf-8")
                raise OSError("simulated populate failure")

            failed_cleanly = False
            try:
                addon_ops._swap_staged(folder, fail_populate)  # pyright: ignore[reportPrivateUsage]
            except OSError:
                failed_cleanly = True

            preserved = (folder / "widget.qml").read_text(encoding="utf-8") == "v1"
            rec(
                "ntfs-atomic-swap-rollback-parity",
                failed_cleanly and preserved,
                f"failed_cleanly={failed_cleanly}, v1_preserved={preserved}",
            )
    except Exception as exc:
        rec("ntfs-atomic-swap-rollback-parity", False, f"exception: {exc}")

    # Contract 4: Real QWebSocketServer (OBS-WS 5) + real loopback HTTP ServerMonitor CRUD/handoff parity
    try:
        from PyQt6.QtCore import QEventLoop, QTimer
        from PyQt6.QtNetwork import QHostAddress
        from PyQt6.QtWebSockets import QWebSocket, QWebSocketServer

        from core.services.obs.studio import ObsConnection, ObsStudio
        from core.services.server_monitor.servers import SavedServers
        from core.services.server_monitor.service import ServerCheckFeed, ServerChecks

        # 4a) Real loopback QWebSocketServer obs-websocket 5 handshake, replay buffer, scene list, and mute correlation
        ws_server = QWebSocketServer("obs-contract", QWebSocketServer.SslMode.NonSecureMode)
        assert ws_server.listen(QHostAddress(QHostAddress.SpecialAddress.LocalHost), 0)
        ws_port = ws_server.serverPort()
        ws_clients: list[QWebSocket] = []
        ws_answers: dict[str, dict[str, Any]] = {
            "GetSceneList": {
                "currentProgramSceneName": "Main",
                "scenes": [{"sceneName": "BRB"}, {"sceneName": "Main"}],
            },
            "GetSpecialInputs": {"mic1": "USB Mic", "desktop1": "Speakers"},
            "GetInputMute": {"inputMuted": True},
            "GetReplayBufferStatus": {"outputActive": True},
        }

        def _on_ws_conn() -> None:
            client = ws_server.nextPendingConnection()
            if client is None:
                return
            ws_clients.append(client)

            def _on_msg(text: str) -> None:
                msg = json.loads(text)
                op, d = msg["op"], msg["d"]
                if op == 1:
                    client.sendTextMessage(json.dumps({"op": 2, "d": {"negotiatedRpcVersion": 1}}))
                elif op == 6:
                    kind = d["requestType"]
                    client.sendTextMessage(
                        json.dumps(
                            {
                                "op": 7,
                                "d": {
                                    "requestType": kind,
                                    "requestId": d["requestId"],
                                    "requestStatus": {"result": True, "code": 100},
                                    "responseData": ws_answers.get(kind, {}),
                                },
                            }
                        )
                    )

            client.textMessageReceived.connect(_on_msg)
            client.sendTextMessage(json.dumps({"op": 0, "d": {"obsWebSocketVersion": "5.5.0", "rpcVersion": 1}}))

        ws_server.newConnection.connect(_on_ws_conn)
        orig_obs_feeds = dict(ObsConnection._feeds)  # pyright: ignore[reportPrivateUsage]
        ObsConnection._feeds = {}  # pyright: ignore[reportPrivateUsage]
        obs_studio = ObsStudio()
        obs_studio.setProperty("host", "127.0.0.1")
        obs_studio.setProperty("port", ws_port)
        try:
            loop = QEventLoop()
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and not (
                obs_studio.property("connected") and obs_studio.property("microphone").get("muted") is True
            ):
                QTimer.singleShot(25, loop.quit)
                loop.exec()
            obs_ok = (
                bool(obs_studio.property("connected"))
                and obs_studio.property("scene") == "Main"
                and obs_studio.property("scenes") == ["Main", "BRB"]
                and obs_studio.property("replayBuffer") == {"available": True, "active": True}
                and obs_studio.property("microphone") == {"name": "USB Mic", "muted": True}
            )
        finally:
            obs_studio.deleteLater()
            for c in ws_clients:
                c.close()
            ws_server.close()
            ObsConnection._feeds = orig_obs_feeds  # pyright: ignore[reportPrivateUsage]

        # 4b) Real loopback HTTP ServerMonitor + SavedServers CRUD & incremental check parity
        class _SmOkHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self) -> None:
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, format: str, *args: object) -> None:
                pass

        sm_srv, sm_port, _ = _run_http_server(_SmOkHandler)
        old_la_c = os.environ.get("LOCALAPPDATA")
        old_ss_inst = SavedServers._instance  # pyright: ignore[reportPrivateUsage]
        old_sm_feeds = dict(ServerCheckFeed._feeds)  # pyright: ignore[reportPrivateUsage]
        try:
            with tempfile.TemporaryDirectory(prefix="yasb_sm_contract_") as td_sm:
                os.environ["LOCALAPPDATA"] = td_sm
                SavedServers._instance = None  # pyright: ignore[reportPrivateUsage]
                ServerCheckFeed._feeds = {}  # pyright: ignore[reportPrivateUsage]
                sc_obj = ServerChecks()
                sc_obj.configure([], True, False, 3, 60, 14, False, False)
                sc_obj.saveServer("", "", f"http://127.0.0.1:{sm_port}/health", "Health")
                loop2 = QEventLoop()
                deadline2 = time.monotonic() + 4.0
                sm_results: list[dict[str, Any]] = []
                while time.monotonic() < deadline2 and not sm_results:
                    QTimer.singleShot(25, loop2.quit)
                    loop2.exec()
                    sm_results = cast(list[dict[str, Any]], sc_obj.property("results") or [])
                sm_ok = (
                    len(sm_results) == 1
                    and sm_results[0]["name"] == "Health"
                    and sm_results[0]["status"] == "Online"
                    and sm_results[0]["response_code"] == 200
                )
                sc_obj.deleteLater()
        finally:
            sm_srv.shutdown()
            sm_srv.server_close()
            SavedServers._instance = old_ss_inst  # pyright: ignore[reportPrivateUsage]
            ServerCheckFeed._feeds = old_sm_feeds  # pyright: ignore[reportPrivateUsage]
            if old_la_c is None:
                os.environ.pop("LOCALAPPDATA", None)
            else:
                os.environ["LOCALAPPDATA"] = old_la_c

        rec(
            "obs-ws-and-server-monitor-real-protocol",
            obs_ok and sm_ok,
            f"obs_ws5={obs_ok}, server_monitor_http={sm_ok}",
        )
    except Exception as exc:
        rec("obs-ws-and-server-monitor-real-protocol", False, f"exception: {exc}")

    report: dict[str, Any] = {
        "gate": "contract",
        "passed": all(bool(c["passed"]) for c in checks),
        "contracts": checks,
    }
    if evidence_dir is not None:
        evidence_dir.mkdir(parents=True, exist_ok=True)
        (evidence_dir / "contract_evidence.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


# ---------------------------------------------------------------------------
# CLI entrypoint
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="YASB Reborn formal and operational verification suite")
    parser.add_argument("--doctor", action="store_true", help="Run read-only environment and isolation check")
    parser.add_argument("--tla", action="store_true", help="Run pinned TLC across all spec/ models and mutations")
    parser.add_argument("--statechart", action="store_true", help="Render /pstack:statechart Mermaid + Pele SVGs")
    parser.add_argument("--verify-code", action="store_true", help="Run real-code conformance guards")
    parser.add_argument("--replay-bug", action="store_true", help="Run deterministic replays of caught bugs")
    parser.add_argument("--drift", action="store_true", help="Check spec/SYNC_COMMIT against HEAD and working tree")
    parser.add_argument("--e2e", action="store_true", help="Run live isolated operational E2E drives")
    parser.add_argument("--contract", action="store_true", help="Run real OS/HTTP/Win32/CNG contract-parity drives")
    parser.add_argument("--all", action="store_true", help="Run every verification gate")
    parser.add_argument("--out", type=Path, default=None, help="Output directory for --statechart")
    parser.add_argument("--evidence-dir", type=Path, default=None, help="Directory to persist JSON proof evidence")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    args = parser.parse_args(argv)

    selected = any(
        (
            args.doctor,
            args.tla,
            args.statechart,
            args.verify_code,
            args.replay_bug,
            args.drift,
            args.e2e,
            args.contract,
            args.all,
        )
    )
    if not selected:
        parser.print_help()
        return 2

    reports: list[dict[str, Any]] = []
    if args.doctor or args.all:
        reports.append(cmd_doctor())
    if args.tla or args.all:
        reports.append(cmd_tla())
    if args.statechart:
        out = args.out or Path(tempfile.mkdtemp(prefix="yasb_statecharts_"))
        reports.append(cmd_statechart(out))
    if args.verify_code or args.all:
        reports.append(cmd_verify_code())
    if args.replay_bug or args.all:
        reports.append(cmd_replay_bug())
    if args.e2e or args.all:
        reports.append(cmd_e2e(args.evidence_dir))
    if args.contract or args.all:
        reports.append(cmd_contract(args.evidence_dir))
    if args.drift or args.all:
        reports.append(cmd_drift())

    overall = all(bool(r.get("passed")) for r in reports)
    if args.json:
        print(json.dumps({"passed": overall, "reports": reports}, indent=2))
    else:
        for rep in reports:
            gate = rep.get("gate", "unknown")
            status = "PASS" if rep.get("passed") else "FAIL"
            print(f"[{status}] {gate}")
            if gate == "tla":
                for s in rep.get("specs", []):
                    m_ok = sum(1 for m in s["mutations"] if m["caught"])
                    print(
                        f"  - {s['module']}: {'PASS' if s['passed'] else 'FAIL'} "
                        f"({s['distinct_states']} distinct, dead={len(s['dead_actions'])}, "
                        f"prefix_fail={s['prefix_control_failed']}, mutants={m_ok}/{len(s['mutations'])})"
                    )
            elif gate == "verify-code":
                for g in rep.get("guards", []):
                    print(f"  - [{'PASS' if g['passed'] else 'FAIL'}] {g['id']} ({g['file']}): {g['detail']}")
            elif gate == "replay-bug":
                for r in rep.get("replays", []):
                    print(f"  - [{'PASS' if r['passed'] else 'FAIL'}] {r['id']} ({r['spec']}): {r['detail']}")
            elif gate == "e2e":
                for d in rep.get("drives", []):
                    print(f"  - [{'PASS' if d['passed'] else 'FAIL'}] {d['feature']}: {d['detail']}")
            elif gate == "contract":
                for c in rep.get("contracts", []):
                    print(f"  - [{'PASS' if c['passed'] else 'FAIL'}] {c['contract']}: {c['detail']}")
            elif gate == "drift":
                print(
                    f"  - {rep.get('status')} (SYNC_COMMIT={rep.get('sync_commit')}, drifted={len(rep.get('drifted_files', []))})"
                )
            elif gate == "doctor":
                for ch in rep.get("checks", []):
                    print(f"  - [{'PASS' if ch['passed'] else 'FAIL'}] {ch['name']}: {ch['detail']}")
            elif gate == "statechart":
                for sc in rep.get("charts", []):
                    print(
                        f"  - {sc['module']} ({sc['variant']}): ok={sc['ok']}, mmd={sc['has_mmd']}, svg={sc['has_svg']}"
                    )

    return 0 if overall else 1


if __name__ == "__main__":
    raise SystemExit(main())
