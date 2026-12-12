#!/usr/bin/env python3
"""Boot: the smallest real control plane for unattended loop-engineering runs.

Boot is intentionally not a model runtime. It owns four things only:

1. a program ledger (ordered units, leases, attempts, status);
2. isolated Git worktrees per unit;
3. worker dispatch through an external non-interactive agent (codex / claude);
4. a deterministic gate and an independent re-verification at an exact commit.

Every verdict is bound to a commit SHA. A worker's own claim never counts as
evidence.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

BOOT_ROOT = Path(__file__).resolve().parent
STATE_ROOT = BOOT_ROOT / "state"
KIT_ROOT = BOOT_ROOT.parent

TERMINAL_FAIL = {"gated_fail", "blocked", "abandoned"}
SCOPE_IGNORE = ("__pycache__/", ".bak-", ".pytest_cache/")

# Lines that start a failing case in common test runners. A check may set
# "failure_pattern" in its spec to override this list.
FAILURE_PATTERNS = (
    r"^(?:FAIL|ERROR):\s+.+$",         # unittest
    r"^FAIL(?:ED)?\s+.+$",             # pytest short summary / vitest file line
    r"^ERROR\s+.+$",                   # pytest collection error
    r"^.*\berror TS\d+:.*$",           # tsc
    r"^\s*(?:✗|×|✕|✖)\s+.+$",         # generic per-test failure marks (incl. node)
    r"^●\s+.+$",                       # jest failing-test header
    r"^\*\s+.*>.*\S.*$",               # jest-style "* suite > test" bullet
    r"^\d+\)\s+.+$",                   # mocha failure header
    r"^--- FAIL:\s+.+$",               # go test
    r"^test .+ \.\.\. FAILED$",        # cargo test
)
# Global outcomes are not failing cases; without this filter unittest's
# "FAILED (failures=1)" or Go's "FAIL pkg 0.12s" would look like one.
SUMMARY_PATTERNS = (
    r"^Ran \d+ tests? in .*$",
    r"^FAILED \(.*\)$",
    r"^OK(?: \(.*\))?$",
    r"^FAIL\s+\S+\s+(?:\d+(?:\.\d+)?s|<duration>)$",
)
MAX_CLASSIFY_CHARS = 2_000_000
PREFLIGHT_FORMAT = 4
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
# Test runners attach per-run noise to labels; strip it so an unchanged
# failure keeps the same identity. Only syntactic timing positions are
# rewritten: a parenthesized trailing duration, an "in 0.12s" summary, and the
# trailing duration on a decorated case line. A duration-shaped case identifier
# such as Go's "TestTimeout/5s" is part of the failure's identity: rewriting it
# would merge it with "TestTimeout/10s" and hide a new failing subtest.
_DURATION = r"\d+(?:\.\d+)?\s*(?:ms|milliseconds?|s|secs?|seconds?)"
PAREN_DURATION_RE = re.compile(r"(?<=\s)\(\s*" + _DURATION + r"\s*\)(?=\s*$)")
IN_DURATION_RE = re.compile(r"\bin\s+" + _DURATION + r"\b")
DECORATED_DURATION_RE = re.compile(
    r"^(\s*[×✗✕✖]\s+.*?)\s+" + _DURATION + r"\s*$")
PYTEST_TEMP_RE = re.compile(r"\bpytest-\d+\b")
# Only a directory directly under the system temp root is a temp directory
# ("<tmp>/tmp.abcd1234", "<tmp>/TMPABCD1234", "<tmp>/tmpab12cd34"). mktemp uses
# dots and can emit uppercase; an underscore is part of an identifier such as
# "tmpdir_create", which must keep its name or two different cases collapse into
# one pre-existing failure.
TEMP_SEGMENT_RE = re.compile(r"(?<=<tmp>/)tmp[.A-Za-z0-9]{6,}\b", re.IGNORECASE)

# Explicit baseline states. "No valid baseline" is not "no baseline needed":
# gate/verify must refuse instead of charging last-known failures to this run.
BASELINE_OK = "ok"
BASELINE_MISSING = "missing"
BASELINE_INVALID = "invalid"
BASELINE_STALE = "stale"
BASELINE_INAPPLICABLE = "inapplicable"
BASELINE_RED_UNWAIVED = "red_unwaived"
BASELINE_UNUSABLE = "unusable"
BASELINE_FROZEN_MISSING = "frozen_missing"
BASELINE_CHANGED_SINCE_GATE = "changed_since_gate"
BASELINE_REFUSAL = {
    BASELINE_MISSING: "no preflight baseline recorded",
    BASELINE_INVALID: "preflight baseline is unreadable or corrupt",
    BASELINE_STALE: "preflight baseline does not match this unit's repo/commit",
    BASELINE_INAPPLICABLE: "preflight baseline does not match this unit's prepare/check set",
    BASELINE_RED_UNWAIVED: "baseline is red and has no waiver",
    BASELINE_UNUSABLE: "baseline has no usable test evidence",
    BASELINE_FROZEN_MISSING: "gate.json does not record the baseline it consumed",
    BASELINE_CHANGED_SINCE_GATE: "baseline changed after the gate ran",
}

# verify may only replay the gate that produced the current unit state. These
# spec fields define the identity a gate verdict covers; changing any of them
# after a gate makes the old verdict inapplicable and forces a fresh gate.
GATE_SPEC_FIELDS = ("repo", "base_ref", "branch", "worktree", "prepare",
                    "checks", "goal", "acceptance", "write_scope", "forbidden")
GATE_REFUSAL = {
    "gate_missing": "no gate.json is recorded for this attempt",
    "gate_invalidated": "gate.json was invalidated by a spec replacement",
    "gate_not_passed": "gate.json did not record a passing commit",
    "gate_unit_mismatch": "gate.json belongs to a different unit",
    "unit_not_gated": "unit is not in the gated state",
    "gate_commit_mismatch": "unit.last_gate does not match gate.json",
    "gate_changed": "gate.json or unit spec changed while verify was running",
    "spec_changed": "unit spec changed after the gate ran",
}



# --------------------------------------------------------------------------
# process and json helpers
# --------------------------------------------------------------------------

def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _wrap_argv(argv):
    """Run package-manager shims through cmd.exe on Windows."""
    if os.name == "nt" and argv and str(argv[0]).lower() in ("pnpm", "npm", "npx"):
        return [os.environ.get("ComSpec", "cmd.exe"), "/d", "/s", "/c", *argv]
    return argv


def _missing_wrapped_tool(argv) -> bool:
    """Detect a missing package manager before cmd.exe can turn it into exit 1.

    `cmd /c pnpm ...` reports "not recognized" as exit 1, which looks like a
    real test failure and would make a broken baseline waivable.
    """
    if os.name != "nt" or not argv:
        return False
    if str(argv[0]).lower() not in ("pnpm", "npm", "npx"):
        return False
    return shutil.which(str(argv[0])) is None


def run(argv, cwd=None, timeout=None, env=None, keep_full=False):
    """Run a command; keep_full retains untruncated output for failure analysis."""
    argv = [str(a) for a in argv]
    started = time.time()
    if _missing_wrapped_tool(argv):
        return {
            "argv": argv,
            "exit_code": 127,
            "stdout": "",
            "stderr": f"tool not found: {argv[0]}",
            "duration_ms": int((time.time() - started) * 1000),
        }
    argv = _wrap_argv(argv)
    merged_env = dict(os.environ)
    merged_env.setdefault("NO_COLOR", "1")
    merged_env.setdefault("CI", "1")
    if env:
        merged_env.update(env)
    try:
        proc = subprocess.run(
            argv,
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=merged_env,
        )
        result = {
            "argv": argv,
            "exit_code": proc.returncode,
            "stdout": proc.stdout[-20000:],
            "stderr": proc.stderr[-20000:],
            "duration_ms": int((time.time() - started) * 1000),
        }
        if keep_full:
            result["stdout_full"] = proc.stdout
            result["stderr_full"] = proc.stderr
        return result
    except subprocess.TimeoutExpired:
        return {
            "argv": argv,
            "exit_code": 124,
            "stdout": "",
            "stderr": f"timeout after {timeout}s",
            "duration_ms": int((time.time() - started) * 1000),
        }
    except FileNotFoundError as exc:
        return {
            "argv": argv,
            "exit_code": 127,
            "stdout": "",
            "stderr": str(exc),
            "duration_ms": int((time.time() - started) * 1000),
        }


def git(args, cwd):
    return run(["git", *args], cwd=cwd)


def read_json(path: Path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def write_json(path: Path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def remove_tree(path) -> None:
    """Remove a directory tree, including Windows paths beyond MAX_PATH.

    pnpm's nested virtual store routinely exceeds 260 characters, where a plain
    ``shutil.rmtree`` fails and ``ignore_errors`` hides it, leaving worktrees
    that later block ``git worktree add``.
    """
    target = Path(path)
    if not target.exists():
        return
    victim = str(target)
    if os.name == "nt":
        absolute = os.path.abspath(victim)
        if not absolute.startswith("\\\\?\\"):
            victim = "\\\\?\\" + absolute
    shutil.rmtree(victim, ignore_errors=True)
    if target.exists():
        subprocess.run([os.environ.get("ComSpec", "cmd.exe"), "/d", "/s", "/c",
                        "rd", "/s", "/q", str(target)],
                       capture_output=True)


def must(condition, message):
    if not condition:
        raise SystemExit(f"boot: {message}")


class FileLock:
    """Single-writer guard for one program ledger."""

    def __init__(self, path: Path, timeout: float = 60.0):
        self.path = Path(path)
        self.timeout = timeout

    def __enter__(self):
        deadline = time.time() + self.timeout
        self.path.parent.mkdir(parents=True, exist_ok=True)
        while True:
            try:
                fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, str(os.getpid()).encode("ascii"))
                os.close(fd)
                return self
            except FileExistsError:
                if time.time() > deadline:
                    raise SystemExit(f"boot: ledger lock busy: {self.path}")
                time.sleep(0.2)

    def __exit__(self, *_exc):
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass


# --------------------------------------------------------------------------
# ledger
# --------------------------------------------------------------------------

def program_dir(name: str) -> Path:
    return STATE_ROOT / name


def program_path(name: str) -> Path:
    return program_dir(name) / "program.json"


def load_program(name: str) -> dict:
    path = program_path(name)
    must(path.exists(), f"unknown program '{name}' (expected {path})")
    return read_json(path)


def save_program(program: dict) -> None:
    write_json(program_path(program["name"]), program)


def locked_program(name: str):
    class _Ctx:
        def __enter__(self):
            self.lock = FileLock(program_dir(name) / ".lock")
            self.lock.__enter__()
            self.program = load_program(name)
            return self.program

        def __exit__(self, *exc):
            save_program(self.program)
            self.lock.__exit__(*exc)

    return _Ctx()


def normalize_unit(spec: dict) -> dict:
    required = ["id", "title", "repo", "base_ref", "branch", "worktree", "goal", "acceptance"]
    for key in required:
        must(key in spec and spec[key], f"unit spec missing '{key}'")
    unit = {
        "id": str(spec["id"]),
        "title": str(spec["title"]),
        "repo": str(spec["repo"]),
        "base_ref": str(spec["base_ref"]),
        "branch": str(spec["branch"]),
        "worktree": str(spec["worktree"]),
        "goal": str(spec["goal"]),
        "acceptance": dict(spec["acceptance"]),
        "risk": str(spec.get("risk", "medium")),
        "route": spec.get("route") or {"risk": spec.get("risk", "medium"), "files": spec.get("files_expected", 3)},
        "write_scope": list(spec.get("write_scope") or []),
        "forbidden": list(spec.get("forbidden") or []),
        "checks": list(spec.get("checks") or []),
        "prepare": list(spec.get("prepare") or []),
        "worker": str(spec.get("worker", "codex")),
        "mode": str(spec.get("mode", "stack")),
        "max_attempts": int(spec.get("max_attempts", 2)),
        "requires_human": bool(spec.get("requires_human", False)),
        "status": "queued",
        "attempts": 0,
        "history": [],
    }
    must(unit["write_scope"], f"unit {unit['id']} needs a non-empty write_scope")
    return unit


def unit_run_dir(program: str, unit_id: str, attempt: int) -> Path:
    return program_dir(program) / "runs" / unit_id / f"attempt-{attempt}"


def invalidate_gate(program: str, unit_id: str, attempt: int, reason: str) -> None:
    """Retire a gate record after the unit spec changed.

    Resetting ``status`` alone is not enough: ``cmd_verify`` used to find the old
    PASS gate.json, replay its commit and set ``verified`` again under a spec that
    was never gated. Marking the record invalid makes that replay impossible even
    if the status check is later bypassed.
    """
    path = unit_run_dir(program, unit_id, attempt) / "gate.json"
    if not path.exists():
        return
    try:
        gate = read_json(path)
    except (OSError, ValueError):
        gate = {}
    if not isinstance(gate, dict):
        gate = {}
    gate["invalidated"] = True
    gate["invalidated_at"] = utc_now()
    gate["invalidated_reason"] = reason
    gate["verdict"] = "FAIL"
    gate["reason"] = "gate_invalidated"
    write_json(path, gate)


# --------------------------------------------------------------------------
# worktree and scope
# --------------------------------------------------------------------------

def _descends_from(cwd, ancestor: str, descendant: str) -> bool:
    result = git(["merge-base", "--is-ancestor", ancestor, descendant], cwd)
    return result["exit_code"] == 0


def ensure_worktree(unit: dict) -> dict:
    repo = Path(unit["repo"])
    must(repo.exists(), f"repo not found: {repo}")
    base = git(["rev-parse", "--verify", unit["base_ref"]], repo)
    must(base["exit_code"] == 0, f"base_ref not found: {unit['base_ref']}")
    base_sha = base["stdout"].strip()
    wt = Path(unit["worktree"])
    branch_ref = f"refs/heads/{unit['branch']}"
    if wt.exists():
        head = git(["rev-parse", "--abbrev-ref", "HEAD"], wt)
        recorded = unit.get("base_sha")
        if not recorded or recorded == base_sha:
            # First observation of an existing worktree: adopt the current base,
            # but only if the worktree actually descends from it.
            must(_descends_from(wt, base_sha, "HEAD"),
                 f"worktree {wt} HEAD does not descend from base {unit['base_ref']} "
                 f"({base_sha[:9]}); refusing to apply a baseline that does not cover it")
            unit["base_sha"] = base_sha
            return {"created": False, "head": head["stdout"].strip(), "base_sha": base_sha}
        # base_ref moved after this worktree was cut. The old preflight no
        # longer describes this unit, so either rebase the clean worktree onto
        # the new base or refuse; never silently mix the two bases.
        dirty = git(["status", "--porcelain"], wt)["stdout"].strip()
        ahead = git(["rev-list", "--count", f"{recorded}..HEAD"], wt)
        tip = git(["rev-parse", "--verify", "--quiet", branch_ref], repo)
        must(tip["exit_code"] != 0 or tip["stdout"].strip() == recorded,
             f"base_ref {unit['base_ref']} moved {recorded[:9]} -> {base_sha[:9]} and "
             f"branch {unit['branch']} has commits; Boot will not reset it, resolve manually")
        must(not dirty,
             f"base_ref {unit['base_ref']} moved {recorded[:9]} -> {base_sha[:9]} and "
             f"worktree {wt} has uncommitted changes; Boot will not discard work, resolve manually")
        must(ahead["exit_code"] == 0 and ahead["stdout"].strip() == "0",
             f"base_ref {unit['base_ref']} moved {recorded[:9]} -> {base_sha[:9]} and "
             f"worktree {wt} has commits on top of the old base; resolve manually")
        git(["worktree", "remove", "--force", str(wt)], repo)
        remove_tree(wt)
        created = git(["worktree", "add", "-B", unit["branch"], str(wt), base_sha], repo)
        must(created["exit_code"] == 0,
             f"git worktree add failed: {created['stderr'] or created['stdout']}")
        unit["base_sha"] = base_sha
        return {"created": True, "base_sha": base_sha, "base_drift_from": recorded}

    branch_exists = git(["rev-parse", "--verify", "--quiet", branch_ref], repo)
    if branch_exists["exit_code"] == 0:
        # A leftover branch may point at an old base (or an old attempt). It is
        # only safe to attach when the current base is one of its ancestors.
        must(_descends_from(repo, base_sha, branch_ref),
             f"branch {unit['branch']} does not descend from base {unit['base_ref']} "
             f"({base_sha[:9]}); refusing to attach it to a baseline that does not cover it")
        args = ["worktree", "add", str(wt), unit["branch"]]
    else:
        args = ["worktree", "add", "-b", unit["branch"], str(wt), unit["base_ref"]]
    created = git(args, repo)
    must(created["exit_code"] == 0, f"git worktree add failed: {created['stderr'] or created['stdout']}")
    unit["base_sha"] = base_sha
    return {"created": True, "base_sha": base_sha}


def changed_paths(unit: dict) -> list[str]:
    wt = Path(unit["worktree"])
    base_sha = unit.get("base_sha") or unit["base_ref"]
    committed = git(["diff", "--name-only", base_sha, "HEAD"], wt)
    tracked = git(["diff", "--name-only", base_sha], wt)
    staged = git(["diff", "--cached", "--name-only"], wt)
    status = git(["status", "--porcelain"], wt)
    paths: set[str] = set()
    for blob in (committed["stdout"], tracked["stdout"], staged["stdout"]):
        paths.update(line.strip() for line in blob.splitlines() if line.strip())
    for line in status["stdout"].splitlines():
        if len(line) < 4:
            continue
        rest = line[3:].strip()
        if " -> " in rest:
            rest = rest.split(" -> ")[-1]
        paths.add(rest.strip('"'))
    return sorted(p.replace("\\", "/") for p in paths if p)


def scope_violations(unit: dict, paths: list[str]) -> list[str]:
    allowed = [s.replace("\\", "/").lstrip("./") for s in unit["write_scope"]]
    forbidden = [s.replace("\\", "/").lstrip("./") for s in unit["forbidden"]]
    bad = []
    for path in paths:
        if any(path.startswith(prefix) for prefix in SCOPE_IGNORE):
            continue
        if any(path == f or path.startswith(f) for f in forbidden):
            bad.append(f"{path} (forbidden)")
            continue
        if not any(path == a or path.startswith(a) for a in allowed):
            bad.append(f"{path} (outside write_scope)")
    return bad


# --------------------------------------------------------------------------
# preflight baseline
# --------------------------------------------------------------------------

def same_path(left, right) -> bool:
    return os.path.normcase(os.path.abspath(str(left))) == \
        os.path.normcase(os.path.abspath(str(right)))


def _strip_durations(line: str) -> str:
    """Rewrite only durations that are syntactic timing noise.

    ``test_timeout[5s]`` and Go's ``TestTimeout/5s`` are case identifiers, not
    runner timing; rewriting them would merge distinct failing cases and let a
    new failure cancel against a pre-existing one. Parenthesized trailing
    timings, ``in 0.12s`` summaries, and the trailing duration of a decorated
    case line are the positions a runner actually uses for timing.
    """
    line = PAREN_DURATION_RE.sub("(<duration>)", line)
    line = IN_DURATION_RE.sub("in <duration>", line)
    decorated = DECORATED_DURATION_RE.match(line)
    if decorated:
        line = decorated.group(1) + " <duration>"
    return line


def normalize_output(text: str, root=None) -> list[str]:
    """Normalize paths and ANSI so the same failure labels compare across trees."""
    replacements = []
    if root:
        replacements.append((str(root), "<root>"))
    for base in (tempfile.gettempdir(), "/tmp", "/var/tmp", "/private/tmp"):
        if base:
            replacements.append((base, "<tmp>"))
    for base, token in replacements:
        for variant in {base, base.replace("\\", "/"), base.replace("\\", "\\\\")}:
            if not variant or variant == "/":
                continue
            flags = re.IGNORECASE if os.name == "nt" else 0
            # Require a path boundary so "/tmp" does not rewrite "/tmpab12cd".
            text = re.sub(re.escape(variant) + r"(?![A-Za-z0-9_.-])", token,
                          text, flags=flags)
    text = ANSI_RE.sub("", text).replace("\\", "/")
    lines = []
    for line in text.splitlines():
        line = re.sub(r"\s+", " ", line).strip()
        line = PYTEST_TEMP_RE.sub("pytest-<n>", line)
        line = TEMP_SEGMENT_RE.sub("<tmpdir>", line)
        line = _strip_durations(line)
        lines.append(line)
    return lines


def _full_output(result: dict):
    stdout = result["stdout_full"] if "stdout_full" in result else result.get("stdout") or ""
    stderr = result["stderr_full"] if "stderr_full" in result else result.get("stderr") or ""
    return stdout or "", stderr or ""


def output_clipped(result: dict) -> bool:
    stdout, stderr = _full_output(result)
    return len(stdout) + len(stderr) + 1 > MAX_CLASSIFY_CHARS


def classification_output(result: dict) -> str:
    """Use untruncated output for analysis, with a hard safety cap."""
    stdout, stderr = _full_output(result)
    text = stdout + "\n" + stderr
    if len(text) > MAX_CLASSIFY_CHARS:
        half = MAX_CLASSIFY_CHARS // 2
        text = text[:half] + "\n<output-snipped>\n" + text[-half:]
    return text


def _failure_regexes(pattern=None):
    if pattern:
        return (re.compile(pattern),)
    return tuple(re.compile(item) for item in FAILURE_PATTERNS)


def _is_summary(line: str) -> bool:
    return any(re.search(pattern, line) for pattern in SUMMARY_PATTERNS)


def failure_labels(result: dict, root=None, pattern=None):
    """Return failing-case label counts and their sorted labels.

    The identity of a pre-existing failure is the set of failing case labels
    with multiplicity, not the surrounding log text. Detail-level fingerprints
    belong to W2-2; ignoring detail here keeps a changed passing line or a
    per-run temp path from re-charging an unchanged failure.
    """
    if result.get("exit_code") == 0:
        return {}, []
    lines = normalize_output(classification_output(result), root)
    regexes = _failure_regexes(pattern)
    labels = [line for line in lines
              if any(regex.search(line) for regex in regexes) and not _is_summary(line)]
    if not labels:
        digest = hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()[:16]
        labels = [f"output-sha256:{digest}"]
    counts = Counter(labels)
    return dict(sorted(counts.items())), sorted(counts)


def failure_keys(result: dict, root=None, pattern=None) -> list[str]:
    """Human-readable failure labels; thin wrapper over failure_labels."""
    return failure_labels(result, root=root, pattern=pattern)[1]


def program_target(program: dict):
    """Resolve the one repo/base_ref a program-wide preflight can cover."""
    entries = [(program["units"][unit_id]["repo"], program["units"][unit_id]["base_ref"])
               for unit_id in program["unit_order"]]
    repo = program.get("repo") or (entries[0][0] if entries else "")
    base_ref = program.get("base_ref") or (entries[0][1] if entries else "")
    must(repo, "program has no repo; pass --repo to init or add a unit")
    must(base_ref, "program has no base_ref; pass --base-ref to init")
    for unit_repo, unit_base in entries:
        must(same_path(unit_repo, repo),
             f"program units disagree on repo ({unit_repo} vs {repo}); preflight is program-wide")
        must(unit_base == base_ref,
             f"program units disagree on base_ref ({unit_base} vs {base_ref}); preflight is program-wide")
    return str(Path(repo).resolve()), str(base_ref)


def program_steps(program: dict):
    """Union of the prepare and check steps declared by all units."""
    prepare, checks = [], []
    seen_prepare, seen_checks = set(), set()
    for unit_id in program["unit_order"]:
        unit = program["units"][unit_id]
        for step in unit.get("prepare") or []:
            key = (step.get("name", "prepare"), tuple(str(a) for a in step.get("argv") or []))
            if key not in seen_prepare:
                seen_prepare.add(key)
                prepare.append(step)
        for check in unit.get("checks") or []:
            key = (str(check.get("name", "check")),
                   tuple(str(a) for a in check.get("argv") or []),
                   check.get("failure_pattern"))
            if key not in seen_checks:
                seen_checks.add(key)
                checks.append(check)
    return prepare, checks


def program_preflight_steps(program: dict):
    """Steps that define the repository baseline.

    An explicit program declaration wins over the unit union. A unit may add a
    test file that does not exist at base_ref, so the union of unit checks is
    not a valid baseline; programs that need the repository's own gate declare
    preflight_prepare / preflight_checks. Programs without a declaration keep
    the historical union behaviour.
    """
    if program.get("preflight_prepare") is not None or program.get("preflight_checks") is not None:
        return (list(program.get("preflight_prepare") or []),
                list(program.get("preflight_checks") or []))
    return program_steps(program)


def preflight_fingerprint(repo: str, commit: str, prepare: list, checks: list) -> str:
    """Identity of a baseline: repository, commit, prepare and check sets.

    Repo identity is part of the hash so a same-commit clone cannot reuse a
    preflight collected from another working copy.
    """
    payload = {
        "format": PREFLIGHT_FORMAT,
        "repo": str(Path(repo).resolve()) if repo else "",
        "commit": commit,
        "prepare": [{"name": step.get("name", "prepare"),
                     "argv": list(map(str, step.get("argv") or []))} for step in prepare],
        "checks": [{"name": str(check.get("name", "check")),
                    "argv": list(map(str, check.get("argv") or [])),
                    "failure_pattern": check.get("failure_pattern")} for check in checks],
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def unit_fingerprint(repo: str, commit: str, unit: dict) -> str:
    """Identity of one unit's prepare/check set at a commit."""
    return preflight_fingerprint(repo, commit, list(unit.get("prepare") or []),
                                 list(unit.get("checks") or []))


