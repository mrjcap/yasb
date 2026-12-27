#!/usr/bin/env python3
"""Deterministic stateful-surface scanner for formal-verify-repo.

Reads specs/repo-profile.json and enumerates synchronization primitives,
async yield/spawn boundaries, channels/IPC handlers, and state/lifecycle hooks
across production source roots using ripgrep (rg) or a pure-Python re fallback.

Zero OUT_OF_SCOPE policy: every newly discovered hit defaults to
subsystem = "UNCLASSIFIED_PENDING" and verified_non_mutating = false.
"""

from __future__ import annotations

import argparse
import datetime as dt
import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, cast

SKILL_ROOT = Path(__file__).resolve().parent.parent
CONCURRENCY_PACKS_MD = SKILL_ROOT / "references" / "concurrency-packs.md"

CATEGORIES = (
    "sync_primitive",
    "async_yield_and_spawn",
    "channel_and_ipc",
    "state_and_lifecycle",
)

PACK_DEFAULTS: dict[str, dict[str, Any]] = {
    "rust": {
        "manifests": ["Cargo.toml"],
        "extensions": [".rs"],
        "exclude_globs": ["target/", "vendor/", "tests/", "benches/", "examples/"],
        "build_cmd": "cargo check --all-targets",
        "test_cmd_template": "cargo test --package {crate} {test_filter} -- --nocapture",
        "lint_cmd": "cargo clippy --all-targets",
        "concurrency_models": ["shared_memory_threads", "async_tokio_cancellation", "channels_ipc"],
    },
    "go": {
        "manifests": ["go.mod"],
        "extensions": [".go"],
        "exclude_globs": ["vendor/", "testdata/", "*_test.go", "*.pb.go", "mock_*.go"],
        "build_cmd": "go build ./...",
        "test_cmd_template": "go test -race -count=1 -run {TestRegex} ./{pkg_path}",
        "lint_cmd": "go vet ./...",
        "concurrency_models": ["goroutines_preemptive", "channels_select", "sync_primitives"],
    },
    "cpp": {
        "manifests": ["CMakeLists.txt", "meson.build", "BUILD.bazel", "*.vcxproj", "*.sln"],
        "extensions": [".cpp", ".cc", ".cxx", ".c", ".hpp", ".hh", ".hxx", ".h"],
        "exclude_globs": [
            "build/",
            "out/",
            "third_party/",
            "external/",
            "dep/",
            "vendor/",
            "*_test.cpp",
            "*Tests.cpp",
        ],
        "build_cmd": "cmake --build build",
        "test_cmd_template": "ctest --test-dir build -R {TestRegex} --output-on-failure",
        "lint_cmd": "",
        "concurrency_models": ["shared_memory_threads", "cpp20_coroutines", "explicit_object_lifetime", "os_ipc"],
    },
    "ts_node": {
        "manifests": ["package.json", "tsconfig.json", "deno.json"],
        "extensions": [".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs"],
        "exclude_globs": [
            "node_modules/",
            "dist/",
            "build/",
            ".next/",
            "coverage/",
            "*.test.ts",
            "*.spec.ts",
            "*.test.js",
            "*.spec.js",
            "*.d.ts",
        ],
        "build_cmd": "npx tsc --noEmit",
        "test_cmd_template": "npx vitest run {file_or_pattern}",
        "lint_cmd": "",
        "concurrency_models": ["single_threaded_event_loop_await", "event_emitter_reentrancy", "ipc_db_transactions"],
    },
    "python": {
        "manifests": ["pyproject.toml", "setup.py", "setup.cfg", "requirements.txt"],
        "extensions": [".py"],
        "exclude_globs": [
            ".venv/",
            "venv/",
            "__pycache__/",
            "build/",
            "dist/",
            "migrations/",
            "tests/",
            "test_*.py",
            "*_test.py",
        ],
        "build_cmd": "python -m compileall -q {source_roots}",
        "test_cmd_template": "pytest -q {test_file} -k {test_filter}",
        "lint_cmd": "",
        "concurrency_models": ["asyncio_cooperative_cancellation", "os_threads_gil", "queues_subprocesses"],
    },
    "jvm": {
        "manifests": ["pom.xml", "build.gradle", "build.gradle.kts"],
        "extensions": [".java", ".kt", ".kts"],
        "exclude_globs": ["target/", "build/", ".gradle/", "src/test/", "generated/"],
        "build_cmd": "./gradlew testClasses",
        "test_cmd_template": './gradlew test --tests "{fqcn}.{method}"',
        "lint_cmd": "",
        "concurrency_models": ["jvm_threads_jmm", "kotlin_coroutines_suspend", "concurrent_collections"],
    },
    "php": {
        "manifests": ["composer.json"],
        "extensions": [".php"],
        "exclude_globs": ["vendor/", "storage/", "bootstrap/cache/", "node_modules/", "tests/"],
        "build_cmd": "php -l",
        "test_cmd_template": "php artisan test --filter={TestFilter}",
        "lint_cmd": "vendor/bin/pint --test",
        "concurrency_models": ["multi_worker_php_fpm_db_tx", "cache_file_locks", "queue_jobs_after_commit"],
    },
}

