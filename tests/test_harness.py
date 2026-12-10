"""Tests del harness. Se ejecutan con:

    python3 -m unittest discover -s tests -v

No invocan agentes ni la red: cubren las piezas deterministas (presets,
diff, seguridad, veredicto, memoria, auditoría y evolución).
"""

from __future__ import annotations

import argparse
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import datetime as dt
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import harness  # noqa: E402


def git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=False
    )


def init_git_repo(repo: Path) -> None:
    git(repo, "init", "-q")
    git(repo, "config", "user.email", "test@example.com")
    git(repo, "config", "user.name", "Test")
    (repo / "README.md").write_text("inicio\n", encoding="utf-8")
    git(repo, "add", "README.md")
    git(repo, "commit", "-q", "-m", "init")


class PresetTests(unittest.TestCase):
    def cfg(self):
        return {
            "presets": {
                "base": {
                    "builder": {"cli": "opencode", "model": "m1"},
                    "reviewer": {"cli": "opencode", "model": "m2"},
                },
                "eco": {"extends": "base", "builder": {"model": "eco"}},
                "deep": {"extends": "base", "reviewer": {"model": "deep"}},
            }
        }

    def test_extends_inherits_and_overrides(self):
        preset = harness.resolve_preset(self.cfg(), "eco")
        self.assertEqual(preset["builder"]["cli"], "opencode")
        self.assertEqual(preset["builder"]["model"], "eco")
        self.assertEqual(preset["reviewer"]["model"], "m2")

    def test_missing_preset_fails(self):
        with self.assertRaises(SystemExit):
            harness.resolve_preset(self.cfg(), "nope")

    def test_circular_inheritance_fails(self):
        cfg = {"presets": {"a": {"extends": "b"}, "b": {"extends": "a"}}}
        with self.assertRaises(SystemExit):
            harness.resolve_preset(cfg, "a")

    def test_deep_merge_keeps_sibling_keys(self):
        cfg = {
            "presets": {
                "base": {"builder": {"cli": "x", "timeout": 10}},
                "child": {"extends": "base", "builder": {"timeout": 20}},
            }
        }
        preset = harness.resolve_preset(cfg, "child")
        self.assertEqual(preset["builder"]["cli"], "x")
        self.assertEqual(preset["builder"]["timeout"], 20)


class RepoPathTests(unittest.TestCase):
    def test_valid_child(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "repo").mkdir()
            resolved = harness.resolve_repo_path(base, "repo")
            self.assertEqual(resolved, (base / "repo").resolve())

    def test_traversal_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "base"
            base.mkdir()
            (Path(tmp) / "evil").mkdir()
            with self.assertRaises(SystemExit):
                harness.resolve_repo_path(base, "../evil")

    def test_base_itself_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(SystemExit):
                harness.resolve_repo_path(Path(tmp), ".")


class VerifyCommandTests(unittest.TestCase):
    def test_commands_are_parsed(self):
        cfg = {"repos": {"r": {"verify_commands": ["python3 -m unittest", ["git", "status"]]}}}
        commands = harness.verify_commands_for(cfg, "r")
        self.assertEqual(commands, [["python3", "-m", "unittest"], ["git", "status"]])

    def test_overrides_appended(self):
        cfg = {"repos": {"r": {"verify_commands": [["echo", "a"]]}}}
        commands = harness.verify_commands_for(cfg, "r", ["echo b"])
        self.assertEqual(commands[-1], ["echo", "b"])

    def test_unknown_repo_returns_overrides(self):
        cfg = {"repos": {}}
        self.assertEqual(harness.verify_commands_for(cfg, "x"), [])


