"""Tests for bin/review, with real git repositories and a fake GitHub API."""

import importlib.machinery
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parent.parent


def load(name):
    loader = importlib.machinery.SourceFileLoader(name, str(ROOT / "bin" / name))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    sys.modules[name] = module  # as check.yml does: @dataclass needs it on Python 3.12
    loader.exec_module(module)
    return module


deploy = load("deploy")
review = load("review")

CONFIG = review.load_config(json.dumps({
    "version": 1, "mergers": ["owner", "merge[bot]"],
    "apps": {"app": {"sensitive": ["gateway/", "*Containerfile"]}}}))

TESTS = """import { it } from "vitest";
it("a", () => {});
it("b", () => {});
test("c", () => {});
"""
PY_TESTS = "import unittest\nclass T(unittest.TestCase):\n    def test_a(self): pass\n    def test_b(self): pass\n"
LOCK = {"name": "app", "lockfileVersion": 3, "packages": {
    "": {"name": "app"},
    "node_modules/left-pad": {"version": "1.3.0", "resolved": "https://registry.npmjs.org/left-pad/-/left-pad-1.3.0.tgz"},
}}


class Repo:
    def __init__(self, tmp: Path):
        self.dir = tmp / "work"
        self.dir.mkdir()
        self.git("init", "-q", "-b", "main")
        self.bare = tmp / "bare.git"

    def git(self, *args):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false",
                               "-C", str(self.dir), *args], check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, files: dict, message="change", remove=()) -> str:
        for path, text in files.items():
            p = self.dir / path
            p.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(text, bytes):
                p.write_bytes(text)
            else:
                p.write_text(text)
        for path in remove:
            self.git("rm", "-q", path)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD")

    def mv(self, a, b) -> str:
        self.git("mv", a, b)
        self.git("commit", "-q", "-m", "move")
        return self.git("rev-parse", "HEAD")


class Fake:
    """GitHub: every commit came through PR 1, merged by `by`, unless told otherwise."""

    def __init__(self, by="owner"):
        self.by, self.no_pr, self.error = by, set(), False

    def __call__(self, path):
        if self.error:
            raise review.ReviewError("GitHub is down")
        if path.endswith("/pulls"):
            sha = path.split("/")[-2]
            return [] if sha in self.no_pr else [{"number": 1, "merged_at": "x", "base": {"ref": "main"}}]
        return {"merged_by": {"login": self.by}}