ALWAYS_EXCLUDED_DIRS = {".git", ".hg", ".svn", "specs", ".pi", ".claude", ".codex"}

COMMENT_ONLY_RE = re.compile(r"^\s*(?://|/\*|\*|#|--)")

SYMBOL_DECL_PATTERNS = [
    re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:unsafe\s+)?fn\s+([A-Za-z_][A-Za-z0-9_]*)"),
    re.compile(r"^\s*func\s+(?:\([^)]*\)\s*)?([A-Za-z_][A-Za-z0-9_]*)"),
    re.compile(r"^\s*(?:async\s+)?def\s+([A-Za-z_][A-Za-z0-9_]*)"),
    re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+([A-Za-z_][A-Za-z0-9_]*)"),
    re.compile(
        r"^\s*(?:public|private|protected|internal|suspend|override|static|final|synchronized|\s)*\bfun\s+([A-Za-z_][A-Za-z0-9_]*)"
    ),
    re.compile(
        r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:class|struct|enum|interface|trait|impl|type)\s+([A-Za-z_][A-Za-z0-9_]*)"
    ),
    re.compile(
        r"^\s*(?:final\s+|abstract\s+)?(?:public|protected|private)?\s*(?:static\s+)?function\s+([A-Za-z_][A-Za-z0-9_]*)\s*\("
    ),
    re.compile(r"^\s*(?:final\s+|abstract\s+|readonly\s+)*(?:class|interface|trait|enum)\s+([A-Za-z_][A-Za-z0-9_]*)"),
    re.compile(
        r"^\s*(?:public|private|protected|static|async|override|readonly|\s)*(?:[A-Za-z_][A-Za-z0-9_<>,\s\[\]*&:~]*\s+)([A-Za-z_~][A-Za-z0-9_:~]*)\s*\([^;]*\)\s*(?:const\s*)?(?:noexcept\s*)?\{\s*$"
    ),
]


def utc_now_iso() -> str:
    return dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_concurrency_packs(packs_md_path: Path) -> dict[str, dict[str, list[str]]]:
    """Extract scanner pattern JSON blocks per pack ID from references/concurrency-packs.md."""
    if not packs_md_path.is_file():
        return {}
    text = packs_md_path.read_text(encoding="utf-8")
    pattern = re.compile(
        r"###\s+Surface scanner patterns\s+\(`([a-z0-9_]+)`\)\s*```json\s*(\{.*?\})\s*```",
        re.DOTALL | re.IGNORECASE,
    )
    packs: dict[str, dict[str, list[str]]] = {}
    for match in pattern.finditer(text):
        pack_id = match.group(1)
        data = json.loads(match.group(2))
        packs[pack_id] = {cat: list(data.get(cat, [])) for cat in CATEGORIES}
    return packs


