"""Tests for bin/deploy without Podman: python3 -m unittest discover -s tests"""

import importlib.machinery
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parent.parent
loader = importlib.machinery.SourceFileLoader("deploy", str(ROOT / "bin" / "deploy"))
deploy = importlib.util.module_from_spec(importlib.util.spec_from_loader("deploy", loader))
loader.exec_module(deploy)

D = "@sha256:" + "a" * 64
SHA = "b" * 40


class Containerfiles(unittest.TestCase):
    def test_allowed(self):
        for text in (f"FROM docker.io/library/python:3{D}\nCOPY a b",
                     f"from x{D} as build\nFROM scratch\nCOPY --from=build /a /b\nCOPY --from=0 /a /b",
                     f"FROM --platform=linux/arm64 x{D} AS Base\nFROM base\n# COPY --from=other /a /b",
                     f"FROM x{D}\nCOPY --from=y{D} /a /b\nRUN --mount=type=bind,from=y{D},target=/x true"):
            deploy.check_containerfile(text)

    def test_refused(self):
        for text in ("", "RUN true", "FROM python:3", "FROM $BASE", "FROM ${BASE}", f"FROM x{D} extra",
                     f"FROM \\\n x{D}", f"ARG A=x{D}\nFROM $A", f"FROM x{D}\nFROM later\nFROM y{D} AS later",
                     f"FROM x{D}\nCOPY --from=python:3 /a /b", f"FROM x{D}\nCOPY --from=1 /a /b",
                     f"FROM x{D}\nRUN --mount=type=bind,from=python:3,target=/x true",
                     "FROM x@sha256:abc", f"  FROM python:3\nFROM x{D}"):
            with self.assertRaises(deploy.DeployError, msg=text):
                deploy.check_containerfile(text)


class Releases(unittest.TestCase):
    def load(self, release=None, app=None, raw=None):
        files = {"release.json": raw or json.dumps(release or {"version": 1, "probe": "c" + D, "apps": {"hello": SHA}}),
                 "apps/hello/app.json": json.dumps(app or {"port": 8000, "health": "/"}),
                 "apps/hello/compose.yaml": "services: {}"}
        with mock.patch.object(deploy, "show", lambda repo, commit, path: files[path]):
            return deploy.load_release(Path("x"), "main")

    def test_the_key_covers_everything(self):
        base = self.load()["hello"]["key"]
        self.assertEqual(base, self.load()["hello"]["key"])
        for kw in ({"release": {"version": 1, "probe": "c" + D, "apps": {"hello": "c" * 40}}},
                   {"release": {"version": 1, "probe": "d" + D, "apps": {"hello": SHA}}},
                   {"app": {"port": 8001, "health": "/"}}, {"app": {"port": 8000, "health": "/up"}}):
            self.assertNotEqual(base, self.load(**kw)["hello"]["key"], kw)

    def test_refused(self):
        ok = {"version": 1, "probe": "c" + D, "apps": {}}
        for release in ({**ok, "version": 2}, {**ok, "extra": 1}, {**ok, "probe": "curl:latest"}, {**ok, "apps": []},
                        *({**ok, "apps": a} for a in ({"hello": "main"}, {"hello": SHA[:12]}, {"hello": SHA.upper()},
                                                      {"hello": None}, {"../x": SHA}, {"Hello": SHA}, {"": SHA}))):
            with self.assertRaises(deploy.DeployError, msg=release):
                self.load(release=release)
        for app in ({"port": 8000}, {"port": "8000", "health": "/"}, {"port": True, "health": "/"}, {"port": 0, "health": "/"},
                    {"port": 8000, "health": "x"}, {"port": 8000, "health": "/@evil"}, {"port": 8000, "health": "/", "x": 1}):
            with self.assertRaises(deploy.DeployError, msg=app):
                self.load(app=app)
        for raw in ("no", "[]", '{"version":1,"version":1,"probe":"","apps":{}}'):
            with self.assertRaises(deploy.DeployError, msg=raw):
                self.load(raw=raw)


