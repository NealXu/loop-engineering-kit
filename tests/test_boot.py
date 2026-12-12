"""Tests for the Boot preflight baseline gate.

Two behaviours matter most:

1. a failure that already exists at the base commit is reported as
   pre-existing and does not fail this run;
2. when the baseline is clean, a failure introduced by the unit still fails
   the gate, and a red baseline never masks an additional new failure.
"""

import argparse
import contextlib
import importlib.util
import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BOOT_PATH = ROOT / "boot" / "boot.py"

CHECK_SCRIPT = """import pathlib
import sys

state = pathlib.Path(__file__).with_name("state.txt").read_text(encoding="utf-8").strip()
if state == "green":
    print("check: OK")
    sys.exit(0)
if state == "missing":
    sys.exit(127)
if state in ("jest1", "jest2"):
    print("FAIL src/sum.test.js")
    print("  ● sum > adds two numbers")
    print("    expect(received).toBe(expected)")
    if state == "jest2":
        print("  ● sum > subtracts two numbers")
        print("    expect(received).toBe(expected)")
    sys.exit(1)
print(f"FAIL: test_alpha (suite.Case.test_alpha) at {pathlib.Path.cwd()}")
if state == "red2":
    print(f"FAIL: test_beta (suite.Case.test_beta) at {pathlib.Path.cwd()}")
sys.exit(1)
"""