def detect_tlc_cmd(repo_root: Path) -> str:
    """Locate tlc CLI or java + tla2tools.jar."""
    tlc_bin = shutil.which("tlc")
    if tlc_bin:
        return "tlc"

    java_bin = shutil.which("java")
    candidates: list[Path] = []
    env_jar = os.environ.get("TLA2TOOLS_JAR")
    if env_jar:
        candidates.append(Path(env_jar))
    candidates.extend(
        [
            Path.home() / ".tla" / "tla2tools.jar",
            repo_root / "tools" / "tla2tools.jar",
            repo_root / "tla2tools.jar",
            Path("/usr/local/lib/tla2tools.jar"),
            Path("/opt/tla/tla2tools.jar"),
        ]
    )
    for jar in candidates:
        if jar.is_file():
            jar_posix = jar.resolve().as_posix()
            if java_bin:
                return f'java -XX:+UseParallelGC -cp "{jar_posix}" tlc2.TLC'
            return f'BLOCKED: found "{jar_posix}" but java is not on PATH'
    return "BLOCKED: tlc CLI and tla2tools.jar not found"


def detect_git_head(repo_root: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except OSError:
        pass
    return "UNKNOWN"


def detect_languages(repo_root: Path, focus_paths: list[str] | None = None) -> list[str]:
    """Detect active language packs from manifests and file extensions."""
    detected: list[str] = []
    roots = [repo_root / p for p in focus_paths] if focus_paths else [repo_root]
    existing_roots = [r for r in roots if r.exists()]

    for pack_id, meta in PACK_DEFAULTS.items():
        found = False
        for root in existing_roots:
            for manifest in meta["manifests"]:
                if "*" in manifest:
                    if any(root.glob(manifest)):
                        found = True
                        break
                elif (root / manifest).exists() or (repo_root / manifest).exists():
                    found = True
                    break
            if found:
                break
        if found:
            detected.append(pack_id)

    if detected:
        return detected

    ext_counts: dict[str, int] = {pack_id: 0 for pack_id in PACK_DEFAULTS}
    for root in existing_roots:
        for _dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in ALWAYS_EXCLUDED_DIRS and not d.startswith(".")]
            for name in filenames:
                suffix = Path(name).suffix.lower()
                for pack_id, meta in PACK_DEFAULTS.items():
                    if suffix in meta["extensions"]:
                        ext_counts[pack_id] += 1
    return [p for p, count in sorted(ext_counts.items(), key=lambda kv: (-kv[1], kv[0])) if count > 0]


def detect_source_roots(repo_root: Path, focus_paths: list[str] | None) -> list[str]:
    if focus_paths:
        return [p.strip("/\\").replace("\\", "/") or "." for p in focus_paths]
    common = ["src", "crates", "pkg", "cmd", "internal", "lib", "app", "packages", "services"]
    found = [name for name in common if (repo_root / name).is_dir()]
    return found if found else ["."]


def build_initial_profile(
    repo_root: Path,
    focus_paths: list[str] | None = None,
    packs_md_path: Path = CONCURRENCY_PACKS_MD,
) -> dict[str, Any]:
    languages = detect_languages(repo_root, focus_paths)
    pack_patterns = parse_concurrency_packs(packs_md_path)
    source_roots = detect_source_roots(repo_root, focus_paths)

    merged_patterns: dict[str, list[str]] = {cat: [] for cat in CATEGORIES}
    extensions: list[str] = []
    exclude_globs: list[str] = []
    concurrency_models: list[str] = []

    for lang in languages:
        meta = PACK_DEFAULTS[lang]
        for ext in meta["extensions"]:
            if ext not in extensions:
                extensions.append(ext)
        for glob in meta["exclude_globs"]:
            if glob not in exclude_globs:
                exclude_globs.append(glob)
        for model in meta["concurrency_models"]:
            if model not in concurrency_models:
                concurrency_models.append(model)
        lang_pats = pack_patterns.get(lang, {})
        for cat in CATEGORIES:
            for regex in lang_pats.get(cat, []):
                if regex not in merged_patterns[cat]:
                    merged_patterns[cat].append(regex)

    primary = languages[0] if languages else ""
    build_cmd = PACK_DEFAULTS[primary]["build_cmd"] if primary else ""
    test_cmd_template = PACK_DEFAULTS[primary]["test_cmd_template"] if primary else ""
    lint_cmd = PACK_DEFAULTS[primary]["lint_cmd"] if primary else ""

    if primary == "jvm" and (repo_root / "pom.xml").is_file() and not (repo_root / "gradlew").is_file():
        build_cmd = "./mvnw test-compile"
        test_cmd_template = "./mvnw test -Dtest={TestClass}#{testMethod}"
    if primary == "ts_node" and (repo_root / "package.json").is_file():
        try:
            pkg = json.loads((repo_root / "package.json").read_text(encoding="utf-8"))
            scripts = pkg.get("scripts", {})
            if "build" in scripts:
                build_cmd = "npm run build"
            if "test" in scripts:
                test_cmd_template = "npm test -- {file_or_pattern}"
        except OSError, json.JSONDecodeError:
            pass

    return {
        "schema_version": 1,
        "generated_at": utc_now_iso(),
        "repo_name": repo_root.resolve().name,
        "baseline_commit": detect_git_head(repo_root),
        "languages": languages,
        "concurrency_models": concurrency_models,
        "source_roots": source_roots,
        "file_extensions": extensions,
        "exclude_globs": exclude_globs,
        "tlc_cmd": detect_tlc_cmd(repo_root),
        "build_cmd": build_cmd,
        "test_cmd_template": test_cmd_template,
        "lint_cmd": lint_cmd,
        "api_compat_rules": [],
        "scanner_patterns": merged_patterns,
    }