class Deploying(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.started, self.bad, self.stored = [], set(), []

        def start(spec, image):
            self.stored.append(deploy.load_state())
            self.started.append(image)
            if image in self.bad:
                raise deploy.DeployError("not healthy")

        for name, value in (("HOME", Path(tmp.name)), ("start", start), ("log", lambda m: None),
                            ("build", lambda spec: "img-" + spec["key"]), ("check_candidate", lambda s, i: None)):
            patch = mock.patch.object(deploy, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def spec(self, key):
        return {"name": "hello", "commit": key * 40, "key": key}

    def go(self, key):
        deploy.deploy_app(deploy.load_state(), self.spec(key), "r")

    def apply(self, key, retry=False, dry_run=False):
        with mock.patch.object(deploy, "fetch"), mock.patch.object(deploy, "git", return_value=SimpleNamespace(stdout="r\n")), \
                mock.patch.object(deploy, "load_release", return_value={"hello": self.spec(key)}):
            deploy.cmd_apply(SimpleNamespace(retry=retry, dry_run=dry_run))

    def test_failure_restores_the_earlier_image(self):
        self.go("a")
        self.bad = {"img-b"}
        with self.assertRaisesRegex(deploy.DeployError, "Restored aaaa"):
            self.go("b")
        self.assertEqual(self.started, ["img-a", "img-b", "img-a"])
        state = deploy.load_state()
        self.assertEqual((state["apps"]["hello"]["image"], state["failed"]["hello"]["key"]), ("img-a", "b"))

    def test_failed_restore_is_loud_and_first_release_has_none(self):
        self.bad = {"img-a"}
        with self.assertRaisesRegex(deploy.DeployError, "no earlier release"):
            self.go("a")
        self.bad = set()
        self.go("a")
        self.bad = {"img-a", "img-b"}
        with self.assertRaisesRegex(deploy.DeployError, "RESTORING FAILED TOO"):
            self.go("b")

    def test_failed_candidate_never_touches_live(self):
        self.go("a")
        with mock.patch.object(deploy, "check_candidate", side_effect=deploy.DeployError("unhealthy")), \
                self.assertRaises(deploy.DeployError):
            self.go("b")
        self.assertEqual(self.started, ["img-a"])

    def test_interrupted_start_isnt_retried_by_itself(self):
        self.go("a")
        self.go("b")
        self.assertEqual(self.stored[1]["failed"]["hello"]["key"], "b")  # saved before starting
        self.assertEqual(self.stored[1]["apps"]["hello"]["image"], "img-a")
        self.assertEqual(deploy.load_state()["failed"], {})

    def test_failed_release_needs_retry_or_a_new_release(self):
        self.apply("a")
        self.bad = {"img-b"}
        with self.assertRaises(deploy.DeployError):
            self.apply("b")
        n, self.bad = len(self.started), set()
        with self.assertRaisesRegex(deploy.DeployError, "--retry"):
            self.apply("b")
        self.assertEqual(len(self.started), n)
        self.apply("c", dry_run=True)
        self.assertEqual(len(self.started), n)
        self.apply("b", retry=True)
        self.apply("b")
        self.assertEqual(self.started[n:], ["img-b"])

    def test_broken_state_is_an_error(self):
        (deploy.HOME / "state.json").write_text("{")
        with self.assertRaises(ValueError):
            deploy.load_state()


class Commits(unittest.TestCase):
    def test_only_commits_on_the_apps_main(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "remote" / "hello.git"

            def git(*a):
                return subprocess.run(["git", "-C", str(src), "-c", "user.name=t", "-c", "user.email=t@localhost", *a],
                                      check=True, capture_output=True, text=True).stdout.strip()

            src.mkdir(parents=True)
            git("init", "-q", "-b", "main")
            git("commit", "-q", "--allow-empty", "-m", "main")
            git("checkout", "-q", "-b", "wb/x")
            git("commit", "-q", "--allow-empty", "-m", "branch")
            branch = git("rev-parse", "HEAD")
            with mock.patch.object(deploy, "HOME", Path(tmp)), mock.patch.object(deploy, "GIT_BASE", f"{tmp}/remote"):
                for sha in (branch, "c" * 40):
                    with self.assertRaisesRegex(deploy.DeployError, "isn't on hello's main"):
                        deploy.build({"name": "hello", "commit": sha, "key": "k"})


if __name__ == "__main__":
    unittest.main()