class Review(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Repo(Path(self.tmp.name))
        self.base = self.repo.commit({
            "test/a.test.ts": TESTS, "tests/test_x.py": PY_TESTS, "src/app.ts": "export const a = 1;\n",
            "package.json": json.dumps({"scripts": {"test": "vitest"}}), "package-lock.json": json.dumps(LOCK),
            "src/links.ts": "const docs = 'https://docs.example.org/x';\n", "gateway/g.py": "x = 1\n"})
        self.api = Fake()

    def tearDown(self):
        self.tmp.cleanup()

    def run_review(self, new):
        return review.review_app("app", self.base, new, self.repo.dir, CONFIG, deploy.git, self.api)

    def test_an_ordinary_change_passes(self):
        new = self.repo.commit({"src/app.ts": "export const a = 2;\n",
                                "test/a.test.ts": TESTS + 'it("d", () => {});\n'})
        r = self.run_review(new)
        self.assertEqual((r.fails, r.sensitive, r.notes), ([], [], []))
        self.assertIn("No rule failed.", r.markdown())

    def test_nothing_to_review(self):
        self.assertEqual(self.run_review(self.base).fails, [])

    def test_provenance(self):
        new = self.repo.commit({"src/app.ts": "export const a = 2;\n"})
        self.assertEqual(self.run_review(new).fails, [])
        self.api.by = "merge[bot]"
        self.assertEqual(self.run_review(new).fails, [])
        self.api.by = "stranger"
        self.assertIn("merged by stranger", self.run_review(new).fails[0])
        self.api.by, self.api.no_pr = "owner", {new}
        self.assertIn("didn't come through a merged pull request", self.run_review(new).fails[0])
        self.api.no_pr, self.api.error = set(), True
        self.assertIn("couldn't check", self.run_review(new).fails[0])

    def test_deleted_or_fewer_tests_fail(self):
        gone = self.repo.commit({}, remove=["tests/test_x.py"])
        fails = self.run_review(gone).fails
        self.assertTrue(any("tests/test_x.py` was deleted, with 2 tests" in f for f in fails), fails)
        self.assertTrue(any("fewer tests: 5 before, 3 after" in f for f in fails), fails)

    def test_fewer_tests_in_one_file_fail(self):
        new = self.repo.commit({"test/a.test.ts": 'it("a", () => {});\n'})
        self.assertEqual(self.run_review(new).fails, ["fewer tests: 5 before, 3 after"])

    def test_moved_tests_pass(self):
        new = self.repo.mv("tests/test_x.py", "tests/test_y.py")
        self.assertEqual(self.run_review(new).fails, [])

    def test_skipped_or_focused_tests_fail(self):
        for line in ('it.skip("e", () => {});', 'it.only("e", () => {});', 'xit("e", () => {});',
                     'describe.skip("x", () => {});'):
            with self.subTest(line):
                self.tearDown()
                self.setUp()
                new = self.repo.commit({"test/a.test.ts": TESTS + line + "\n"})
                self.assertTrue(any("skips or focuses" in f for f in self.run_review(new).fails), line)
        for text in (PY_TESTS + "    @unittest.skip('later')\n    def test_c(self): pass\n",
                     PY_TESTS + "    def test_c(self):\n        self.skipTest('no')\n"):
            self.tearDown()
            self.setUp()
            new = self.repo.commit({"tests/test_x.py": text})
            self.assertTrue(any("skips or focuses" in f for f in self.run_review(new).fails), text)

    def test_ordinary_test_code_doesnt_look_skipped(self):
        new = self.repo.commit({"test/a.test.ts": TESTS + 'it("d", () => { expect(button.disabled).toBe(true); });\n'})
        self.assertEqual(self.run_review(new).fails, [])

    def test_swift_tests_are_counted(self):
        self.assertEqual(review.count_tests("@Test func a() {}\n  @Test(\"b\") func b() {}\nfunc test_c() {}\n",
                                            "mac-agent/Tests/X/YTests.swift"), 3)

    def test_install_scripts_and_odd_sources_fail(self):
        lock = json.loads(json.dumps(LOCK))
        lock["packages"]["node_modules/evil"] = {"version": "1.0.0", "hasInstallScript": True,
                                                 "resolved": "https://registry.npmjs.org/evil/-/evil-1.0.0.tgz"}
        lock["packages"]["node_modules/from-git"] = {"version": "1.0.0", "resolved": "git+ssh://git@github.com/x/y.git#abc"}
        lock["packages"]["node_modules/ok"] = {"version": "2.0.0", "resolved": "https://registry.npmjs.org/ok/-/ok-2.0.0.tgz"}
        lock["packages"]["node_modules/left-pad"]["version"] = "1.3.1"
        pkg = {"scripts": {"test": "vitest run", "postinstall": "node x.js"}}
        new = self.repo.commit({"package-lock.json": json.dumps(lock), "package.json": json.dumps(pkg)})
        r = self.run_review(new)
        self.assertEqual(sorted(r.fails), sorted([
            "`package-lock.json`: evil@1.0.0 runs an install script",
            "`package-lock.json`: from-git doesn't come from the npm registry (git+ssh://git@github.com/x/y.git#abc)",
            "`package.json` sets the `postinstall` script: `node x.js`"]))
        notes = "\n".join(r.notes)
        self.assertIn("new packages: evil@1.0.0, from-git@1.0.0, ok@2.0.0", notes)
        self.assertIn("updated: left-pad 1.3.0 → 1.3.1", notes)
        self.assertIn("changes scripts: test", notes)

    def test_sensitive_paths_are_listed_first_and_dont_fail(self):
        new = self.repo.commit({"gateway/g.py": "x = 2\n", "control/Containerfile": "FROM x\n"})
        r = self.run_review(new)
        self.assertEqual(r.fails, [])
        self.assertEqual(r.sensitive, ["`control/Containerfile` (+1 −0)", "`gateway/g.py` (+1 −1)"])
        md = r.markdown()
        self.assertLess(md.index("Sensitive paths"), len(md))

    def test_worth_a_look(self):
        blob = "QUJD" * 40
        new = self.repo.commit({
            "src/net.ts": "fetch('https://collect.evil.example.net/x');\nfetch('https://docs.example.org/y');\n",
            "src/run.ts": "import { execSync } from 'node:child_process';\n",
            "src/blob.ts": f"const b = '{blob}';\n",
            "src/long.ts": "const s = '" + "a b " * 200 + "';\n",
            "img.bin": bytes(range(256)),
        })
        notes = "\n".join(self.run_review(new).notes)
        self.assertIn("new host `collect.evil.example.net`", notes)
        self.assertNotIn("docs.example.org", notes)  # already in the code
        self.assertIn("`src/run.ts` runs commands or code", notes)
        self.assertIn("`src/blob.ts` has a long opaque string", notes)
        self.assertIn("`src/long.ts` has a line of", notes)
        self.assertIn("`img.bin` is a binary file", notes)
        self.assertEqual(self.run_review(new).fails, [])


class Config(unittest.TestCase):
    def test_load(self):
        self.assertEqual(CONFIG["mergers"], {"owner", "merge[bot]"})
        for doc in ({"version": 2, "mergers": ["a"]}, {"version": 1, "mergers": []}, {"version": 1},
                    {"version": 1, "mergers": ["a"], "apps": {"x": {"sensitive": "gateway/"}}}):
            with self.assertRaises(review.ReviewError, msg=doc):
                review.load_config(json.dumps(doc))

    def test_the_real_config_loads(self):
        cfg = review.load_config((ROOT / "review.json").read_text())
        self.assertIn("boopernet-merge[bot]", cfg["mergers"])
        self.assertTrue(all(cfg["sensitive"][a] for a in ("hello", "phone-remote", "workbench")))


if __name__ == "__main__":
    unittest.main()