def load_boot():
    spec = importlib.util.spec_from_file_location("boot_under_test", BOOT_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@unittest.skipUnless(shutil.which("git"), "git unavailable")
class BootPreflightTests(unittest.TestCase):
    def setUp(self):
        self.boot = load_boot()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.worktree = self.root / "wt" / "u-1"
        # Keep all ledger and worktree state inside the temporary directory.
        self.boot.STATE_ROOT = self.root / "state"

    # -- fixtures ---------------------------------------------------------

    def git(self, *args):
        result = subprocess.run(["git", *args], cwd=str(self.repo), text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(
            result.returncode, 0,
            "git %s failed:\n%s\n%s" % (" ".join(args), result.stdout, result.stderr))
        return result

    def seed(self, state):
        self.repo.mkdir(parents=True)
        self.git("init", "-q")
        self.git("config", "user.email", "boot@test")
        self.git("config", "user.name", "boot")
        (self.repo / "check.py").write_text(CHECK_SCRIPT, encoding="utf-8")
        (self.repo / "state.txt").write_text(state + "\n", encoding="utf-8")
        (self.repo / "note.txt").write_text("base\n", encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "base")

    def move_base(self, message="move base"):
        (self.repo / "note.txt").write_text("base moved\n", encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD").stdout.strip()

    def add_program(self, prepare=None, checks=None, preflight_prepare=None,
                    preflight_checks=None):
        self.invoke("init", "--name", "P", "--repo", str(self.repo), "--base-ref", "HEAD")
        if preflight_prepare is not None or preflight_checks is not None:
            path = self.root / "state" / "P" / "program.json"
            program = json.loads(path.read_text(encoding="utf-8"))
            program["preflight_prepare"] = preflight_prepare or []
            program["preflight_checks"] = preflight_checks or []
            path.write_text(json.dumps(program), encoding="utf-8")
        spec = {
            "id": "U-1",
            "title": "unit one",
            "repo": str(self.repo),
            "base_ref": "HEAD",
            "branch": "boot/u-1",
            "worktree": str(self.worktree),
            "goal": "change one tracked file",
            "acceptance": {"AC-1": "the gate separates baseline failures"},
            "write_scope": ["note.txt", "state.txt"],
            "forbidden": [],
            "prepare": prepare or [],
            "checks": checks or [{"name": "check",
                                  "argv": [sys.executable, "-X", "utf8", "check.py"]}],
            "max_attempts": 2,
            "mode": "stack",
        }
        spec_path = self.root / "unit.json"
        spec_path.write_text(json.dumps(spec), encoding="utf-8")
        self.invoke("add", "--program", "P", "--spec", str(spec_path))

    def replace_unit(self, spec):
        path = self.root / "unit-replaced.json"
        path.write_text(json.dumps(spec), encoding="utf-8")
        self.invoke("add", "--program", "P", "--spec", str(path), "--replace")

    def invoke(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = self.boot.main(list(args))
        return code, out.getvalue()

    def read_state(self, *parts):
        path = self.root / "state" / "P" / Path(*parts)
        return json.loads(path.read_text(encoding="utf-8"))

    def gate(self):
        self.invoke("gate", "--program", "P", "--unit", "U-1")
        return self.read_state("runs", "U-1", "attempt-1", "gate.json")

    def gate_cmd(self, *extra):
        code, out = self.invoke("gate", "--program", "P", "--unit", "U-1", *extra)
        return code, self.read_state("runs", "U-1", "attempt-1", "gate.json"), out

    def verified_unit(self):
        self.seed("green")
        self.add_program()
        self.invoke("preflight", "--program", "P")
        self.invoke("run", "--program", "P", "--worker", "manual")
        (self.worktree / "note.txt").write_text("changed\n", encoding="utf-8")
        code, gate, _ = self.gate_cmd()
        self.assertIsNone(code)
        self.assertEqual(gate["verdict"], "PASS", gate)
        code, _ = self.invoke("verify", "--program", "P", "--unit", "U-1")
        self.assertIsNone(code)
        unit = self.read_state("program.json")["units"]["U-1"]
        self.assertEqual(unit["status"], "verified")
        self.assertIn("last_verify", unit)
        return unit

    # -- baselines that are already red -----------------------------------

    def test_preflight_rejects_red_baseline_and_run_refuses_to_dispatch(self):
        self.seed("red")
        self.add_program()

        code, out = self.invoke("preflight", "--program", "P")
        self.assertEqual(code, 2)
        self.assertIn("test_alpha", out)

        baseline = self.read_state("preflight.json")
        self.assertEqual(baseline["verdict"], "FAIL")
        self.assertFalse(baseline["waived"])
        self.assertEqual(baseline["failed_checks"], ["check"])
        self.assertTrue(
            any("test_alpha" in case for case in baseline["failed_cases"]),
            baseline["failed_cases"])

        code, out = self.invoke("run", "--program", "P", "--worker", "manual")
        self.assertEqual(code, 2)
        self.assertIn("test_alpha", out)
        program = self.read_state("program.json")
        self.assertEqual(program["units"]["U-1"]["status"], "queued")
        self.assertFalse((self.root / "state" / "P" / "runs" / "U-1").exists())

    # -- the baseline is a program declaration, not a unit union ----------

    def test_program_preflight_steps_override_the_unit_union(self):
        # The unit's own check is red at base; the declared baseline is green.
        # A declaration must win, otherwise a unit that adds a new test file
        # would poison the baseline.
        self.seed("red")
        self.add_program(preflight_checks=[
            {"name": "declared", "argv": [sys.executable, "-c", "print('ok')"]}])

        code, out = self.invoke("preflight", "--program", "P")

        self.assertIsNone(code, out)
        baseline = self.read_state("preflight.json")
        self.assertEqual(baseline["verdict"], "PASS", baseline)
        self.assertEqual([check["name"] for check in baseline["checks"]], ["declared"])

    def test_program_without_a_declaration_keeps_the_unit_union(self):
        self.seed("green")
        self.add_program()

        code, out = self.invoke("preflight", "--program", "P")

        self.assertIsNone(code, out)
        baseline = self.read_state("preflight.json")
        self.assertEqual([check["name"] for check in baseline["checks"]], ["check"])

    def test_declaring_preflight_steps_changes_the_baseline_fingerprint(self):
        self.seed("green")
        self.add_program()
        self.invoke("preflight", "--program", "P")
        union_fingerprint = self.read_state("preflight.json")["fingerprint"]

        path = self.root / "state" / "P" / "program.json"
        program = json.loads(path.read_text(encoding="utf-8"))
        program["preflight_checks"] = [
            {"name": "declared", "argv": [sys.executable, "-c", "print('ok')"]}]
        path.write_text(json.dumps(program), encoding="utf-8")

        code, out = self.invoke("preflight", "--program", "P")

        self.assertIsNone(code, out)
        declared = self.read_state("preflight.json")
        self.assertNotEqual(declared["fingerprint"], union_fingerprint)
        self.assertEqual([check["name"] for check in declared["checks"]], ["declared"])

    def test_leftover_preflight_directory_does_not_block_a_recollect(self):
        self.seed("green")
        self.add_program()
        commit = self.git("rev-parse", "HEAD").stdout.strip()
        leftover = (self.root / "state" / "P" / "preflight-worktrees"
                    / f"preflight-{commit[:12]}")
        leftover.mkdir(parents=True)

        code, out = self.invoke("preflight", "--program", "P")

        self.assertIsNone(code, out)
        self.assertEqual(self.read_state("preflight.json")["verdict"], "PASS")

    def test_occupied_preflight_path_falls_back_to_a_sibling(self):
        # A stale file or a locked directory at the canonical path must not
        # abort the run; git cannot add a worktree onto an existing path.
        self.seed("green")
        self.add_program()
        commit = self.git("rev-parse", "HEAD").stdout.strip()
        occupied = (self.root / "state" / "P" / "preflight-worktrees"
                    / f"preflight-{commit[:12]}")
        occupied.parent.mkdir(parents=True)
        occupied.write_text("stale\n", encoding="utf-8")

        code, out = self.invoke("preflight", "--program", "P")

        self.assertIsNone(code, out)
        self.assertEqual(self.read_state("preflight.json")["verdict"], "PASS")

    def test_declared_baseline_survives_adding_a_unit(self):
        # A program-level baseline does not include the unit union, so adding a
        # unit must not force a recollect.
        self.seed("green")
        self.add_program(preflight_checks=[
            {"name": "declared", "argv": [sys.executable, "-c", "print('ok')"]}])
        self.invoke("preflight", "--program", "P")
        record = self.read_state("preflight.json")
        commit = self.git("rev-parse", "HEAD").stdout.strip()
        program = self.read_state("program.json")

        self.assertTrue(self.boot.preflight_covers_program(
            record, program, str(self.repo), commit))

        extra = dict(program["units"]["U-1"])
        extra["id"] = "U-2"
        program["units"]["U-2"] = extra
        program["unit_order"].append("U-2")
        self.assertTrue(self.boot.preflight_covers_program(
            record, program, str(self.repo), commit))

    def test_undeclared_baseline_is_invalidated_by_a_new_unit(self):
        self.seed("green")
        self.add_program()
        self.invoke("preflight", "--program", "P")
        record = self.read_state("preflight.json")
        commit = self.git("rev-parse", "HEAD").stdout.strip()
        program = self.read_state("program.json")

        extra = dict(program["units"]["U-1"])
        extra["id"] = "U-2"
        program["units"]["U-2"] = extra
        program["unit_order"].append("U-2")

        self.assertFalse(self.boot.preflight_covers_program(
            record, program, str(self.repo), commit))

    def test_declared_baseline_applies_to_a_unit_added_later(self):
        self.seed("green")
        self.add_program(preflight_checks=[
            {"name": "declared", "argv": [sys.executable, "-c", "print('ok')"]}])
        self.invoke("preflight", "--program", "P")
        program = self.read_state("program.json")
        extra = dict(program["units"]["U-1"])
        extra["id"] = "U-2"
        program["units"]["U-2"] = extra
        program["unit_order"].append("U-2")
        (self.root / "state" / "P" / "program.json").write_text(
            json.dumps(program), encoding="utf-8")

        state = self.boot.baseline_status("P", program["units"]["U-2"])

        self.assertEqual(state["state"], "ok", state)

    def test_discard_refuses_a_verified_unit_without_force(self):
        self.verified_unit()

        with self.assertRaises(SystemExit):
            self.invoke("discard", "--program", "P", "--unit", "U-1")

    def test_discard_drops_the_worktree_and_branch_but_keeps_the_sha(self):
        unit = self.verified_unit()
        sha = unit["last_gate"]["commit"]

        code, out = self.invoke("discard", "--program", "P", "--unit", "U-1", "--force")

        self.assertIsNone(code, out)
        self.assertFalse(self.worktree.exists())
        self.assertEqual(self.git("branch", "--list", "boot/u-1").stdout.strip(), "")
        state = self.read_state("program.json")["units"]["U-1"]
        self.assertEqual(state["status"], "queued")
        self.assertNotIn("last_gate", state)
        self.assertEqual(state["history"][-1]["event"], "discard")
        self.assertEqual(state["history"][-1]["commit"], sha)

    def test_remove_tree_clears_a_nested_directory(self):
        deep = self.root / "a" / "b" / "c"
        deep.mkdir(parents=True)
        (deep / "payload.txt").write_text("x\n", encoding="utf-8")

        self.boot.remove_tree(self.root / "a")

        self.assertFalse((self.root / "a").exists())

    def test_pre_existing_failure_is_not_charged_to_this_run(self):
        self.seed("red")
        self.add_program()

        code, _ = self.invoke(
            "preflight", "--program", "P", "--allow-red-baseline", "--reason", "test fixture")
        self.assertIsNone(code)
        code, out = self.invoke(
            "run", "--program", "P", "--worker", "manual",
            "--allow-red-baseline", "--reason", "test fixture")
        self.assertIsNone(code)
        self.assertIn("manual dispatch ready", out)

        (self.worktree / "note.txt").write_text("changed by unit\n", encoding="utf-8")
        gate = self.gate()

        self.assertEqual(gate["verdict"], "PASS", gate)
        self.assertEqual(gate["new_failures"], [])
        self.assertTrue(gate["pre_existing_failures"])
        self.assertEqual(gate["reason"], "pre_existing_failures")
        self.assertEqual(gate["baseline"]["verdict"], "FAIL")
        self.assertTrue(gate["baseline"]["waived"])
        self.assertEqual(gate["baseline"]["waived_reason"], "test fixture")

        self.invoke("verify", "--program", "P", "--unit", "U-1")
        verify = self.read_state("runs", "U-1", "attempt-1", "verify.json")
        self.assertEqual(verify["verdict"], "PASS", verify)
        self.assertEqual(verify["new_failures"], [])
        self.assertTrue(verify["pre_existing_failures"])

        _, report = self.invoke("report", "--program", "P")
        self.assertIn("## Baseline", report)
        self.assertIn("**RED**", report)
        self.assertIn("test fixture", report)
        self.assertIn("pre-existing failure", report)

    def test_gate_without_any_preflight_refuses_and_does_not_charge_the_run(self):
        # No baseline means "attribution impossible", not "every failure is new".
        self.seed("red")
        self.add_program()
        self.invoke("worktree", "--program", "P", "--unit", "U-1")
        (self.worktree / "note.txt").write_text("changed by unit\n", encoding="utf-8")

        code, gate, out = self.gate_cmd()

        self.assertEqual(code, 2)
        self.assertEqual(gate["verdict"], "FAIL", gate)
        self.assertEqual(gate["reason"], "baseline_unavailable:missing")
        self.assertIsNone(gate["baseline"])
        self.assertFalse(gate["attribution_trusted"])
        self.assertEqual(gate["new_failures"], [])
        self.assertEqual(gate["pre_existing_failures"], [])
        self.assertIn("no preflight baseline", out)
        # A refusing gate must not commit the probe change.
        self.assertTrue(
            self.git("-C", str(self.worktree), "status", "--porcelain").stdout.strip())
        self.assertEqual(
            self.read_state("program.json")["units"]["U-1"]["status"], "dispatched")

    def test_red_baseline_does_not_mask_an_added_failure(self):
        self.seed("red")
        self.add_program()

        self.invoke("preflight", "--program", "P", "--allow-red-baseline",
                    "--reason", "test fixture")
        self.invoke("run", "--program", "P", "--worker", "manual",
                    "--allow-red-baseline", "--reason", "test fixture")

        (self.worktree / "state.txt").write_text("red2\n", encoding="utf-8")
        gate = self.gate()

        self.assertEqual(gate["verdict"], "FAIL", gate)
        self.assertTrue(
            any("test_beta" in failure for failure in gate["new_failures"]),
            gate["new_failures"])

    # -- clean baselines ---------------------------------------------------

    def test_clean_baseline_still_catches_a_new_failure(self):
        self.seed("green")
        self.add_program()

        code, _ = self.invoke("preflight", "--program", "P")
        self.assertIsNone(code)
        baseline = self.read_state("preflight.json")
        self.assertEqual(baseline["verdict"], "PASS")
        self.assertEqual(baseline["failed_cases"], [])

        calls = []
        original = self.boot.run_preflight

        def counting(*args, **kwargs):
            calls.append(1)
            return original(*args, **kwargs)

        self.boot.run_preflight = counting
        code, _ = self.invoke("run", "--program", "P", "--worker", "manual")
        self.assertIsNone(code)
        # run must reuse the matching baseline instead of paying for it twice.
        self.assertEqual(calls, [])
        self.assertEqual(
            self.read_state("preflight.json")["checked_at"], baseline["checked_at"])

        (self.worktree / "state.txt").write_text("red\n", encoding="utf-8")
        code, gate, _ = self.gate_cmd()

        self.assertEqual(code, 1)
        self.assertEqual(gate["verdict"], "FAIL", gate)
        self.assertEqual(gate["pre_existing_failures"], [])
        self.assertTrue(
            any("test_alpha" in failure for failure in gate["new_failures"]),
            gate["new_failures"])

    def test_run_collects_a_missing_baseline_before_dispatch(self):
        self.seed("green")
        self.add_program()
        self.assertFalse((self.root / "state" / "P" / "preflight.json").exists())

        code, out = self.invoke("run", "--program", "P", "--worker", "manual")

        self.assertIsNone(code)
        self.assertIn("manual dispatch ready", out)
        self.assertEqual(self.read_state("preflight.json")["verdict"], "PASS")
        self.assertEqual(
            self.read_state("program.json")["units"]["U-1"]["status"], "dispatched")

    def test_unwaived_red_baseline_blocks_a_direct_gate(self):
        self.seed("red")
        self.add_program()
        code, _ = self.invoke("preflight", "--program", "P")
        self.assertEqual(code, 2)

        self.invoke("worktree", "--program", "P", "--unit", "U-1")
        (self.worktree / "note.txt").write_text("changed\n", encoding="utf-8")
        gate = self.gate()

        self.assertEqual(gate["verdict"], "FAIL", gate)
        self.assertEqual(gate["reason"], "baseline_waiver_required")
        self.assertTrue(gate["baseline_waiver_required"])

    # -- the baseline gate is global ---------------------------------------

    def test_direct_dispatch_refuses_a_red_baseline_before_spending_an_attempt(self):
        self.seed("red")
        self.add_program()
        code, _ = self.invoke("preflight", "--program", "P")
        self.assertEqual(code, 2)

        code, out = self.invoke("dispatch", "--program", "P", "--unit", "U-1",
                                "--worker", "manual")

        self.assertEqual(code, 2)
        self.assertIn("not usable", out)
        program = self.read_state("program.json")
        self.assertEqual(program["units"]["U-1"]["attempts"], 0)
        self.assertEqual(program["units"]["U-1"]["status"], "queued")

    def test_direct_dispatch_can_explicitly_waive_a_red_baseline(self):
        self.seed("red")
        self.add_program()
        self.invoke("preflight", "--program", "P")

        code, out = self.invoke("dispatch", "--program", "P", "--unit", "U-1",
                                "--worker", "manual",
                                "--allow-red-baseline", "--reason", "fixture")

        self.assertIsNone(code)
        self.assertIn("manual dispatch ready", out)
        self.assertEqual(self.read_state("program.json")["units"]["U-1"]["attempts"], 1)

    def test_waived_baseline_is_reused_without_repeating_the_flag(self):
        # The waiver is recorded evidence; a run must not silently ignore it,
        # but it also must not demand the same flag again for every command.
        self.seed("red")
        self.add_program()
        self.invoke("preflight", "--program", "P", "--allow-red-baseline",
                    "--reason", "fixture")

        code, out = self.invoke("run", "--program", "P", "--worker", "manual")

        self.assertIsNone(code)
        self.assertIn("manual dispatch ready", out)

    def test_verify_without_a_baseline_refuses(self):
        self.seed("green")
        self.add_program()
        self.invoke("preflight", "--program", "P")
        self.invoke("run", "--program", "P", "--worker", "manual")
        (self.worktree / "note.txt").write_text("changed\n", encoding="utf-8")
        code, gate, _ = self.gate_cmd()
        self.assertIsNone(code)
        self.assertEqual(gate["verdict"], "PASS", gate)

        (self.root / "state" / "P" / "preflight.json").unlink()
        code, out = self.invoke("verify", "--program", "P", "--unit", "U-1")
        self.assertEqual(code, 2)
        report = self.read_state("runs", "U-1", "attempt-1", "verify.json")
        self.assertEqual(report["verdict"], "FAIL", report)
        self.assertEqual(report["reason"], "baseline_unavailable:missing")
        self.assertFalse(report["attribution_trusted"])
        self.assertEqual(report["new_failures"], [])
        self.assertIn("no preflight baseline", out)

    def test_changed_check_set_invalidates_the_baseline(self):
        self.seed("green")
        self.add_program()
        self.invoke("preflight", "--program", "P")

        spec = json.loads((self.root / "unit.json").read_text(encoding="utf-8"))
        spec["checks"] = [{"name": "check", "argv": [
            sys.executable, "-X", "utf8", "-c", "import sys; sys.exit(0)"]}]
        replacement = self.root / "unit-replaced.json"
        replacement.write_text(json.dumps(spec), encoding="utf-8")
        self.invoke("add", "--program", "P", "--spec", str(replacement), "--replace")

        self.invoke("worktree", "--program", "P", "--unit", "U-1")
        (self.worktree / "note.txt").write_text("changed\n", encoding="utf-8")
        code, gate, _ = self.gate_cmd()

        self.assertEqual(code, 2)
        self.assertEqual(gate["reason"], "baseline_unavailable:inapplicable")
        self.assertFalse(gate["attribution_trusted"])
        self.assertEqual(gate["new_failures"], [])

    def test_replacing_checks_after_verify_requeues_the_unit(self):
        self.verified_unit()

        spec = json.loads((self.root / "unit.json").read_text(encoding="utf-8"))
        spec["checks"] = [{"name": "check", "argv": [
            sys.executable, "-c", "import sys; sys.exit(1)"]}]
        self.replace_unit(spec)

        unit = self.read_state("program.json")["units"]["U-1"]
        self.assertEqual(unit["status"], "queued")
        self.assertNotIn("last_gate", unit)
        self.assertNotIn("last_verify", unit)

    def test_replacing_scope_after_verify_requeues_the_unit(self):
        self.verified_unit()

        spec = json.loads((self.root / "unit.json").read_text(encoding="utf-8"))
        spec["write_scope"] = ["state.txt"]
        self.replace_unit(spec)

        unit = self.read_state("program.json")["units"]["U-1"]
        self.assertEqual(unit["status"], "queued")
        self.assertNotIn("last_verify", unit)

    def test_verify_after_scope_replacement_is_refused_with_a_reason(self):
        # B-1: a status reset alone is not enough. The old PASS gate must not be
        # replayable under the new write_scope, and the refusal must name why.
        self.verified_unit()
        old_gate = self.read_state("runs", "U-1", "attempt-1", "gate.json")
        self.assertEqual(old_gate["verdict"], "PASS", old_gate)

        spec = json.loads((self.root / "unit.json").read_text(encoding="utf-8"))
        spec["write_scope"] = ["state.txt"]
        self.replace_unit(spec)

        # The replacement retires the gate record on disk, not just the status.
        stale_gate = self.read_state("runs", "U-1", "attempt-1", "gate.json")
        self.assertTrue(stale_gate.get("invalidated"), stale_gate)
        self.assertEqual(stale_gate["reason"], "gate_invalidated")

        # The old commit really did change a file outside the new write_scope;
        # replaying it would have verified an ungated out-of-scope change.
        changed = self.git("-C", str(self.worktree), "show", "--name-only",
                           "--format=", old_gate["commit"]).stdout.split()
        self.assertIn("note.txt", changed)
        self.assertEqual(spec["write_scope"], ["state.txt"])

        code, out = self.invoke("verify", "--program", "P", "--unit", "U-1")

        self.assertEqual(code, 2)
        self.assertIn("invalidated", out)
        report = self.read_state("runs", "U-1", "attempt-1", "verify.json")
        self.assertEqual(report["verdict"], "FAIL", report)
        self.assertTrue(report["refused"])
        self.assertEqual(report["reason"], "gate_not_current:gate_invalidated")
        self.assertEqual(report["refusal_kind"], "gate")
        self.assertFalse(report["attribution_trusted"])
        self.assertNotEqual(
            self.read_state("program.json")["units"]["U-1"]["status"], "verified")

    def test_verify_refuses_a_gate_after_the_spec_changed_without_replace(self):
        # Even without `add --replace`, the gate must be bound to the spec it
        # covered: editing write_scope in program.json must not let the old
        # PASS gate through.
        self.seed("green")
        self.add_program()
        self.invoke("preflight", "--program", "P")
        self.invoke("run", "--program", "P", "--worker", "manual")
        (self.worktree / "note.txt").write_text("changed\n", encoding="utf-8")
        code, gate, _ = self.gate_cmd()
        self.assertIsNone(code)
        self.assertEqual(gate["verdict"], "PASS", gate)
        self.assertTrue(gate.get("spec_digest"), gate)

        program_path = self.root / "state" / "P" / "program.json"
        program = json.loads(program_path.read_text(encoding="utf-8"))
        program["units"]["U-1"]["write_scope"] = ["state.txt"]
        program_path.write_text(json.dumps(program), encoding="utf-8")

        code, out = self.invoke("verify", "--program", "P", "--unit", "U-1")

        self.assertEqual(code, 2)
        self.assertIn("unit spec changed after the gate", out)
        report = self.read_state("runs", "U-1", "attempt-1", "verify.json")
        self.assertEqual(report["reason"], "gate_not_current:spec_changed")
        self.assertFalse(report["attribution_trusted"])
        # A refusal must not launder the old gate into `verified`.
        self.assertEqual(
            self.read_state("program.json")["units"]["U-1"]["status"], "gated")

    def test_verify_refuses_a_replay_when_the_gate_is_not_current(self):
        # A status reset and a mismatched last_gate each block replay on their
        # own, independently of the spec digest.
        self.seed("green")
        self.add_program()
        self.invoke("preflight", "--program", "P")
        self.invoke("run", "--program", "P", "--worker", "manual")
        (self.worktree / "note.txt").write_text("changed\n", encoding="utf-8")
        code, gate, _ = self.gate_cmd()
        self.assertIsNone(code)
        self.assertEqual(gate["verdict"], "PASS", gate)

        program_path = self.root / "state" / "P" / "program.json"

        def rewrite(mutate):
            program = json.loads(program_path.read_text(encoding="utf-8"))
            mutate(program["units"]["U-1"])
            program_path.write_text(json.dumps(program), encoding="utf-8")

        rewrite(lambda unit: unit.update(status="queued"))
        code, out = self.invoke("verify", "--program", "P", "--unit", "U-1")
        self.assertEqual(code, 2)
        self.assertIn("not in the gated state", out)
        report = self.read_state("runs", "U-1", "attempt-1", "verify.json")
        self.assertEqual(report["reason"], "gate_not_current:unit_not_gated")

        rewrite(lambda unit: unit.update(status="gated"))
        rewrite(lambda unit: unit["last_gate"].update(commit="0" * 40))
        code, out = self.invoke("verify", "--program", "P", "--unit", "U-1")
        self.assertEqual(code, 2)
        self.assertIn("last_gate", out)
        report = self.read_state("runs", "U-1", "attempt-1", "verify.json")
        self.assertEqual(report["reason"], "gate_not_current:gate_commit_mismatch")

    def test_verify_rechecks_the_gate_under_the_ledger_lock(self):
        # A concurrent `add --replace` can reset the status after cmd_verify's
        # fast-path check but before finish_verify writes `verified`.
        self.seed("green")
        self.add_program()
        self.invoke("preflight", "--program", "P")
        self.invoke("run", "--program", "P", "--worker", "manual")
        (self.worktree / "note.txt").write_text("changed\n", encoding="utf-8")
        code, gate, _ = self.gate_cmd()
        self.assertIsNone(code)
        self.assertEqual(gate["verdict"], "PASS", gate)

        program_path = self.root / "state" / "P" / "program.json"
        original_run = self.boot.run
        fired = []

        def racing_run(argv, **kwargs):
            result = original_run(argv, **kwargs)
            if not fired:
                fired.append(1)
                program = json.loads(program_path.read_text(encoding="utf-8"))
                program["units"]["U-1"]["status"] = "queued"
                program_path.write_text(json.dumps(program), encoding="utf-8")
            return result

        self.boot.run = racing_run
        try:
            code, out = self.invoke("verify", "--program", "P", "--unit", "U-1")
        finally:
            self.boot.run = original_run

        self.assertEqual(fired, [1])  # the race really happened during verify
        self.assertEqual(code, 2)
        report = self.read_state("runs", "U-1", "attempt-1", "verify.json")
        self.assertEqual(report["reason"], "gate_not_current:unit_not_gated")
        self.assertEqual(
            self.read_state("program.json")["units"]["U-1"]["status"], "queued")

    def test_verify_refuses_when_the_baseline_changed_after_gate(self):
        self.seed("green")
        self.add_program()
        self.invoke("preflight", "--program", "P")
        self.invoke("run", "--program", "P", "--worker", "manual")
        (self.worktree / "note.txt").write_text("changed\n", encoding="utf-8")
        code, gate, _ = self.gate_cmd()
        self.assertIsNone(code)
        self.assertEqual(gate["verdict"], "PASS", gate)

        baseline = self.read_state("preflight.json")
        baseline["checks"][0]["exit_code"] = 1
        (self.root / "state" / "P" / "preflight.json").write_text(
            json.dumps(baseline), encoding="utf-8")

        code, out = self.invoke("verify", "--program", "P", "--unit", "U-1")

        self.assertEqual(code, 2)
        report = self.read_state("runs", "U-1", "attempt-1", "verify.json")
        self.assertEqual(report["reason"], "baseline_unavailable:changed_since_gate")
        self.assertFalse(report["attribution_trusted"])
        self.assertIn("changed after the gate", out)

    def test_baseline_format_mismatch_refuses_the_gate(self):
        self.seed("green")
        self.add_program()
        self.invoke("preflight", "--program", "P")
        baseline = self.read_state("preflight.json")
        baseline["format"] = 3
        (self.root / "state" / "P" / "preflight.json").write_text(
            json.dumps(baseline), encoding="utf-8")

        self.invoke("worktree", "--program", "P", "--unit", "U-1")
        (self.worktree / "note.txt").write_text("changed\n", encoding="utf-8")
        code, gate, _ = self.gate_cmd()

        self.assertEqual(code, 2)
        self.assertEqual(gate["reason"], "baseline_unavailable:inapplicable")

    def test_corrupt_baseline_refuses_the_gate(self):
        self.seed("green")
        self.add_program()
        self.invoke("preflight", "--program", "P")
        (self.root / "state" / "P" / "preflight.json").write_text(
            '{"format": 4, "checks": "boom"}', encoding="utf-8")

        self.invoke("worktree", "--program", "P", "--unit", "U-1")
        (self.worktree / "note.txt").write_text("changed\n", encoding="utf-8")
        code, gate, _ = self.gate_cmd()

        self.assertEqual(code, 2)
        self.assertEqual(gate["reason"], "baseline_unavailable:invalid")
        self.assertFalse(gate["attribution_trusted"])

    def test_stale_baseline_is_classified_not_ok(self):
        self.seed("green")
        self.add_program()
        self.invoke("preflight", "--program", "P")
        unit = self.read_state("program.json")["units"]["U-1"]
        unit["base_sha"] = "0" * 40

        state = self.boot.baseline_status("P", unit)

        self.assertEqual(state["state"], "stale")
        self.assertIn("commit", state["detail"])

    def test_run_propagates_a_nonzero_unit_result(self):
        self.seed("green")
        self.add_program()
        self.boot.ensure_preflight = lambda *a, **k: None
        self.boot.cmd_dispatch = lambda args: None
        self.boot.cmd_gate = lambda args: 1
        self.boot.cmd_verify = lambda args: None

        code = self.boot.cmd_run(argparse.Namespace(
            program="P", max=1, worker="codex", timeout=10,
            stop_on_fail=False, allow_human=False,
            allow_red_baseline=False, reason=""))

        self.assertEqual(code, 1)

    # -- base_ref drift -----------------------------------------------------

    def test_base_ref_move_resets_a_clean_worktree_and_recollects(self):
        self.seed("green")
        self.add_program()
        self.invoke("worktree", "--program", "P", "--unit", "U-1")
        old_base = self.git("rev-parse", "HEAD").stdout.strip()
        new_base = self.move_base()
        self.assertNotEqual(old_base, new_base)

        self.invoke("preflight", "--program", "P")
        self.assertEqual(self.read_state("preflight.json")["commit"], new_base)

        self.invoke("dispatch", "--program", "P", "--unit", "U-1", "--worker", "manual")

        self.assertEqual(
            self.read_state("program.json")["units"]["U-1"]["base_sha"], new_base)
        self.assertEqual(
            self.git("-C", str(self.worktree), "rev-parse", "HEAD").stdout.strip(),
            new_base)
        (self.worktree / "note.txt").write_text("changed by unit\n", encoding="utf-8")
        code, gate, _ = self.gate_cmd()
        self.assertIsNone(code)
        self.assertEqual(gate["verdict"], "PASS", gate)
        self.assertEqual(gate["baseline"]["commit"], new_base)

    def test_base_ref_move_with_dirty_worktree_is_refused_not_discarded(self):
        self.seed("green")
        self.add_program()
        self.invoke("worktree", "--program", "P", "--unit", "U-1")
        (self.worktree / "note.txt").write_text("work in progress\n", encoding="utf-8")
        self.move_base()

        with self.assertRaises(SystemExit) as caught:
            self.invoke("gate", "--program", "P", "--unit", "U-1")

        self.assertIn("will not discard work", str(caught.exception))
        self.assertEqual((self.worktree / "note.txt").read_text(encoding="utf-8"),
                         "work in progress\n")

    def test_leftover_branch_that_does_not_descend_from_the_base_is_refused(self):
        self.seed("green")
        self.add_program()
        self.invoke("preflight", "--program", "P")
        self.invoke("worktree", "--program", "P", "--unit", "U-1")
        (self.worktree / "note.txt").write_text("unit change\n", encoding="utf-8")
        code, gate, _ = self.gate_cmd()
        self.assertIsNone(code)
        self.assertEqual(gate["verdict"], "PASS", gate)
        self.git("worktree", "remove", "--force", str(self.worktree))
        self.move_base()

        with self.assertRaises(SystemExit) as caught:
            self.invoke("dispatch", "--program", "P", "--unit", "U-1",
                        "--worker", "manual")

        self.assertIn("does not descend", str(caught.exception))

    def test_drift_does_not_reset_a_branch_with_extra_commits(self):
        self.seed("green")
        self.add_program()
        self.invoke("worktree", "--program", "P", "--unit", "U-1")
        (self.worktree / "note.txt").write_text("unit commit\n", encoding="utf-8")
        self.git("-C", str(self.worktree), "add", "-A")
        self.git("-C", str(self.worktree), "commit", "-q", "-m", "unit commit")
        unit_commit = self.git(
            "-C", str(self.worktree), "rev-parse", "HEAD").stdout.strip()
        self.git("-C", str(self.worktree), "checkout", "--detach", "HEAD~1")
        self.move_base()

        with self.assertRaises(SystemExit) as caught:
            self.invoke("dispatch", "--program", "P", "--unit", "U-1",
                        "--worker", "manual")

        self.assertIn("has commits", str(caught.exception))
        self.assertEqual(
            self.git("-C", str(self.repo), "rev-parse",
                     "refs/heads/boot/u-1").stdout.strip(),
            unit_commit)

    def test_red_prepare_baseline_cannot_be_waived(self):
        self.seed("green")
        self.add_program(prepare=[{
            "name": "install",
            "argv": [sys.executable, "-c", "import sys; sys.exit(4)"]}])

        code, _ = self.invoke("preflight", "--program", "P")
        self.assertEqual(code, 2)
        baseline = self.read_state("preflight.json")
        self.assertEqual(baseline["reason"], "prepare_failed:install")
        self.assertFalse(baseline["waived"])

        code, out = self.invoke(
            "preflight", "--program", "P", "--allow-red-baseline", "--reason", "test fixture")
        self.assertEqual(code, 2)
        self.assertIn("waiver cannot make checks run", out)
        baseline = self.read_state("preflight.json")
        self.assertFalse(baseline["waived"])
        self.assertTrue(baseline["waiver_refused"])

        code, out = self.invoke(
            "run", "--program", "P", "--worker", "manual",
            "--allow-red-baseline", "--reason", "test fixture")
        self.assertEqual(code, 2)
        self.assertIn("waiver cannot make checks run", out)

        # A baseline with no usable evidence refuses the gate outright; it must
        # not run checks and charge their failures to this unit.
        self.invoke("worktree", "--program", "P", "--unit", "U-1")
        (self.worktree / "note.txt").write_text("changed\n", encoding="utf-8")
        code, gate, out = self.gate_cmd()
        self.assertEqual(code, 2)
        self.assertEqual(gate["verdict"], "FAIL", gate)
        self.assertEqual(gate["reason"], "baseline_unusable")
        self.assertFalse(gate["attribution_trusted"])
        self.assertEqual(gate["new_failures"], [])
        self.assertIsNotNone(gate["baseline"])
        self.assertEqual(gate["baseline"]["verdict"], "FAIL")

        # An explicit waiver cannot rescue evidence that never existed.
        code, gate, out = self.gate_cmd(
            "--allow-red-baseline", "--reason", "test fixture")
        self.assertEqual(code, 2)
        self.assertEqual(gate["reason"], "baseline_unusable")
        self.assertFalse(gate["attribution_trusted"])
        self.assertIn("no usable test evidence", out)

    def test_waiver_requires_a_reason(self):
        self.seed("red")
        self.add_program()

        code, out = self.invoke("preflight", "--program", "P", "--allow-red-baseline")

        self.assertEqual(code, 2)
        self.assertIn("requires --reason", out)
        self.assertFalse((self.root / "state" / "P" / "preflight.json").exists())

        code, out = self.invoke(
            "run", "--program", "P", "--worker", "manual", "--allow-red-baseline")
        self.assertEqual(code, 2)
        self.assertIn("requires --reason", out)

    def test_setup_exit_baseline_cannot_be_waived(self):
        # Exit 127 means the check never ran, so there is no evidence to waive.
        self.seed("missing")
        self.add_program()

        code, _ = self.invoke("preflight", "--program", "P")
        self.assertEqual(code, 2)

        code, out = self.invoke(
            "preflight", "--program", "P", "--allow-red-baseline", "--reason", "test fixture")
        self.assertEqual(code, 2)
        self.assertIn("124/126/127", out)
        baseline = self.read_state("preflight.json")
        self.assertFalse(baseline["waived"])
        self.assertTrue(baseline["waiver_refused"])

    @unittest.skipUnless(sys.platform == "win32", "Windows cmd.exe wrapper")
    def test_wrapped_missing_tool_cannot_be_waived(self):
        # cmd.exe reports a missing pnpm as exit 1, which looks like a real
        # test failure. Boot must detect the missing tool before wrapping and
        # report 127 so the baseline cannot be waived.
        self.seed("green")
        self.add_program(checks=[{"name": "check", "argv": ["pnpm", "--version"]}])
        original = self.boot.shutil.which
        self.boot.shutil.which = lambda name: None
        try:
            code, out = self.invoke(
                "preflight", "--program", "P",
                "--allow-red-baseline", "--reason", "test fixture")
        finally:
            self.boot.shutil.which = original

        self.assertEqual(code, 2)
        baseline = self.read_state("preflight.json")
        self.assertEqual(baseline["checks"][0]["exit_code"], 127)
        self.assertFalse(baseline["waived"])
        self.assertTrue(baseline["waiver_refused"])
        self.assertIn("124/126/127", out)

    def test_signal_killed_check_is_unusable(self):
        self.assertTrue(self.boot.setup_broken(
            {"reason": "check_failed:check",
             "checks": [{"exit_code": -9, "output_clipped": False}]}))
        counts = {"FAIL: alpha": 1}
        baseline = {"checks": [{
            "name": "check", "argv": ["x"], "failure_pattern": None,
            "exit_code": -9, "failure_counts": dict(counts),
            "failure_keys": ["FAIL: alpha"]}]}
        check = {"name": "check", "argv": ["x"], "failure_pattern": None,
                 "exit_code": -9, "failure_counts": dict(counts),
                 "failure_keys": ["FAIL: alpha"]}

        new, pre_existing = self.boot.annotate_against_baseline([check], baseline)

        self.assertTrue(new)
        self.assertEqual(pre_existing, [])

    def test_unidentifiable_baseline_failure_cannot_be_waived(self):
        # A "present but broken" tool exits 1 with no parseable failing case.
        # The whole-output hash must not make that environment failure waivable.
        self.seed("green")
        self.add_program(checks=[{"name": "check", "argv": [
            sys.executable, "-c",
            "import sys; print('ERR_PNPM_NO_MODULES No node_modules found'); "
            "sys.exit(1)"]}])

        code, out = self.invoke(
            "preflight", "--program", "P",
            "--allow-red-baseline", "--reason", "node_modules missing")

        self.assertEqual(code, 2)
        baseline = self.read_state("preflight.json")
        self.assertFalse(baseline["waived"])
        self.assertTrue(baseline["waiver_refused"])
        self.assertTrue(
            baseline["failed_cases"][0].startswith("check: output-sha256:"),
            baseline["failed_cases"])
        self.assertIn("no usable test evidence", out)

    def test_jest_style_new_case_in_an_already_failing_file_fails_the_gate(self):
        self.seed("jest1")
        self.add_program()

        self.invoke("preflight", "--program", "P", "--allow-red-baseline",
                    "--reason", "test fixture")
        self.invoke("run", "--program", "P", "--worker", "manual",
                    "--allow-red-baseline", "--reason", "test fixture")

        (self.worktree / "state.txt").write_text("jest2\n", encoding="utf-8")
        gate = self.gate()

        self.assertEqual(gate["verdict"], "FAIL", gate)
        self.assertTrue(
            any("subtracts" in failure for failure in gate["new_failures"]),
            gate["new_failures"])

    # -- failure labels ----------------------------------------------------

    def test_fingerprint_includes_the_repository_identity(self):
        checks = [{"name": "check", "argv": ["x"]}]
        first = self.boot.preflight_fingerprint(str(self.root / "a"), "deadbeef", [], checks)
        second = self.boot.preflight_fingerprint(str(self.root / "b"), "deadbeef", [], checks)
        self.assertNotEqual(first, second)

    def test_temp_like_case_names_do_not_cancel_each_other(self):
        base_counts, _ = self.boot.failure_labels(
            {"exit_code": 1, "stdout": "FAIL: tmpdir_create\n", "stderr": ""})
        cur_counts, cur_keys = self.boot.failure_labels(
            {"exit_code": 1,
             "stdout": "FAIL: tmpdir_create\nFAIL: tmpdir_delete\n", "stderr": ""})
        self.assertEqual(cur_keys, ["FAIL: tmpdir_create", "FAIL: tmpdir_delete"])
        baseline = {"checks": [{
            "name": "check", "argv": ["x"], "failure_pattern": None,
            "exit_code": 1, "failure_counts": base_counts, "failure_keys": []}]}
        check = {"name": "check", "argv": ["x"], "failure_pattern": None,
                 "exit_code": 1, "failure_counts": cur_counts,
                 "failure_keys": cur_keys}

        new, _ = self.boot.annotate_against_baseline([check], baseline)

        self.assertEqual(new, ["check: FAIL: tmpdir_delete"])
        # The pre-existing label is not re-charged, and the new one is not
        # cancelled by it.
        self.assertNotIn("check: FAIL: tmpdir_create", new)

    def test_temp_shaped_test_paths_do_not_collide(self):
        first = self.boot.failure_keys(
            {"exit_code": 1, "stdout": "FAILED tests/tmpdir_create.py::test_x\n",
             "stderr": ""})
        second = self.boot.failure_keys(
            {"exit_code": 1, "stdout": "FAILED tests/tmpdir_delete.py::test_x\n",
             "stderr": ""})
        self.assertEqual(first, ["FAILED tests/tmpdir_create.py::test_x"])
        self.assertNotEqual(first, second)

    def test_failure_keys_normalize_the_worktree_root(self):
        result = {
            "exit_code": 1,
            "stdout": "noise\nFAIL: test_x (%s/tests/test_x.py)\n" % self.repo,
            "stderr": "",
        }
        self.assertEqual(
            self.boot.failure_keys(result, root=self.repo),
            ["FAIL: test_x (<root>/tests/test_x.py)"])

    def test_failure_keys_fall_back_to_the_output_hash(self):
        self.assertEqual(
            self.boot.failure_keys({"exit_code": 0, "stdout": "FAIL: x", "stderr": ""}),
            [])
        first = self.boot.failure_keys({"exit_code": 1, "stdout": "boom 1", "stderr": ""})
        second = self.boot.failure_keys({"exit_code": 1, "stdout": "boom 2", "stderr": ""})
        self.assertTrue(first[0].startswith("output-sha256:"), first)
        self.assertNotEqual(first, second)

    def test_failure_keys_honor_a_custom_pattern(self):
        result = {"exit_code": 1, "stdout": "not a failure\nCASE broken: x\n", "stderr": ""}
        self.assertEqual(
            self.boot.failure_keys(result, pattern=r"^CASE broken:"),
            ["CASE broken: x"])

    def test_failure_labels_normalize_the_system_temp_root(self):
        result = {
            "exit_code": 1,
            "stdout": "FAIL: test_x (%s/pytest-1/test_x.py)\n" % tempfile.gettempdir(),
            "stderr": "",
        }
        self.assertEqual(
            self.boot.failure_keys(result, root=self.repo),
            ["FAIL: test_x (<tmp>/pytest-<n>/test_x.py)"])

    def test_global_summaries_are_not_failing_cases(self):
        result = {
            "exit_code": 1,
            "stdout": "FAIL: test_a\nRan 1 test in 0.1s\nFAILED (failures=1)\n",
            "stderr": "",
        }
        self.assertEqual(self.boot.failure_keys(result), ["FAIL: test_a"])

    def test_baseline_matching_uses_the_whole_check_identity(self):
        # Same check name, different argv must not borrow the baseline waiver.
        baseline = {"checks": [{
            "name": "check", "argv": ["a"], "failure_pattern": None,
            "exit_code": 1, "failure_counts": {"FAIL: alpha": 1},
            "failure_keys": ["FAIL: alpha"]}]}
        checks = [{
            "name": "check", "argv": ["b"], "failure_pattern": None,
            "exit_code": 1, "failure_counts": {"FAIL: alpha": 1},
            "failure_keys": ["FAIL: alpha"]}]

        new, pre_existing = self.boot.annotate_against_baseline(checks, baseline)

        self.assertEqual(pre_existing, [])
        self.assertEqual(len(new), 1)
        self.assertFalse(checks[0]["pre_existing"])

    def test_failure_analysis_uses_full_output_beyond_the_stored_tail(self):
        filler = "x" * 25000
        base_full = "FAIL: test_old (suite.Case.test_old)\n" + filler
        cur_full = "FAIL: test_new (suite.Case.test_new)\n" + base_full
        base = {"exit_code": 1, "stdout": base_full[-20000:],
                "stdout_full": base_full, "stderr": ""}
        cur = {"exit_code": 1, "stdout": cur_full[-20000:],
               "stdout_full": cur_full, "stderr": ""}

        base_counts, _ = self.boot.failure_labels(base)
        cur_counts, cur_keys = self.boot.failure_labels(cur)
        baseline = {"checks": [{
            "name": "check", "argv": ["x"], "failure_pattern": None,
            "exit_code": 1, "failure_counts": base_counts, "failure_keys": []}]}
        check = {"name": "check", "argv": ["x"], "failure_pattern": None,
                 "exit_code": 1, "failure_counts": cur_counts,
                 "failure_keys": cur_keys}

        new, _ = self.boot.annotate_against_baseline([check], baseline)

        self.assertTrue(any("test_new" in item for item in new), new)

    def test_new_failing_case_under_an_already_failing_file_is_detected(self):
        base_stdout = ("FAIL src/sum.test.js\n"
                       "  ● sum > adds two numbers\n"
                       "    expect(received).toBe(expected)\n")
        cur_stdout = base_stdout + ("  ● sum > subtracts two numbers\n"
                                    "    expect(received).toBe(expected)\n")
        base_counts, _ = self.boot.failure_labels(
            {"exit_code": 1, "stdout": base_stdout, "stderr": ""})
        cur_counts, cur_keys = self.boot.failure_labels(
            {"exit_code": 1, "stdout": cur_stdout, "stderr": ""})
        baseline = {"checks": [{
            "name": "check", "argv": ["x"], "failure_pattern": None,
            "exit_code": 1, "failure_counts": base_counts, "failure_keys": []}]}
        check = {"name": "check", "argv": ["x"], "failure_pattern": None,
                 "exit_code": 1, "failure_counts": cur_counts,
                 "failure_keys": cur_keys}

        new, _ = self.boot.annotate_against_baseline([check], baseline)

        self.assertTrue(any("subtracts" in item for item in new), new)

    def test_same_failure_with_changed_detail_is_pre_existing_by_design(self):
        # W2-1 identifies a failure by its failing-case label. Assertion-level
        # fingerprints are explicitly W2-2 scope, so a changed detail line of
        # the same case stays pre-existing instead of re-charging the unit.
        base_counts, _ = self.boot.failure_labels(
            {"exit_code": 1, "stdout": "FAIL: test_alpha\n  detail: red\n", "stderr": ""})
        cur_counts, cur_keys = self.boot.failure_labels(
            {"exit_code": 1, "stdout": "FAIL: test_alpha\n  detail: red_new\n", "stderr": ""})
        baseline = {"checks": [{
            "name": "check", "argv": ["x"], "failure_pattern": None,
            "exit_code": 1, "failure_counts": base_counts, "failure_keys": []}]}
        check = {"name": "check", "argv": ["x"], "failure_pattern": None,
                 "exit_code": 1, "failure_counts": cur_counts,
                 "failure_keys": cur_keys}

        new, _ = self.boot.annotate_against_baseline([check], baseline)

        self.assertEqual(new, [])
        self.assertTrue(check["pre_existing"])

    def test_changed_passing_output_does_not_recharge_a_failure(self):
        base_counts, _ = self.boot.failure_labels(
            {"exit_code": 1, "stdout": "FAIL: test_alpha\nok test_old\n", "stderr": ""})
        cur_counts, cur_keys = self.boot.failure_labels(
            {"exit_code": 1, "stdout": "FAIL: test_alpha\nok test_new\n", "stderr": ""})
        baseline = {"checks": [{
            "name": "check", "argv": ["x"], "failure_pattern": None,
            "exit_code": 1, "failure_counts": base_counts, "failure_keys": []}]}
        check = {"name": "check", "argv": ["x"], "failure_pattern": None,
                 "exit_code": 1, "failure_counts": cur_counts,
                 "failure_keys": cur_keys}

        new, _ = self.boot.annotate_against_baseline([check], baseline)

        self.assertEqual(new, [])

    def test_reordered_failure_labels_are_still_pre_existing(self):
        alpha = "FAIL: test_alpha (suite.Case.test_alpha)\n  detail a\n"
        beta = "FAIL: test_beta (suite.Case.test_beta)\n  detail b\n"
        base_counts, _ = self.boot.failure_labels(
            {"exit_code": 1, "stdout": alpha + beta, "stderr": ""})
        cur_counts, cur_keys = self.boot.failure_labels(
            {"exit_code": 1, "stdout": beta + alpha, "stderr": ""})
        baseline = {"checks": [{
            "name": "check", "argv": ["x"], "failure_pattern": None,
            "exit_code": 1, "failure_counts": base_counts, "failure_keys": []}]}
        check = {"name": "check", "argv": ["x"], "failure_pattern": None,
                 "exit_code": 1, "failure_counts": cur_counts,
                 "failure_keys": cur_keys}

        new, pre_existing = self.boot.annotate_against_baseline([check], baseline)

        self.assertEqual(new, [])
        self.assertTrue(pre_existing)

    def test_extra_occurrence_of_an_identical_label_is_new(self):
        base_counts, _ = self.boot.failure_labels(
            {"exit_code": 1, "stdout": "FAIL: test_alpha\n", "stderr": ""})
        cur_counts, cur_keys = self.boot.failure_labels(
            {"exit_code": 1, "stdout": "FAIL: test_alpha\nFAIL: test_alpha\n", "stderr": ""})
        baseline = {"checks": [{
            "name": "check", "argv": ["x"], "failure_pattern": None,
            "exit_code": 1, "failure_counts": base_counts, "failure_keys": []}]}
        check = {"name": "check", "argv": ["x"], "failure_pattern": None,
                 "exit_code": 1, "failure_counts": cur_counts,
                 "failure_keys": cur_keys}

        new, pre_existing = self.boot.annotate_against_baseline([check], baseline)

        self.assertEqual(pre_existing, [])
        self.assertTrue(new)

    def test_clipped_output_is_never_treated_as_pre_existing(self):
        half = self.boot.MAX_CLASSIFY_CHARS // 2
        full = ("FAIL: test_old (suite.Case.test_old)\n"
                + "a" * (half + 250000)
                + "FAIL: test_new (suite.Case.test_new)\n"
                + "b" * half)
        self.assertGreater(len(full), self.boot.MAX_CLASSIFY_CHARS)
        clipped = {"exit_code": 1, "stdout": full[-20000:],
                   "stdout_full": full, "stderr": ""}
        self.assertTrue(self.boot.output_clipped(clipped))

        counts, keys = self.boot.failure_labels(clipped)
        # The new label sits in the snipped middle, so it is not extracted...
        self.assertEqual(counts, {"FAIL: test_old (suite.Case.test_old)": 1})
        baseline = {"checks": [{
            "name": "check", "argv": ["x"], "failure_pattern": None,
            "exit_code": 1, "failure_counts": dict(counts), "failure_keys": keys}]}
        check = {"name": "check", "argv": ["x"], "failure_pattern": None,
                 "exit_code": 1, "failure_counts": dict(counts),
                 "failure_keys": list(keys), "output_clipped": True}

        new, pre_existing = self.boot.annotate_against_baseline([check], baseline)

        # ...but the clipped check fails closed instead of being excused.
        self.assertTrue(new)
        self.assertEqual(pre_existing, [])

    def test_star_bullet_and_node_cross_marks_are_labels(self):
        result = {
            "exit_code": 1,
            "stdout": "* sum > subtracts two numbers\n✖ failing node test\n",
            "stderr": "",
        }
        self.assertEqual(
            self.boot.failure_keys(result),
            ["* sum > subtracts two numbers", "✖ failing node test"])

    def test_duration_shaped_case_params_do_not_collide(self):
        first = self.boot.failure_keys(
            {"exit_code": 1,
             "stdout": "FAILED tests/x.py::test_timeout[5s]\n", "stderr": ""})
        second = self.boot.failure_keys(
            {"exit_code": 1,
             "stdout": "FAILED tests/x.py::test_timeout[10s]\n", "stderr": ""})
        self.assertEqual(first, ["FAILED tests/x.py::test_timeout[5s]"])
        self.assertNotEqual(first, second)

        compound_first = self.boot.failure_keys(
            {"exit_code": 1,
             "stdout": "FAILED tests/x.py::test_timeout[case-5s-extra]\n",
             "stderr": ""})
        compound_second = self.boot.failure_keys(
            {"exit_code": 1,
             "stdout": "FAILED tests/x.py::test_timeout[case-10s-extra]\n",
             "stderr": ""})
        self.assertNotEqual(compound_first, compound_second)
        self.assertEqual(
            compound_first, ["FAILED tests/x.py::test_timeout[case-5s-extra]"])

        kwargs_first = self.boot.failure_keys(
            {"exit_code": 1,
             "stdout": "FAILED tests/x.py::test_timeout[timeout=5s,retries=3]\n",
             "stderr": ""})
        kwargs_second = self.boot.failure_keys(
            {"exit_code": 1,
             "stdout": "FAILED tests/x.py::test_timeout[timeout=10s,retries=3]\n",
             "stderr": ""})
        self.assertNotEqual(kwargs_first, kwargs_second)

    def test_duration_noise_in_failure_marks_is_normalized(self):
        base_counts, _ = self.boot.failure_labels(
            {"exit_code": 1, "stdout": "× adds two numbers 5ms\n", "stderr": ""})
        cur_counts, cur_keys = self.boot.failure_labels(
            {"exit_code": 1, "stdout": "× adds two numbers 7ms\n", "stderr": ""})
        self.assertEqual(base_counts, cur_counts)
        baseline = {"checks": [{
            "name": "check", "argv": ["x"], "failure_pattern": None,
            "exit_code": 1, "failure_counts": base_counts, "failure_keys": []}]}
        check = {"name": "check", "argv": ["x"], "failure_pattern": None,
                 "exit_code": 1, "failure_counts": cur_counts,
                 "failure_keys": cur_keys}

        new, _ = self.boot.annotate_against_baseline([check], baseline)

        self.assertEqual(new, [])
        self.assertTrue(check["pre_existing"])

    def test_go_subtest_durations_are_case_names_not_timing(self):
        # A5: Go prints `--- FAIL: TestTimeout/5s (0.00s)`. The duration in the
        # parentheses is noise, but `/5s` is the subtest name. Normalizing both
        # names to one label let a new `/10s` failure cancel against `/5s`.
        baseline = {
            "exit_code": 1,
            "stdout": ("--- FAIL: TestTimeout/5s (0.00s)\n"
                       "--- FAIL: TestTimeout/5s (0.00s)\n"),
            "stderr": "",
        }
        current = {
            "exit_code": 1,
            "stdout": ("--- FAIL: TestTimeout/10s (0.00s)\n"
                       "--- FAIL: TestTimeout/10s (0.00s)\n"),
            "stderr": "",
        }
        base_counts, base_keys = self.boot.failure_labels(baseline)
        cur_counts, cur_keys = self.boot.failure_labels(current)

        self.assertEqual(base_keys, ["--- FAIL: TestTimeout/5s (<duration>)"])
        self.assertEqual(cur_keys, ["--- FAIL: TestTimeout/10s (<duration>)"])
        # Equal multiplicities are the trap: one key would make fresh empty.
        self.assertEqual(sum(base_counts.values()), sum(cur_counts.values()))

        check = {"name": "check", "argv": ["x"], "failure_pattern": None,
                 "exit_code": 1, "failure_counts": cur_counts,
                 "failure_keys": cur_keys}
        baseline_record = {"checks": [{
            "name": "check", "argv": ["x"], "failure_pattern": None,
            "exit_code": 1, "failure_counts": base_counts,
            "failure_keys": base_keys}]}

        new, _ = self.boot.annotate_against_baseline([check], baseline_record)

        self.assertEqual(
            new, ["check: --- FAIL: TestTimeout/10s (<duration>)"])
        self.assertFalse(check["pre_existing"])

    def test_space_separated_subtest_durations_are_case_names(self):
        first = self.boot.failure_keys(
            {"exit_code": 1, "stdout": "--- FAIL: TestTimeout 5s (0.00s)\n",
             "stderr": ""})
        second = self.boot.failure_keys(
            {"exit_code": 1, "stdout": "--- FAIL: TestTimeout 10s (0.00s)\n",
             "stderr": ""})
        self.assertEqual(first, ["--- FAIL: TestTimeout 5s (<duration>)"])
        self.assertNotEqual(first, second)

    def test_pytest_temp_suffix_is_normalized(self):
        first = self.boot.failure_keys(
            {"exit_code": 1,
             "stdout": "FAILED tests/x.py::test (/tmp/pytest-of-u/pytest-101/x.py)\n",
             "stderr": ""})
        second = self.boot.failure_keys(
            {"exit_code": 1,
             "stdout": "FAILED tests/x.py::test (/tmp/pytest-of-u/pytest-202/x.py)\n",
             "stderr": ""})
        self.assertEqual(first, second)

    def test_random_temp_directory_suffix_is_normalized(self):
        first = self.boot.failure_keys(
            {"exit_code": 1,
             "stdout": "FAIL: test_x (/tmp/tmpab12cd34/test_x.py)\n",
             "stderr": ""})
        second = self.boot.failure_keys(
            {"exit_code": 1,
             "stdout": "FAIL: test_x (/tmp/tmpzz99yy88/test_x.py)\n",
             "stderr": ""})
        self.assertEqual(first, second)
        self.assertEqual(first, ["FAIL: test_x (<tmp>/<tmpdir>/test_x.py)"])

    def test_real_mktemp_directory_shapes_are_normalized(self):
        # GNU mktemp emits `tmp.XXXXXXXX`; uppercase TMP... is also common. Neither
        # may turn into a fresh failure just because the directory name rotated.
        for left, right in (
                ("/tmp/tmp.abcd1234/test_x.py", "/tmp/tmp.zz99yy88/test_x.py"),
                ("/tmp/TMPABCD1234/test_x.py", "/tmp/TMPZZ99YY88/test_x.py")):
            first = self.boot.failure_keys(
                {"exit_code": 1,
                 "stdout": "FAIL: test_x (%s)\n" % left, "stderr": ""})
            second = self.boot.failure_keys(
                {"exit_code": 1,
                 "stdout": "FAIL: test_x (%s)\n" % right, "stderr": ""})
            self.assertEqual(first, second)
            self.assertEqual(first, ["FAIL: test_x (<tmp>/<tmpdir>/test_x.py)"])

        # An underscore belongs to the case name, not to a mktemp suffix.
        named = self.boot.failure_keys(
            {"exit_code": 1,
             "stdout": "FAIL: test_x (/tmp/tmpdir_create/test_x.py)\n", "stderr": ""})
        self.assertEqual(named, ["FAIL: test_x (<tmp>/tmpdir_create/test_x.py)"])

    def test_go_package_summary_is_not_a_failing_case(self):
        result = {
            "exit_code": 1,
            "stdout": "--- FAIL: TestX (0.00s)\nFAIL\tpkg/x\t0.123s\n",
            "stderr": "",
        }
        self.assertEqual(
            self.boot.failure_keys(result), ["--- FAIL: TestX (<duration>)"])

    def test_mocha_numbered_failure_header_is_a_label(self):
        result = {
            "exit_code": 1,
            "stdout": "FAIL: old\n1) suite\n  test body\n2) new suite\n",
            "stderr": "",
        }
        self.assertEqual(
            self.boot.failure_keys(result), ["1) suite", "2) new suite", "FAIL: old"])

    def test_clipped_baseline_is_not_comparable(self):
        counts = {"FAIL: old (suite.Case.test_old)": 1}
        baseline = {"checks": [{
            "name": "check", "argv": ["x"], "failure_pattern": None,
            "exit_code": 1, "failure_counts": dict(counts),
            "failure_keys": list(counts), "output_clipped": True}]}
        check = {"name": "check", "argv": ["x"], "failure_pattern": None,
                 "exit_code": 1, "failure_counts": dict(counts),
                 "failure_keys": list(counts), "output_clipped": False}

        new, pre_existing = self.boot.annotate_against_baseline([check], baseline)

        self.assertTrue(new)
        self.assertEqual(pre_existing, [])
        self.assertTrue(self.boot.setup_broken(
            {"reason": "check_failed:check",
             "checks": [{"exit_code": 1, "output_clipped": True}]}))

    def test_exit_code_and_setup_exit_changes_are_new_failures(self):
        counts = {"FAIL: alpha": 1}
        for baseline_exit, current_exit in ((1, 2), (124, 124), (126, 126), (127, 127)):
            baseline = {"checks": [{
                "name": "check", "argv": ["x"], "failure_pattern": None,
                "exit_code": baseline_exit, "failure_counts": dict(counts),
                "failure_keys": ["FAIL: alpha"]}]}
            check = {"name": "check", "argv": ["x"], "failure_pattern": None,
                     "exit_code": current_exit, "failure_counts": dict(counts),
                     "failure_keys": ["FAIL: alpha"]}

            new, pre_existing = self.boot.annotate_against_baseline([check], baseline)

            self.assertEqual(pre_existing, [], (baseline_exit, current_exit))
            self.assertEqual(len(new), 1, (baseline_exit, current_exit))


if __name__ == "__main__":
    unittest.main()