def unit_spec_digest(unit: dict) -> str:
    """Identity of every spec field a gate verdict covers.

    Kept separate from the baseline fingerprint: write_scope/forbidden/goal/
    acceptance do not change how the baseline is collected, but a gate verdict
    made under the old spec cannot be replayed under the new one.
    """
    payload = {field: unit.get(field) for field in GATE_SPEC_FIELDS}
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def gate_refusal_state(kind: str, detail: str = "") -> dict:
    """A refused-verify state that is not a baseline state."""
    return {"state": kind, "detail": detail, "record": None,
            "digest": None, "fingerprint": None}


def resolve_commit(repo: str, ref: str) -> str:
    target = f"{ref}^{{commit}}" if ref else "HEAD^{commit}"
    result = git(["rev-parse", "--verify", target], repo)
    must(result["exit_code"] == 0,
         f"cannot resolve base_ref '{ref}' in {repo}: {result['stderr'] or result['stdout']}")
    return result["stdout"].strip()


def preflight_worktree(program_name: str, repo: str, commit: str) -> Path:
    parent = program_dir(program_name) / "preflight-worktrees"
    base = parent / f"preflight-{commit[:12]}"
    last = None
    # A stale directory can be undeletable while a process still holds a handle
    # into it, and `git worktree add` refuses any existing path. Try the
    # canonical name first, then siblings, instead of failing the whole run.
    for suffix in ("", "-b", "-c", "-d"):
        worktree = Path(str(base) + suffix)
        if worktree.exists():
            git(["worktree", "remove", "--force", str(worktree)], repo)
            remove_tree(worktree)
        added = git(["worktree", "add", "--detach", str(worktree), commit], repo)
        if added["exit_code"] == 0:
            return worktree
        last = added
        git(["worktree", "prune"], repo)
        time.sleep(0.2)
    must(False, f"cannot create preflight worktree: "
                f"{(last or {}).get('stderr') or (last or {}).get('stdout')}")