def _normalize_rel_posix(path: Path, repo_root: Path) -> str:
    return path.resolve().relative_to(repo_root.resolve()).as_posix()


def _is_excluded(rel_posix: str, exclude_globs: list[str]) -> bool:
    parts = rel_posix.split("/")
    if any(part in ALWAYS_EXCLUDED_DIRS for part in parts[:-1]):
        return True
    filename = parts[-1]
    for raw_glob in exclude_globs:
        glob = raw_glob.replace("\\", "/").lstrip("./")
        if not glob:
            continue
        if glob.endswith("/"):
            dir_pat = glob.rstrip("/")
            if "/" in dir_pat:
                if rel_posix == dir_pat or rel_posix.startswith(dir_pat + "/") or f"/{dir_pat}/" in f"/{rel_posix}":
                    return True
            else:
                if any(fnmatch.fnmatch(part, dir_pat) for part in parts[:-1]):
                    return True
        else:
            if fnmatch.fnmatch(rel_posix, glob) or fnmatch.fnmatch(filename, glob):
                return True
            if "/" not in glob and any(fnmatch.fnmatch(part, glob) for part in parts):
                return True
    return False


def collect_target_files(repo_root: Path, profile: dict[str, Any]) -> list[Path]:
    """Return deterministically sorted list of production source files to scan."""
    source_roots: list[str] = list(profile.get("source_roots") or ["."])
    exclude_globs: list[str] = list(profile.get("exclude_globs") or [])
    raw_exts = cast(list[str], profile.get("file_extensions") or [])
    extensions: set[str] = {e.lower() for e in raw_exts}

    seen: set[str] = set()
    files: list[Path] = []
    resolved_root = repo_root.resolve()

    for root_entry in source_roots:
        root_path = (resolved_root / root_entry).resolve()
        if not root_path.exists():
            continue
        if root_path.is_file():
            rel = _normalize_rel_posix(root_path, resolved_root)
            if rel not in seen and not _is_excluded(rel, exclude_globs):
                if not extensions or root_path.suffix.lower() in extensions:
                    seen.add(rel)
                    files.append(root_path)
            continue

        for dirpath, dirnames, filenames in os.walk(root_path):
            current_dir = Path(dirpath)
            rel_dir = _normalize_rel_posix(current_dir, resolved_root) if current_dir != resolved_root else ""
            kept_dirs: list[str] = []
            for d in sorted(dirnames):
                if d in ALWAYS_EXCLUDED_DIRS:
                    continue
                candidate_rel = f"{rel_dir}/{d}/dummy" if rel_dir else f"{d}/dummy"
                if not _is_excluded(candidate_rel, exclude_globs):
                    kept_dirs.append(d)
            dirnames[:] = kept_dirs

            for fname in sorted(filenames):
                fpath = current_dir / fname
                if extensions and fpath.suffix.lower() not in extensions:
                    continue
                rel = _normalize_rel_posix(fpath, resolved_root)
                if rel in seen or _is_excluded(rel, exclude_globs):
                    continue
                seen.add(rel)
                files.append(fpath)

    files.sort(key=lambda p: _normalize_rel_posix(p, resolved_root))
    return files


