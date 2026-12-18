import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from src.config import (ENGINE_ROOT, load_config, load_project, matches, parse_tasks,
                        read_design, validate_tasks)


class ConfigTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.engine = self.base / "engine"
        self.workspace = self.base / "demo"
        self.workspace.mkdir()
        (self.engine / "projects").mkdir(parents=True)
        self.template = (ENGINE_ROOT / "projects/demo.example.toml").read_text(encoding="utf-8")
        self.register("demo", self.workspace)
        self.project = load_project("demo", self.engine)
        self.sample = json.loads((ENGINE_ROOT / "examples/demo.json").read_bytes())

    def register(self, name, path):
        text = self.template.replace('"demo"', json.dumps(name))
        text = text.replace("/path/to/demo", path.as_posix())
        (self.engine / f"projects/{name}.toml").write_text(text, encoding="utf-8")

    def test_examples_and_schema(self):
        schema = json.loads((ENGINE_ROOT / "schema/tasks.v1.schema.json").read_bytes())
        self.assertFalse(schema["additionalProperties"])
        for path in (ENGINE_ROOT / "examples").glob("*.json"):
            project, plan = validate_tasks(path, self.engine)
            self.assertEqual(plan.project, project.name)
            self.assertEqual(plan.tasks[0].test_suite, "unit")
        source = (ENGINE_ROOT / "config.toml").read_text(encoding="utf-8")
        (self.engine / "config.toml").write_text(source, encoding="utf-8")
        self.assertEqual(load_config(self.engine)["roles"]["review"]["runner"], "gui_manual")

    def test_order_and_contract(self):
        first = self.sample["tasks"][0]
        self.sample["tasks"] = [dict(first, id="T9"), dict(first, id="T2")]
        plan = parse_tasks(self.sample, self.project)
        self.assertEqual([t.id for t in plan.tasks], ["T9", "T2"])
        self.sample["tasks"][1]["id"] = "T9"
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
        self.assertEqual(load_project("second", self.engine).workspace, other)
        self.assertEqual(self.project.workspace, self.workspace)
        with self.assertRaises(ValueError):
            load_project("../second", self.engine)
        self.register("nested", self.engine / "projects")
        with self.assertRaises(ValueError):
            load_project("nested", self.engine)
        source = (ENGINE_ROOT / "config.toml").read_text(encoding="utf-8")
        for replacement in ['model = "bad & value"', 'model = "-wrong"']:
            (self.engine / "config.toml").write_text(source.replace('model = ""', replacement),
                                                      encoding="utf-8")
            with self.assertRaises(ValueError):
                load_config(self.engine)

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
            load_config(self.engine)

    def test_local_config_override_and_validation(self):
        source = (ENGINE_ROOT / "config.toml").read_text(encoding="utf-8")
        (self.engine / "config.toml").write_text(source, encoding="utf-8")
        (self.engine / "config.local.toml").write_text("""
[runners.codex_cli]
cmd = ["codex", "exec", "--ignore-user-config", "-c", "approval_policy=never", "{model_args}", "{step_args}", "-o", "{final_file}", "-"]

[roles.review]
runner = "codex_cli"
model = "custom-model"

[profiles.local_mix]
implement = {runner = "gui_manual", model = ""}
review = {runner = "codex_cli", model = "custom-model"}
""", encoding="utf-8")
        cfg = load_config(self.engine)
        self.assertNotIn("windows.sandbox=mxc", cfg["runners"]["codex_cli"]["cmd"])
        self.assertEqual(cfg["runners"]["codex_cli"]["output_mode"], "final_file")
        self.assertEqual(cfg["roles"]["review"]["runner"], "codex_cli")
        self.assertEqual(cfg["roles"]["review"]["timeout_sec"], 900)
        self.assertIn("local_mix", cfg["profiles"])

        (self.engine / "config.local.toml").write_text(
            '[roles.review]\nmodel = "bad & model"\n', encoding="utf-8")
        with self.assertRaises(ValueError):
            load_config(self.engine)

        (self.engine / "config.local.toml").unlink()
        (self.engine / "config.local.toml").mkdir()
        with self.assertRaises(ValueError):
            load_config(self.engine)

    def test_runner_prompt_max_bytes_validation(self):
        source = (ENGINE_ROOT / "config.toml").read_text(encoding="utf-8")
        (self.engine / "config.toml").write_text(source, encoding="utf-8")
        cfg = load_config(self.engine)
        self.assertEqual(cfg["runners"]["agy_cli"]["prompt_max_bytes"], 180000)
        self.assertNotIn("prompt_max_bytes", cfg["runners"]["codex_cli"])
        for bad in ("prompt_max_bytes = 0", 'prompt_max_bytes = "180000"', "prompt_max_bytes = true"):
            (self.engine / "config.local.toml").write_text(
                f"[runners.agy_cli]\n{bad}\n", encoding="utf-8")
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                load_config(self.engine)