class DiffTests(unittest.TestCase):
    def test_git_diff_includes_untracked(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            init_git_repo(repo)
            (repo / "README.md").write_text("cambiado\n", encoding="utf-8")
            (repo / "nuevo.txt").write_text("hola\n", encoding="utf-8")

            diff = harness.collect_diff(repo, {"max_diff_chars": 100000})
            self.assertIn("README.md", diff.files)
            self.assertIn("nuevo.txt", diff.files)
            self.assertIn("+hola", diff.text)

    def test_git_diff_without_commits(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            git(repo, "init", "-q")
            (repo / "a.txt").write_text("uno\n", encoding="utf-8")
            git(repo, "add", "a.txt")
            (repo / "b.txt").write_text("dos\n", encoding="utf-8")

            diff = harness.collect_diff(repo, {"max_diff_chars": 100000})
            self.assertIn("a.txt", diff.files)
            self.assertIn("b.txt", diff.files)

    def test_snapshot_mode_without_git(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "a.txt").write_text("uno\n", encoding="utf-8")
            cfg = {"max_diff_chars": 100000}
            baseline = harness.snapshot_tree(repo, cfg)
            (repo / "a.txt").write_text("dos\n", encoding="utf-8")
            (repo / "b.txt").write_text("nuevo\n", encoding="utf-8")

            diff = harness.collect_diff(repo, cfg, baseline)
            self.assertFalse(diff.is_git)
            self.assertIn("a.txt", diff.files)
            self.assertIn("b.txt", diff.files)
            self.assertIn("-uno", diff.text)
            self.assertIn("+dos", diff.text)
            self.assertIn("+nuevo", diff.text)

    def test_truncation(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "big.txt").write_text("x" * 500, encoding="utf-8")
            cfg = {"max_diff_chars": 50}
            baseline = harness.snapshot_tree(repo, cfg)
            (repo / "big.txt").write_text("y" * 500, encoding="utf-8")
            diff = harness.collect_diff(repo, cfg, baseline)
            self.assertLessEqual(len(diff.text), 50)


class SecurityTests(unittest.TestCase):
    def cfg(self, **extra):
        base = {
            "forbidden_diff_patterns": ["pdb.set_trace()"],
            "warn_diff_patterns": ["console.log("],
            "test_weakening_patterns": ["pytest.mark.skip"],
            "blocking_severities": ["high", "medium"],
        }
        base.update(extra)
        return base

    def test_secret_detected(self):
        diff = '+API = "AKIAABCDEFGHIJKLMNOP"\n'
        findings = harness.scan_diff(diff, self.cfg())
        self.assertTrue(any(f["kind"] == "secret" for f in findings))

    def test_placeholder_not_flagged(self):
        diff = '+key = os.environ["API_KEY"]\n'
        findings = harness.scan_diff(diff, self.cfg())
        self.assertFalse(any(f["kind"] == "secret" for f in findings))

    def test_private_key_detected(self):
        diff = "+-----BEGIN RSA PRIVATE KEY-----\n"
        findings = harness.scan_diff(diff, self.cfg())
        self.assertTrue(any(f["kind"] == "secret" for f in findings))

    def test_forbidden_pattern(self):
        diff = "+    pdb.set_trace()\n"
        findings = harness.scan_diff(diff, self.cfg())
        self.assertTrue(any(f["kind"] == "forbidden" for f in findings))

    def test_test_weakening(self):
        diff = "+@pytest.mark.skip\n"
        findings = harness.scan_diff(diff, self.cfg())
        self.assertTrue(any(f["kind"] == "test_weakening" for f in findings))

    def test_xit_inside_exit_calls_is_not_weakening(self):
        cfg = self.cfg(test_weakening_patterns=["xit("])
        diff = (
            '+    raise SystemExit(f"fallo: {reason}")\n'
            "+    sys.exit(2)\n"
            '+    raise SystemExit("otro mensaje")\n'
        )
        findings = harness.scan_diff(diff, cfg)
        self.assertFalse(any(f["kind"] == "test_weakening" for f in findings))

    def test_real_xit_is_weakening(self):
        cfg = self.cfg(test_weakening_patterns=["xit("])
        diff = '+    xit("pendiente")\n'
        findings = harness.scan_diff(diff, cfg)
        weakening = [f for f in findings if f["kind"] == "test_weakening"]
        self.assertEqual(len(weakening), 1)
        self.assertEqual(weakening[0]["pattern"], "xit(")

    def test_xit_mixed_with_exit_and_real_xit_is_weakening(self):
        cfg = self.cfg(test_weakening_patterns=["xit("])
        diff = "+    sys.exit(1); xit('pendiente')\n"
        findings = harness.scan_diff(diff, cfg)
        self.assertTrue(any(f["kind"] == "test_weakening" for f in findings))

    def test_other_weakening_patterns_still_detected(self):
        cfg = self.cfg(test_weakening_patterns=[
            "pytest.mark.skip", "pytest.mark.xfail", "@unittest.skip",
            ".only(", "xit(", "xdescribe(", "it.skip(", "test.skip(",
        ])
        diff = (
            "+@pytest.mark.skip\n"
            "+@pytest.mark.xfail\n"
            "+@unittest.skip('x')\n"
            "+    describe.only('x')\n"
            "+    it.skip('x')\n"
            "+    test.skip('x')\n"
            "+    xdescribe('x')\n"
            "+    xit('x')\n"
        )
        findings = harness.scan_diff(diff, cfg)
        patterns = {f["pattern"] for f in findings if f["kind"] == "test_weakening"}
        self.assertEqual(patterns, set(cfg["test_weakening_patterns"]))

    def test_warn_pattern_is_low(self):
        diff = "+console.log('x')\n"
        findings = harness.scan_diff(diff, self.cfg())
        warn = [f for f in findings if f["kind"] == "debug"]
        self.assertEqual(warn[0]["severity"], "low")
        self.assertEqual(harness.blocking_findings(findings, self.cfg()), [])

    def test_protected_path(self):
        findings = harness.scan_diff(
            "", self.cfg(), ["config.json"], {"protected_paths": ["config.json"]}
        )
        self.assertTrue(any(f["kind"] == "protected_path" for f in findings))

    def test_protected_path_default_severity_blocks(self):
        findings = harness.scan_diff(
            "", self.cfg(), ["config.json"], {"protected_paths": ["config.json"]}
        )
        protected = [f for f in findings if f["kind"] == "protected_path"]
        self.assertEqual(protected[0]["severity"], "medium")
        self.assertTrue(harness.blocking_findings(findings, self.cfg()))

    def test_protected_path_low_severity_does_not_block(self):
        findings = harness.scan_diff(
            "", self.cfg(), ["harness.py"],
            {"protected_paths": ["harness.py"], "protected_paths_severity": "low"},
        )
        protected = [f for f in findings if f["kind"] == "protected_path"]
        self.assertEqual(protected[0]["severity"], "low")
        self.assertEqual(harness.blocking_findings(findings, self.cfg()), [])

    def test_redaction(self):
        text = 'token = "sk-abcdefghijklmnopqrstuvwxyz123456"'
        self.assertIn("[REDACTED", harness.redact(text))
        self.assertNotIn("sk-abcdefghijklmnopqrstuvwxyz123456", harness.redact(text))


class VerdictTests(unittest.TestCase):
    def test_json_approved(self):
        verdict = harness.parse_verdict('{"verdict":"APPROVED","summary":"ok","findings":[]}')
        self.assertTrue(verdict.approved)
        self.assertTrue(verdict.parsed)

    def test_json_changes_requested(self):
        verdict = harness.parse_verdict(
            '{"verdict":"CHANGES_REQUESTED","summary":"no","findings":[{"issue":"x"}]}'
        )
        self.assertFalse(verdict.approved)
        self.assertEqual(len(verdict.findings), 1)

    def test_json_embedded_in_prose(self):
        text = 'Aquí está mi revisión:\n```json\n{"verdict":"APPROVED","summary":"ok"}\n```'
        self.assertTrue(harness.parse_verdict(text).approved)

    def test_text_fallback_approved(self):
        self.assertTrue(harness.parse_verdict("Todo correcto. APROBADO.").approved)

    def test_text_fallback_negative_wins(self):
        self.assertFalse(harness.parse_verdict("NO APROBADO: falta test").approved)

    def test_ambiguous_fails_closed(self):
        self.assertFalse(harness.parse_verdict("Me parece razonable.").approved)


class AgentOutputTests(unittest.TestCase):
    def test_parse_json_events(self):
        stdout = "\n".join(
            [
                json.dumps({"type": "text", "sessionID": "s1", "part": {"text": "hola"}}),
                json.dumps({"type": "text", "part": {"text": "mundo"}}),
                json.dumps(
                    {
                        "type": "step_finish",
                        "part": {
                            "cost": 0.5,
                            "tokens": {"input": 10, "output": 5, "cache": {"read": 2}},
                        },
                    }
                ),
            ]
        )
        text, meta = harness.parse_agent_output(stdout, True)
        self.assertEqual(text, "hola\nmundo")
        self.assertEqual(meta["session_id"], "s1")
        self.assertAlmostEqual(meta["cost"], 0.5)
        self.assertEqual(meta["tokens"]["input"], 10)
        self.assertEqual(meta["tokens"]["cache_read"], 2)

    def test_plain_text_passthrough(self):
        text, meta = harness.parse_agent_output("texto plano", False)
        self.assertEqual(text, "texto plano")
        self.assertEqual(meta["cost"], 0.0)

    def test_stdin_invocation(self):
        spec = {
            "cli": "opencode",
            "args_template": ["run", "--format", "json"],
            "stdin_prompt": True,
            "model": "m",
            "agent": "build",
        }
        cmd, stdin_text = harness.build_agent_invocation(spec, "hola")
        self.assertEqual(cmd[:4], ["opencode", "run", "--format", "json"])
        self.assertIn("--model", cmd)
        self.assertIn("--agent", cmd)
        self.assertEqual(stdin_text, "hola")
        self.assertNotIn("hola", cmd)

    def test_argv_invocation(self):
        spec = {"cli": "pi", "args_template": ["--prompt", "{prompt}"], "stdin_prompt": False}
        cmd, stdin_text = harness.build_agent_invocation(spec, "hola")
        self.assertEqual(cmd, ["pi", "--prompt", "hola"])
        self.assertIsNone(stdin_text)

    def test_default_prompt_appended(self):
        spec = {"cli": "x", "args_template": ["run"], "stdin_prompt": False}
        cmd, stdin_text = harness.build_agent_invocation(spec, "hola")
        self.assertEqual(cmd, ["x", "run", "hola"])
        self.assertIsNone(stdin_text)

    def test_session_id_added_for_opencode(self):
        spec = {"cli": "opencode", "args_template": ["run", "--format", "json"],
                "stdin_prompt": False}
        cmd, _ = harness.build_agent_invocation(spec, "hola", session_id="ses_h123")
        self.assertEqual(cmd[cmd.index("--session") + 1], "ses_h123")
        self.assertEqual(cmd[-1], "hola")

    def test_session_id_ignored_for_other_clis(self):
        spec = {"cli": "pi", "args_template": ["--prompt", "{prompt}"]}
        cmd, _ = harness.build_agent_invocation(spec, "hola", session_id="ses_h123")
        self.assertNotIn("--session", cmd)


class AgentSecurityTests(unittest.TestCase):
    """Fallback estricto, separación de roles y guarda de CLIs sin permisos."""

    def _harness(self, require=True, allow_unrestricted=False,
                 agent_builder=None, agent_reviewer=None, cli="opencode"):
        import argparse

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        cfg = {
            "base_projects": str(root / "projects"),
            "obsidian_harness_dir": str(root / "vault"),
            "default_preset": "eco",
            "default_mode": "standard",
            "require_harness_agents": require,
            "allow_unrestricted_read_only_agents": allow_unrestricted,
            "presets": {
                "base": {
                    "builder": {"cli": cli, "agent": "harness-builder"},
                    "planner": {"cli": cli, "agent": "harness-planner"},
                    "reviewer": {"cli": cli, "agent": "harness-reviewer"},
                },
                "eco": {"extends": "base"},
            },
            "model_profiles": {},
            "repos": {},
        }
        args = argparse.Namespace(
            repo="demo", preset="eco", mode="standard", skill="feature-nueva",
            verify_cmd=[], json=False, repo_path=None, repo_name=None,
            model_builder=None, model_reviewer=None,
            agent_builder=agent_builder, agent_reviewer=agent_reviewer,
        )
        runner = harness.Harness(cfg, args)
        harness.apply_overrides(runner, args)
        runner.log = lambda message: None
        return runner

    @staticmethod
    def _returns_requested(repo, requested, fallback, cache):
        return requested

    def test_strict_fallback_aborts_for_planner(self):
        runner = self._harness(require=True)
        with mock.patch.object(harness, "resolve_agent_name", return_value="plan"):
            with self.assertRaises(SystemExit) as ctx:
                runner._resolve_agent_names(["planner"])
        message = str(ctx.exception)
        self.assertIn("planner", message)
        self.assertIn("harness-planner", message)
        self.assertIn("plan", message)
        self.assertIn("setup.sh", message)
        self.assertIn("require_harness_agents=false", message)

    def test_non_strict_fallback_keeps_warning_and_plan(self):
        runner = self._harness(require=False)
        with mock.patch.object(harness, "resolve_agent_name", return_value="plan"):
            runner._resolve_agent_names(["planner"])
        self.assertEqual(runner.agents["planner"]["agent"], "plan")

    def test_reviewer_override_build_is_rejected(self):
        runner = self._harness(agent_reviewer="build")
        with mock.patch.object(
            harness, "resolve_agent_name", side_effect=self._returns_requested
        ):
            with self.assertRaises(SystemExit) as ctx:
                runner._resolve_agent_names(["planner", "reviewer"])
        self.assertIn("no permitido", str(ctx.exception))

    def test_reviewer_override_harness_reviewer_passes(self):
        runner = self._harness(agent_reviewer="harness-reviewer")
        with mock.patch.object(
            harness, "resolve_agent_name", side_effect=self._returns_requested
        ):
            runner._resolve_agent_names(["planner", "reviewer"])
        self.assertEqual(runner.agents["planner"]["agent"], "harness-reviewer")
        self.assertEqual(runner.agents["reviewer"]["agent"], "harness-reviewer")

    def test_reviewer_override_harness_planner_passes(self):
        runner = self._harness(agent_reviewer="harness-planner")
        with mock.patch.object(
            harness, "resolve_agent_name", side_effect=self._returns_requested
        ):
            runner._resolve_agent_names(["planner", "reviewer"])
        self.assertEqual(runner.agents["planner"]["agent"], "harness-planner")
        self.assertEqual(runner.agents["reviewer"]["agent"], "harness-planner")

    def test_builder_override_build_is_rejected_in_strict_mode(self):
        runner = self._harness(agent_builder="build")
        with mock.patch.object(
            harness, "resolve_agent_name", side_effect=self._returns_requested
        ):
            with self.assertRaises(SystemExit) as ctx:
                runner._resolve_agent_names(["builder"])
        self.assertIn("harness-builder", str(ctx.exception))
        self.assertIn("require_harness_agents=false", str(ctx.exception))

    def test_builder_override_harness_builder_passes(self):
        runner = self._harness(agent_builder="harness-builder")
        with mock.patch.object(
            harness, "resolve_agent_name", side_effect=self._returns_requested
        ):
            runner._resolve_agent_names(["builder"])
        self.assertEqual(runner.agents["builder"]["agent"], "harness-builder")

    def test_builder_override_plan_is_rejected(self):
        runner = self._harness(agent_builder="plan")
        with mock.patch.object(
            harness, "resolve_agent_name", side_effect=self._returns_requested
        ):
            with self.assertRaises(SystemExit):
                runner._resolve_agent_names(["builder"])

    def test_build_fallback_only_allowed_when_not_strict(self):
        runner = self._harness(require=False, agent_builder="harness-builder")
        with mock.patch.object(harness, "resolve_agent_name", return_value="build"):
            runner._resolve_agent_names(["builder"])
        self.assertEqual(runner.agents["builder"]["agent"], "build")

    def test_non_opencode_read_only_cli_is_blocked(self):
        runner = self._harness(cli="pi")
        with self.assertRaises(SystemExit) as ctx:
            runner._validate_read_only_agent_clis(["planner"])
        self.assertIn("OpenCode", str(ctx.exception))
        self.assertIn("allow_unrestricted_read_only_agents=true", str(ctx.exception))

    def test_non_opencode_read_only_cli_allowed_with_explicit_flag(self):
        runner = self._harness(cli="pi", allow_unrestricted=True)
        runner._validate_read_only_agent_clis(["planner", "reviewer", "builder"])

    def test_opencode_read_only_cli_passes_guard(self):
        runner = self._harness(cli="opencode")
        runner._validate_read_only_agent_clis(["planner", "reviewer"])


class InstinctTests(unittest.TestCase):
    def test_parse_and_format_roundtrip(self):
        line = harness.format_instinct(7, 3, "regla útil", "repo1")
        parsed = harness.parse_instinct_line(line)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["score"], 7)
        self.assertEqual(parsed["seen"], 3)
        self.assertEqual(parsed["scope"], "repo1")
        self.assertEqual(parsed["rule"], "regla útil")

    def test_record_increments(self):
        with tempfile.TemporaryDirectory() as tmp:
            memory = harness.Memory(Path(tmp), "repo1", {})
            first = memory.record_instinct("regla", delta=1)
            second = memory.record_instinct("regla", delta=1)
            self.assertEqual(first["score"], 4)
            self.assertEqual(second["score"], 5)
            self.assertEqual(second["seen"], 2)

    def test_multiline_rule_stays_one_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            memory = harness.Memory(Path(tmp), "repo1", {})
            memory.record_instinct("primera línea\nsegunda línea\n\ntercera", delta=0)
            path = Path(tmp) / "Proyectos" / "repo1" / "instintos.md"
            lines = [line for line in path.read_text(encoding="utf-8").splitlines()
                     if line.strip()]
            self.assertEqual(len(lines), 2)
            self.assertTrue(lines[-1].startswith("- [confianza:"))
            self.assertIn("primera línea segunda línea tercera", lines[-1])

    def test_one_line_truncates_without_newlines(self):
        text = harness.one_line("a\nb " + "x" * 300, 20)
        self.assertNotIn("\n", text)
        self.assertTrue(text.endswith("…"))
        self.assertLessEqual(len(text), 20)

    def test_promotion_is_scoped_to_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            memory = harness.Memory(root, "repo1", {})
            memory.record_instinct("regla promovida", delta=5)  # score 8
            memory.record_instinct("regla promovida", delta=0)  # seen 2
            memory.record_instinct("regla promovida", delta=0)  # seen 3 -> promoción

            global_text = (root / "Memoria" / "instintos.md").read_text(encoding="utf-8")
            self.assertIn("[repo1]", global_text)

            same = harness.Memory(root, "repo1", {}).read_context("feature-nueva")
            other = harness.Memory(root, "repo2", {}).read_context("feature-nueva")
            self.assertIn("regla promovida", same.instincts)
            self.assertNotIn("regla promovida", other.instincts)

    def test_meta_high_risk(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "Proyectos" / "repo1"
            project.mkdir(parents=True)
            (project / "meta-actual.md").write_text("Cambiar la autenticación", encoding="utf-8")
            memory = harness.Memory(root, "repo1", {"high_risk_keywords": ["auth", "autenticación"]})
            context = memory.read_context("feature-nueva")
            self.assertTrue(context.high_risk)

    def test_project_meta_preferred_over_global(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "Proyectos" / "repo1"
            project.mkdir(parents=True)
            (project / "meta-actual.md").write_text("meta local", encoding="utf-8")
            (root / "Proyectos" / "meta-actual.md").write_text("meta global", encoding="utf-8")
            memory = harness.Memory(root, "repo1", {})
            context = memory.read_context("feature-nueva")
            self.assertEqual(context.meta, "meta local")


class OntologyTests(unittest.TestCase):
    """Capa ligera de ontología: init/show/validate/certify e inyección."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.vault = Path(self.tmp.name) / "vault"
        self.cfg = {
            "obsidian_harness_dir": str(self.vault),
            "base_projects": str(Path(self.tmp.name) / "projects"),
        }

    def _args(self, action, **overrides):
        import argparse

        values = {"ontology_command": action, "proyecto": "demo", "json": False}
        values.update(overrides)
        return argparse.Namespace(**values)

    def _run(self, action, **overrides):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            code = harness.run_ontology(self.cfg, self._args(action, **overrides))
        return code, out.getvalue()

    def _sample(self):
        return {
            "version": 1,
            "project": "demo",
            "updated_at": "2026-12-09T10:00:00+00:00",
            "concepts": [
                {
                    "id": "pedido", "label": "Pedido", "aliases": ["order"],
                    "description": "Solicitud de compra.", "tags": ["dominio"],
                },
                {
                    "id": "linea-pedido", "label": "Línea de pedido",
                    "aliases": [], "description": "", "tags": [],
                },
            ],
            "relations": [
                {"from": "linea-pedido", "type": "part_of", "to": "pedido",
                 "note": ""},
            ],
            "mappings": [
                {"source": "pedido", "target": "src/pedido.py", "kind": "code",
                 "confidence": 0.9, "note": ""},
            ],
            "metrics": [
                {"id": "pedidos-dia", "label": "Pedidos por día",
                 "unit": "pedidos", "direction": "up", "target": 100,
                 "source": "contador interno"},
            ],
            "lineage": [
                {"entity": "pedido", "derived_from": ["entrevista"],
                 "source": "human", "run_id": None, "note": ""},
            ],
            "certification": {
                "status": "draft", "certified_by": None, "certified_at": None,
            },
        }

    def _write(self, data):
        json_path, md_path = harness.ontology_paths(self.vault, "demo")
        harness.write_json_atomic(json_path, data)
        return json_path, md_path

    def _read(self):
        json_path, _ = harness.ontology_paths(self.vault, "demo")
        return json.loads(json_path.read_text(encoding="utf-8"))

    def test_init_creates_valid_skeleton_and_markdown(self):
        code, _ = self._run("init")
        self.assertEqual(code, 0)
        json_path, md_path = harness.ontology_paths(self.vault, "demo")
        self.assertTrue(json_path.exists())
        self.assertTrue(md_path.exists())
        data = self._read()
        self.assertEqual(data["project"], "demo")
        self.assertEqual(data["concepts"], [])
        self.assertEqual(data["certification"]["status"], "draft")
        self.assertEqual(harness.validate_ontology(data), [])
        self.assertIn("Ontología — demo", md_path.read_text(encoding="utf-8"))

    def test_init_is_idempotent_and_force_resets(self):
        self._run("init")
        json_path, _ = harness.ontology_paths(self.vault, "demo")
        self._write(self._sample())
        before = json_path.read_text(encoding="utf-8")
        code, _ = self._run("init")
        self.assertEqual(code, 0)
        self.assertEqual(before, json_path.read_text(encoding="utf-8"))
        code, _ = self._run("init", force=True)
        self.assertEqual(code, 0)
        self.assertEqual(self._read()["concepts"], [])

    def test_validate_accepts_valid_schema(self):
        self._write(self._sample())
        code, out = self._run("validate")
        self.assertEqual(code, 0)
        self.assertIn("válida", out)

    def test_validate_reports_concrete_errors(self):
        cases = [
            ("duplicado", lambda d: d["concepts"].append(dict(d["concepts"][0]))),
            ("inexistente",
             lambda d: d["relations"][0].update(to="fantasma")),
            ("direction",
             lambda d: d["metrics"][0].update(direction="sideways")),
            ("confidence",
             lambda d: d["mappings"][0].update(confidence=1.5)),
            ("updated_at",
             lambda d: d.update(updated_at="ayer")),
        ]
        for needle, mutate in cases:
            with self.subTest(needle=needle):
                data = json.loads(json.dumps(self._sample()))
                mutate(data)
                errors = harness.validate_ontology(data)
                self.assertTrue(any(needle in error for error in errors), errors)

    def test_validate_json_flag_and_missing_file(self):
        self._write(self._sample())
        code, out = self._run("validate", json=True)
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["errors"], [])
        code, _ = self._run("validate", proyecto="otro", json=True)
        self.assertEqual(code, 2)

    def test_certify_blocked_when_invalid_or_empty(self):
        data = self._sample()
        data["concepts"].append(dict(data["concepts"][0]))
        self._write(data)
        code, _ = self._run("certify", by="Ada")
        self.assertEqual(code, 2)
        self.assertEqual(self._read()["certification"]["status"], "draft")

        self._write(harness.empty_ontology("demo"))
        code, _ = self._run("certify", by="Ada")
        self.assertEqual(code, 2)
        self.assertEqual(self._read()["certification"]["status"], "draft")

    def test_certify_updates_json_and_markdown_idempotently(self):
        self._write(self._sample())
        code, _ = self._run("certify", by="Ada")
        self.assertEqual(code, 0)
        data = self._read()
        self.assertEqual(data["certification"]["status"], "certified")
        self.assertEqual(data["certification"]["certified_by"], "Ada")
        self.assertIsNotNone(harness._parse_iso(
            data["certification"]["certified_at"]))
        self.assertEqual(data["lineage"][-1]["entity"], "certification")
        self.assertEqual(data["lineage"][-1]["source"], "human")
        _, md_path = harness.ontology_paths(self.vault, "demo")
        self.assertIn("certified por Ada",
                      md_path.read_text(encoding="utf-8"))
        lineage_len = len(data["lineage"])
        certified_at = data["certification"]["certified_at"]
        code, _ = self._run("certify", by="Ada")
        self.assertEqual(code, 0)
        again = self._read()
        self.assertEqual(len(again["lineage"]), lineage_len)
        self.assertEqual(again["certification"]["certified_at"], certified_at)

    def test_show_text_and_json(self):
        self._write(self._sample())
        code, out = self._run("show")
        self.assertEqual(code, 0)
        self.assertIn("demo", out)
        self.assertIn("pedido", out)
        code, out = self._run("show", json=True)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["concepts"][0]["id"], "pedido")

    def test_context_injects_ontology(self):
        self._write(self._sample())
        context = harness.Memory(self.vault, "demo", {}).read_context("feature-nueva")
        self.assertIn("pedido", context.ontology)
        self.assertIn("draft", context.ontology)

    def test_context_without_or_corrupt_ontology_is_safe(self):
        context = harness.Memory(self.vault, "demo", {}).read_context("feature-nueva")
        self.assertEqual(context.ontology, "(sin ontología)")
        json_path, _ = harness.ontology_paths(self.vault, "demo")
        harness.write_text(json_path, "{no es json")
        context = harness.Memory(self.vault, "demo", {}).read_context("feature-nueva")
        self.assertEqual(context.ontology, "(sin ontología)")

    def test_context_block_has_ontology_section(self):
        import argparse

        cfg = {
            "base_projects": str(Path(self.tmp.name) / "projects"),
            "obsidian_harness_dir": str(self.vault),
            "default_preset": "eco",
            "presets": {"eco": {"builder": {"cli": "python3"}}},
            "model_profiles": {},
            "repos": {},
        }
        args = argparse.Namespace(
            repo="demo", preset="eco", mode="quick", skill="feature-nueva",
            verify_cmd=[], json=False, repo_path=None, repo_name=None,
        )
        runner = harness.Harness(cfg, args)
        runner.context = harness.Context(
            rules="", skill="", instincts="", meta="", meta_source="test",
            high_risk=False, ontology="Proyecto: demo · Certificación: draft",
        )
        block = runner._context_block()
        self.assertIn("ONTOLOGÍA DEL PROYECTO", block)
        self.assertIn("Proyecto: demo", block)

    def _sample_v2(self):
        data = self._sample()
        data["version"] = 2
        data["actors"] = [
            {
                "id": "usuario", "label": "Usuario", "kind": "human",
                "description": "Persona que usa el panel.",
            },
        ]
        data["states"] = [
            {
                "entity": "pedido", "field": "estado", "type": "enum",
                "values": ["nuevo", "pagado"],
                "description": "Estado del pedido.",
            },
            {
                "entity": "pedido", "field": "totalBalance", "type": "float",
                "unit": "EUR", "range": [0, 10000],
                "description": "Importe del pedido.",
            },
        ]
        data["invariants"] = [
            {
                "id": "total-no-negativo",
                "statement": "El total nunca es negativo.",
                "severity": "high",
            },
        ]
        data["events"] = [
            {
                "id": "crear-pedido",
                "trigger": "El usuario confirma el pedido.",
                "effect": "Se crea un pedido nuevo.",
                "description": "Alta de pedido.",
            },
        ]
        return data

    def test_v2_sections_validate_and_render(self):
        data = self._sample_v2()

        self.assertEqual(harness.validate_ontology(data), [])
        markdown = harness.render_ontology_markdown(data)
        for needle in (
            "## Actores", "## Estados", "## Invariantes", "## Eventos",
            "total-no-negativo", "pedido.estado",
        ):
            self.assertIn(needle, markdown)
        prompt = harness.ontology_prompt_text(data)
        self.assertIn("Actores: usuario (human)", prompt)
        self.assertIn("pedido.estado:enum", prompt)
        self.assertIn("El total nunca es negativo.", prompt)

    def test_v2_reports_concrete_errors(self):
        cases = [
            ("kind", lambda d: d["actors"][0].update(kind="robot")),
            ("slug", lambda d: d["actors"][0].update(id="Usuario!")),
            ("concepto existente",
             lambda d: d["states"][0].update(entity="fantasma")),
            ("range", lambda d: d["states"][1].update(range=[10, 0])),
            ("values", lambda d: d["states"][0].update(values=[])),
            ("severity",
             lambda d: d["invariants"][0].update(severity="critical")),
            ("trigger", lambda d: d["events"][0].update(trigger="")),
            ("duplicado", lambda d: d["events"].append(dict(d["events"][0]))),
        ]
        for needle, mutate in cases:
            with self.subTest(needle=needle):
                data = self._sample_v2()
                mutate(data)
                errors = harness.validate_ontology(data)
                self.assertTrue(
                    any(needle in error for error in errors), (needle, errors)
                )

    def test_v1_is_still_valid(self):
        data = self._sample()

        self.assertEqual(data["version"], 1)
        self.assertEqual(harness.validate_ontology(data), [])

    def test_init_creates_v2_with_empty_sections(self):
        code, _ = self._run("init")

        self.assertEqual(code, 0)
        data = self._read()
        self.assertEqual(data["version"], 2)
        for key in ("actors", "states", "invariants", "events"):
            self.assertEqual(data[key], [])


class AuditTests(unittest.TestCase):
    def test_audit_reports_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "projects"
            base.mkdir()
            obsidian = Path(tmp) / "vault"
            (obsidian / "Memoria").mkdir(parents=True)
            (obsidian / "Proyectos").mkdir(parents=True)
            cfg = {
                "version": 2,
                "base_projects": str(base),
                "obsidian_harness_dir": str(obsidian),
                "default_preset": "eco",
                "presets": {
                    "base": {
                        "builder": {"cli": "python3"},
                        "planner": {"cli": "python3"},
                        "reviewer": {"cli": "python3"},
                    },
                    "eco": {"extends": "base"},
                },
                "blocked_patterns": ["rm -rf /"],
                "forbidden_diff_patterns": ["pdb.set_trace()"],
                "require_clean_tree": True,
                "trace_redaction": True,
                "max_verify_retries": 2,
                "max_review_rounds": 1,
                "repos": {},
            }
            audit = harness.run_audit(cfg)
            self.assertGreater(audit["total"], 0)
            self.assertIn("checks", audit)
            self.assertIn("score", audit)
            config_checks = [c for c in audit["checks"] if c["category"] == "Config"]
            self.assertTrue(all(c["ok"] for c in config_checks))

    def test_audit_detects_invalid_config(self):
        cfg = {"version": 1, "presets": {}, "base_projects": "/no/existe/xyz"}
        audit = harness.run_audit(cfg)
        failed = [c for c in audit["failed"]]
        self.assertTrue(any("v2" in c["name"] for c in failed))
        self.assertTrue(any("base/eco" in c["name"] for c in failed))

    def test_audit_accepts_explicit_repo_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = root / "projects"
            base.mkdir()
            repo = root / "orca" / "workspaces" / "demo" / "wt"
            repo.mkdir(parents=True)
            init_git_repo(repo)
            obsidian = root / "vault"
            (obsidian / "Memoria").mkdir(parents=True)
            (obsidian / "Proyectos").mkdir(parents=True)
            cfg = {
                "version": 2,
                "base_projects": str(base),
                "obsidian_harness_dir": str(obsidian),
                "default_preset": "eco",
                "presets": {
                    "base": {
                        "builder": {"cli": "python3"},
                        "planner": {"cli": "python3"},
                        "reviewer": {"cli": "python3"},
                    },
                    "eco": {"extends": "base"},
                },
                "blocked_patterns": ["rm -rf /"],
                "forbidden_diff_patterns": ["pdb.set_trace()"],
                "require_clean_tree": True,
                "trace_redaction": True,
                "repos": {
                    "demo": {
                        "verify_commands": [["python3", "-c", "pass"]],
                        "eval_commands": [["python3", "-c", "pass"]],
                    }
                },
            }
            audit = harness.run_audit(cfg, None, str(repo))
            repo_checks = {c["name"]: c for c in audit["checks"]
                           if c["category"] == "Repositorio"}
            self.assertTrue(repo_checks["existe"]["ok"])
            self.assertTrue(repo_checks["es git"]["ok"])
            self.assertTrue(repo_checks["verify_commands"]["ok"])
            quality = {c["name"]: c for c in audit["checks"]
                       if c["category"] == "Calidad"}
            self.assertTrue(quality["eval/aceptación"]["ok"])


class DeterministicGatesTests(unittest.TestCase):
    """Gates deterministas: configuración, CLI y auditoría."""

    def _cfg(self, gates=None, verify=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        base = root / "projects"
        (base / "demo").mkdir(parents=True)
        obsidian = root / "vault"
        (obsidian / "Memoria").mkdir(parents=True)
        (obsidian / "Proyectos").mkdir(parents=True)
        cfg = {
            "version": 2,
            "base_projects": str(base),
            "obsidian_harness_dir": str(obsidian),
            "default_preset": "eco",
            "presets": {
                "base": {
                    "builder": {"cli": "python3"},
                    "planner": {"cli": "python3"},
                    "reviewer": {"cli": "python3"},
                },
                "eco": {"extends": "base"},
            },
            "blocked_patterns": ["rm -rf /"],
            "forbidden_diff_patterns": ["pdb.set_trace()"],
            "require_clean_tree": True,
            "trace_redaction": True,
            "max_verify_retries": 2,
            "max_review_rounds": 1,
            "command_timeout": 30,
            "repos": {
                "demo": {
                    "verify_commands": verify or [],
                    "gates": gates or [],
                },
            },
        }
        return cfg

    def _args(self, **overrides):
        import argparse

        values = {
            "repo": "demo", "repo_path": None, "run": False, "json": True,
            "timeout": 0,
        }
        values.update(overrides)
        return argparse.Namespace(**values)

    def _run(self, cfg, **overrides):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            code = harness.run_gates(cfg, self._args(**overrides))
        return code, out.getvalue()

    def test_verify_commands_merges_gates_and_dedupes(self):
        cfg = self._cfg(
            verify=[["python3", "-c", "pass"]],
            gates=[
                {"id": "same", "category": "test",
                 "command": ["python3", "-c", "pass"]},
                {"id": "extra", "category": "lint", "command": ["echo", "x"]},
            ],
        )

        commands = harness.verify_commands_for(cfg, "demo")

        self.assertEqual(
            commands,
            [["python3", "-c", "pass"], ["echo", "x"]],
        )

    def test_gate_specs_normalize_and_skip_invalid(self):
        cfg = self._cfg(gates=[
            "no-es-un-gate",
            {"id": "vacio", "category": "test", "command": []},
            {"id": "texto", "category": "TEST", "command": "python3 -c pass"},
            {"category": "lint", "command": ["true"]},
        ])

        specs = harness.repo_gate_specs(cfg, "demo")

        self.assertEqual([spec["id"] for spec in specs], ["texto", "gate-4"])
        self.assertEqual(specs[0]["command"], ["python3", "-c", "pass"])
        self.assertEqual(specs[0]["category"], "test")
        self.assertEqual(specs[1]["category"], "lint")

    def test_gates_cli_reports_coverage_and_warnings(self):
        cfg = self._cfg(gates=[
            {"id": "unit", "category": "test", "command": ["python3", "-c", "pass"]},
        ])

        code, output = self._run(cfg)

        payload = json.loads(output)
        self.assertEqual(code, 0)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["coverage"]["test"])
        self.assertFalse(payload["coverage"]["typecheck"])
        self.assertTrue(any("typecheck o lint" in w for w in payload["warnings"]))

    def test_gates_cli_run_executes_and_fails(self):
        cfg = self._cfg(gates=[
            {"id": "pass", "category": "test", "command": ["python3", "-c", "pass"]},
            {"id": "fail", "category": "build",
             "command": ["python3", "-c", "import sys; sys.exit(3)"]},
        ])

        code, output = self._run(cfg, run=True)

        payload = json.loads(output)
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])
        self.assertEqual(
            [result["ok"] for result in payload["results"]], [True, False]
        )

    def test_gates_cli_without_gates_exits_nonzero(self):
        cfg = self._cfg()

        code, output = self._run(cfg)

        self.assertEqual(code, 1)
        self.assertFalse(json.loads(output)["ok"])

    def test_audit_reports_gate_coverage(self):
        cfg = self._cfg(gates=[
            {"id": "unit", "category": "test", "command": ["python3", "-c", "pass"]},
        ])

        audit = harness.run_audit(cfg, "demo")
        quality = {check["name"]: check for check in audit["checks"]
                   if check["category"] == "Calidad"}

        self.assertTrue(quality["gates deterministas"]["ok"])
        self.assertTrue(quality["gate de tests"]["ok"])
        self.assertFalse(quality["gate de tipos o lint"]["ok"])
        self.assertTrue(quality["categorías de gates válidas"]["ok"])


class EvalRunnerTests(unittest.TestCase):
    """Eval A/B: plan, ejecución, informe y limpieza de worktrees."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.base = root / "projects"
        self.base.mkdir()
        self.repo = self.base / "demo"
        self.repo.mkdir()
        init_git_repo(self.repo)
        self.obsidian = root / "vault"
        self.meta = self.obsidian / "Evals" / "demo" / "meta.md"
        self.meta.parent.mkdir(parents=True)
        self.meta.write_text("# Meta demo\n", encoding="utf-8")
        self.cfg = {
            "base_projects": str(self.base),
            "obsidian_harness_dir": str(self.obsidian),
            "default_preset": "eco",
            "evals": {
                "demo": {
                    "repo": "demo",
                    "preset": "eco",
                    "mode": "standard",
                    "variants": [
                        {"name": "baseline"},
                        {"name": "con-skill", "skill": "feature-nueva"},
                    ],
                },
            },
        }

    def _args(self, **overrides):
        values = {
            "name": "demo", "yes": True, "dry_run": False, "keep": False,
            "timeout": 0, "json": False,
        }
        values.update(overrides)
        return argparse.Namespace(**values)

    def _fake_child(self, returncode=0, outcome="success", verified=True):
        counter = {"value": 0}

        def child(command, cwd, timeout):
            counter["value"] += 1
            trace = Path(self.tmp.name) / f"trace-{counter['value']}.json"
            trace.write_text(json.dumps({
                "run_id": f"run-{counter['value']}",
                "outcome": outcome,
                "verification": {"ok": verified},
                "steps": [{"cost": 0.01}],
            }), encoding="utf-8")
            return argparse.Namespace(
                returncode=returncode, stdout=f"Traza: {trace}\n", stderr="",
            )

        return child

    def test_dry_run_does_not_touch_git(self):
        with mock.patch("harness.eval_git") as git:
            out = io.StringIO()
            with mock.patch("sys.stdout", out):
                code = harness.run_eval(self.cfg, self._args(dry_run=True))

        self.assertEqual(code, 0)
        git.assert_not_called()
        self.assertIn("--skill feature-nueva", out.getvalue())

    def test_runs_variants_and_writes_report(self):
        calls = []

        def fake_git(args, cwd, timeout=120):
            calls.append(args)
            return harness.ProcessResult(ok=True, stdout="", stderr="", duration_s=0.0)

        with mock.patch("harness.eval_git", side_effect=fake_git), \
                mock.patch("harness.run_eval_child",
                           side_effect=self._fake_child()):
            out = io.StringIO()
            with mock.patch("sys.stdout", out):
                code = harness.run_eval(self.cfg, self._args())

        self.assertEqual(code, 0)
        reports = list((self.obsidian / "Evals" / "demo" / "results").glob("*.json"))
        self.assertEqual(len(reports), 1)
        report = json.loads(reports[0].read_text(encoding="utf-8"))
        self.assertEqual(len(report["results"]), 2)
        self.assertTrue(report["ok"])
        self.assertTrue(all(item["verified"] for item in report["results"]))
        self.assertEqual(sum(1 for c in calls if c[0] == "worktree" and c[1] == "add"), 2)
        self.assertEqual(sum(1 for c in calls if c[0] == "worktree" and c[1] == "remove"), 2)

    def test_failed_variant_exits_nonzero(self):
        with mock.patch("harness.eval_git",
                        return_value=harness.ProcessResult(ok=True, stdout="", stderr="", duration_s=0.0)), \
                mock.patch("harness.run_eval_child",
                           side_effect=self._fake_child(
                               returncode=1, outcome="failed_review", verified=False)):
            with mock.patch("sys.stdout", io.StringIO()):
                code = harness.run_eval(self.cfg, self._args())

        self.assertEqual(code, 1)
        reports = list((self.obsidian / "Evals" / "demo" / "results").glob("*.json"))
        report = json.loads(reports[0].read_text(encoding="utf-8"))
        self.assertFalse(report["ok"])

    def test_missing_meta_fails(self):
        self.meta.unlink()

        code = harness.run_eval(self.cfg, self._args())

        self.assertEqual(code, 2)

    def test_unknown_or_invalid_eval_fails(self):
        self.assertEqual(harness.run_eval(self.cfg, self._args(name="nope")), 2)
        self.cfg["evals"]["demo"]["variants"] = []
        self.assertEqual(harness.run_eval(self.cfg, self._args()), 2)


class GuardrailsCommandTests(unittest.TestCase):
    """Auditoría determinista de la config viva de OpenCode (sin red)."""

    def write_config(self, tmp, mutate=None) -> Path:
        data = json.loads(
            (ROOT / "opencode.guardrails.json").read_text(encoding="utf-8")
        )
        if mutate:
            mutate(data)
        path = Path(tmp) / "opencode.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def run_main(self, *argv):
        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            with self.assertRaises(SystemExit) as ctx:
                harness.main(list(argv))
        return ctx.exception.code, out.getvalue()

    def failing_names(self, result):
        return {check["name"] for check in result["checks"] if not check["ok"]}

    def test_valid_config_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self.write_config(tmp)
            result = harness.audit_guardrails(path)
            self.assertTrue(result["ok"])
            self.assertEqual(result["passed"], result["total"])
            self.assertGreater(result["total"], 0)

    def test_read_only_shell_allow_fails(self):
        def mutate(data):
            data["agents"]["harness-planner"]["permissions"].append(
                {"action": "shell", "resource": "*", "effect": "allow"}
            )

        with tempfile.TemporaryDirectory() as tmp:
            result = harness.audit_guardrails(self.write_config(tmp, mutate))
            self.assertFalse(result["ok"])
            self.assertIn("harness-planner: shell deny", self.failing_names(result))

    def test_builder_push_allow_after_denies_fails(self):
        # La última regla que casa gana: un allow final anula los deny previos.
        def mutate(data):
            data["agents"]["harness-builder"]["permissions"].append(
                {"action": "shell", "resource": "git push *", "effect": "allow"}
            )

        with tempfile.TemporaryDirectory() as tmp:
            result = harness.audit_guardrails(self.write_config(tmp, mutate))
            self.assertFalse(result["ok"])
            self.assertIn("harness-builder: git push deny", self.failing_names(result))

    def test_non_empty_global_policies_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = harness.audit_guardrails(
                self.write_config(tmp, lambda data: data.update({"policies": [{"x": 1}]}))
            )
            self.assertFalse(result["ok"])
            self.assertIn("sin policies globales", self.failing_names(result))

    def test_missing_required_agent_fails(self):
        def mutate(data):
            del data["agents"]["harness-reviewer"]

        with tempfile.TemporaryDirectory() as tmp:
            result = harness.audit_guardrails(self.write_config(tmp, mutate))
            self.assertFalse(result["ok"])
            self.assertIn("agente harness-reviewer", self.failing_names(result))

    def test_invalid_json_is_controlled_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "opencode.json"
            path.write_text("{no es json", encoding="utf-8")
            result = harness.audit_guardrails(path)
            self.assertFalse(result["ok"])
            self.assertEqual(result["total"], 1)
            self.assertIn("config: JSON válido", self.failing_names(result))

    def test_missing_file_is_controlled_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = harness.audit_guardrails(Path(tmp) / "no-existe.json")
            self.assertFalse(result["ok"])
            self.assertIn("config: JSON válido", self.failing_names(result))

    def test_effective_permission_last_match_wins(self):
        agents = {
            "demo": {"permissions": [
                {"action": "shell", "resource": "*", "effect": "allow"},
                {"action": "shell", "resource": "git push *", "effect": "deny"},
                {"action": "shell", "resource": "git push --dry-run *", "effect": "allow"},
            ]}
        }
        self.assertEqual(harness.effective_permission(agents, "demo", "shell", "ls"), "allow")
        self.assertEqual(
            harness.effective_permission(agents, "demo", "shell", "git push origin main"), "deny"
        )
        self.assertEqual(
            harness.effective_permission(
                agents, "demo", "shell", "git push --dry-run origin main"
            ), "allow"
        )
        self.assertEqual(harness.effective_permission(agents, "otro", "shell", "ls"), "allow")

    def test_config_path_precedence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            explicit = root / "explicit.json"
            from_env = root / "env.json"
            base_dir = root / "projects"
            base_dir.mkdir()
            from_base = base_dir / "opencode.json"
            for path in (explicit, from_env, from_base):
                path.write_text("{}", encoding="utf-8")
            cfg = {"base_projects": str(base_dir)}
            self.assertEqual(harness.opencode_config_path(cfg, explicit), explicit)
            with mock.patch.dict(os.environ, {"OPENCODE_CONFIG": str(from_env)}, clear=True):
                self.assertEqual(harness.opencode_config_path(cfg), from_env)
            with mock.patch.dict(os.environ, {}, clear=True):
                self.assertEqual(harness.opencode_config_path(cfg), from_base)

    def test_cli_exit_codes_and_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            valid = self.write_config(tmp)
            code, output = self.run_main("guardrails", "--config", str(valid))
            self.assertEqual(code, 0)
            self.assertIn("PASS", output)

            code, output = self.run_main("guardrails", "--config", str(valid), "--json")
            self.assertEqual(code, 0)
            parsed = json.loads(output)
            self.assertTrue(parsed["ok"])
            self.assertEqual(parsed["config"], str(valid))

            broken = Path(tmp) / "broken.json"
            broken.write_text("{", encoding="utf-8")
            code, output = self.run_main("guardrails", "--config", str(broken))
            self.assertEqual(code, 1)
            self.assertIn("FAIL", output)


class EvolveTests(unittest.TestCase):
    def test_evolve_writes_report_and_detects_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs = Path(tmp)
            trace = {
                "version": 2,
                "run_id": "r1",
                "repo": "repo1",
                "skill": "bugfix",
                "preset": "eco",
                "outcome": "failed_verify",
                "duration_s": 12.0,
                "steps": [{"phase": "verify_1", "ok": False}],
            }
            (runs / "r1.json").write_text(json.dumps(trace), encoding="utf-8")
            original = harness.RUNS_DIR
            harness.RUNS_DIR = runs
            try:
                report = harness.run_evolve(
                    {"obsidian_harness_dir": str(Path(tmp) / "vault")}, apply=False
                )
            finally:
                harness.RUNS_DIR = original
            self.assertTrue(report.exists())
            content = report.read_text(encoding="utf-8")
            self.assertIn("verify_1", content)

    def test_evolve_excludes_dry_runs_from_stats(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs = Path(tmp)
            common = {"version": 2, "repo": "repo1", "skill": "bugfix", "preset": "eco"}
            (runs / "r1.json").write_text(json.dumps({
                **common, "run_id": "r1", "outcome": "success",
                "duration_s": 10.0, "steps": [],
            }), encoding="utf-8")
            for index in range(3):
                (runs / f"dry{index}.json").write_text(json.dumps({
                    **common, "run_id": f"dry{index}", "outcome": "dry_run",
                    "duration_s": 0.0, "steps": [],
                }), encoding="utf-8")
            original = harness.RUNS_DIR
            harness.RUNS_DIR = runs
            try:
                report = harness.run_evolve({}, apply=False)
            finally:
                harness.RUNS_DIR = original
            content = report.read_text(encoding="utf-8")
            self.assertIn("Trazas analizadas: 1 (+3 dry-run excluidas)", content)
            self.assertNotIn("Tasa de éxito baja", content)
            self.assertNotIn("prueba el preset eco", content)

    def test_evolve_names_fastest_preset(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs = Path(tmp)
            base = {"version": 2, "repo": "repo1", "skill": "bugfix",
                    "outcome": "success", "steps": []}
            (runs / "eco.json").write_text(json.dumps(
                {**base, "run_id": "eco", "preset": "eco", "duration_s": 10.0}
            ), encoding="utf-8")
            (runs / "deep.json").write_text(json.dumps(
                {**base, "run_id": "deep", "preset": "deep", "duration_s": 30.0}
            ), encoding="utf-8")
            original = harness.RUNS_DIR
            harness.RUNS_DIR = runs
            try:
                report = harness.run_evolve({}, apply=False)
            finally:
                harness.RUNS_DIR = original
            content = report.read_text(encoding="utf-8")
            self.assertIn("El preset más rápido es 'eco' (10.0s)", content)

    def test_evolve_apply_writes_low_confidence_instincts(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs = Path(tmp) / "runs"
            runs.mkdir()
            vault = Path(tmp) / "vault"
            trace = {
                "version": 2, "run_id": "r1", "repo": "repo1",
                "skill": "bugfix", "preset": "eco",
                "outcome": "failed_verify", "duration_s": 9.0,
                "steps": [{"phase": "verify_1", "ok": False}],
            }
            (runs / "r1.json").write_text(json.dumps(trace), encoding="utf-8")
            original = harness.RUNS_DIR
            harness.RUNS_DIR = runs
            try:
                harness.run_evolve({"obsidian_harness_dir": str(vault)}, apply=True)
            finally:
                harness.RUNS_DIR = original
            instincts = vault / "Memoria" / "instintos.md"
            self.assertTrue(instincts.exists())
            content = instincts.read_text(encoding="utf-8")
            self.assertIn("Automejora:", content)
            self.assertIn("confianza:", content)


class RunNoteTests(unittest.TestCase):
    def _runner(self, enabled=True):
        import argparse

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        original_runs, original_lock = harness.RUNS_DIR, harness.LOCK_PATH
        harness.RUNS_DIR = root / "runs"
        harness.LOCK_PATH = harness.RUNS_DIR / ".lock"
        self.addCleanup(lambda: setattr(harness, "RUNS_DIR", original_runs))
        self.addCleanup(lambda: setattr(harness, "LOCK_PATH", original_lock))
        cfg = {
            "base_projects": str(root / "projects"),
            "obsidian_harness_dir": str(root / "vault"),
            "default_preset": "eco",
            "default_mode": "standard",
            "obsidian_run_notes": enabled,
            "trace_redaction": True,
            "terminal_title": False,
            "presets": {
                "base": {"builder": {"cli": "opencode"}},
                "eco": {"extends": "base"},
            },
            "model_profiles": {},
            "repos": {},
        }
        args = argparse.Namespace(
            repo="demo", preset="eco", mode="standard", skill="feature-nueva",
            verify_cmd=[], json=False, repo_path=None, repo_name=None,
        )
        runner = harness.Harness(cfg, args)
        runner.trace.update({
            "outcome": "success",
            "finished_at": "2026-11-27T10:00:00+01:00",
            "duration_s": 12.5,
            "verdict": {
                "approved": True,
                "summary": "Todo bien.",
                "findings": [
                    {"severity": "low", "file": "a.py", "issue": "detalle"},
                ],
            },
            "verification": {
                "ok": True,
                "attempts": [{
                    "attempt": 1, "ok": True,
                    "results": [{"command": ["python3", "-m", "unittest"], "ok": True}],
                }],
            },
        })
        diff = harness.DiffSnapshot(
            text="x" * 20, hash="h", files=["a.py", "tests/test_a.py"],
        )
        return runner, root, diff

    def test_markdown_has_properties_links_and_findings(self):
        runner, root, diff = self._runner()
        note = runner._run_note_markdown(diff)
        self.assertIn('outcome: "success"', note)
        self.assertIn("date: 2026-11-27T10:00:00+01:00", note)
        self.assertIn("duration_s: 12.5", note)
        self.assertIn('  - "harness/run"', note)
        self.assertIn("# demo · success", note)
        self.assertIn("../../Proyectos/demo/meta-actual.md", note)
        self.assertIn("| `low` | `a.py` | detalle |", note)
        self.assertIn("| `python3 -m unittest` | OK |", note)
        self.assertIn("- `tests/test_a.py`", note)

    def test_write_run_note_creates_file(self):
        runner, root, diff = self._runner()
        runner.write_run_note(diff)
        path = root / "vault" / "Corridas" / "demo" / f"{runner.run_id}.md"
        self.assertTrue(path.exists())
        self.assertIn('outcome: "success"', path.read_text(encoding="utf-8"))

    def test_write_run_note_skips_dry_run_and_can_be_disabled(self):
        runner, root, diff = self._runner()
        runner.trace["outcome"] = "dry_run"
        runner.write_run_note(diff)
        self.assertFalse((root / "vault" / "Corridas").exists())

        runner, root, diff = self._runner(enabled=False)
        runner.write_run_note(diff)
        self.assertFalse((root / "vault" / "Corridas").exists())

    def test_backfill_writes_notes_once(self):
        runner, root, diff = self._runner()
        runs = root / "runs"
        runs.mkdir()
        trace = dict(runner.trace, run_id="r1",
                     final_diff={"chars": 5, "hash": "h", "files": ["a.py"]})
        (runs / "r1.json").write_text(json.dumps(trace), encoding="utf-8")
        (runs / "r2.json").write_text(
            json.dumps(dict(trace, run_id="r2", outcome="dry_run")),
            encoding="utf-8",
        )
        original = harness.RUNS_DIR
        harness.RUNS_DIR = runs
        try:
            first = harness.backfill_run_notes(runner.cfg)
            second = harness.backfill_run_notes(runner.cfg)
        finally:
            harness.RUNS_DIR = original

        self.assertEqual(first["written"], 1)
        self.assertEqual(second["written"], 0)
        self.assertTrue((root / "vault" / "Corridas" / "demo" / "r1.md").exists())
        self.assertFalse((root / "vault" / "Corridas" / "demo" / "r2.md").exists())

    def test_record_success_keeps_findings_on_one_line(self):
        runner, root, diff = self._runner()
        runner.finish = lambda code=0: None
        verdict = harness.Verdict(
            approved=True, summary="ok",
            findings=[{"issue": "línea uno\nlínea dos " + "x" * 300}],
            raw="", parsed=True,
        )
        runner.record_success(verdict)
        path = root / "vault" / "Proyectos" / "demo" / "instintos.md"
        content = path.read_text(encoding="utf-8")
        self.assertNotIn("\n... [truncado", content)
        for line in content.splitlines():
            if line.strip():
                self.assertTrue(line.startswith("#") or line.startswith("- [confianza:"))


class LiveStatusTests(unittest.TestCase):
    def _runner(self, root):
        import argparse

        cfg = {
            "base_projects": str(root / "projects"),
            "obsidian_harness_dir": str(root / "vault"),
            "default_preset": "eco",
            "default_mode": "standard",
            "live_status": True,
            "terminal_title": False,
            "presets": {
                "base": {
                    "builder": {"cli": "opencode", "model": "m"},
                    "planner": {"cli": "opencode", "model": "m"},
                },
                "eco": {"extends": "base"},
            },
            "model_profiles": {},
            "repos": {},
        }
        args = argparse.Namespace(
            repo="demo", preset="eco", mode="standard", skill="feature-nueva",
            verify_cmd=[], json=False, repo_path=None, repo_name=None,
        )
        return harness.Harness(cfg, args)

    def _patched_runs(self, root):
        original_runs, original_lock = harness.RUNS_DIR, harness.LOCK_PATH
        harness.RUNS_DIR = root / "runs"
        harness.LOCK_PATH = harness.RUNS_DIR / ".lock"
        self.addCleanup(lambda: setattr(harness, "RUNS_DIR", original_runs))
        self.addCleanup(lambda: setattr(harness, "LOCK_PATH", original_lock))
        return root / "runs"

    def test_lifecycle_writes_current_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runs = self._patched_runs(root)
            runner = self._runner(root)
            self.addCleanup(runner._heartbeat_stop.set)
            runner.start_live_status()
            runner.set_phase("plan", "planner")
            runner.update_live_diff(harness.DiffSnapshot("x" * 10, "h", ["a.py"]))
            runner.update_live_session("plan", "ses_test")

            data = json.loads((runs / "current.json").read_text(encoding="utf-8"))
            self.assertEqual(data["status"], "running")
            self.assertEqual(data["phase"], "plan")
            self.assertEqual(data["role"], "planner")
            self.assertEqual(data["model"], "m")
            self.assertEqual(data["diff"]["files"], 1)
            self.assertEqual(data["sessions"]["plan"], "ses_test")

            runner.stop_live_status("done", "success")
            data = json.loads((runs / "current.json").read_text(encoding="utf-8"))
            self.assertEqual(data["status"], "done")
            self.assertEqual(data["outcome"], "success")
            self.assertTrue(data["finished_at"])
            self.assertFalse(runner._heartbeat_thread.is_alive())

    def _running_data(self, **extra):
        data = {
            "repo": "lander", "preset": "deep", "status": "running",
            "phase": "review_1", "role": "reviewer", "model": "m",
            "elapsed_s": 1142, "step_elapsed_s": 240,
            "diff": {"files": 9, "chars": 65000},
            "updated_at": harness.now_iso(), "pid": os.getpid(),
            "host": harness.socket.gethostname(),
            "last_session_id": "ses_x", "run_id": "r1",
        }
        data.update(extra)
        return data

    def test_format_running(self):
        snapshot = harness.live_snapshot(self._running_data(), {})
        text = harness.format_live_status(snapshot)
        self.assertIn("🔄", text)
        self.assertIn("review_1", text)
        self.assertIn("9 archivo", text)
        self.assertIn("ses_x", text)
        self.assertIn("19m 02s", text)

    def test_format_finished(self):
        data = self._running_data(status="done", outcome="success")
        text = harness.format_live_status(harness.live_snapshot(data, {}))
        self.assertIn("✅", text)
        self.assertIn("success", text)

    def test_stale_and_dead_process(self):
        old = (dt.datetime.now().astimezone()
               - dt.timedelta(seconds=300)).isoformat(timespec="seconds")
        snapshot = harness.live_snapshot(
            self._running_data(updated_at=old), {},
        )
        self.assertTrue(snapshot["stale"])
        self.assertIn("Sin heartbeat", harness.format_live_status(snapshot))

        snapshot = harness.live_snapshot(
            self._running_data(pid=2 ** 31 - 1), {},
        )
        self.assertTrue(snapshot["dead"])
        self.assertTrue(snapshot["terminal"])
        self.assertIn("ya no existe", harness.format_live_status(snapshot))

    def test_idle_message(self):
        snapshot = harness.live_snapshot(None, {})
        self.assertEqual(snapshot["status"], "idle")
        self.assertIn("No hay ninguna corrida", harness.format_live_status(snapshot))


class IntegrationTests(unittest.TestCase):
    """Flujo completo con un CLI falso: sin red ni modelos reales."""

    # Se compone en tiempo de ejecución para no dejar un secreto con forma
    # real en el diff (el propio escáner del harness lo marcaría).
    FAKE_OPENAI_KEY = "sk-" + "abcdefghijklmnopqrstuvwxyz"

    def _setup(self, review_verdict: str = "APPROVED", max_review_rounds: int = 0,
               failing_first: bool = False, max_verify_retries: int = 0,
               post_verify_verdict: str = "APPROVED", blocked_phase: str = ""):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        base = root / "projects"
        repo = base / "demo"
        repo.mkdir(parents=True)
        init_git_repo(repo)
        git(repo, "checkout", "-q", "-b", "work")

        obsidian = root / "vault"
        project = obsidian / "Proyectos" / "demo"
        project.mkdir(parents=True)
        (project / "meta-actual.md").write_text(
            "Añade calc.mul(a, b) y un test unittest.", encoding="utf-8"
        )
        (obsidian / "Memoria").mkdir(parents=True)
        (obsidian / "Memoria" / "reglas-codigo.md").write_text(
            "No toques nada fuera de la meta.", encoding="utf-8"
        )
        (obsidian / "Skills").mkdir(parents=True)
        (obsidian / "Skills" / "feature-nueva.md").write_text(
            "Implementa y prueba.", encoding="utf-8"
        )

        good_body = (
            "    open('calc.py', 'w').write('def mul(a, b):\\n"
            "    \"\"\"Multiplica.\"\"\"\\n    return a * b\\n')\n"
            "    os.makedirs('tests', exist_ok=True)\n"
            "    open('tests/test_calc.py', 'w').write(\n"
            "        'import unittest\\nfrom calc import mul\\n'\n"
            "        'class T(unittest.TestCase):\\n'\n"
            "        '    def test_mul(self):\\n'\n"
            "        '        self.assertEqual(mul(2, 3), 6)\\n')\n"
        )
        bad_body = (
            "    open('calc.py', 'w').write('def mul(a, b):\\n    return a + b\\n')\n"
            "    os.makedirs('tests', exist_ok=True)\n"
            "    open('tests/test_calc.py', 'w').write(\n"
            "        'import unittest\\nfrom calc import mul\\n'\n"
            "        'class T(unittest.TestCase):\\n'\n"
            "        '    def test_mul(self):\\n'\n"
            "        '        self.assertEqual(mul(2, 3), 6)\\n')\n"
        )
        build_body = bad_body if failing_first else good_body
        fix_body = good_body if failing_first else ""
        fix_emit = "    emit('Corregido.')\n" if not failing_first else ""
        blocked_exit = ""
        if blocked_phase:
            blocked_exit = (
                f"if {blocked_phase!r} in prompt:\n"
                f"    print('HARNESS_BLOCKED: falta credencial {self.FAKE_OPENAI_KEY}', "
                "flush=True)\n"
                "    sys.exit(7)\n"
            )

        script = root / "fake_agent.py"
        script.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "prompt = sys.stdin.read()\n"
            "def emit(text):\n"
            "    print(json.dumps({'type': 'text', 'part': {'text': text}}), flush=True)\n"
            f"{blocked_exit}"
            "if 'FASE 1' in prompt:\n"
            "    emit('Plan: crear calc.py y tests.')\n"
            "elif 'FASE 2' in prompt:\n"
            f"{build_body}"
            "    emit('Implementado.')\n"
            "elif 'FASE 3b' in prompt:\n"
            f"{good_body}"
            "    emit('Implementado.')\n"
            "elif 'FASE 3c' in prompt:\n"
            f"    emit(json.dumps({{'verdict': {post_verify_verdict!r}, 'summary': 'post', 'findings': []}}))\n"
            "elif 'FASE 3' in prompt:\n"
            f"    emit(json.dumps({{'verdict': {review_verdict!r}, 'summary': 'auto', 'findings': []}}))\n"
            "elif 'FASE 4b' in prompt:\n"
            f"{fix_body}"
            f"{fix_emit}"
            "else:\n"
            "    emit('ok')\n"
            "print(json.dumps({'type': 'step_finish', 'part': {'cost': 0.0, "
            "'tokens': {'input': 1, 'output': 1}}}), flush=True)\n",
            encoding="utf-8",
        )
        script.chmod(0o755)

        cfg = {
            "version": 2,
            "base_projects": str(base),
            "obsidian_harness_dir": str(obsidian),
            "default_preset": "eco",
            "default_mode": "standard",
            # El CLI falso no es OpenCode; el flag permite probar el flujo sin
            # simular permisos (en producción planner/reviewer exigen opencode).
            "allow_unrestricted_read_only_agents": True,
            "max_verify_retries": max_verify_retries,
            "max_review_rounds": max_review_rounds,
            "require_clean_tree": True,
            "trace_redaction": True,
            "terminal_title": False,
            "max_diff_chars": 60000,
            "max_file_bytes": 262144,
            "command_timeout": 60,
            "blocking_severities": ["high", "medium"],
            "ignore_dirs": [".git", "__pycache__"],
            "presets": {
                "base": {
                    "builder": {"cli": str(script), "args_template": [], "stdin_prompt": True},
                    "planner": {"cli": str(script), "args_template": [], "stdin_prompt": True},
                    "reviewer": {"cli": str(script), "args_template": [], "stdin_prompt": True},
                },
                "eco": {"extends": "base"},
            },
            "model_profiles": {},
            "repos": {
                "demo": {
                    "verify_commands": [
                        ["python3", "-m", "unittest", "discover", "-s", "tests", "-v"]
                    ],
                    "eval_commands": [],
                }
            },
            "blocked_patterns": ["rm -rf /"],
            "forbidden_diff_patterns": ["pdb.set_trace()"],
            "warn_diff_patterns": [],
            "test_weakening_patterns": ["pytest.mark.skip"],
            "high_risk_keywords": [],
        }
        return cfg, repo, obsidian, root

    def _args(self):
        import argparse

        return argparse.Namespace(
            repo="demo", skill="feature-nueva", preset="eco", mode="standard",
            meta=None, verify_cmd=[], worktree=None, allow_dirty=False,
            skip_review=False, force=False, dry_run=False, json=False, yes=True,
            model_builder=None, model_reviewer=None,
            agent_builder=None, agent_reviewer=None,
        )

    def _run_flow(self, cfg, root):
        original_runs = harness.RUNS_DIR
        original_lock = harness.LOCK_PATH
        harness.RUNS_DIR = root / "runs"
        harness.LOCK_PATH = harness.RUNS_DIR / ".lock"
        try:
            runner = harness.Harness(cfg, self._args())
            self.addCleanup(runner._heartbeat_stop.set)
            with self.assertRaises(SystemExit) as ctx:
                runner.run()
        finally:
            harness.RUNS_DIR = original_runs
            harness.LOCK_PATH = original_lock
        return runner, ctx.exception

    def test_end_to_end_success(self):
        cfg, repo, obsidian, root = self._setup()
        original_runs = harness.RUNS_DIR
        original_lock = harness.LOCK_PATH
        harness.RUNS_DIR = root / "runs"
        harness.LOCK_PATH = harness.RUNS_DIR / ".lock"
        try:
            runner = harness.Harness(cfg, self._args())
            self.addCleanup(runner._heartbeat_stop.set)
            with self.assertRaises(SystemExit) as ctx:
                runner.run()
        finally:
            harness.RUNS_DIR = original_runs
            harness.LOCK_PATH = original_lock

        self.assertEqual(ctx.exception.code, 0)
        self.assertEqual(runner.trace["outcome"], "success")
        self.assertTrue((repo / "calc.py").exists())
        self.assertTrue((repo / "tests" / "test_calc.py").exists())
        self.assertTrue((runner.trace.get("verdict") or {}).get("approved"))
        self.assertTrue((runner.trace.get("verification") or {}).get("ok"))
        self.assertTrue((root / "runs" / "index.jsonl").exists())
        self.assertTrue((obsidian / "Proyectos" / "demo" / "instintos.md").exists())
        note = obsidian / "Corridas" / "demo" / f"{runner.run_id}.md"
        self.assertTrue(note.exists())
        self.assertIn('outcome: "success"', note.read_text(encoding="utf-8"))
        live = json.loads((root / "runs" / "current.json").read_text(encoding="utf-8"))
        self.assertEqual(live["status"], "done")
        self.assertEqual(live["outcome"], "success")
        self.assertEqual(live["run_id"], runner.run_id)

    def test_review_gate_blocks(self):
        cfg, repo, obsidian, root = self._setup(review_verdict="CHANGES_REQUESTED")
        original_runs = harness.RUNS_DIR
        original_lock = harness.LOCK_PATH
        harness.RUNS_DIR = root / "runs"
        harness.LOCK_PATH = harness.RUNS_DIR / ".lock"
        try:
            runner = harness.Harness(cfg, self._args())
            self.addCleanup(runner._heartbeat_stop.set)
            with self.assertRaises(SystemExit) as ctx:
                runner.run()
        finally:
            harness.RUNS_DIR = original_runs
            harness.LOCK_PATH = original_lock

        self.assertEqual(ctx.exception.code, 2)
        self.assertEqual(runner.trace["outcome"], "failed_review")

    def test_initial_verify_success_skips_post_verify_review(self):
        cfg, repo, obsidian, root = self._setup(max_verify_retries=1)
        runner, exc = self._run_flow(cfg, root)

        self.assertEqual(exc.code, 0)
        self.assertEqual(runner.trace["outcome"], "success")
        self.assertNotIn("post_verify_review", runner.trace)
        self.assertNotIn("fixes", runner.trace["verification"])

    def test_post_verify_review_runs_after_changed_fix(self):
        cfg, repo, obsidian, root = self._setup(
            failing_first=True, max_verify_retries=1,
        )
        runner, exc = self._run_flow(cfg, root)

        self.assertEqual(exc.code, 0)
        self.assertEqual(runner.trace["outcome"], "success")
        fixes = runner.trace["verification"]["fixes"]
        self.assertEqual(len(fixes), 1)
        self.assertTrue(fixes[0]["changed"])
        self.assertNotEqual(fixes[0]["hash_before"], fixes[0]["hash_after"])
        post = runner.trace["post_verify_review"]
        self.assertTrue(post["approved"])
        self.assertEqual(post["diff_hash"], runner.trace["final_diff"]["hash"])
        phases = [step["phase"] for step in runner.trace["steps"]]
        self.assertIn("post_verify_review", phases)
        self.assertEqual(phases.count("post_verify_review"), 1)

    def test_post_verify_review_rejection_fails_closed(self):
        cfg, repo, obsidian, root = self._setup(
            failing_first=True, max_verify_retries=1,
            post_verify_verdict="CHANGES_REQUESTED",
        )
        runner, exc = self._run_flow(cfg, root)

        self.assertEqual(exc.code, 2)
        self.assertEqual(runner.trace["outcome"], "failed_post_verify_review")
        self.assertFalse(runner.trace["post_verify_review"]["approved"])
        self.assertTrue(runner.trace["verification"]["ok"])

    def test_harness_blocked_aborts_with_clear_error(self):
        cfg, repo, obsidian, root = self._setup(blocked_phase="FASE 2")

        runner, exc = self._run_flow(cfg, root)

        self.assertEqual(exc.code, 4)
        self.assertEqual(runner.trace["outcome"], "failed_blocked")
        self.assertEqual(runner.trace["steps"][-1]["phase"], "build")
        self.assertEqual(runner.trace["blocked"]["phase"], "build")
        self.assertEqual(runner.trace["blocked"]["role"], "builder")
        self.assertIn("credencial", runner.trace["blocked"]["reason"])
        self.assertIn("[REDACTED:openai_key]", runner.trace["blocked"]["reason"])
        self.assertNotIn(self.FAKE_OPENAI_KEY, runner.trace["blocked"]["reason"])
        self.assertFalse((repo / "calc.py").exists())


class PhaseBudgetAndPromptTests(unittest.TestCase):
    def _runner(self):
        import argparse

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        cfg = {
            "base_projects": str(root / "projects"),
            "obsidian_harness_dir": str(root / "vault"),
            "default_preset": "eco",
            "default_mode": "standard",
            "command_timeout": 99,
            "max_review_rounds": 2,
            "max_verify_retries": 3,
            "terminal_title": False,
            "presets": {
                "base": {
                    "builder": {"cli": "opencode", "timeout": 120},
                    "planner": {"cli": "opencode", "timeout": 300},
                    "reviewer": {"cli": "opencode", "timeout": 420},
                },
                "eco": {"extends": "base"},
            },
            "model_profiles": {},
            "repos": {},
        }
        args = argparse.Namespace(
            repo="demo", preset="eco", mode="standard", skill="feature-nueva",
            verify_cmd=[], json=False, repo_path=None, repo_name=None,
        )
        runner = harness.Harness(cfg, args)
        runner.context = harness.Context(
            rules="reglas", skill="skill", instincts="",
            meta="meta", meta_source="test", high_risk=False,
        )
        return runner

    def test_phase_budget_reports_timeout_attempt_and_limits(self):
        runner = self._runner()

        budget = runner._phase_budget("builder", "fix_2", 2, 4)

        self.assertIn("PRESUPUESTO DE FASE", budget)
        self.assertIn("Timeout del rol: 120s", budget)
        self.assertIn("Intento: 2/4", budget)
        self.assertIn("rondas de revisión: 2", budget)
        self.assertIn("reintentos de verificación: 3", budget)

    def test_budget_is_injected_into_every_agent_prompt(self):
        runner = self._runner()
        plan = "plan"
        diff = harness.DiffSnapshot(text="diff", hash="h", files=["a.py"])
        verdict = harness.Verdict(False, "cambios", [], "", True)

        prompts = [
            runner.plan_prompt(),
            runner.build_prompt(plan),
            runner.review_prompt(plan, diff, attempt=2, limit=3),
            runner.refine_prompt(verdict, attempt=1, limit=2),
            runner.fix_prompt("fallo", [], attempt=2, limit=4),
        ]

        for prompt in prompts:
            self.assertIn("PRESUPUESTO DE FASE", prompt)
            self.assertIn("Timeout del rol:", prompt)
            self.assertIn("Intento:", prompt)

    def test_plan_prompt_is_goal_oriented_without_rigid_checklist(self):
        runner = self._runner().plan_prompt().lower()

        for expected in ("objetivo", "enfoque", "riesgos", "criterios verificables"):
            self.assertIn(expected, runner)
        self.assertNotIn("1) archivos a tocar", runner)
        self.assertNotIn("2) enfoque técnico", runner)

    def test_build_and_refine_do_not_repeat_local_verification(self):
        runner = self._runner()
        verdict = harness.Verdict(False, "cambios", [], "", True)

        build = runner.build_prompt("plan").lower()
        refine = runner.refine_prompt(verdict).lower()

        self.assertIn("verificación determinista", build)
        self.assertIn("harness", build)
        self.assertNotIn("ejecuta la verificación local", build)
        self.assertIn("verificación determinista", refine)
        self.assertNotIn("vuelve a ejecutar la verificación local", refine)

    def test_prompts_push_decidable_work_into_gates(self):
        runner = self._runner()
        diff = harness.DiffSnapshot(text="diff", hash="h", files=["a.py"])

        self.assertIn("gate", runner.plan_prompt().lower())
        self.assertIn("gate", runner.build_prompt("plan").lower())
        review = runner.review_prompt("plan", diff).lower()
        self.assertIn("criterio decidible", review)
        self.assertIn("gate", review)
        self.assertIn("gates deterministas", runner._preamble().lower())


class HarnessBlockedParserTests(unittest.TestCase):
    def test_extracts_reason_from_line_start(self):
        text = "No puedo continuar.\nHARNESS_BLOCKED:   sin acceso a la red   \n"

        self.assertEqual(
            harness.extract_harness_blocked(text),
            "sin acceso a la red",
        )

    def test_empty_reason_still_blocks(self):
        reason = harness.extract_harness_blocked("HARNESS_BLOCKED:\n")

        self.assertTrue(reason)
        self.assertIn("no especificado", reason)

    def test_marker_inside_prose_or_inline_code_is_ignored(self):
        self.assertIsNone(
            harness.extract_harness_blocked("Ejemplo: HARNESS_BLOCKED: falta red")
        )
        self.assertIsNone(
            harness.extract_harness_blocked("Uso `HARNESS_BLOCKED: falta red` en el prompt")
        )

    def test_plain_text_without_marker_is_none(self):
        self.assertIsNone(harness.extract_harness_blocked("todo correcto"))


class WorktreeTests(unittest.TestCase):
    def _setup(self):
        import argparse

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        base = root / "projects"
        repo = base / "demo"
        repo.mkdir(parents=True)
        init_git_repo(repo)
        git(repo, "checkout", "-q", "-b", "work")

        cfg = {
            "base_projects": str(base),
            "obsidian_harness_dir": str(root / "vault"),
            "default_preset": "eco",
            "default_mode": "standard",
            "presets": {
                "base": {"builder": {"cli": "opencode"}},
                "eco": {"extends": "base"},
            },
            "model_profiles": {},
            "repos": {"demo": {"verify_commands": [["python3", "-c", "pass"]]}},
        }

        def args(**extra):
            values = dict(
                repo="demo", preset="eco", mode="standard", skill="feature-nueva",
                verify_cmd=[], json=False, worktree="wt", worktree_backend="git",
            )
            values.update(extra)
            return argparse.Namespace(**values)

        return root, base, repo, cfg, args

    def test_creates_isolated_worktree_and_switches_repo_path(self):
        root, base, repo, cfg, args = self._setup()
        runner = harness.Harness(cfg, args())
        runner._create_worktree()

        wt = (base / ".worktrees" / "demo-wt").resolve()
        self.assertTrue((wt / "README.md").exists())
        self.assertEqual(runner.repo_path.resolve(), wt)
        self.assertEqual(git(wt, "branch", "--show-current").stdout.strip(),
                         "harness/demo-wt")
        self.assertEqual(runner.trace["worktree"]["branch"], "harness/demo-wt")
        self.assertEqual(runner.trace["worktree"]["backend"], "git")

    def test_backend_selection(self):
        self.assertEqual(harness.select_worktree_backend("auto", True), "orca")
        self.assertEqual(harness.select_worktree_backend("auto", False), "git")
        self.assertEqual(harness.select_worktree_backend("git", True), "git")
        self.assertEqual(harness.select_worktree_backend("orca", False), "orca")
        self.assertEqual(harness.select_worktree_backend(None, False), "git")

    def test_orca_backend_builds_command_and_switches_path(self):
        root, base, repo, cfg, args = self._setup()
        target = root / "orca" / "workspaces" / "demo" / "wt"
        target.mkdir(parents=True)
        payload = {
            "ok": True,
            "result": {"worktree": {"path": str(target), "id": "demo::target"}},
        }
        calls = []

        def fake_run(cmd, cwd, **kwargs):
            calls.append(list(cmd))
            return harness.ProcessResult(True, json.dumps(payload), "", 0.05)

        orig_run, orig_orca, orig_head = (
            harness.run_process, harness.orca_command, harness.git_head
        )
        harness.run_process = fake_run
        harness.orca_command = lambda: "orca"
        harness.git_head = lambda path: "abc123"
        try:
            runner = harness.Harness(cfg, args(worktree_backend="orca"))
            self.assertTrue(runner._create_orca_worktree(strict=True))
        finally:
            harness.run_process = orig_run
            harness.orca_command = orig_orca
            harness.git_head = orig_head

        cmd = calls[0]
        self.assertEqual(cmd[:3], ["orca", "worktree", "create"])
        self.assertIn(f"path:{repo.resolve()}", cmd)
        self.assertIn("--no-parent", cmd)
        self.assertEqual(cmd[cmd.index("--setup") + 1], "skip")
        self.assertEqual(cmd[cmd.index("--branch") + 1], "harness/demo-wt")
        self.assertEqual(cmd[cmd.index("--base-branch") + 1], "abc123")
        self.assertEqual(runner.repo_path, target.resolve())
        self.assertEqual(runner.trace["worktree"]["backend"], "orca")
        self.assertEqual(runner.trace["worktree"]["id"], "demo::target")

    def test_orca_backend_reports_repo_not_registered(self):
        root, base, repo, cfg, args = self._setup()
        payload = {"ok": False, "error": {"message": "repo_not_found"}}

        def fake_run(cmd, cwd, **kwargs):
            return harness.ProcessResult(False, json.dumps(payload), "", 0.05)

        orig_run, orig_orca, orig_head = (
            harness.run_process, harness.orca_command, harness.git_head
        )
        harness.run_process = fake_run
        harness.orca_command = lambda: "orca"
        harness.git_head = lambda path: "abc123"
        try:
            runner = harness.Harness(cfg, args(worktree_backend="orca"))
            with self.assertRaises(SystemExit) as ctx:
                runner._create_orca_worktree(strict=True)
        finally:
            harness.run_process = orig_run
            harness.orca_command = orig_orca
            harness.git_head = orig_head

        self.assertIn("no está registrado", str(ctx.exception))

    def test_repo_path_uses_orca_layout_name_for_memory(self):
        root, base, repo, cfg, args = self._setup()
        path = root / "orca" / "workspaces" / "demo" / "fix-login"
        path.mkdir(parents=True)
        runner = harness.Harness(
            cfg, args(repo=None, repo_path=str(path), worktree=None,
                      worktree_backend="git"),
        )
        self.assertEqual(runner.repo_name, "demo")
        self.assertEqual(runner.repo_path, path.resolve())
        self.assertEqual(runner.memory.proyecto.name, "demo")
        self.assertEqual(runner.verify_commands, [["python3", "-c", "pass"]])

    def test_default_repo_name_plain_folder(self):
        self.assertEqual(harness.default_repo_name(Path("/tmp/checkout")), "checkout")

    def test_parser_allows_repo_path_without_repo(self):
        parser = harness.build_parser()
        args = parser.parse_args(["run", "--repo-path", "/tmp/checkout", "--skill", "bugfix"])
        self.assertIsNone(args.repo)
        self.assertEqual(args.repo_path, "/tmp/checkout")
        self.assertEqual(args.worktree_backend, "auto")


class ProcessTests(unittest.TestCase):
    def test_captures_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = harness.run_process(
                [sys.executable, "-c", "print('ok')"], Path(tmp), timeout=10
            )
            self.assertTrue(result.ok)
            self.assertEqual(result.stdout.strip(), "ok")

    def test_timeout_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = harness.run_process(
                [sys.executable, "-c", "import time; time.sleep(5)"],
                Path(tmp),
                timeout=1,
            )
            self.assertFalse(result.ok)
            self.assertTrue(result.timed_out)

    def test_missing_binary(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = harness.run_process(["definitely-not-a-binary-xyz"], Path(tmp), timeout=5)
            self.assertFalse(result.ok)
            self.assertEqual(result.returncode, 127)

    def test_pwd_matches_cwd(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = harness.run_process(
                [sys.executable, "-c", "import os; print(os.environ.get('PWD'))"],
                Path(tmp),
                timeout=10,
            )
            self.assertTrue(result.ok)
            self.assertEqual(result.stdout.strip(), str(Path(tmp).resolve()))


class UtilityTests(unittest.TestCase):
    def test_truncate(self):
        self.assertEqual(harness.truncate("abc", 10), "abc")
        out = harness.truncate("a" * 20, 5)
        self.assertTrue(out.startswith("aaaaa"))
        self.assertIn("truncado", out)

    def test_sha256_stable(self):
        self.assertEqual(harness.sha256_text("x"), harness.sha256_text("x"))
        self.assertNotEqual(harness.sha256_text("x"), harness.sha256_text("y"))


if __name__ == "__main__":
    unittest.main()