def infer_enclosing_symbol(lines: list[str], line_no: int, fallback: str) -> str:
    """Best-effort backward scan (up to 60 lines) to identify enclosing function/type."""
    start_idx = max(0, line_no - 1)
    stop_idx = max(0, start_idx - 60)
    for idx in range(start_idx, stop_idx - 1, -1):
        candidate = lines[idx]
        if COMMENT_ONLY_RE.match(candidate):
            continue
        for pat in SYMBOL_DECL_PATTERNS:
            m = pat.match(candidate)
            if m:
                sym = m.group(1)
                if sym not in {
                    "if",
                    "for",
                    "while",
                    "switch",
                    "catch",
                    "match",
                    "return",
                    "sizeof",
                    "else",
                    "func",
                    "go",
                }:
                    return sym
    return fallback


def _scan_with_python(
    repo_root: Path,
    files: list[Path],
    scanner_patterns: dict[str, list[str]],
    include_comments: bool,
) -> list[dict[str, Any]]:
    compiled: dict[str, re.Pattern[str] | None] = {}
    for cat in CATEGORIES:
        pats = [p for p in scanner_patterns.get(cat, []) if p]
        compiled[cat] = re.compile("|".join(f"(?:{p})" for p in pats)) if pats else None

    hits: list[dict[str, Any]] = []
    resolved_root = repo_root.resolve()

    for fpath in files:
        try:
            content = fpath.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        lines = content.splitlines()
        rel = _normalize_rel_posix(fpath, resolved_root)
        for idx, line_text in enumerate(lines, start=1):
            if not include_comments and COMMENT_ONLY_RE.match(line_text):
                continue
            snippet = line_text.strip()[:160]
            for cat in CATEGORIES:
                combined_re = compiled[cat]
                if combined_re is None:
                    continue
                m = combined_re.search(line_text)
                if m:
                    matched_text = m.group(0).strip()
                    symbol = infer_enclosing_symbol(lines, idx, matched_text)
                    hits.append(
                        {
                            "file": rel,
                            "line": idx,
                            "symbol": symbol,
                            "match": matched_text,
                            "snippet": snippet,
                            "category": cat,
                        }
                    )
    return hits


def _build_rg_exclude_args(exclude_globs: list[str]) -> list[str]:
    args: list[str] = []
    for d in sorted(ALWAYS_EXCLUDED_DIRS):
        args.extend(["-g", f"!{d}/**", "-g", f"!**/{d}/**"])
    for raw_glob in exclude_globs:
        glob = raw_glob.replace("\\", "/").lstrip("./")
        if not glob:
            continue
        if glob.endswith("/"):
            d = glob.rstrip("/")
            args.extend(["-g", f"!{d}/**", "-g", f"!**/{d}/**"])
        else:
            args.extend(["-g", f"!{glob}", "-g", f"!**/{glob}"])
    return args