def run_preflight(program: dict, repo: str, base_ref: str, timeout: int = 1800,
                  waived: bool = False, reason: str = "") -> dict:
    """Run prepare + checks on a pristine worktree at base_ref and record it."""
    commit = resolve_commit(repo, base_ref)
    prepare, checks = program_preflight_steps(program)
    worktree = preflight_worktree(program["name"], repo, commit)
    started = time.time()
    record = {
        "program": program["name"],
        "format": PREFLIGHT_FORMAT,
        "repo": repo,
        "base_ref": base_ref,
        "commit": commit,
        "checked_at": utc_now(),
        "fingerprint": preflight_fingerprint(repo, commit, prepare, checks),
        "unit_fingerprints": {
            unit_id: unit_fingerprint(repo, commit, program["units"][unit_id])
            for unit_id in program["unit_order"]},
        "worktree": str(worktree),
        "prepare": [],
        "checks": [],
        "failed_checks": [],
        "failed_cases": [],
        "clipped_checks": [],
        "verdict": "PASS",
        "reason": None,
        "waived": False,
        "waived_reason": "",
        "waiver_refused": False,
    }
    try:
        for step in prepare:
            result = run(step["argv"], cwd=worktree, timeout=timeout)
            record["prepare"].append({
                "name": step.get("name", "prepare"),
                "argv": list(map(str, step.get("argv") or [])),
                "exit_code": result["exit_code"],
                "duration_ms": result["duration_ms"],
                "stdout": result["stdout"][-4000:],
                "stderr": result["stderr"][-4000:],
            })
        failed_prepare = [step["name"] for step in record["prepare"] if step["exit_code"] != 0]
        if failed_prepare:
            record["verdict"] = "FAIL"
            record["reason"] = f"prepare_failed:{','.join(failed_prepare)}"
        else:
            for check in checks:
                result = run(check["argv"], cwd=worktree, timeout=timeout, keep_full=True)
                counts, labels = failure_labels(result, root=worktree,
                                                pattern=check.get("failure_pattern"))
                record["checks"].append({
                    "name": check.get("name", "check"),
                    "argv": list(map(str, check.get("argv") or [])),
                    "failure_pattern": check.get("failure_pattern"),
                    "exit_code": result["exit_code"],
                    "duration_ms": result["duration_ms"],
                    "stdout": result["stdout"][-4000:],
                    "stderr": result["stderr"][-4000:],
                    "failure_counts": counts,
                    "failure_keys": labels,
                    "output_clipped": output_clipped(result),
                })
            record["clipped_checks"] = [
                check["name"] for check in record["checks"] if check["output_clipped"]]
            record["failed_checks"] = [
                check["name"] for check in record["checks"] if check["exit_code"] != 0]
            record["failed_cases"] = [
                f"{check['name']}: {label}"
                for check in record["checks"] if check["exit_code"] != 0
                for label in check["failure_keys"]]
            if record["failed_checks"]:
                record["verdict"] = "FAIL"
                record["reason"] = f"check_failed:{','.join(record['failed_checks'])}"
    finally:
        git(["worktree", "remove", "--force", str(worktree)], repo)
        remove_tree(worktree)
        try:
            worktree.parent.rmdir()
        except OSError:
            pass
    record["duration_ms"] = int((time.time() - started) * 1000)
    # A broken prepare step or a check that never really ran (timeout / missing
    # tool) means there is no usable test evidence, so no waiver can help.
    if waived and record["verdict"] != "PASS":
        if setup_broken(record):
            record["waiver_refused"] = True
        else:
            record["waived"] = True
            record["waived_reason"] = reason
    write_json(program_dir(program["name"]) / "preflight.json", record)
    return record


