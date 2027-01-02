import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.config import (DEFAULT_HOME, ENGINE_ROOT, load_config, load_project, matches,
                        parse_tasks, read_design, resolve_home, validate_tasks)


class ConfigTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.engine = self.base / "engine"
        self.home = self.base / "home"
        self.workspace = self.base / "workspace"
        self.engine.mkdir()
        (self.home / "projects").mkdir(parents=True)
        self.workspace.mkdir()
        self.template = (ENGINE_ROOT / "projects/demo.example.toml").read_text(encoding="utf-8")
        self.register("demo", self.workspace)
        self.project = load_project("demo", self.engine, home=self.home)
        self.sample = json.loads((ENGINE_ROOT / "examples/demo.json").read_bytes())

    def register(self, name, path):
        text = self.template.replace('"demo"', json.dumps(name))
        text = text.replace("/path/to/demo", path.as_posix())
        (self.home / f"projects/{name}.toml").write_text(text, encoding="utf-8")

    def test_design_rejects_sensitive_names_before_reading(self):
        for name in ("docs/.ENV.dev", "credentials-demo.txt", "demo.PEM", "demo.key", "demo.p12", "demo.pfx"):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "敏感"):
                read_design(self.workspace, name)
        (self.workspace / ".env.example").write_bytes(b"example")
        self.assertEqual(read_design(self.workspace, ".env.example"), b"example")

    def test_examples_and_schema(self):
        schema = json.loads((ENGINE_ROOT / "schema/tasks.v1.schema.json").read_bytes())
        self.assertFalse(schema["additionalProperties"])
        for path in (ENGINE_ROOT / "examples").glob("*.json"):
            project, plan = validate_tasks(path, self.engine, home=self.home)
            self.assertEqual(plan.project, project.name)
            self.assertEqual(plan.tasks[0].test_suite, "unit")
        source = (ENGINE_ROOT / "config.toml").read_text(encoding="utf-8")
        (self.engine / "config.toml").write_text(source, encoding="utf-8")
        self.assertEqual(load_config(self.engine, home=self.home)["roles"]["review"]["runner"], "gui_manual")

    def test_resolve_home_default_and_explicit(self):
        self.assertEqual(DEFAULT_HOME, Path.home() / ".agent-workbench")
        fake_user = self.base / "fake_user"
        with patch.object(Path, "home", return_value=fake_user):
            self.assertEqual(resolve_home(), (fake_user / ".agent-workbench").resolve())
        self.assertEqual(resolve_home(self.home), self.home.resolve())

    def test_order_and_contract(self):
        first = self.sample["tasks"][0]
        self.sample["tasks"] = [dict(first, id="T3"), dict(first, id="T2")]
        plan = parse_tasks(self.sample, self.project)
        self.assertEqual([t.id for t in plan.tasks], ["T3", "T2"])
        self.sample["tasks"][1]["id"] = "T3"
        with self.assertRaises(ValueError):
            parse_tasks(self.sample, self.project)

    def test_invalid_inputs(self):
        t = self.sample["tasks"][0]
        bad = [dict(id=value) for value in ["T0", "R1", "T01", "T2\n", "../T1"]]
        bad += [dict(test_suite="other"), dict(acceptance=[]), dict(test_args="-v"),
                dict(goal=" "), dict(extra=True), dict(allowed_files=[])]
        bad += [dict(allowed_files=[x]) for x in
                ["C:/file", "/path", r"\\remote\share", "a/../b", "a//b", ".git/index"]]
        bad += [dict(test_args=[x]) for x in
                ["../module", "-x&dir", "C:/path", "--dest=../tmp", "//host/path", "bad name"]]
        for fields in bad:
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                parse_tasks(dict(self.sample, tasks=[dict(t, **fields)]), self.project)
        for fields in [dict(tasks=[]), dict(project="../outside"), dict(schema_version=1),
                       dict(design_doc="../design"), dict(new_key=[])]:
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                parse_tasks(dict(self.sample, **fields), self.project)

    def test_glob_semantics(self):
        for pattern, path, expected in [
            ("a/", "abc/item", False), ("a/", "a/item", True),
            ("a/*.py", "a/b/c.py", False), ("a/**/*.py", "a/b/c.py", True),
            ("**/*.py", "main.py", True), ("x[1].py", "x1.py", False),
            ("a/**/*.py", "a/file.py", True), ("a/dir*/", "a/dir2/x", True),
        ]:
            self.assertEqual(matches(pattern, path), expected)

    def test_independent_roots_and_config_validation(self):
        other = self.base / "other"
        other.mkdir()
        self.register("second", other)
        self.assertEqual(load_project("second", self.engine, home=self.home).workspace, other)
        self.assertEqual(self.project.workspace, self.workspace)
        with self.assertRaises(ValueError):
            load_project("../second", self.engine, home=self.home)
        nested = self.engine / "nested"
        nested.mkdir()
        self.register("nested", nested)
        with self.assertRaises(ValueError):
            load_project("nested", self.engine, home=self.home)
        home_nested = self.home / "nested_ws"
        home_nested.mkdir()
        self.register("home_nested", home_nested)
        with self.assertRaisesRegex(ValueError, "数据目录"):
            load_project("home_nested", self.engine, home=self.home)
        embedded_home = other / ".agent-workbench"
        (embedded_home / "projects").mkdir(parents=True)
        text = self.template.replace('"demo"', '"embedded"').replace("/path/to/demo", other.as_posix())
        (embedded_home / "projects/embedded.toml").write_text(text, encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "数据目录"):
            load_project("embedded", self.engine, home=embedded_home)
        source = (ENGINE_ROOT / "config.toml").read_text(encoding="utf-8")
        for replacement in ['model = "bad & value"', 'model = "-wrong"']:
            (self.engine / "config.toml").write_text(source.replace('model = ""', replacement),
                                                      encoding="utf-8")
            with self.assertRaises(ValueError):
                load_config(self.engine, home=self.home)

    def test_design_link_cannot_escape(self):
        external = self.base / "external"
        external.mkdir()
        (external / "design.md").write_bytes(b"outside")
        link = self.workspace / "docs"
        if os.name == "nt":
            subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(external)],
                           check=True, stdout=subprocess.DEVNULL)
        else:
            link.symlink_to(external, target_is_directory=True)
        with self.assertRaises(ValueError):
            read_design(self.workspace, "docs/design.md")

    def test_bad_template_even_when_not_selected(self):
        source = (ENGINE_ROOT / "config.toml").read_text(encoding="utf-8")
        (self.engine / "config.toml").write_text(
            source.replace('["-m", "{model}"]', '["-m", "{model}", "{unknown}"]'), encoding="utf-8")
        with self.assertRaises(ValueError):
            load_config(self.engine, home=self.home)

    def test_local_config_override_and_validation(self):
        source = (ENGINE_ROOT / "config.toml").read_text(encoding="utf-8")
        (self.engine / "config.toml").write_text(source, encoding="utf-8")
        (self.home / "config.local.toml").write_text("""
[runners.codex_cli]
cmd = ["codex", "exec", "--ignore-user-config", "-c", "approval_policy=never", "{model_args}", "{step_args}", "-o", "{final_file}", "-"]

[roles.review]
runner = "codex_cli"
model = "custom-model"

[profiles.local_mix]
implement = {runner = "gui_manual", model = ""}
review = {runner = "codex_cli", model = "custom-model"}
""", encoding="utf-8")
        cfg = load_config(self.engine, home=self.home)
        self.assertNotIn("windows.sandbox=mxc", cfg["runners"]["codex_cli"]["cmd"])
        self.assertEqual(cfg["runners"]["codex_cli"]["output_mode"], "final_file")
        self.assertEqual(cfg["roles"]["review"]["runner"], "codex_cli")
        self.assertEqual(cfg["roles"]["review"]["timeout_sec"], 900)
        self.assertIn("local_mix", cfg["profiles"])

        (self.home / "config.local.toml").write_text(
            '[roles.review]\nmodel = "bad & model"\n', encoding="utf-8")
        with self.assertRaises(ValueError):
            load_config(self.engine, home=self.home)

        (self.home / "config.local.toml").unlink()
        (self.home / "config.local.toml").mkdir()
        with self.assertRaises(ValueError):
            load_config(self.engine, home=self.home)

    def test_runner_prompt_max_bytes_validation(self):
        source = (ENGINE_ROOT / "config.toml").read_text(encoding="utf-8")
        (self.engine / "config.toml").write_text(source, encoding="utf-8")
        cfg = load_config(self.engine, home=self.home)
        self.assertEqual(cfg["runners"]["agy_cli"]["prompt_max_bytes"], 180000)
        self.assertNotIn("prompt_max_bytes", cfg["runners"]["codex_cli"])
        for bad in ("prompt_max_bytes = 0", 'prompt_max_bytes = "180000"', "prompt_max_bytes = true"):
            (self.home / "config.local.toml").write_text(
                f"[runners.agy_cli]\n{bad}\n", encoding="utf-8")
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                load_config(self.engine, home=self.home)

    def test_result_file_validation(self):
        base_allowed = list(self.sample["tasks"][0]["allowed_files"])
        t = dict(self.sample["tasks"][0], allowed_files=[*base_allowed, "out/result.json"])
        plan = parse_tasks(dict(self.sample, result_file="out/result.json", tasks=[t]), self.project)
        self.assertEqual(plan.result_file, "out/result.json")

        # 仅通配匹配 allowed_files 不满足逐字声明要求
        wildcard_task = dict(self.sample["tasks"][0], allowed_files=[*base_allowed, "out/*.json"])
        with self.assertRaises(ValueError):
            parse_tasks(dict(self.sample, result_file="out/result.json", tasks=[wildcard_task]), self.project)

        bad_paths = [
            "",
            " out/result.json",
            "out/result.json ",
            "out/result.txt",
            ".json",
            "out/.json",
            "/out/result.json",
            "out/result.json/",
            "out//result.json",
            r"out\result.json",
            "C:/out/result.json",
            "../result.json",
            "out/../result.json",
            "out/./result.json",
            "out/*.json",
            "out/res?.json",
            "out/res[1].json",
            ".git/result.json",
            ".env.json",
            ".env.local.json",
            ".env/result.json",
            "credentials.json",
            "config/credentials_dev.json",
            "credentials/result.json",
            "secrets.json",
            "secret_keys.json",
            "secrets/output.json",
        ]
        for bad in bad_paths:
            with self.subTest(result_file=bad), self.assertRaises(ValueError):
                t_bad = dict(self.sample["tasks"][0], allowed_files=[bad])
                parse_tasks(dict(self.sample, result_file=bad, tasks=[t_bad]), self.project)

    def test_plan_skill_contract_and_schema_coverage(self):
        schema = json.loads((ENGINE_ROOT / "schema/tasks.v1.schema.json").read_bytes())
        top_props = set(schema["properties"].keys())
        task_props = set(schema["properties"]["tasks"]["items"]["properties"].keys())
        all_schema_fields = top_props | task_props

        guide = (ENGINE_ROOT / "prompts/plan_skill.md").read_text(encoding="utf-8")
        for field in ("allowed_files", "regression_tests", "design_doc", "result_file"):
            self.assertIn(field, all_schema_fields)
            self.assertIn(field, guide)

        skill_shell = (ENGINE_ROOT / "skill/plan-orchestrator/SKILL.md").read_text(encoding="utf-8")
        self.assertIn("wb skill", skill_shell)
        self.assertIn("wb schema", skill_shell)