def _scan_with_rg(
    repo_root: Path,
    profile: dict[str, Any],
    scanner_patterns: dict[str, list[str]],
    include_comments: bool,
) -> list[dict[str, Any]]:
    rg_bin = shutil.which("rg")
    if not rg_bin:
        raise RuntimeError("rg not found on PATH")

    resolved_root = repo_root.resolve()
    source_roots: list[str] = list(profile.get("source_roots") or ["."])
    existing_roots = [r for r in source_roots if (resolved_root / r).exists()]
    if not existing_roots:
        return []

    exclude_globs: list[str] = list(profile.get("exclude_globs") or [])
    extensions: list[str] = list(profile.get("file_extensions") or [])

    base_args = [
        rg_bin,
        "--json",
        "--no-heading",
        "--line-number",
        "--no-ignore",
        "--hidden",
        "--color",
        "never",
    ]
    for ext in extensions:
        clean_ext = ext if ext.startswith(".") else f".{ext}"
        base_args.extend(["-g", f"*{clean_ext}"])
    base_args.extend(_build_rg_exclude_args(exclude_globs))

    raw_hits: dict[tuple[str, int, str], tuple[str, str]] = {}
    file_cache: dict[str, list[str]] = {}

    for cat in CATEGORIES:
        pats = [p for p in scanner_patterns.get(cat, []) if p]
        if not pats:
            continue
        cmd = list(base_args)
        for p in pats:
            cmd.extend(["-e", p])
        cmd.append("--")
        cmd.extend(existing_roots)

        proc = subprocess.run(
            cmd,
            cwd=str(resolved_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if proc.returncode not in (0, 1):
            raise RuntimeError(f"rg failed for category {cat} (exit {proc.returncode}): {proc.stderr.strip()}")

        for raw_line in proc.stdout.splitlines():
            if not raw_line.strip():
                continue
            try:
                event = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            if event.get("type") != "match":
                continue
            data = event["data"]
            path_text = data["path"]["text"].replace("\\", "/").lstrip("./")
            if _is_excluded(path_text, exclude_globs):
                continue
            line_no = int(data["line_number"])
            line_text = data["lines"].get("text", "").rstrip("\r\n")
            if not include_comments and COMMENT_ONLY_RE.match(line_text):
                continue
            submatches: list[dict[str, Any]] = list(data.get("submatches") or [])
            matched_text = str(submatches[0]["match"]["text"]).strip() if submatches else ""
            key = (path_text, line_no, cat)
            if key not in raw_hits:
                raw_hits[key] = (matched_text, line_text.strip()[:160])

    hits: list[dict[str, Any]] = []
    for (rel, line_no, cat), (matched_text, snippet) in sorted(raw_hits.items()):
        if rel not in file_cache:
            fpath = resolved_root / rel
            try:
                file_cache[rel] = fpath.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                file_cache[rel] = []
        symbol = infer_enclosing_symbol(file_cache[rel], line_no, matched_text)
        hits.append(
            {
                "file": rel,
                "line": line_no,
                "symbol": symbol,
                "match": matched_text,
                "snippet": snippet,
                "category": cat,
            }
        )
    return hits


def scan_repository(
    repo_root: Path,
    profile: dict[str, Any],
    engine: str = "auto",
    include_comments: bool = False,
) -> tuple[list[dict[str, Any]], str]:
    """Scan repo deterministically and return normalized items plus engine used."""
    scanner_patterns: dict[str, list[str]] = cast(dict[str, list[str]], profile.get("scanner_patterns") or {})
    used_engine = engine
    if engine == "auto":
        used_engine = "rg" if shutil.which("rg") else "python"

    if used_engine == "rg":
        raw_hits = _scan_with_rg(repo_root, profile, scanner_patterns, include_comments)
    elif used_engine == "python":
        files = collect_target_files(repo_root, profile)
        raw_hits = _scan_with_python(repo_root, files, scanner_patterns, include_comments)
    else:
        raise ValueError(f"Unsupported engine: {engine}")

    raw_hits.sort(key=lambda h: (h["file"], h["line"], CATEGORIES.index(h["category"]), h["match"]))

    items: list[dict[str, Any]] = []
    for idx, hit in enumerate(raw_hits, start=1):
        items.append(
            {
                "id": f"surf-{idx:04d}",
                "file": hit["file"],
                "line": hit["line"],
                "symbol": hit["symbol"],
                "match": hit["match"],
                "snippet": hit["snippet"],
                "category": hit["category"],
                "subsystem": "UNCLASSIFIED_PENDING",
                "verified_non_mutating": False,
                "note": "",
            }
        )
    return items, used_engine


def merge_into_audit_state(
    state_path: Path,
    scanned_items: list[dict[str, Any]],
    repo_root: Path,
    profile: dict[str, Any],
) -> dict[str, Any]:
    """Idempotently merge scanned items into audit-state.json without dropping classifications."""
    if state_path.is_file():
        state: dict[str, Any] = cast(dict[str, Any], json.loads(state_path.read_text(encoding="utf-8")))
    else:
        state = {
            "schema_version": 1,
            "repo_name": profile.get("repo_name", repo_root.resolve().name),
            "target": str(repo_root.resolve().as_posix()),
            "branch": "formal-verification-fixes",
            "baseline_commit": profile.get("baseline_commit") or detect_git_head(repo_root),
            "iteration": 0,
            "updated_at": utc_now_iso(),
            "stateful_surface": {"engine": "", "scanned_at": "", "items": []},
            "subsystems": [],
            "defects": [],
            "baseline_fixed": [],
            "rejected_false_positives": [],
            "verified_guards": [],
        }

    existing_items: list[dict[str, Any]] = cast(
        list[dict[str, Any]],
        cast(dict[str, Any], state.get("stateful_surface", {})).get("items", []),
    )
    exact_map: dict[tuple[str, int, str, str], dict[str, Any]] = {}
    fallback_counts: dict[tuple[str, str, str], int] = {}
    fallback_map: dict[tuple[str, str, str], dict[str, Any]] = {}

    for old in existing_items:
        exact_key = (
            str(old.get("file", "")),
            int(old.get("line", 0)),
            str(old.get("category", "")),
            str(old.get("match", "")),
        )
        exact_map[exact_key] = old
        fb_key = (str(old.get("file", "")), str(old.get("category", "")), str(old.get("snippet", "")))
        fallback_counts[fb_key] = fallback_counts.get(fb_key, 0) + 1
        fallback_map[fb_key] = old

    merged: list[dict[str, Any]] = []
    preserved = 0
    added = 0
    out_of_scope_reset = 0

    for item in scanned_items:
        exact_key = (item["file"], item["line"], item["category"], item["match"])
        fb_key = (item["file"], item["category"], item["snippet"])
        prior = exact_map.get(exact_key)
        if prior is None and fallback_counts.get(fb_key) == 1:
            prior = fallback_map.get(fb_key)

        if prior is not None:
            prior_sub = prior.get("subsystem", "UNCLASSIFIED_PENDING")
            if prior_sub == "OUT_OF_SCOPE":
                out_of_scope_reset += 1
                item["subsystem"] = "UNCLASSIFIED_PENDING"
                item["verified_non_mutating"] = False
                item["note"] = "Reset from forbidden OUT_OF_SCOPE bucket by scan_surface.py"
            else:
                item["subsystem"] = prior_sub
                item["verified_non_mutating"] = bool(prior.get("verified_non_mutating", False))
                item["note"] = str(prior.get("note", ""))
                preserved += 1
        else:
            added += 1
        merged.append(item)

    removed = max(0, len(existing_items) - preserved - out_of_scope_reset)
    state.setdefault("stateful_surface", {})
    state["stateful_surface"]["scanned_at"] = utc_now_iso()
    state["stateful_surface"]["items"] = merged
    state["stateful_surface"]["summary"] = summarize_items(merged)
    state["updated_at"] = utc_now_iso()

    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    return {
        "total": len(merged),
        "preserved": preserved,
        "added": added,
        "removed": removed,
        "out_of_scope_reset": out_of_scope_reset,
    }


def summarize_items(items: list[dict[str, Any]]) -> dict[str, Any]:
    by_category: dict[str, int] = {cat: 0 for cat in CATEGORIES}
    by_subsystem: dict[str, int] = {}
    for item in items:
        cat = item.get("category", "unknown")
        by_category[cat] = by_category.get(cat, 0) + 1
        sub = item.get("subsystem", "UNCLASSIFIED_PENDING")
        by_subsystem[sub] = by_subsystem.get(sub, 0) + 1
    return {
        "total": len(items),
        "by_category": by_category,
        "by_subsystem": dict(sorted(by_subsystem.items())),
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Deterministic stateful-surface scanner for formal-verify-repo.")
    parser.add_argument("--repo", default=".", help="Target repository root (default: .)")
    parser.add_argument(
        "--profile",
        default="specs/repo-profile.json",
        help="Path to repo-profile.json relative to --repo unless absolute",
    )
    parser.add_argument(
        "--init-profile",
        action="store_true",
        help="Auto-detect languages/toolchain and write specs/repo-profile.json before scanning",
    )
    parser.add_argument(
        "--focus-paths",
        default="",
        help="Comma-separated source root allowlist used with --init-profile",
    )
    parser.add_argument(
        "--engine",
        choices=("auto", "rg", "python"),
        default="auto",
        help="Regex search backend (default: auto)",
    )
    parser.add_argument(
        "--include-comments",
        action="store_true",
        help="Include pure comment lines in scan matches",
    )
    parser.add_argument(
        "--merge-state",
        default="",
        help="Merge scanned hits idempotently into audit-state.json (relative to --repo unless absolute)",
    )
    parser.add_argument(
        "--output",
        default="",
        help="Write raw scan JSON payload to a file path",
    )
    parser.add_argument(
        "--profile-only",
        action="store_true",
        help="With --init-profile, stop after writing repo-profile.json without scanning",
    )
    parser.add_argument(
        "--packs",
        default="",
        help="Path to concurrency-packs.md (defaults to bundled or user skill path)",
    )
    return parser.parse_args(argv)


def resolve_concurrency_packs_md(explicit: str = "") -> Path:
    """Resolve concurrency-packs.md even when scan_surface.py is copied to specs/_tools/."""
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit).expanduser())
    candidates.append(CONCURRENCY_PACKS_MD)
    home = Path.home()
    candidates.append(
        home / ".gemini" / "antigravity-cli" / "skills" / "formal-verify-repo" / "references" / "concurrency-packs.md"
    )
    candidates.append(home / ".agents" / "skills" / "formal-verify-repo" / "references" / "concurrency-packs.md")
    for cand in candidates:
        if cand.is_file():
            return cand
    return Path(explicit).expanduser() if explicit else CONCURRENCY_PACKS_MD


def _resolve_under_repo(repo_root: Path, path_str: str) -> Path:
    p = Path(path_str)
    return p if p.is_absolute() else (repo_root / p)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    repo_root = Path(args.repo).resolve()
    if not repo_root.is_dir():
        print(f"Error: repo path does not exist: {repo_root}", file=sys.stderr)
        return 2

    profile_path = _resolve_under_repo(repo_root, args.profile)

    if args.init_profile:
        focus = [s.strip() for s in args.focus_paths.split(",") if s.strip()] if args.focus_paths else None
        packs_md_path = resolve_concurrency_packs_md(args.packs)
        profile = build_initial_profile(repo_root, focus_paths=focus, packs_md_path=packs_md_path)
        if profile["languages"] and not any(profile["scanner_patterns"].values()):
            print(
                f"Error: detected languages {profile['languages']} but scanner_patterns are empty "
                f"(concurrency-packs.md not found at {packs_md_path}). Pass --packs <path>.",
                file=sys.stderr,
            )
            return 2
        profile_path.parent.mkdir(parents=True, exist_ok=True)
        profile_path.write_text(json.dumps(profile, indent=2) + "\n", encoding="utf-8")
        if args.profile_only:
            print(json.dumps({"profile_written": profile_path.as_posix(), "languages": profile["languages"]}, indent=2))
            return 0
    else:
        if not profile_path.is_file():
            print(
                f"Error: profile not found at {profile_path}. Run with --init-profile first.",
                file=sys.stderr,
            )
            return 2
        profile = json.loads(profile_path.read_text(encoding="utf-8"))

    items, used_engine = scan_repository(
        repo_root,
        profile,
        engine=args.engine,
        include_comments=args.include_comments,
    )
    payload: dict[str, Any] = {
        "repo": repo_root.as_posix(),
        "engine": used_engine,
        "scanned_at": utc_now_iso(),
        "summary": summarize_items(items),
        "items": items,
    }

    if args.output:
        out_path = _resolve_under_repo(repo_root, args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    if args.merge_state:
        state_path = _resolve_under_repo(repo_root, args.merge_state)
        merge_stats = merge_into_audit_state(state_path, items, repo_root, profile)
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["stateful_surface"]["engine"] = used_engine
        state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
        print(
            json.dumps(
                {
                    "engine": used_engine,
                    "state_file": state_path.as_posix(),
                    "merge": merge_stats,
                    "summary": state["stateful_surface"]["summary"],
                },
                indent=2,
            )
        )
        return 0

    print(json.dumps(payload, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
