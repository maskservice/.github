#!/usr/bin/env python3
"""Standalone stdlib SEMVER-025 / SEMVER-026 checker and atomic bump helper.

Parity with ``wellman.semver_bump`` for GitHub Actions and standalone checkouts
without external dependencies.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath
from typing import Any, Dict, List, Optional, Sequence, Tuple

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:  # pragma: no cover
    tomllib = None  # type: ignore[assignment]

BUMP_POLICY_SCHEMA = "wellmanifest.semver/bump-policy/v1"
VALID_FORMATS = frozenset({"plain", "toml-project", "json-version", "python-dunder", "c-define"})
_MAX_FILE_BYTES = 2 * 1024 * 1024

SEMVER_RE = re.compile(
    r"^(?P<major>0|[1-9]\d*)\.(?P<minor>0|[1-9]\d*)\.(?P<patch>0|[1-9]\d*)"
    r"(?:-(?P<prerelease>(?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*)"
    r"(?:\.(?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*))*))?"
    r"(?:\+(?P<buildmetadata>[0-9a-zA-Z-]+(?:\.[0-9a-zA-Z-]+)*))?$"
)
SAFE_RELPATH_RE = re.compile(r"^(?!/)(?!.*(?:^|/)\.\.(?:/|$))(?!.*\\).+$")

DEFAULT_NON_MATERIAL_PATHS: Tuple[str, ...] = (
    "project/**",
    "TODO.md",
    "CHANGELOG.md",
    "README.md",
    "docs/**",
    ".governance/**",
    ".subactor/**",
    ".githooks/**",
    ".github/**",
    "AGENTS.md",
    "CLAUDE.md",
    "GEMINI.md",
    ".cursor/**",
    ".aider.conf.yml",
    ".wellmanifest/**",
    "standards/**",
    "tests/**",
    "test/**",
    "errors/**",
    "*.md",
)

_ALLOWED_POLICY_KEYS = frozenset({
    "$schema",
    "schema",
    "version",
    "authority",
    "effect_model",
    "enforcement",
    "primary_version_file",
    "default_bump",
    "require_changelog",
    "synchronized_files",
    "material_paths",
    "non_material_paths",
    "excluded_dirs",
})


def _git_env() -> Dict[str, str]:
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def _run_git(root: Path, *args: str) -> Tuple[int, str, str]:
    proc = subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
        env=_git_env(),
    )
    return proc.returncode, proc.stdout, proc.stderr


def _has_symlink(root: Path, candidate: Path) -> bool:
    if candidate.is_symlink():
        return True
    try:
        rel = candidate.relative_to(root)
    except ValueError:
        return True
    cur = root
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            return True
    return False


def _read_text_bounded(root: Path, rel_path: str) -> Tuple[Optional[str], Optional[str]]:
    if not SAFE_RELPATH_RE.fullmatch(rel_path):
        return None, f"unsafe relative path '{rel_path}'"
    target = root / rel_path
    if _has_symlink(root, target):
        return None, f"refusing symlink path '{rel_path}'"
    if not target.is_file():
        return None, f"missing file '{rel_path}'"
    try:
        st = target.stat()
    except OSError as exc:
        return None, f"cannot stat '{rel_path}': {exc}"
    if st.st_size > _MAX_FILE_BYTES:
        return None, f"file '{rel_path}' exceeds {_MAX_FILE_BYTES} bytes"
    try:
        raw = target.read_bytes()
    except OSError as exc:
        return None, f"cannot read '{rel_path}': {exc}"
    if len(raw) > _MAX_FILE_BYTES:
        return None, f"file '{rel_path}' exceeds {_MAX_FILE_BYTES} bytes"
    try:
        return raw.decode("utf-8"), None
    except UnicodeDecodeError as exc:
        return None, f"file '{rel_path}' is not UTF-8: {exc}"


def _load_unique_json_text(text: str) -> Dict[str, Any]:
    def hook(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
        obj: Dict[str, Any] = {}
        for k, v in pairs:
            if k in obj:
                raise ValueError(f"duplicate JSON key '{k}'")
            obj[k] = v
        return obj

    data = json.loads(text, object_pairs_hook=hook)
    if not isinstance(data, dict):
        raise ValueError("expected JSON object")
    return data


def _strip_dot_slash(value: str) -> str:
    clean = value.replace("\\", "/")
    while clean.startswith("./"):
        clean = clean[2:]
    return clean.lstrip("/")


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    norm = _strip_dot_slash(pattern)
    parts: List[str] = ["^"]
    idx = 0
    while idx < len(norm):
        ch = norm[idx]
        if ch == "*":
            if idx + 1 < len(norm) and norm[idx + 1] == "*":
                if idx + 2 < len(norm) and norm[idx + 2] == "/":
                    parts.append("(?:.+/)?")
                    idx += 3
                    continue
                parts.append(".*")
                idx += 2
                continue
            parts.append("[^/]*")
        elif ch == "?":
            parts.append("[^/]")
        else:
            parts.append(re.escape(ch))
        idx += 1
    parts.append("$")
    return re.compile("".join(parts))


def _matches_any(rel_path: str, patterns: Sequence[str]) -> bool:
    clean = _strip_dot_slash(rel_path)
    return any(_glob_to_regex(pat).fullmatch(clean) is not None for pat in patterns)


def parse_semver(raw: str) -> Tuple[int, int, int, Tuple[str, ...], Optional[str]]:
    text = raw.strip()
    match = SEMVER_RE.fullmatch(text)
    if not match:
        raise ValueError(f"Invalid SemVer 2.0.0 version: {raw!r}")
    pre_raw = match.group("prerelease")
    pre = tuple(pre_raw.split(".")) if pre_raw else ()
    return (
        int(match.group("major")),
        int(match.group("minor")),
        int(match.group("patch")),
        pre,
        match.group("buildmetadata"),
    )


def _cmp_pre_id(left: str, right: str) -> int:
    if left.isdigit() and right.isdigit():
        li, ri = int(left), int(right)
        return -1 if li < ri else (1 if li > ri else 0)
    if left.isdigit() != right.isdigit():
        return -1 if left.isdigit() else 1
    return -1 if left < right else (1 if left > right else 0)


def compare_semver(left: str, right: str) -> int:
    lmaj, lmin, lpat, lpre, _ = parse_semver(left)
    rmaj, rmin, rpat, rpre, _ = parse_semver(right)
    for lv, rv in ((lmaj, rmaj), (lmin, rmin), (lpat, rpat)):
        if lv != rv:
            return -1 if lv < rv else 1
    if not lpre and not rpre:
        return 0
    if not lpre:
        return 1
    if not rpre:
        return -1
    for li, ri in zip(lpre, rpre):
        cmp = _cmp_pre_id(li, ri)
        if cmp != 0:
            return cmp
    if len(lpre) != len(rpre):
        return -1 if len(lpre) < len(rpre) else 1
    return 0


def increment_semver(raw: str, part: str = "patch") -> str:
    maj, min_, pat, _, _ = parse_semver(raw)
    if part == "major":
        return f"{maj + 1}.0.0"
    if part == "minor":
        return f"{maj}.{min_ + 1}.0"
    if part == "patch":
        return f"{maj}.{min_}.{pat + 1}"
    raise ValueError(f"Unsupported SemVer part '{part}'")


def _finding(code: str, message: str, path: str, severity: str = "ERROR") -> Dict[str, str]:
    return {"code": code, "severity": severity, "message": message, "path": path}


def validate_bump_policy_doc(doc: Dict[str, Any], rel: str) -> List[Dict[str, str]]:
    findings: List[Dict[str, str]] = []
    unknown = sorted(set(doc) - _ALLOWED_POLICY_KEYS)
    if unknown:
        findings.append(_finding("GOV-SEMVER-POLICY-INVALID", f"{rel} has unknown keys: {', '.join(unknown)}", rel))
    if doc.get("schema") != BUMP_POLICY_SCHEMA:
        findings.append(_finding("GOV-SEMVER-POLICY-INVALID", f"{rel} invalid schema '{doc.get('schema')}'", rel))
    if not SEMVER_RE.fullmatch(str(doc.get("version") or "")):
        findings.append(_finding("GOV-SEMVER-POLICY-INVALID", f"{rel} invalid policy SemVer version", rel))
    if doc.get("authority") != "none" or doc.get("effect_model") != "read-only-conformance":
        findings.append(_finding("SEMVER-POLICY-001", f"{rel} must preserve authority='none' and effect_model='read-only-conformance'", rel))
    if doc.get("enforcement") not in ("enforce", "advisory"):
        findings.append(_finding("GOV-SEMVER-POLICY-INVALID", f"{rel} invalid enforcement '{doc.get('enforcement')}'", rel))
    primary = doc.get("primary_version_file")
    if not isinstance(primary, str) or not SAFE_RELPATH_RE.fullmatch(primary):
        findings.append(_finding("GOV-SEMVER-POLICY-INVALID", f"{rel} invalid primary_version_file '{primary}'", rel))
    if doc.get("default_bump") not in ("patch", "minor", "major"):
        findings.append(_finding("GOV-SEMVER-POLICY-INVALID", f"{rel} invalid default_bump", rel))
    if not isinstance(doc.get("require_changelog"), bool):
        findings.append(_finding("GOV-SEMVER-POLICY-INVALID", f"{rel} require_changelog must be boolean", rel))
    synced = doc.get("synchronized_files")
    if not isinstance(synced, list):
        findings.append(_finding("GOV-SEMVER-POLICY-INVALID", f"{rel} synchronized_files must be list", rel))
    else:
        for idx, item in enumerate(synced):
            if not isinstance(item, dict):
                findings.append(_finding("GOV-SEMVER-POLICY-INVALID", f"{rel} synchronized_files[{idx}] not object", rel))
                continue
            sp = item.get("path")
            fmt = item.get("format")
            if not isinstance(sp, str) or not SAFE_RELPATH_RE.fullmatch(sp):
                findings.append(_finding("GOV-SEMVER-POLICY-INVALID", f"{rel} synchronized_files[{idx}] invalid path '{sp}'", rel))
            if fmt not in VALID_FORMATS:
                findings.append(_finding("GOV-SEMVER-POLICY-INVALID", f"{rel} synchronized_files[{idx}] invalid format '{fmt}'", rel))
    return findings


def default_bump_policy() -> Dict[str, Any]:
    return {
        "schema": BUMP_POLICY_SCHEMA,
        "version": "0.2.0",
        "authority": "none",
        "effect_model": "read-only-conformance",
        "enforcement": "enforce",
        "primary_version_file": "VERSION",
        "default_bump": "patch",
        "require_changelog": False,
        "synchronized_files": [],
        "non_material_paths": list(DEFAULT_NON_MATERIAL_PATHS),
    }


def load_bump_policy(root: Path) -> Tuple[Optional[Dict[str, Any]], str, List[Dict[str, str]]]:
    for rel in (".governance/semver-policy.json", "semver-policy.json"):
        cand = root / rel
        if cand.exists() or cand.is_symlink():
            text, err = _read_text_bounded(root, rel)
            if err is not None or text is None:
                return None, rel, [_finding("GOV-SEMVER-POLICY-INVALID", f"Cannot read {rel}: {err}", rel)]
            try:
                doc = _load_unique_json_text(text)
            except Exception as exc:
                return None, rel, [_finding("GOV-SEMVER-POLICY-INVALID", f"Invalid JSON in {rel}: {exc}", rel)]
            findings = validate_bump_policy_doc(doc, rel)
            if findings:
                return None, rel, findings
            return doc, rel, []
    return default_bump_policy(), "(default)", []


def _read_source_text(root: Path, rel_path: str, *, git_ref: Optional[str] = None, staged: bool = False) -> Tuple[Optional[str], Optional[str]]:
    if staged:
        rc, out, _ = _run_git(root, "show", f":{rel_path}")
        if rc == 0:
            return out, None
        return _read_text_bounded(root, rel_path)
    if git_ref and git_ref != "WORKTREE":
        rc, out, _ = _run_git(root, "show", f"{git_ref}:{rel_path}")
        if rc != 0:
            return None, f"missing '{rel_path}' at {git_ref}"
        return out, None
    return _read_text_bounded(root, rel_path)


def _parse_toml_fallback(text: str) -> Dict[str, Any]:
    section = ""
    project: Dict[str, Any] = {}
    package: Dict[str, Any] = {}
    dyn: Dict[str, Any] = {}
    hatch_ver: Dict[str, Any] = {}
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            continue
        if "=" not in line:
            continue
        key, val = [p.strip() for p in line.split("=", 1)]
        key = key.strip("\"'")
        if key == "dynamic" and section == "project" and val.startswith("[") and val.endswith("]"):
            project["dynamic"] = [x.strip().strip("\"'") for x in val[1:-1].split(",") if x.strip()]
            continue
        if key == "version" and val.startswith("{") and val.endswith("}"):
            m = re.search(r'file\s*=\s*["\']([^"\']+)["\']', val)
            if m and section == "tool.setuptools.dynamic":
                dyn["version"] = {"file": m.group(1)}
            continue
        if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
            unquoted = val[1:-1]
            if section == "project":
                project[key] = unquoted
            elif section == "package":
                package[key] = unquoted
            elif section == "tool.hatch.version" and key == "path":
                hatch_ver["path"] = unquoted
    out: Dict[str, Any] = {}
    if project:
        out["project"] = project
    if package:
        out["package"] = package
    tool: Dict[str, Any] = {}
    if dyn:
        tool["setuptools"] = {"dynamic": dyn}
    if hatch_ver:
        tool["hatch"] = {"version": hatch_ver}
    if tool:
        out["tool"] = tool
    return out


def _parse_toml_text(text: str) -> Dict[str, Any]:
    if tomllib is not None:
        doc = tomllib.loads(text)
        return doc if isinstance(doc, dict) else {}
    return _parse_toml_fallback(text)


def extract_carrier_version_from_text(
    text: str,
    spec: Dict[str, Any],
    *,
    primary_version_file: str = "VERSION",
    primary_version: Optional[str] = None,
) -> Tuple[Optional[str], Optional[str], bool]:
    fmt = str(spec.get("format") or "plain")
    key = spec.get("key")
    path_label = str(spec.get("path") or "<carrier>")

    if fmt == "plain":
        val = text.strip()
        return (val, None, False) if val else (None, f"{path_label} is empty", False)

    if fmt == "json-version":
        try:
            doc = _load_unique_json_text(text)
        except Exception as exc:
            return None, f"invalid JSON in {path_label}: {exc}", False
        field = str(key or "version")
        val = doc.get(field)
        return (val.strip(), None, False) if isinstance(val, str) and val.strip() else (None, f"{path_label} missing '{field}'", False)

    if fmt == "toml-project":
        try:
            doc = _parse_toml_text(text)
        except Exception as exc:
            return None, f"invalid TOML in {path_label}: {exc}", False
        proj = doc.get("project") if isinstance(doc.get("project"), dict) else {}
        pkg = doc.get("package") if isinstance(doc.get("package"), dict) else {}
        dynamic = proj.get("dynamic") if isinstance(proj.get("dynamic"), list) else []
        tool = doc.get("tool") if isinstance(doc.get("tool"), dict) else {}
        if "version" in dynamic:
            st_dyn = ((tool.get("setuptools") or {}).get("dynamic") or {}) if isinstance(tool.get("setuptools"), dict) else {}
            st_ver = st_dyn.get("version") if isinstance(st_dyn, dict) else None
            hatch_ver = ((tool.get("hatch") or {}).get("version") or {}) if isinstance(tool.get("hatch"), dict) else {}
            ref_file = (
                st_ver.get("file") if isinstance(st_ver, dict)
                else (hatch_ver.get("path") if isinstance(hatch_ver, dict) else None)
            )
            if isinstance(ref_file, str):
                return primary_version, None, True
        ver = proj.get("version") or pkg.get("version")
        return (ver.strip(), None, False) if isinstance(ver, str) and ver.strip() else (None, f"{path_label} missing version", False)

    if fmt == "python-dunder":
        attr = str(key or "__version__")
        match = re.search(rf"^{re.escape(attr)}\s*=\s*['\"]([^'\"]+)['\"]", text, re.MULTILINE)
        return (match.group(1).strip(), None, False) if match else (None, f"{path_label} missing {attr}", False)

    if fmt == "c-define":
        keys = [str(key)] if key else ["FIRMWARE_VERSION", "APP_VERSION", "VERSION"]
        for k in keys:
            match = re.search(rf"^\s*#define\s+{re.escape(k)}\s+\"([^\"]+)\"", text, re.MULTILINE)
            if match:
                return match.group(1).strip(), None, False
        return None, f"{path_label} missing #define", False

    return None, f"unsupported format '{fmt}'", False


def check_version_sync(
    root: Path,
    policy: Optional[Dict[str, Any]] = None,
    *,
    git_ref: Optional[str] = None,
    staged: bool = False,
) -> List[Dict[str, str]]:
    if policy is None:
        loaded, _, load_findings = load_bump_policy(root)
        if load_findings or loaded is None:
            return load_findings
        policy = loaded

    primary = str(policy.get("primary_version_file") or "VERSION")
    findings: List[Dict[str, str]] = []
    ptext, perr = _read_source_text(root, primary, git_ref=git_ref, staged=staged)
    if perr is not None or ptext is None:
        return [_finding("GOV-SEMVER-MISSING", f"Primary version file '{primary}' missing: {perr}", primary)]
    prim_ver, pextract_err, _ = extract_carrier_version_from_text(ptext, {"path": primary, "format": "plain"})
    if pextract_err is not None or prim_ver is None:
        return [_finding("GOV-SEMVER-VERSION-INVALID", f"Primary version file '{primary}': {pextract_err}", primary)]
    if not SEMVER_RE.fullmatch(prim_ver):
        return [_finding("GOV-SEMVER-VERSION-INVALID", f"Invalid SemVer '{prim_ver}' in '{primary}'", primary)]

    for item in policy.get("synchronized_files") or []:
        if not isinstance(item, dict):
            continue
        c_path = str(item.get("path") or "")
        ctext, cerr = _read_source_text(root, c_path, git_ref=git_ref, staged=staged)
        if cerr is not None or ctext is None:
            findings.append(_finding("SEMVER-026", f"Synchronized carrier '{c_path}' unreadable: {cerr}", c_path))
            continue
        c_ver, cextract_err, _ = extract_carrier_version_from_text(
            ctext, item, primary_version_file=primary, primary_version=prim_ver
        )
        if cextract_err is not None or c_ver is None:
            findings.append(_finding("SEMVER-026", f"Synchronized carrier '{c_path}' invalid: {cextract_err}", c_path))
        elif c_ver != prim_ver:
            findings.append(_finding("SEMVER-026", f"Version drift in '{c_path}': '{c_ver}' != '{prim_ver}' ({primary})", c_path))
    return findings


def check_bump_against_base(
    root: Path,
    *,
    base: Optional[str] = None,
    head: str = "HEAD",
    staged: bool = False,
) -> Dict[str, Any]:
    policy, policy_path, load_findings = load_bump_policy(root)
    if load_findings or policy is None:
        return {"ok": False, "status": "invalid_policy", "policy": policy_path, "findings": load_findings}

    primary = str(policy.get("primary_version_file") or "VERSION")
    enforcement = str(policy.get("enforcement") or "enforce")
    sev = "WARNING" if enforcement == "advisory" else "ERROR"
    synced_paths = {str(x.get("path")) for x in policy.get("synchronized_files") or [] if isinstance(x, dict)}
    carrier_paths = {primary} | synced_paths

    if staged:
        rc, out, err = _run_git(root, "diff", "--cached", "--name-only")
        if rc != 0:
            return {"ok": False, "status": "git_error", "findings": [_finding("SEMVER-025", err.strip(), primary)]}
        changed_paths = [l.strip() for l in out.splitlines() if l.strip()]
        base_ref: Optional[str] = "HEAD" if _run_git(root, "rev-parse", "--verify", "HEAD")[0] == 0 else None
        head_ref = "STAGED"
    else:
        target_base = base or "origin/main"
        merge_head = "HEAD" if head == "WORKTREE" else head
        rc_mb, mb_out, mb_err = _run_git(root, "merge-base", target_base, merge_head)
        if rc_mb != 0:
            return {"ok": False, "status": "git_error", "findings": [_finding("SEMVER-025", mb_err.strip(), primary)]}
        merge_base = mb_out.strip()
        diff_args = ("diff", "--name-only", merge_base) if head == "WORKTREE" else ("diff", "--name-only", f"{merge_base}..{head}")
        rc, out, err = _run_git(root, *diff_args)
        if rc != 0:
            return {"ok": False, "status": "git_error", "findings": [_finding("SEMVER-025", err.strip(), primary)]}
        changed_paths = [l.strip() for l in out.splitlines() if l.strip()]
        base_ref = merge_base
        head_ref = head

    material_globs = list(policy.get("material_paths") or [])
    non_material_globs = list(policy.get("non_material_paths") or DEFAULT_NON_MATERIAL_PATHS)
    material_files: List[str] = []
    non_material_files: List[str] = []
    for raw_path in changed_paths:
        norm = _strip_dot_slash(PurePosixPath(raw_path.replace("\\", "/")).as_posix())
        if norm in carrier_paths:
            non_material_files.append(norm)
            continue
        is_material = _matches_any(norm, material_globs) if material_globs else not _matches_any(norm, non_material_globs)
        (material_files if is_material else non_material_files).append(norm)

    findings: List[Dict[str, str]] = []
    htext, herr = _read_source_text(root, primary, git_ref=None if staged else head_ref, staged=staged)
    head_ver = htext.strip() if herr is None and htext is not None else None
    base_ver: Optional[str] = None
    base_present = False
    if base_ref is not None:
        btext, berr = _read_source_text(root, primary, git_ref=base_ref, staged=False)
        if berr is None and btext is not None:
            base_ver = btext.strip()
            base_present = True

    if material_files:
        if head_ver is None or not SEMVER_RE.fullmatch(head_ver):
            findings.append(_finding("SEMVER-025", f"Material changes require valid SemVer in '{primary}' (got {head_ver!r})", primary, sev))
        elif base_present and base_ver is not None:
            if not SEMVER_RE.fullmatch(base_ver):
                findings.append(_finding("SEMVER-025", f"Invalid base SemVer '{base_ver}' in '{primary}'", primary, sev))
            elif compare_semver(head_ver, base_ver) <= 0:
                sample = ", ".join(material_files[:5]) + ("..." if len(material_files) > 5 else "")
                findings.append(_finding(
                    "SEMVER-025",
                    f"Material changes ({sample}) require strict SemVer increment above '{base_ver}', got '{head_ver}'",
                    primary,
                    sev,
                ))

    if material_files or head_ver is not None:
        findings.extend(check_version_sync(root, policy, git_ref=None if staged else head_ref, staged=staged))

    if material_files and policy.get("require_changelog") and head_ver and SEMVER_RE.fullmatch(head_ver):
        cl_text, cl_err = _read_source_text(root, "CHANGELOG.md", git_ref=None if staged else head_ref, staged=staged)
        if cl_err is not None or cl_text is None or head_ver not in cl_text:
            findings.append(_finding("SEMVER-024", f"CHANGELOG.md must reference '{head_ver}'", "CHANGELOG.md", sev))

    status = "ok"
    if not material_files:
        status = "skipped_non_material"
    elif not base_present and head_ver and not any(f["severity"] == "ERROR" for f in findings):
        status = "initial_version_adoption"

    return {
        "ok": not any(f["severity"] == "ERROR" for f in findings),
        "status": status,
        "policy": policy_path,
        "enforcement": enforcement,
        "primary_version_file": primary,
        "base_version": base_ver,
        "head_version": head_ver,
        "material_files": material_files,
        "non_material_files": non_material_files,
        "findings": findings,
    }


def _replace_carrier_text(text: str, spec: Dict[str, Any], new_version: str) -> Tuple[str, Optional[str]]:
    fmt = str(spec.get("format") or "plain")
    key = spec.get("key")
    path_label = str(spec.get("path") or "<carrier>")

    if fmt == "plain":
        return f"{new_version}\n", None
    if fmt == "json-version":
        field = str(key or "version")
        try:
            doc = _load_unique_json_text(text)
        except Exception as exc:
            return text, f"invalid JSON in {path_label}: {exc}"
        cur_val = doc.get(field)
        if not isinstance(cur_val, str):
            return text, f"{path_label} missing \"{field}\""
        pat = re.compile(rf'("{re.escape(field)}"\s*:\s*"){re.escape(cur_val)}(")')
        new_text, n = pat.subn(lambda m: f"{m.group(1)}{new_version}{m.group(2)}", text, count=1)
        if n == 0:
            return text, f"{path_label} missing \"{field}\""
        return new_text, None
    if fmt == "toml-project":
        lines = text.splitlines(keepends=True)
        in_sec = False
        replaced = False
        ver_re = re.compile(r'^([ \t]*version\s*=\s*["\'])([^"\']+)(["\'].*)$')
        out_lines: List[str] = []
        for line in lines:
            st = line.strip()
            if st.startswith("[") and st.endswith("]"):
                in_sec = st[1:-1].strip() in ("project", "package")
            elif in_sec and not replaced:
                m = ver_re.match(line.rstrip("\r\n"))
                if m:
                    eol = "\r\n" if line.endswith("\r\n") else ("\n" if line.endswith("\n") else "")
                    line = f"{m.group(1)}{new_version}{m.group(3)}{eol}"
                    replaced = True
            out_lines.append(line)
        return ("".join(out_lines), None) if replaced else (text, f"{path_label} missing static version")
    if fmt == "python-dunder":
        attr = str(key or "__version__")
        pat = re.compile(rf'^({re.escape(attr)}\s*=\s*["\'])([^"\']+)(["\'])', re.MULTILINE)
        if not pat.search(text):
            return text, f"{path_label} missing {attr}"
        return pat.sub(lambda m: f"{m.group(1)}{new_version}{m.group(3)}", text, count=1), None
    if fmt == "c-define":
        keys = [str(key)] if key else ["FIRMWARE_VERSION", "APP_VERSION", "VERSION"]
        for k in keys:
            pat = re.compile(rf'^([ \t]*#define\s+{re.escape(k)}\s+")([^"]+)(")', re.MULTILINE)
            if pat.search(text):
                return pat.sub(lambda m: f"{m.group(1)}{new_version}{m.group(3)}", text, count=1), None
        return text, f"{path_label} missing #define"
    return text, f"unsupported format '{fmt}'"


def apply_bump(
    root: Path,
    *,
    part: Optional[str] = None,
    set_version: Optional[str] = None,
    dry_run: bool = False,
    allow_main: bool = False,
) -> Dict[str, Any]:
    root = root.resolve()
    rc_br, br_out, _ = _run_git(root, "rev-parse", "--abbrev-ref", "HEAD")
    branch = br_out.strip() if rc_br == 0 else None
    if not allow_main and branch in ("main", "master"):
        return {"ok": False, "error": f"Refusing bump on protected branch '{branch}' without --allow-main"}

    policy, policy_path, load_findings = load_bump_policy(root)
    if load_findings or policy is None:
        return {"ok": False, "error": "; ".join(f["message"] for f in load_findings), "policy": policy_path}

    primary = str(policy.get("primary_version_file") or "VERSION")
    chosen_part = part or str(policy.get("default_bump") or "patch")
    ptext, perr = _read_text_bounded(root, primary)
    if perr is not None or ptext is None or not SEMVER_RE.fullmatch(ptext.strip()):
        return {"ok": False, "error": f"Invalid or missing primary version in '{primary}': {perr}"}
    cur_ver = ptext.strip()

    if set_version is not None:
        next_ver = set_version.strip()
        if not SEMVER_RE.fullmatch(next_ver) or compare_semver(next_ver, cur_ver) <= 0:
            return {"ok": False, "error": f"Requested version '{next_ver}' must be valid SemVer > '{cur_ver}'"}
    else:
        next_ver = increment_semver(cur_ver, chosen_part)

    targets: List[Dict[str, Any]] = [{"path": primary, "format": "plain"}]
    for item in policy.get("synchronized_files") or []:
        if isinstance(item, dict) and str(item.get("path")) != primary:
            targets.append(item)

    pending: List[Tuple[Path, str]] = []
    updated: List[str] = []
    skipped_dynamic: List[str] = []
    for spec in targets:
        rel_path = str(spec["path"])
        text, rerr = _read_text_bounded(root, rel_path)
        if rerr is not None or text is None:
            return {"ok": False, "error": f"Cannot read '{rel_path}': {rerr}"}
        _, _, is_dyn = extract_carrier_version_from_text(text, spec, primary_version_file=primary, primary_version=cur_ver)
        if is_dyn:
            skipped_dynamic.append(rel_path)
            continue
        new_text, rep_err = _replace_carrier_text(text, spec, next_ver)
        if rep_err is not None:
            return {"ok": False, "error": rep_err}
        pending.append((root / rel_path, new_text))
        updated.append(rel_path)

    if not dry_run:
        for dest, content in pending:
            dest.write_text(content, encoding="utf-8")
        sync_findings = check_version_sync(root, policy)
        if sync_findings:
            return {"ok": False, "error": "; ".join(f["message"] for f in sync_findings)}

    return {
        "ok": True,
        "policy": policy_path,
        "old_version": cur_ver,
        "new_version": next_ver,
        "dry_run": dry_run,
        "updated_files": updated,
        "skipped_dynamic_files": skipped_dynamic,
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="SEMVER-025 / SEMVER-026 bump gate and atomic version helper")
    parser.add_argument("--root", "-r", default=".", help="Repository root path")
    parser.add_argument("--base", help="Base ref/SHA for bump check")
    parser.add_argument("--head", default="HEAD", help="Head ref/SHA or WORKTREE")
    parser.add_argument("--staged", action="store_true", help="Check staged changes against HEAD")
    parser.add_argument("--bump", choices=("patch", "minor", "major"), help="Atomically bump version")
    parser.add_argument("--set", dest="set_version", help="Atomically set explicit SemVer > current")
    parser.add_argument("--dry-run", action="store_true", help="Preview bump without writing files")
    parser.add_argument("--allow-main", action="store_true", help="Allow bump on main/master branch")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    args = parser.parse_args(argv)

    root = Path(args.root).resolve()
    if args.bump or args.set_version:
        result = apply_bump(
            root,
            part=args.bump,
            set_version=args.set_version,
            dry_run=args.dry_run,
            allow_main=args.allow_main,
        )
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            if result["ok"]:
                print(f"{'[dry-run] ' if result['dry_run'] else ''}Bumped {result['old_version']} -> {result['new_version']}")
                for p in result["updated_files"]:
                    print(f"  updated: {p}")
            else:
                print(f"Bump failed: {result.get('error')}", file=sys.stderr)
        return 0 if result["ok"] else 1

    summary = check_bump_against_base(root, base=args.base, head=args.head, staged=args.staged)
    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        status = "PASS" if summary["ok"] else "FAIL"
        print(
            f"SEMVER BUMP CHECK: {status} ({summary['status']}) "
            f"[{summary.get('base_version')} -> {summary.get('head_version')}]"
        )
        for f in summary["findings"]:
            print(f"  [{f['severity']}] {f['code']} ({f['path']}): {f['message']}")
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