def preflight_digest(record: dict) -> str:
    """Content digest used to freeze the exact baseline a gate consumed.

    Format, repo, commit, verdict, waiver, prepare results and per-check
    failure counts all participate, so re-collecting (or editing) the baseline
    between gate and verify changes the digest.
    """
    payload = {
        "format": record.get("format"),
        "repo": record.get("repo"),
        "commit": record.get("commit"),
        "verdict": record.get("verdict"),
        "waived": bool(record.get("waived")),
        "waived_reason": record.get("waived_reason") or "",
        "prepare": [{"name": step.get("name"), "argv": step.get("argv"),
                     "exit_code": step.get("exit_code")}
                    for step in record.get("prepare") or []],
        "checks": [{"name": check.get("name"), "argv": check.get("argv"),
                    "failure_pattern": check.get("failure_pattern"),
                    "exit_code": check.get("exit_code"),
                    "failure_counts": check.get("failure_counts") or {},
                    "output_clipped": bool(check.get("output_clipped"))}
                   for check in record.get("checks") or []],
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def baseline_meta(baseline, *, fingerprint=None, digest=None):
    if not baseline:
        return None
    meta = {
        "commit": baseline.get("commit"),
        "verdict": baseline.get("verdict"),
        "waived": bool(baseline.get("waived")),
        "waived_reason": baseline.get("waived_reason") or "",
        "checked_at": baseline.get("checked_at"),
        "failed_cases": list(baseline.get("failed_cases") or []),
    }
    if fingerprint is not None:
        meta["fingerprint"] = fingerprint
    if digest is not None:
        meta["digest"] = digest
    return meta


def baseline_status(program_name: str, unit: dict) -> dict:
    """Classify the on-disk preflight against one unit.

    States: ok, missing, invalid, stale (repo/commit), inapplicable (format or
    prepare/check identity), red_unwaived, unusable (no evidence a waiver could
    cover). Only ``ok`` may be consumed by gate/verify.
    """
    path = program_dir(program_name) / "preflight.json"
    state = {"state": BASELINE_MISSING, "record": None, "detail": "",
             "path": str(path), "digest": None, "fingerprint": None}
    if not path.exists():
        state["detail"] = f"{path} does not exist"
        return state
    try:
        record = read_json(path)
    except (OSError, ValueError) as exc:
        state.update(state=BASELINE_INVALID, detail=f"cannot read {path}: {exc}")
        return state
    if not isinstance(record, dict):
        state.update(state=BASELINE_INVALID, detail="baseline is not a JSON object")
        return state
    if not isinstance(record.get("checks"), list) or \
            not all(isinstance(check, dict) for check in record["checks"]):
        state.update(state=BASELINE_INVALID, detail="baseline checks is not a list of objects")
        return state
    if not isinstance(record.get("prepare", []), list) or \
            not all(isinstance(step, dict) for step in record.get("prepare") or []):
        state.update(state=BASELINE_INVALID, detail="baseline prepare is not a list of objects")
        return state
    state["record"] = record
    if record.get("format") != PREFLIGHT_FORMAT:
        state.update(state=BASELINE_INAPPLICABLE,
                     detail=f"format {record.get('format')!r} != {PREFLIGHT_FORMAT}")
        return state
    if not same_path(record.get("repo", ""), unit["repo"]):
        state.update(state=BASELINE_STALE,
                     detail=f"baseline repo {record.get('repo')!r} != {unit['repo']!r}")
        return state
    base_sha = unit.get("base_sha")
    if not base_sha:
        resolved = git(["rev-parse", "--verify", f"{unit['base_ref']}^{{commit}}"], unit["repo"])
        base_sha = resolved["stdout"].strip() if resolved["exit_code"] == 0 else None
    if not base_sha or record.get("commit") != base_sha:
        state.update(state=BASELINE_STALE,
                     detail="baseline commit %s != unit base %s" % (
                         (record.get("commit") or "-")[:12],
                         (base_sha or "unresolved")[:12]))
        return state
    repo = record.get("repo") or unit["repo"]
    declared_baseline = False
    try:
        program = load_program(program_name)
    except SystemExit:
        program = None
    if isinstance(program, dict) and (
            program.get("preflight_prepare") is not None
            or program.get("preflight_checks") is not None):
        declared_baseline = True
    # A program that declares its own baseline does not include the unit union,
    # so adding a unit must not invalidate the collected baseline.
    expected = unit_fingerprint(repo, base_sha, unit)
    if not declared_baseline:
        recorded_map = record.get("unit_fingerprints")
        if not isinstance(recorded_map, dict):
            state.update(state=BASELINE_INAPPLICABLE,
                         detail="baseline has no per-unit fingerprint map")
            return state
        recorded = recorded_map.get(unit["id"])
        if not recorded:
            state.update(state=BASELINE_INAPPLICABLE,
                         detail=f"baseline has no fingerprint for unit {unit['id']}")
            return state
        if recorded != expected:
            state.update(state=BASELINE_INAPPLICABLE,
                         detail="unit prepare/check set changed after the baseline was collected")
            return state
    if record.get("verdict") != "PASS":
        if setup_broken(record) or record.get("waiver_refused"):
            state.update(state=BASELINE_UNUSABLE,
                         detail=f"baseline reason: {record.get('reason') or 'unknown'}")
            return state
        if not record.get("waived"):
            state.update(state=BASELINE_RED_UNWAIVED,
                         detail=f"baseline reason: {record.get('reason') or 'unknown'}")
            return state
    state["state"] = BASELINE_OK
    state["digest"] = preflight_digest(record)
    state["fingerprint"] = expected
    return state


def baseline_refusal_reason(state: dict) -> str:
    """Stable machine-readable reason for a refused gate/verify."""
    if state.get("state") == BASELINE_RED_UNWAIVED:
        return "baseline_waiver_required"
    if state.get("state") == BASELINE_UNUSABLE:
        return "baseline_unusable"
    return f"baseline_unavailable:{state.get('state')}"


def print_baseline_refusal(program_name: str, state: dict) -> None:
    print(f"boot: refusing: {BASELINE_REFUSAL.get(state.get('state'), state.get('state'))}"
          f" ({state.get('detail') or 'no detail'})")
    print(f"boot: collect a fresh baseline with: boot preflight --program {program_name}")
    if state.get("state") != BASELINE_UNUSABLE:
        print('boot: or explicitly accept a red baseline with '
              '--allow-red-baseline --reason "<why>"')


def acquire_baseline(program_name: str, unit: dict, timeout: int,
                     allow_red: bool = False, reason: str = "") -> tuple:
    """Return (state, exit_code); exit_code is not None when gate/verify must refuse.

    A usable baseline is reused. Anything else is a hard refusal unless the
    caller explicitly waives a red baseline, in which case a fresh preflight is
    collected (or the cached red one is waived) before deciding.
    """
    state = baseline_status(program_name, unit)
    if state["state"] == BASELINE_OK:
        return state, None
    if not allow_red:
        print_baseline_refusal(program_name, state)
        return state, 2
    if not reason.strip():
        print('boot: --allow-red-baseline requires --reason "<why the baseline is accepted>"')
        return state, 2
    print(f"boot: baseline is {state['state']}; re-collecting before continuing")
    code = ensure_preflight(program_name, timeout, True, reason)
    state = baseline_status(program_name, unit)
    if code or state["state"] != BASELINE_OK:
        print_baseline_refusal(program_name, state)
        return state, code or 2
    return state, None


def check_identity(check: dict) -> tuple:
    return (check.get("name"),
            tuple(str(a) for a in check.get("argv") or []),
            check.get("failure_pattern"))


def prepare_broken(record) -> bool:
    return bool(record and str(record.get("reason") or "").startswith("prepare_failed"))


def _unusable_exit(exit_code) -> bool:
    """Timeout, not-executable, missing tool, or signal-killed: no evidence."""
    return exit_code in (124, 126, 127) or (
        isinstance(exit_code, int) and exit_code < 0)


def setup_broken(record) -> bool:
    """A baseline with no usable test evidence cannot be waived.

    This covers a failed prepare step, checks that exited 124 (timeout), 126
    (not executable) or 127 (missing tool), a check killed by a signal
    (negative exit on POSIX), and a failing check whose output was clipped: in
    every case the evidence is unusable, so excusing it would be a false PASS.
    """
    if prepare_broken(record):
        return True
    checks = (record or {}).get("checks")
    if not isinstance(checks, list) or not all(isinstance(check, dict) for check in checks):
        # Malformed evidence is unusable evidence.
        return bool(record)
    for check in checks:
        if _unusable_exit(check.get("exit_code")):
            return True
        if check.get("exit_code") not in (0, None):
            if check.get("output_clipped"):
                return True
            labels = set(check.get("failure_keys") or [])
            if not labels:
                labels = set((check.get("failure_counts") or {}).keys())
            # No identified failing case (only a whole-output hash) means the
            # check never produced a test report we can trust.
            if not labels or all(str(label).startswith("output-sha256:") for label in labels):
                return True
    return False


def _failure_counts(record: dict) -> Counter:
    counts = record.get("failure_counts")
    if isinstance(counts, dict) and counts:
        return Counter({str(label): int(value) for label, value in counts.items()})
    return Counter(record.get("failure_keys") or [])


def annotate_against_baseline(checks: list, baseline) -> tuple:
    """Split failed checks into newly introduced and pre-existing failures.

    A failure is pre-existing only when an identical check (name, argv and
    failure pattern) failed at baseline with the same exit code, was not a
    timeout or a missing-tool exit, and every current failing-case label is
    covered with at least the baseline multiplicity. Added cases and repeated
    occurrences count as new.
    """
    index = {check_identity(item): item
             for item in (baseline or {}).get("checks") or []}
    new_failures, pre_existing = [], []
    for check in checks:
        check["new_failure_keys"] = []
        check["pre_existing"] = False
        if check.get("exit_code") == 0:
            continue
        current = _failure_counts(check)
        if not current:
            label = f"exit {check.get('exit_code')}"
            current = Counter({label: 1})
            check["failure_counts"] = {label: 1}
            check["failure_keys"] = [label]
        ref = index.get(check_identity(check))
        comparable = bool(
            ref
            and not check.get("output_clipped")
            and not ref.get("output_clipped")
            and not _unusable_exit(ref.get("exit_code"))
            and not _unusable_exit(check.get("exit_code"))
            and ref.get("exit_code") not in (0, None)
            and ref.get("exit_code") == check.get("exit_code"))
        known = _failure_counts(ref) if comparable else Counter()
        fresh = current - known
        fresh_labels = sorted(fresh)
        check["new_failure_keys"] = fresh_labels
        check["pre_existing"] = comparable and not fresh
        if fresh:
            new_failures.extend(f"{check.get('name')}: {label}" for label in fresh_labels)
        else:
            pre_existing.extend(
                f"{check.get('name')}: {label}"
                for label in sorted(current) if label not in fresh)
    return new_failures, pre_existing


# --------------------------------------------------------------------------
# prompt and worker
# --------------------------------------------------------------------------

def build_prompt(unit: dict, run_dir: Path) -> str:
    acceptance = "\n".join(f"- {key}: {value}" for key, value in unit["acceptance"].items())
    checks = "\n".join(
        f"- {c['name']}: {' '.join(str(a) for a in c['argv'])}" for c in unit["checks"]
    ) or "- (none configured)"
    scope = "\n".join(f"- {s}" for s in unit["write_scope"])
    forbidden = "\n".join(f"- {s}" for s in unit["forbidden"]) or "- (none)"
    return f"""You are the Producer for work item {unit['id']} in {unit['repo']}.

Working root: {unit['worktree']}
Branch: {unit['branch']}
Base: {unit['base_ref']} ({unit.get('base_sha', 'unresolved')})
Route: {unit['route'].get('risk', 'medium')} risk, about {unit['route'].get('files', 3)} files

GOAL
{unit['goal']}

ACCEPTANCE CRITERIA
{acceptance}

WRITE SCOPE (only these paths may change)
{scope}

FORBIDDEN
{forbidden}

ENGINEERING RULES
1. Read AGENTS.md and .agents/skills/loop-engineering/SKILL.md, then follow the
   selected route. This is a bounded change, not a refactor.
2. Read the existing code before editing. Reuse what is already there.
3. Add or update a test that fails without your change.
4. Run exactly these checks and make them pass:
{checks}
5. Do not run the full suite, do not push, do not merge, do not deploy, do not
   edit .loop-engineering-kit.json or .agents/** unless the write scope says so.
6. Leave your changes in the working tree. The Boot gate commits, so do not
   create commits yourself and do not revert unrelated files.
7. Never print credentials, tokens, or full model output.

OUTPUT CONTRACT
End your run with exactly one line:
  BOOT_DONE {unit['id']} <one-line summary>
or
  BOOT_BLOCKED {unit['id']} <concrete blocker>

IF BLOCKED
Do not guess and do not weaken a test to make the gate green. If the correct
change depends on a product, release, or authority decision that this task does
not grant, write {run_dir / 'BLOCKED.md'} containing:
  - the exact evidence you collected;
  - the two or three viable options;
  - the single question a human must answer.
Then leave the working tree unchanged and stop. Boot records needs_human.
"""


def worker_command(kind: str, prompt: str, worktree: str, last_message: Path):
    if kind == "codex":
        return ["codex", "exec", "-C", worktree, "-s", "workspace-write",
                "-o", str(last_message), prompt]
    if kind == "claude":
        return ["claude", "-p", "--permission-mode", "bypassPermissions",
                "--output-format", "text", prompt]
    raise SystemExit(f"boot: unknown worker '{kind}' (use codex, claude, or manual)")


# --------------------------------------------------------------------------
# commands
# --------------------------------------------------------------------------

def cmd_init(args):
    target = program_dir(args.name)
    must(not program_path(args.name).exists() or args.force, f"program '{args.name}' already exists")
    target.mkdir(parents=True, exist_ok=True)
    program = {
        "name": args.name,
        "repo": str(Path(args.repo).resolve()) if args.repo else "",
        "base_ref": args.base_ref or "",
        "created_at": utc_now(),
        "updated_at": utc_now(),
        "unit_order": [],
        "units": {},
    }
    save_program(program)
    print(f"program {args.name} -> {target}")


def cmd_add(args):
    specs = []
    if args.spec:
        for item in args.spec:
            value = read_json(Path(item)) if Path(item).exists() else json.loads(item)
            specs.extend(value if isinstance(value, list) else [value])
    must(specs, "no unit spec supplied")
    with locked_program(args.program) as program:
        for raw in specs:
            unit = normalize_unit(raw)
            existing = program["units"].get(unit["id"])
            if existing and not args.replace:
                raise SystemExit(f"boot: duplicate unit id {unit['id']}")
            if existing:
                # A spec replacement that changes the repo/base/worktree or the
                # prepare/check set invalidates the old verdict: keeping
                # `verified` would let changed checks skip gate/verify.
                identity_changed = any(
                    existing.get(key) != unit.get(key)
                    for key in ("repo", "base_ref", "branch", "worktree",
                                "prepare", "checks", "goal", "acceptance",
                                "write_scope", "forbidden"))
                for key in ("status", "attempts", "history", "base_sha",
                            "last_gate", "last_verify"):
                    if key in existing:
                        unit[key] = existing[key]
                if identity_changed:
                    unit["status"] = "queued"
                    unit.pop("last_gate", None)
                    unit.pop("last_verify", None)
                    invalidate_gate(args.program, unit["id"],
                                    max(int(existing.get("attempts") or 0), 1),
                                    "unit spec replaced")
                    if any(existing.get(key) != unit.get(key)
                           for key in ("repo", "base_ref", "branch", "worktree")):
                        unit["base_sha"] = None
                program["units"][unit["id"]] = unit
                continue
            program["units"][unit["id"]] = unit
            program["unit_order"].append(unit["id"])
        program["updated_at"] = utc_now()
    print(f"added {len(specs)} unit(s) to {args.program}")


def cmd_list(args):
    program = load_program(args.program)
    print(f"{'ID':<22}{'STATUS':<14}{'RISK':<8}{'ATT':<5}TITLE")
    for unit_id in program["unit_order"]:
        unit = program["units"][unit_id]
        print(f"{unit_id:<22}{unit['status']:<14}{unit['risk']:<8}{unit['attempts']:<5}{unit['title']}")


def cmd_worktree(args):
    with locked_program(args.program) as program:
        unit = program["units"].get(args.unit)
        must(unit, f"unknown unit {args.unit}")
        result = ensure_worktree(unit)
        run_dir = unit_run_dir(args.program, args.unit, max(unit["attempts"], 1))
        run_dir.mkdir(parents=True, exist_ok=True)
        prompt = build_prompt(unit, run_dir)
        (run_dir / "prompt.md").write_text(prompt, encoding="utf-8")
        write_json(run_dir / "spec.json", unit)
        unit["status"] = "dispatched"
        program["updated_at"] = utc_now()
    print(json.dumps({"worktree": unit["worktree"], "created": result, "prompt": str(run_dir / 'prompt.md')}, indent=2))


def cmd_dispatch(args):
    with locked_program(args.program) as program:
        unit = program["units"].get(args.unit)
        must(unit, f"unknown unit {args.unit}")
        must(unit["status"] not in TERMINAL_FAIL, f"unit {unit['id']} is {unit['status']}")
        # Ensure the worktree first: a base_ref move changes the commit the
        # baseline must be bound to.
        ensure_worktree(unit)
        refused = ensure_preflight(args.program, args.timeout,
                                   args.allow_red_baseline, args.reason)
        if refused:
            return refused
        unit["attempts"] += 1
        unit["worker"] = args.worker
        run_dir = unit_run_dir(args.program, unit["id"], unit["attempts"])
        run_dir.mkdir(parents=True, exist_ok=True)
        prompt = build_prompt(unit, run_dir)
        (run_dir / "prompt.md").write_text(prompt, encoding="utf-8")
        write_json(run_dir / "spec.json", unit)
        unit["status"] = "dispatched"
        attempt = unit["attempts"]
        program["updated_at"] = utc_now()

    if args.worker == "manual":
        print(f"manual dispatch ready: edit {unit['worktree']}, prompt at {run_dir / 'prompt.md'}")
        return

    last_message = run_dir / "worker-last.md"
    result = run(worker_command(args.worker, prompt, unit["worktree"], last_message),
                 cwd=unit["worktree"], timeout=args.timeout)
    (run_dir / "worker.log").write_text(
        json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    if last_message.exists():
        shutil.copyfile(last_message, run_dir / "worker-last.md")
    print(json.dumps({"unit": unit["id"], "attempt": attempt, "exit_code": result["exit_code"],
                      "log": str(run_dir / "worker.log")}, indent=2))


def _commit(unit: dict, message: str) -> dict:
    wt = Path(unit["worktree"])
    git(["add", "-A"], wt)
    return git(["-c", "user.name=boot", "-c", "user.email=boot@local",
                "commit", "-m", message], wt)


def gate_refusal(unit: dict, state: dict) -> dict:
    """A gate record for a refused baseline: no attribution to this run."""
    record = state.get("record")
    fingerprint = None
    if record:
        fingerprint = unit_fingerprint(record.get("repo") or unit["repo"],
                                       record.get("commit") or "", unit)
    return {
        "unit": unit["id"], "checked_at": utc_now(), "changed_files": [],
        "scope_violations": [], "checks": [], "commit": None, "verdict": "FAIL",
        "reason": baseline_refusal_reason(state),
        "spec_digest": unit_spec_digest(unit),
        "baseline": baseline_meta(record, fingerprint=fingerprint, digest=state.get("digest")),
        "baseline_state": state.get("state"), "baseline_detail": state.get("detail") or "",
        "baseline_waiver_required": state.get("state") != BASELINE_UNUSABLE,
        "attribution_trusted": False, "refused": True,
        "output_clipped_checks": [], "new_failures": [], "pre_existing_failures": [],
    }


def finish_gate(program: dict, unit: dict, gate: dict, run_dir: Path):
    """Persist a gate result and return a process exit code (None = PASS)."""
    write_json(run_dir / "gate.json", gate)
    if gate.get("refused"):
        # Infrastructure refusal, not a unit failure: keep the status so a
        # transient baseline problem does not consume an attempt or block it.
        pass
    elif gate["verdict"] == "PASS":
        unit["status"] = "gated"
    else:
        unit["status"] = "gated_fail"
    unit["last_gate"] = {"verdict": gate["verdict"], "commit": gate["commit"],
                         "reason": gate["reason"],
                         "baseline": gate.get("baseline"),
                         "baseline_state": gate.get("baseline_state") or "ok",
                         "baseline_waiver_required": gate.get("baseline_waiver_required", False),
                         "new_failures": gate.get("new_failures") or [],
                         "pre_existing_failures": gate.get("pre_existing_failures") or []}
    unit["history"].append({"at": gate["checked_at"], "event": "gate", "verdict": gate["verdict"],
                            "reason": gate["reason"], "commit": gate["commit"]})
    program["updated_at"] = utc_now()
    if gate["verdict"] == "BLOCKED":
        unit["status"] = "needs_human"
    elif gate["verdict"] != "PASS" and not gate.get("refused"):
        unit["status"] = "blocked" if unit["attempts"] >= unit["max_attempts"] else "queued"
    print(json.dumps({"unit": unit["id"], "verdict": gate["verdict"], "reason": gate["reason"],
                      "commit": gate["commit"],
                      "baseline_state": gate.get("baseline_state") or "ok",
                      "gate": str(run_dir / "gate.json")}, indent=2))
    if gate["verdict"] == "PASS":
        return None
    return 2 if gate.get("refused") else 1


def cmd_gate(args):
    with locked_program(args.program) as program:
        unit = program["units"].get(args.unit)
        must(unit, f"unknown unit {args.unit}")
        ensure_worktree(unit)
        run_dir = unit_run_dir(args.program, unit["id"], max(unit["attempts"], 1))
        run_dir.mkdir(parents=True, exist_ok=True)

        # The baseline gate runs before committing anything: no usable
        # baseline means the run cannot be attributed, so refuse to execute.
        baseline_state, refusal = acquire_baseline(
            args.program, unit, args.timeout,
            allow_red=args.allow_red_baseline, reason=args.reason)
        if refusal is not None:
            return finish_gate(program, unit, gate_refusal(unit, baseline_state), run_dir)

        paths = changed_paths(unit)
        violations = scope_violations(unit, paths)

        gate = {"unit": unit["id"], "checked_at": utc_now(), "changed_files": paths,
                "scope_violations": violations, "checks": [], "commit": None, "verdict": "FAIL",
                "reason": None, "spec_digest": unit_spec_digest(unit),
                "baseline": None, "baseline_waiver_required": False,
                "baseline_state": BASELINE_OK, "attribution_trusted": True,
                "output_clipped_checks": [],
                "new_failures": [], "pre_existing_failures": []}
        if violations:
            gate["reason"] = "out_of_scope"
        elif not paths:
            blocked_file = run_dir / "BLOCKED.md"
            if blocked_file.exists():
                gate["verdict"] = "BLOCKED"
                gate["reason"] = "worker_blocked"
                gate["blocked"] = blocked_file.read_text(encoding="utf-8")[:6000]
            else:
                gate["reason"] = "no_change"
        else:
            wt = Path(unit["worktree"])
            commit_ok = True
            if git(["status", "--porcelain"], wt)["stdout"].strip():
                commit = _commit(unit, f"boot({unit['id']}): {unit['title']}")
                commit_ok = commit["exit_code"] == 0
                if not commit_ok:
                    gate["reason"] = "commit_failed"
                    gate["commit_error"] = (commit["stderr"] or commit["stdout"])[-4000:]
            sha = git(["rev-parse", "HEAD"], wt)
            gate["commit"] = sha["stdout"].strip() if sha["exit_code"] == 0 else None
            if not commit_ok:
                pass
            else:
                baseline = baseline_state["record"]
                gate["baseline"] = baseline_meta(baseline,
                                                 fingerprint=baseline_state["fingerprint"],
                                                 digest=baseline_state["digest"])
                prepare = []
                for step in unit.get("prepare", []):
                    result = run(step["argv"], cwd=unit["worktree"], timeout=args.timeout)
                    prepare.append({"name": step.get("name", "prepare"),
                                    "argv": list(map(str, step.get("argv") or [])),
                                    "exit_code": result["exit_code"],
                                    "duration_ms": result["duration_ms"],
                                    "stdout": result["stdout"][-4000:],
                                    "stderr": result["stderr"][-4000:]})
                gate["prepare"] = prepare
                if any(step["exit_code"] != 0 for step in prepare):
                    gate["reason"] = "prepare_failed"
                else:
                    for check in unit["checks"]:
                        result = run(check["argv"], cwd=unit["worktree"],
                                     timeout=args.timeout, keep_full=True)
                        counts, labels = failure_labels(
                            result, root=unit["worktree"],
                            pattern=check.get("failure_pattern"))
                        gate["checks"].append({
                            "name": check["name"],
                            "argv": list(map(str, check.get("argv") or [])),
                            "failure_pattern": check.get("failure_pattern"),
                            "exit_code": result["exit_code"],
                            "duration_ms": result["duration_ms"],
                            "stdout": result["stdout"][-4000:],
                            "stderr": result["stderr"][-4000:],
                            "failure_counts": counts,
                            "failure_keys": labels,
                            "output_clipped": output_clipped(result),
                        })
                    gate["output_clipped_checks"] = [
                        c["name"] for c in gate["checks"] if c["output_clipped"]]
                    new_failures, pre_existing = annotate_against_baseline(
                        gate["checks"], baseline)
                    gate["new_failures"] = new_failures
                    gate["pre_existing_failures"] = pre_existing
                    failed = sorted({c["name"] for c in gate["checks"]
                                     if c["new_failure_keys"]})
                    if failed:
                        gate["reason"] = f"check_failed:{','.join(failed)}"
                    elif pre_existing:
                        gate["reason"] = "pre_existing_failures"
                    gate["verdict"] = "FAIL" if failed else "PASS"

        return finish_gate(program, unit, gate, run_dir)


def gate_replay_refusal(unit: dict, gate):
    """Return why an existing gate.json may not be replayed, or None.

    ``verify`` re-runs checks on the gate commit, so it must be the same gate
    that produced the current ``gated`` status under the same unit spec. A
    status reset, a stale ``last_gate``, or any identity change (including
    write_scope) forces a fresh gate instead of laundering the old verdict.
    """
    if not isinstance(gate, dict):
        return gate_refusal_state("gate_missing", "gate.json is missing or unreadable")
    if gate.get("invalidated"):
        return gate_refusal_state(
            "gate_invalidated", gate.get("invalidated_reason") or "invalidated")
    if gate.get("verdict") != "PASS" or not gate.get("commit"):
        return gate_refusal_state(
            "gate_not_passed", "verdict=%r commit=%r" % (
                gate.get("verdict"), gate.get("commit")))
    if gate.get("unit") != unit["id"]:
        return gate_refusal_state(
            "gate_unit_mismatch", "gate unit %r != %r" % (
                gate.get("unit"), unit["id"]))
    if unit.get("status") != "gated":
        return gate_refusal_state(
            "unit_not_gated", "unit status is %r" % unit.get("status"))
    last_gate = unit.get("last_gate") or {}
    if last_gate.get("verdict") != "PASS" or last_gate.get("commit") != gate.get("commit"):
        return gate_refusal_state(
            "gate_commit_mismatch", "last_gate commit %r != gate commit %r" % (
                last_gate.get("commit"), gate.get("commit")))
    recorded = gate.get("spec_digest")
    if not recorded:
        return gate_refusal_state(
            "spec_changed", "gate.json has no spec_digest; re-run gate")
    if recorded != unit_spec_digest(unit):
        return gate_refusal_state(
            "spec_changed", "unit spec changed after the gate ran; re-run gate")
    return None


def verify_refusal(unit: dict, gate, state: dict) -> dict:
    """A verify record for a refused baseline or non-replayable gate."""
    kind = state.get("state")
    gate_refused = kind in GATE_REFUSAL
    reason = ("gate_not_current:" + kind) if gate_refused else baseline_refusal_reason(state)
    return {
        "unit": unit["id"],
        "commit": gate.get("commit") if isinstance(gate, dict) else None,
        "verified_at": utc_now(),
        "independent": True, "prepare": [], "checks": [], "verdict": "FAIL",
        "reason": reason, "refusal_kind": "gate" if gate_refused else "baseline",
        "baseline": baseline_meta(state.get("record"), digest=state.get("digest")),
        "baseline_state": state.get("state"), "baseline_detail": state.get("detail") or "",
        "baseline_waiver_required": (not gate_refused)
        and state.get("state") != BASELINE_UNUSABLE,
        "attribution_trusted": False, "refused": True,
        "output_clipped_checks": [], "new_failures": [], "pre_existing_failures": [],
    }


def finish_verify(args, unit: dict, report: dict, run_dir: Path):
    with locked_program(args.program) as program:
        live = program["units"][unit["id"]]
        if not report.get("refused"):
            # The check in cmd_verify is a fast path only. A concurrent
            # `add --replace` can reset status or invalidate gate.json while the
            # checks run; the ledger lock is the authority that decides whether
            # this run may still be marked `verified`.
            gate_path = run_dir / "gate.json"
            gate = None
            if gate_path.exists():
                try:
                    gate = read_json(gate_path)
                except (OSError, ValueError):
                    gate = None
            replay = gate_replay_refusal(live, gate)
            if replay is None and (
                    gate.get("commit") != report.get("commit")
                    or gate.get("spec_digest") != report.get("spec_digest")):
                replay = gate_refusal_state(
                    "gate_changed", "gate.json changed while verify was running")
            if replay is not None:
                report = verify_refusal(live, gate, replay)
        write_json(run_dir / "verify.json", report)
        if not report.get("refused"):
            live["status"] = "verified" if report["verdict"] == "PASS" else "gated_fail"
        live["last_verify"] = {"verdict": report["verdict"], "commit": report["commit"],
                               "baseline_state": report.get("baseline_state") or "ok",
                               "new_failures": report.get("new_failures") or [],
                               "pre_existing_failures": report.get("pre_existing_failures") or []}
        live["history"].append({"at": report["verified_at"], "event": "verify",
                                "verdict": report["verdict"], "commit": report["commit"]})
        program["updated_at"] = utc_now()
    print(json.dumps({"unit": unit["id"], "verdict": report["verdict"],
                      "commit": report["commit"],
                      "baseline_state": report.get("baseline_state") or "ok",
                      "verify": str(run_dir / "verify.json")}, indent=2))
    if report.get("refused"):
        state = report.get("baseline_state")
        message = (BASELINE_REFUSAL.get(state) or GATE_REFUSAL.get(state)
                   or report.get("reason"))
        print("boot: refusing verify: %s (%s)" % (
            message, report.get("baseline_detail") or "no detail"))
    if report["verdict"] == "PASS":
        return None
    return 2 if report.get("refused") else 1


def cmd_verify(args):
    program = load_program(args.program)
    unit = program["units"].get(args.unit)
    must(unit, f"unknown unit {args.unit}")
    run_dir = unit_run_dir(args.program, unit["id"], max(unit["attempts"], 1))
    gate_path = run_dir / "gate.json"
    gate = None
    if gate_path.exists():
        try:
            gate = read_json(gate_path)
        except (OSError, ValueError) as exc:
            return finish_verify(args, unit, verify_refusal(
                unit, None, gate_refusal_state(
                    "gate_missing", "cannot read %s: %s" % (gate_path, exc))), run_dir)
    # A gate record is only replayable for the status/spec it was made under.
    gate_state = gate_replay_refusal(unit, gate)
    if gate_state is not None:
        return finish_verify(args, unit, verify_refusal(unit, gate, gate_state), run_dir)

    baseline_state, refusal = acquire_baseline(
        args.program, unit, args.timeout,
        allow_red=args.allow_red_baseline, reason=args.reason)
    if refusal is None:
        # Freeze the baseline identity at gate time: verify may not silently
        # switch to a baseline collected or edited after the gate.
        gate_baseline = gate.get("baseline") or {}
        frozen = gate_baseline.get("digest")
        if not frozen:
            refusal = 2
            baseline_state = {"state": BASELINE_FROZEN_MISSING,
                              "record": baseline_state.get("record"),
                              "detail": "gate.json has no baseline.digest; re-run gate",
                              "digest": None, "fingerprint": baseline_state.get("fingerprint")}
        elif frozen != baseline_state["digest"]:
            refusal = 2
            baseline_state = {"state": BASELINE_CHANGED_SINCE_GATE,
                              "record": baseline_state.get("record"),
                              "detail": "gate used digest %s, current is %s" % (
                                  frozen[:12], baseline_state["digest"][:12]),
                              "digest": baseline_state["digest"],
                              "fingerprint": baseline_state.get("fingerprint")}
    if refusal is not None:
        return finish_verify(args, unit, verify_refusal(unit, gate, baseline_state), run_dir)

    verify_dir = program_dir(args.program) / "verify-worktrees" / f"{unit['id']}-a{max(unit['attempts'],1)}"
    if verify_dir.exists():
        git(["worktree", "remove", "--force", str(verify_dir)], unit["repo"])
        remove_tree(verify_dir)
    added = git(["worktree", "add", "--detach", str(verify_dir), gate["commit"]], unit["repo"])
    must(added["exit_code"] == 0, f"cannot create verifier worktree: {added['stderr']}")

    report = {"unit": unit["id"], "commit": gate["commit"],
              "spec_digest": gate.get("spec_digest"), "verified_at": utc_now(),
              "independent": True, "prepare": [], "checks": [], "verdict": "FAIL",
              "reason": None, "baseline": None, "baseline_waiver_required": False,
              "baseline_state": BASELINE_OK, "attribution_trusted": True,
              "output_clipped_checks": [],
              "new_failures": [], "pre_existing_failures": []}
    baseline = baseline_state["record"]
    report["baseline"] = baseline_meta(baseline, fingerprint=baseline_state["fingerprint"],
                                       digest=baseline_state["digest"])
    try:
        for step in unit.get("prepare", []):
            result = run(step["argv"], cwd=verify_dir, timeout=args.timeout)
            report["prepare"].append({"name": step.get("name", "prepare"),
                                      "argv": list(map(str, step.get("argv") or [])),
                                      "exit_code": result["exit_code"],
                                      "duration_ms": result["duration_ms"],
                                      "stdout": result["stdout"][-4000:],
                                      "stderr": result["stderr"][-4000:]})
        if any(step["exit_code"] != 0 for step in report["prepare"]):
            report["failed"] = ["prepare"]
            report["reason"] = "prepare_failed"
            report["checks"] = []
        else:
            for check in unit["checks"]:
                result = run(check["argv"], cwd=verify_dir, timeout=args.timeout,
                             keep_full=True)
                counts, labels = failure_labels(
                    result, root=verify_dir, pattern=check.get("failure_pattern"))
                report["checks"].append({
                    "name": check["name"],
                    "argv": list(map(str, check.get("argv") or [])),
                    "failure_pattern": check.get("failure_pattern"),
                    "exit_code": result["exit_code"],
                    "duration_ms": result["duration_ms"],
                    "stderr": result["stderr"][-4000:],
                    "failure_counts": counts,
                    "failure_keys": labels,
                    "output_clipped": output_clipped(result),
                })
            report["output_clipped_checks"] = [
                c["name"] for c in report["checks"] if c["output_clipped"]]
            new_failures, pre_existing = annotate_against_baseline(
                report["checks"], baseline)
            report["new_failures"] = new_failures
            report["pre_existing_failures"] = pre_existing
            failed = sorted({c["name"] for c in report["checks"]
                             if c["new_failure_keys"]})
            report["failed"] = failed
            report["verdict"] = "PASS" if not failed else "FAIL"
    finally:
        git(["worktree", "remove", "--force", str(verify_dir)], unit["repo"])
        remove_tree(verify_dir)

    return finish_verify(args, unit, report, run_dir)


def cmd_status(args):
    program = load_program(args.program)
    counts = {}
    for unit_id in program["unit_order"]:
        status = program["units"][unit_id]["status"]
        counts[status] = counts.get(status, 0) + 1
    print(json.dumps({"program": program["name"], "updated_at": program["updated_at"],
                      "counts": counts}, indent=2))
    for unit_id in program["unit_order"]:
        unit = program["units"][unit_id]
        gate = (unit.get("last_gate") or {}).get("verdict", "-")
        verify = (unit.get("last_verify") or {}).get("verdict", "-")
        commit = (unit.get("last_gate") or {}).get("commit") or "-"
        print(f"{unit_id:<22}{unit['status']:<12}gate={gate:<6}verify={verify:<6}{commit[:9]}")


def cmd_report(args):
    program = load_program(args.program)
    baseline = None
    baseline_path = program_dir(args.program) / "preflight.json"
    if baseline_path.exists():
        try:
            baseline = read_json(baseline_path)
        except (OSError, ValueError):
            baseline = None
    lines = [f"# Boot report: {program['name']}", "",
             f"- repository: `{program['repo']}`",
             f"- base_ref: `{program['base_ref']}`",
             f"- updated: {program['updated_at']}", "",
             "| Unit | Status | Gate | Verify | Commit | Reason |",
             "|---|---|---|---|---|---|"]
    attention = []
    for unit_id in program["unit_order"]:
        unit = program["units"][unit_id]
        gate = unit.get("last_gate") or {}
        verify = unit.get("last_verify") or {}
        lines.append(
            f"| `{unit_id}` | {unit['status']} | {gate.get('verdict', '-')} | "
            f"{verify.get('verdict', '-')} | `{(gate.get('commit') or '-')[:9]}` | "
            f"{gate.get('reason') or '-'} |")
        if unit["status"] in TERMINAL_FAIL or unit["status"] in ("gated_fail", "needs_human"):
            attention.append(f"- `{unit_id}`: {unit['status']} ({gate.get('reason') or 'gate failed'}) — see `gate.json`")
        if unit["requires_human"] and unit["status"] == "verified":
            attention.append(f"- `{unit_id}`: verified at `{verify.get('commit')}`, waiting for human merge/approval")
        if unit["status"] == "dispatched":
            attention.append(f"- `{unit_id}`: worker still running or awaiting manual production")
        if (unit["status"] in TERMINAL_FAIL or unit["status"] == "gated_fail") and gate.get("commit"):
            attention.append(
                f"- `{unit_id}`: failed commit `{gate['commit'][:9]}` is still on `{unit['branch']}`;"
                f" run `boot discard --program {args.program} --unit {unit_id}` to drop it")
        pre_existing = gate.get("pre_existing_failures") or []
        if gate.get("verdict") == "PASS" and pre_existing:
            attention.append(
                f"- `{unit_id}`: {len(pre_existing)} pre-existing failure(s) excluded from this run's verdict; see `gate.json`")
    if baseline and baseline.get("verdict") != "PASS":
        if baseline.get("waived"):
            waived = " (waived with --allow-red-baseline"
            if baseline.get("waived_reason"):
                waived += f": {baseline['waived_reason']}"
            waived += ")"
        else:
            waived = " (no waiver; gate/verify refuse with exit 2)"
        attention.insert(
            0, f"- baseline: preflight is red at `{(baseline.get('commit') or '')[:9]}`{waived}; see `preflight.json`")
    lines += ["", "## Baseline", ""]
    if baseline:
        state = "PASS" if baseline.get("verdict") == "PASS" else "**RED**"
        unit_bases = {unit.get("base_sha") for unit in program["units"].values()
                      if unit.get("base_sha")}
        stale = bool(unit_bases) and baseline.get("commit") not in unit_bases
        if baseline.get("format") != PREFLIGHT_FORMAT:
            stale = True
        if baseline.get("waived"):
            waived = " (waived with --allow-red-baseline"
            if baseline.get("waived_reason"):
                waived += f": {baseline['waived_reason']}"
            waived += ")"
        elif baseline.get("verdict") != "PASS":
            waived = " (no waiver; gate/verify refuse with exit 2)"
        else:
            waived = ""
        lines.append(
            f"- preflight: {state} at `{(baseline.get('commit') or '')[:9]}` "
            f"checked {baseline.get('checked_at') or '-'}{waived}")
        if baseline.get("format") != PREFLIGHT_FORMAT:
            lines.append(f"- note: baseline format {baseline.get('format')!r} != {PREFLIGHT_FORMAT}; "
                         "gate/verify refuse until `preflight` is run again")
        if stale:
            lines.append("- note: this baseline does not match every unit's base_sha / check set; run `preflight` again")
        failed_cases = baseline.get("failed_cases") or []
        if failed_cases:
            lines.append("- pre-existing failures:")
            lines += [f"  - `{case}`" for case in failed_cases]
        elif baseline.get("verdict") != "PASS":
            lines.append(f"- reason: {baseline.get('reason') or 'unknown'}")
        if baseline.get("waiver_refused"):
            lines.append("- waiver refused: no usable test evidence (prepare failed, "
                         "a check could not run, or its output was clipped)")
        clipped = baseline.get("clipped_checks") or []
        if clipped:
            lines.append(
                f"- note: baseline output clipped for {', '.join(clipped)}; "
                "those checks are treated as fail-closed")
    else:
        lines.append("- no preflight recorded; run `boot preflight --program <name>`")
    lines += ["", "## Attention", ""] + (attention or ["- nothing needs a human right now"])
    text = "\n".join(lines) + "\n"
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        print(f"report -> {args.out}")
    else:
        print(text)


def cmd_preflight(args):
    if args.allow_red_baseline and not args.reason.strip():
        print('boot: --allow-red-baseline requires --reason "<why the baseline is accepted>"')
        return 2
    program = load_program(args.program)
    repo, base_ref = program_target(program)
    record = run_preflight(program, repo, base_ref, timeout=args.timeout,
                           waived=args.allow_red_baseline, reason=args.reason)
    print(json.dumps({"program": program["name"], "verdict": record["verdict"],
                      "commit": record["commit"], "waived": record["waived"],
                      "waived_reason": record["waived_reason"],
                      "waiver_refused": record["waiver_refused"],
                      "reason": record.get("reason"),
                      "failed_checks": record["failed_checks"],
                      "failed_cases": record["failed_cases"],
                      "clipped_checks": record["clipped_checks"],
                      "preflight": str(program_dir(program["name"]) / "preflight.json")},
                     indent=2))
    if record["verdict"] != "PASS":
        cases = record["failed_cases"] or [record.get("reason") or "unknown failure"]
        print("boot: baseline is red: " + "; ".join(cases))
        if record["waiver_refused"]:
            if prepare_broken(record):
                print("boot: the baseline prepare step failed; a waiver cannot make checks run")
            else:
                print("boot: a baseline check produced no usable test evidence "
                      "(timeout / 124/126/127 / signal / clipped output / no identifiable failing case); "
                      "fix the environment or add a failure_pattern instead of waiving it")
            return 2
        if not args.allow_red_baseline:
            return 2
    return None


def preflight_covers_program(record: dict, program: dict, repo: str, commit: str) -> bool:
    """A cached baseline is reusable only if it covers every unit's identity.

    When the program declares its own baseline, the unit union is not part of
    the baseline, so adding or replacing a unit must not force a recollect.
    """
    if not isinstance(record, dict):
        return False
    prepare, checks = program_preflight_steps(program)
    if record.get("fingerprint") != preflight_fingerprint(repo, commit, prepare, checks):
        return False
    if program.get("preflight_prepare") is not None or program.get("preflight_checks") is not None:
        return True
    recorded = record.get("unit_fingerprints")
    if not isinstance(recorded, dict):
        return False
    return all(recorded.get(unit_id) ==
               unit_fingerprint(repo, commit, program["units"][unit_id])
               for unit_id in program["unit_order"])


def ensure_preflight(program_name: str, timeout: int, allow_red: bool, reason: str = ""):
    """Reuse a matching baseline, otherwise collect one before dispatch."""
    if allow_red and not reason.strip():
        print('boot: --allow-red-baseline requires --reason "<why the baseline is accepted>"')
        return 2
    program = load_program(program_name)
    repo, base_ref = program_target(program)
    commit = resolve_commit(repo, base_ref)
    path = program_dir(program_name) / "preflight.json"
    record = None
    if path.exists():
        try:
            cached = read_json(path)
        except (OSError, ValueError):
            cached = None
        if preflight_covers_program(cached, program, repo, commit):
            record = cached
            if (record.get("verdict") != "PASS" and allow_red
                    and not record.get("waived") and not setup_broken(record)):
                record["waived"] = True
                record["waived_reason"] = reason
                write_json(path, record)
    if record is None:
        record = run_preflight(program, repo, base_ref, timeout=timeout,
                               waived=allow_red, reason=reason)
    if record["verdict"] != "PASS":
        # An already-waived baseline stays usable without repeating the flag;
        # the waiver is the recorded decision. A red baseline without one
        # needs --allow-red-baseline again.
        usable = (bool(record.get("waived")) and not setup_broken(record)
                  and not record.get("waiver_refused"))
        if not usable:
            print("boot: refusing: preflight baseline is not usable")
            for case in record.get("failed_cases") or [record.get("reason") or "unknown failure"]:
                print(f"  - {case}")
            if prepare_broken(record):
                print("boot: the baseline prepare step failed; a waiver cannot make checks run")
            elif setup_broken(record):
                print("boot: a baseline check produced no usable test evidence "
                      "(timeout / 124/126/127 / signal / clipped output / no identifiable failing case); "
                      "fix the environment or add a failure_pattern instead of waiving it")
            elif record.get("waiver_refused"):
                print("boot: a previous waiver was refused for lack of usable evidence")
            else:
                print('boot: fix the baseline, or re-run with --allow-red-baseline --reason "<why>"')
            return 2
    return None


def cmd_discard(args):
    """Drop a failed attempt: remove its worktree and branch, keep the SHA in history.

    A failed gate still commits, because a verdict must bind to a commit. That
    leaves a failed commit on the unit branch, which must not be mistaken for
    delivered work. Discard is the explicit way to drop it.
    """
    with locked_program(args.program) as program:
        unit = program["units"].get(args.unit)
        must(unit, f"unknown unit {args.unit}")
        if unit["status"] == "verified" and not args.force:
            raise SystemExit("boot: refusing to discard a verified unit (pass --force)")
        repo = unit["repo"]
        worktree = Path(unit["worktree"])
        discarded = (unit.get("last_gate") or {}).get("commit")
        if worktree.exists():
            git(["worktree", "remove", "--force", str(worktree)], repo)
            remove_tree(worktree)
        git(["worktree", "prune"], repo)
        branch_deleted = False
        if not args.keep_branch:
            branch = git(["rev-parse", "--verify", "--quiet", f"refs/heads/{unit['branch']}"], repo)
            if branch["exit_code"] == 0:
                deleted = git(["branch", "-D", unit["branch"]], repo)
                branch_deleted = deleted["exit_code"] == 0
        unit["history"].append({"at": utc_now(), "event": "discard",
                                "commit": discarded, "branch": unit["branch"],
                                "branch_deleted": branch_deleted})
        for key in ("last_gate", "last_verify", "base_sha"):
            unit.pop(key, None)
        unit["status"] = "queued"
        unit["attempts"] = 0
        program["updated_at"] = utc_now()
    print(json.dumps({"unit": unit["id"], "status": unit["status"],
                      "discarded_commit": discarded,
                      "branch_deleted": branch_deleted}, indent=2))


def cmd_run(args):
    program = load_program(args.program)
    order = [u for u in program["unit_order"] if program["units"][u]["status"] == "queued"]
    if not order:
        print("nothing queued")
        return None
    refused = ensure_preflight(args.program, args.timeout, args.allow_red_baseline,
                               args.reason)
    if refused:
        return refused
    processed = 0
    worst = 0
    for unit_id in order:
        if processed >= args.max:
            break
        unit = program["units"][unit_id]
        if unit["requires_human"] and not args.allow_human:
            print(f"skip {unit_id}: requires_human (pass --allow-human after explicit approval)")
            continue
        print(f"== {unit_id} ==")
        code = cmd_dispatch(argparse.Namespace(program=args.program, unit=unit_id,
                                               worker=args.worker, timeout=args.timeout,
                                               allow_red_baseline=args.allow_red_baseline,
                                               reason=args.reason))
        if code:
            worst = max(worst, code)
        if code == 2:
            # A refused baseline is a batch-level problem: stop before spending
            # more worker budget.
            return code
        if args.worker == "manual":
            print("manual worker: stopping batch so a human or session can produce the change")
            return worst or None
        code = cmd_gate(argparse.Namespace(program=args.program, unit=unit_id,
                                           timeout=args.timeout,
                                           allow_red_baseline=args.allow_red_baseline,
                                           reason=args.reason))
        if code:
            worst = max(worst, code)
        if code == 2:
            # Baseline refused mid-batch: stop rather than judge more units
            # against an attribution we do not trust.
            return 2
        current = load_program(args.program)["units"][unit_id]
        if current["status"] == "gated":
            code = cmd_verify(argparse.Namespace(program=args.program, unit=unit_id,
                                                 timeout=args.timeout,
                                                 allow_red_baseline=args.allow_red_baseline,
                                                 reason=args.reason))
            if code:
                worst = max(worst, code)
            if code == 2:
                return 2
        processed += 1
        if args.stop_on_fail and load_program(args.program)["units"][unit_id]["status"] != "verified":
            print(f"stopping: {unit_id} not verified")
            return worst or 1
    return worst or None


def build_parser():
    parser = argparse.ArgumentParser(prog="boot", description="Minimal unattended program runner")
    subs = parser.add_subparsers(dest="command", required=True)

    p = subs.add_parser("init", help="create a program")
    p.add_argument("--name", required=True)
    p.add_argument("--repo", default="")
    p.add_argument("--base-ref", default="")
    p.add_argument("--force", action="store_true")
    p.set_defaults(func=cmd_init)

    p = subs.add_parser("add", help="add unit specs from files or inline JSON")
    p.add_argument("--program", required=True)
    p.add_argument("--spec", action="append", required=True)
    p.add_argument("--replace", action="store_true")
    p.set_defaults(func=cmd_add)

    p = subs.add_parser("list", help="list units")
    p.add_argument("--program", required=True)
    p.set_defaults(func=cmd_list)

    p = subs.add_parser("worktree", help="create the unit worktree and prompt only")
    p.add_argument("--program", required=True)
    p.add_argument("--unit", required=True)
    p.set_defaults(func=cmd_worktree)

    p = subs.add_parser("preflight", help="collect the repository baseline before any dispatch")
    p.add_argument("--program", required=True)
    p.add_argument("--timeout", type=int, default=1800)
    p.add_argument("--allow-red-baseline", action="store_true")
    p.add_argument("--reason", default="")
    p.set_defaults(func=cmd_preflight)

    p = subs.add_parser("dispatch", help="run the worker for one unit")
    p.add_argument("--program", required=True)
    p.add_argument("--unit", required=True)
    p.add_argument("--worker", default="codex", choices=["codex", "claude", "manual"])
    p.add_argument("--timeout", type=int, default=1800)
    p.add_argument("--allow-red-baseline", action="store_true")
    p.add_argument("--reason", default="")
    p.set_defaults(func=cmd_dispatch)

    p = subs.add_parser("gate", help="scope check, commit, and run checks")
    p.add_argument("--program", required=True)
    p.add_argument("--unit", required=True)
    p.add_argument("--timeout", type=int, default=1800)
    p.add_argument("--allow-red-baseline", action="store_true")
    p.add_argument("--reason", default="")
    p.set_defaults(func=cmd_gate)

    p = subs.add_parser("verify", help="re-run checks in a pristine worktree at the commit")
    p.add_argument("--program", required=True)
    p.add_argument("--unit", required=True)
    p.add_argument("--timeout", type=int, default=1800)
    p.add_argument("--allow-red-baseline", action="store_true")
    p.add_argument("--reason", default="")
    p.set_defaults(func=cmd_verify)

    p = subs.add_parser("status", help="program status")
    p.add_argument("--program", required=True)
    p.set_defaults(func=cmd_status)

    p = subs.add_parser("report", help="markdown attention report")
    p.add_argument("--program", required=True)
    p.add_argument("--out", default="")
    p.set_defaults(func=cmd_report)

    p = subs.add_parser("discard", help="drop a failed attempt's worktree and branch, keep the SHA in history")
    p.add_argument("--program", required=True)
    p.add_argument("--unit", required=True)
    p.add_argument("--keep-branch", action="store_true")
    p.add_argument("--force", action="store_true")
    p.set_defaults(func=cmd_discard)

    p = subs.add_parser("run", help="dispatch, gate, and verify queued units")
    p.add_argument("--program", required=True)
    p.add_argument("--max", type=int, default=1)
    p.add_argument("--worker", default="codex", choices=["codex", "claude", "manual"])
    p.add_argument("--timeout", type=int, default=1800)
    p.add_argument("--stop-on-fail", action="store_true")
    p.add_argument("--allow-human", action="store_true")
    p.add_argument("--allow-red-baseline", action="store_true")
    p.add_argument("--reason", default="")
    p.set_defaults(func=cmd_run)

    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.command == "init":
        return cmd_init(args)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
