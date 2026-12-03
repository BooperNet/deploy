"""Tests for bin/deploy without Podman: python3 -m unittest discover -s tests"""

import hashlib
import io
from contextlib import redirect_stdout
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

    def test_test_env(self):
        app = {"port": 8000, "health": "/"}
        plain, one, two = (self.load(app={**app, **x})["hello"] for x in (
            {}, {"test_env": {"A": "1"}}, {"test_env": {"A": "2"}}))
        # An app without test_env keeps the key it had before test_env existed.
        old = {"name": "hello", "commit": SHA, "probe": "c" + D, **app, "compose": "services: {}"}
        self.assertEqual(plain["key"], hashlib.sha256(json.dumps(old, sort_keys=True).encode()).hexdigest()[:16])
        self.assertEqual(len({plain["key"], one["key"], two["key"]}), 3)
        for env in (None, [], "A=1", {"a": "1"}, {"A=B": "1"}, {"": "1"}, {"A": 1}, {"A": ""}, {"A": None},
                    {"A": "1\n2"}, {"A\n": "1"}, {"A": "x" * 201}):
            with self.assertRaisesRegex(deploy.DeployError, "bad test_env", msg=env):
                self.load(app={**app, "test_env": env})

    def test_optional_settings(self):
        app, plain = {"port": 8000, "health": "/"}, self.load()["hello"]["key"]
        good = {"project": "control", "containerfile": "control/Containerfile", "tool": "bin/wb",
                "images": {"WB_GATEWAY_IMAGE": "gateway"}, "live_check": ["python3", "/app/bin/wb", "check"]}
        for key, value in good.items():
            self.assertNotEqual(self.load(app={**app, key: value})["hello"]["key"], plain, key)
        bad = {"project": ["", "Control", "a/b", None, 1], "live_check": [[], "x", [1], [""], ["a\n"], None],
               "containerfile": ["", "/x", "../x", "a/../x", "a//x", "a/", ".git/x", "a\n", None],
               "tool": ["../wb", "bin/deploy", "propose", "/bin/wb", "", None],
               "images": [[], None, {"PATH": "x"}, {"APP_IMAGE": "x"}, {"X_IMAGE": "../x"}, {"X_IMAGE": "."},
                          {"x_IMAGE": "x"}, {"X_IMAGE": 1}]}
        for key, values in bad.items():
            for value in values:
                with self.assertRaisesRegex(deploy.DeployError, f"bad {key}", msg=(key, value)):
                    self.load(app={**app, key: value})

    def test_projects_must_differ(self):
        files = {"release.json": json.dumps({"version": 1, "probe": "c" + D, "apps": {"a": SHA, "b": SHA}}),
                 "apps/a/app.json": json.dumps({"port": 1, "health": "/"}),
                 "apps/b/app.json": json.dumps({"port": 1, "health": "/", "project": "a"}),
                 "apps/a/compose.yaml": "", "apps/b/compose.yaml": ""}
        with mock.patch.object(deploy, "show", lambda repo, commit, f: files[f]), \
                self.assertRaisesRegex(deploy.DeployError, "same project"):
            deploy.load_release(Path("x"), "main")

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


class Candidates(unittest.TestCase):
    def test_gets_only_test_env(self):
        ran = []
        spec = {"name": "app", "port": 1, "health": "/", "compose": "secrets: [real]", "test_env": {"A": "x y", "B": "--privileged"}}
        with mock.patch.object(deploy, "run", lambda *cmd, **kw: ran.append(cmd)), \
                mock.patch.object(deploy, "probe", lambda *a: True):
            deploy.check_candidate(spec, "IMG")
            deploy.check_candidate({k: v for k, v in spec.items() if k != "test_env"}, "IMG")
        self.assertIn(("podman", "network", "create", "--internal", "release-candidate-app"), ran)
        with_env, without = (c for c in ran if c[:2] == ("podman", "run"))
        self.assertEqual(with_env[-5:], ("-e", "A=x y", "-e", "B=--privileged", "IMG"))
        self.assertEqual(with_env[:-5], without[:-1])
        for flag in ("--secret", "-v", "--volume", "--mount", "-p", "--publish", "--env-file"):
            self.assertNotIn(flag, with_env)


class Deploying(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.started, self.bad, self.stored = [], set(), []

        def start(spec, images):
            image = images["APP_IMAGE"]
            self.stored.append(deploy.load_state())
            self.started.append(image)
            if image in self.bad:
                raise deploy.DeployError("not healthy")

        for name, value in (("HOME", Path(tmp.name)), ("start", start), ("log", lambda m: None),
                            ("build", lambda spec: {"APP_IMAGE": "img-" + spec["key"]}), ("check_candidate", lambda s, i: None)):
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


class ToolApps(unittest.TestCase):
    """Apps with their own tool, like workbench. Records every step in order."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.did, self.fail, self.exists = [], {}, True
        self.found = [{"Id": "C", "State": "running"}]

        def step(name):
            self.did.append(name)
            error = self.fail.get(name)
            if error:
                # A list fails once per entry, None meaning it works.
                if isinstance(error, list):
                    error = error.pop(0) if error else None
                if error:
                    raise error

        def podman(*cmd, **kw):
            if cmd[1:3] == ("container", "exists"):
                return SimpleNamespace(returncode=0 if self.exists else 1, stdout="")
            step(f"{cmd[1]} {cmd[-1]}")
            return SimpleNamespace(returncode=0, stdout="")

        for name, value in (("HOME", Path(tmp.name)), ("log", lambda m: None), ("run", podman),
                            ("build", lambda s: {"APP_IMAGE": "app-" + s["key"], "X_IMAGE": "x-" + s["key"]}),
                            ("check_candidate", lambda s, i: step(f"candidate {i}")),
                            ("containers", lambda s: self.found),
                            ("tool", lambda s, images, what: step(f"{what} {images['X_IMAGE']}")),
                            ("start", lambda s, images: step("up " + images["APP_IMAGE"])),
                            ("install_tool", lambda s, images: step("install " + images["X_IMAGE"]))):
            patch = mock.patch.object(deploy, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def go(self, key):
        self.did.clear()
        deploy.deploy_app(deploy.load_state(), {"name": "wb", "commit": key * 40, "key": key, "tool": "bin/wb"}, "r")

    def fails(self, key, message):
        with self.assertRaisesRegex(deploy.DeployError, message):
            self.go(key)

    def test_the_app_is_stopped_while_the_rest_moves(self):
        self.go("a")
        self.assertEqual(self.did, ["candidate app-a", "test x-a", "busy x-a", "stop C", "busy x-a",
                                    "backup x-a", "switch x-a", "up app-a", "install x-a"])
        self.assertEqual(deploy.load_state()["apps"]["wb"]["images"], {"APP_IMAGE": "app-a", "X_IMAGE": "x-a"})

    def test_a_failed_test_changes_nothing(self):
        self.fail = {"test x-a": deploy.DeployError("leak")}
        self.fails("a", "leak")
        self.assertEqual(self.did[-1], "test x-a")

    def test_busy_changes_nothing_and_can_be_tried_again(self):
        self.go("a")
        self.fail = {"busy x-b": [deploy.Busy("run")]}
        self.fails("b", "run")
        self.assertEqual(self.did[-1], "busy x-b")
        self.fail = {"busy x-b": [None, deploy.Busy("run")]}
        self.fails("b", "run")
        self.assertEqual(self.did[-3:], ["stop C", "busy x-b", "start C"])
        state = deploy.load_state()
        self.assertEqual((state["failed"], state["apps"]["wb"]["spec"]["key"]), ({}, "a"))

    def test_failures_go_back_in_the_same_order(self):
        self.go("a")
        back = ["stop C", "switch x-a", "up app-a", "install x-a"]
        for bad in ("switch x-b", "up app-b", "install x-b"):
            self.fail = {bad: OSError("boom")}  # any error, not only ours
            self.fails("b", "boom. Restored aaaa")
            self.assertEqual(self.did[self.did.index(bad) + 1:], back)
        # Before anything moved, only the app is started again.
        for bad in ("backup x-b", "stop C"):
            self.fail = {bad: [deploy.DeployError("boom")]}
            self.fails("b", "Restored aaaa")
            self.assertEqual(self.did[self.did.index(bad) + 1:], ["up app-a", "install x-a"])

    def test_the_app_starts_even_if_the_rest_cant_go_back(self):
        self.go("a")
        self.fail = {"up app-b": deploy.DeployError("boom"), "switch x-a": deploy.DeployError("stuck")}
        self.fails("b", "Restored aaaa.*NOT EVERYTHING: stuck")
        self.assertEqual(self.did[-2:], ["up app-a", "install x-a"])

    def test_first_release(self):
        self.fail = {"backup x-a": deploy.DeployError("boom")}
        self.fails("a", "Started the earlier container again$")
        self.assertEqual(self.did[-1], "start C")
        self.fail = {"switch x-a": deploy.DeployError("boom")}
        self.fails("a", "other parts have moved")
        self.fail, self.exists = {"up app-a": deploy.DeployError("boom")}, False
        self.fails("a", "no earlier release")
        self.exists, self.found = True, []
        self.fail = {}
        self.go("a")
        self.assertNotIn("stop C", self.did)

    def test_more_than_one_container_is_refused(self):
        self.found = self.found * 2
        self.fails("a", "found 2")
        self.assertFalse([d for d in self.did if d.split()[0] in ("stop", "switch", "up")])


class Tools(unittest.TestCase):
    def test_exit_codes_and_the_installed_tool(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(deploy, "HOME", Path(tmp) / "it's here"), \
                mock.patch.object(deploy, "log", lambda m: None):
            spec = {"name": "app", "key": "k", "tool": "bin/wb"}
            path = deploy.tool_path(spec)
            path.parent.mkdir(parents=True)
            path.write_text("import os, sys\nprint(os.environ.get('X_IMAGE'), os.environ.get('APP_IMAGE'), *sys.argv[1:])\n"
                            "sys.exit(int(os.environ.get('CODE', 0)))\n")
            images = {"APP_IMAGE": "app", "X_IMAGE": "x y"}
            logged = []
            with mock.patch.object(deploy, "log", logged.append):
                deploy.tool(spec, images, "busy")
            self.assertEqual(logged, ["app: busy: x y app release busy"])
            for step, code, error in (("busy", "3", deploy.Busy), ("busy", "1", deploy.DeployError),
                                      ("switch", "3", deploy.DeployError)):
                with mock.patch.dict(deploy.os.environ, {"CODE": code}), self.assertRaises(deploy.DeployError) as e:
                    deploy.tool(spec, images, step)
                self.assertIs(type(e.exception), error)
            deploy.install_tool(spec, images)
            out = subprocess.run([str(deploy.HOME / "bin" / "wb"), "ls", "a b"], capture_output=True, text=True)
            self.assertEqual(out.stdout, "x y None ls a b\n")


class LiveChecks(unittest.TestCase):
    def test_needed_to_be_live(self):
        c = {"Id": "C", "Image": "i", "State": {"Running": True},
             "NetworkSettings": {"Networks": {deploy.NETWORK: {"IPAddress": "10.0.0.2"}}}}
        for code, want in ((0, True), (1, False), (None, False)):
            def run(*cmd, code=code, **kw):
                self.assertEqual(cmd, ("podman", "exec", "C", "x", "check"))
                if code is None:
                    raise deploy.DeployError("took too long")
                return SimpleNamespace(returncode=code)
            with mock.patch.object(deploy, "live_container", lambda s: c), mock.patch.object(deploy, "run", run), \
                    mock.patch.object(deploy, "probe", lambda *a: True):
                self.assertEqual(deploy.is_live({"name": "a", "live_check": ["x", "check"]}, "i"), want)
                self.assertTrue(deploy.is_live({"name": "a"}, "i"))

    def test_slow_commands_stop(self):
        with self.assertRaisesRegex(deploy.DeployError, "too long"):
            deploy.run(sys.executable, "-c", "import time; time.sleep(9)", timeout=0.2)


class Automatic(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.head, self.results, self.applied, self.sent, self.podman_down = "a" * 40, {}, 0, [], False
        self.refreshed = 0

        def run(*cmd, **kw):
            if cmd[:2] == ("git", "ls-remote"):
                return SimpleNamespace(returncode=0 if self.head else 2, stdout=f"{self.head}\trefs/heads/main\n" if self.head else "")
            if cmd[:2] == ("podman", "info"):
                return SimpleNamespace(returncode=int(self.podman_down), stdout="")
            raise AssertionError(cmd)

        def apply():
            self.applied += 1
            return self.head, dict(self.results)

        def refresh():
            self.refreshed += 1

        for name, value in (("HOME", Path(tmp.name)), ("log", lambda m: None), ("run", run), ("apply", apply),
                            ("notify", self.sent.append), ("refresh_release_prs", refresh)):
            patch = mock.patch.object(deploy, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def auto(self):
        deploy.cmd_auto(None)

    def test_only_when_main_changes(self):
        self.results = {"hello": ("deployed", "aaaa"), "other": ("unchanged", "")}
        self.auto()
        self.auto()
        self.assertEqual((self.applied, self.sent), (1, ["hello: aaaa is live"]))
        self.assertEqual(self.refreshed, 1)
        self.head = "b" * 40
        self.results = {"hello": ("failed", "boom"), "x": ("refused", "failed before")}
        self.auto()
        self.auto()
        self.assertEqual(self.applied, 2)
        self.assertEqual(self.sent[1:], ["hello: the deploy failed. See ~/Library/Logs/BooperNet/deploy.log"])
        self.assertEqual(self.refreshed, 2)  # once each time main changed

    def test_waiting_tries_again_and_tells_once(self):
        self.results = {"wb": ("waiting", "a run")}
        self.auto()
        self.auto()
        self.assertEqual(self.applied, 2)
        self.assertEqual(self.sent, ["wb: waiting for a run to end before deploying"])
        self.results = {"wb": ("deployed", "cccc")}
        self.auto()
        self.auto()
        self.assertEqual((self.applied, self.sent[-1]), (3, "wb: cccc is live"))

    def test_paused_offline_or_no_podman(self):
        deploy.auto_file("PAUSED").touch()
        self.auto()
        deploy.auto_file("PAUSED").unlink()
        self.head = ""
        self.auto()
        self.head, self.podman_down = "not a commit", False
        self.auto()
        self.head, self.podman_down = "a" * 40, True
        self.auto()
        self.assertEqual(self.applied, 0)
        self.assertFalse(deploy.auto_file("AUTO").exists())  # checked again next time
        self.podman_down = False
        self.auto()
        self.assertEqual(self.applied, 1)


    def test_status_says_whether_it_is_paused(self):
        with mock.patch.object(deploy, "is_live", lambda s, i: True):
            for paused, want in ((True, "automatic deploys: PAUSED, not checked yet; notifications off"),
                                 (False, "automatic deploys: on, last checked 2026-12-02T08:00:00Z, waiting: wb; notifications off")):
                if paused:
                    deploy.auto_file("PAUSED").touch()
                else:
                    deploy.auto_file("PAUSED").unlink()
                    deploy.auto_file("AUTO").write_text('{"at": "2026-12-02T08:00:00+00:00", "waiting": ["wb"]}')
                with redirect_stdout(io.StringIO()) as out:
                    deploy.cmd_status(None)
                self.assertIn(want, out.getvalue())


class ControlPlane(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home, self.ops = Path(tmp.name) / "deploy", Path(tmp.name) / "ops"
        self.home.mkdir()
        (self.ops / "requests").mkdir(parents=True)
        self.calls = []

        def run(*cmd, **kw):
            self.calls.append(cmd)
            return SimpleNamespace(returncode=0, stdout=f"{cmd[1]}: proposed bbbb in https://github.com/BooperNet/deploy/pull/42\n",
                                   stderr="")

        for name, value in (("HOME", self.home), ("OPS", self.ops), ("log", lambda m: None), ("run", run)):
            patch = mock.patch.object(deploy, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def request(self, name, doc):
        path = self.ops / "requests" / name
        path.write_text(doc if isinstance(doc, str) else json.dumps(doc))
        return path

    def result(self, rid):
        return json.loads((self.ops / "results" / f"{rid}.json").read_text())

    def test_proposes_and_answers(self):
        self.request("a" * 16 + ".json", {"action": "propose", "app": "hello"})
        self.request("b" * 16 + ".json", {"action": "propose", "app": "hello", "commit": SHA})
        deploy.serve_requests()
        self.assertEqual(self.calls, [(str(self.home / "bin/propose"), "hello"),
                                      (str(self.home / "bin/propose"), "hello", "--commit", SHA)])
        r = self.result("a" * 16)
        self.assertEqual((r["ok"], r["app"], r["pr"]), (True, "hello", "https://github.com/BooperNet/deploy/pull/42"))
        self.assertEqual(list((self.ops / "requests").iterdir()), [])

    def test_refuses_bad_requests_without_running_anything(self):
        bad = {"1" * 16: {"action": "deploy", "app": "hello"},
               "2" * 16: {"action": "propose", "app": "hello; rm -rf /"},
               "3" * 16: {"action": "propose", "app": "hello", "commit": "--rollback"},
               "4" * 16: {"action": "propose", "app": "hello", "rollback": True},
               "5" * 16: "x" * 2000}
        for rid, doc in bad.items():
            self.request(rid + ".json", doc)
        deploy.serve_requests()
        self.assertEqual(self.calls, [])
        for rid in bad:
            self.assertFalse(self.result(rid)["ok"])

    def test_links_and_odd_names(self):
        target = self.ops / "secret.json"
        target.write_text(json.dumps({"action": "propose", "app": "hello"}))
        (self.ops / "requests" / ("c" * 16 + ".json")).symlink_to(target)
        self.request("notanid.json", {"action": "propose", "app": "hello"})
        self.request(".half.json.tmp", "{")
        deploy.serve_requests()
        self.assertEqual(self.calls, [])
        self.assertFalse(self.result("c" * 16)["ok"])
        self.assertTrue(target.exists())
        self.assertEqual([p.name for p in (self.ops / "requests").iterdir()], [".half.json.tmp"])

    def test_limit_each_run(self):
        for i in range(deploy.MAX_REQUESTS + 2):
            self.request(f"{i:016x}.json", {"action": "propose", "app": "hello"})
        deploy.serve_requests()
        self.assertEqual(len(self.calls), deploy.MAX_REQUESTS)
        self.assertEqual(len(list((self.ops / "requests").iterdir())), 2)

    def test_status(self):
        deploy.save_state({"apps": {"workbench": {"spec": {"commit": SHA, "project": "control"}, "image": "i" * 64,
                                                  "at": "2026-12-01T00:00:00Z"}},
                           "failed": {"hello": {"key": "k", "error": "boom"}}})
        deploy.auto_file("PAUSED").touch()
        with mock.patch.object(deploy, "approved_release", lambda: {"workbench": SHA}):
            deploy.write_status()
        status = json.loads((self.ops / "status.json").read_text())
        self.assertEqual(status["apps"]["workbench"]["project"], "control")
        self.assertEqual(status["failed"], {"hello": "boom"})
        self.assertEqual(status["approved"], {"workbench": SHA})
        self.assertTrue(status["auto"]["paused"])

    def test_never_stops_auto(self):
        with mock.patch.object(deploy, "load_state", side_effect=ValueError("broken")):
            deploy.write_status_safely()  # no exception


class Notifications(unittest.TestCase):
    def test_off_unless_set_and_never_fatal(self):
        posts = []

        class Fake:
            def close(self):
                pass

        def urlopen(req, timeout):
            posts.append((req.full_url, req.data, req.get_method()))
            if b"fail" in req.data:
                raise OSError("down")
            return Fake()

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(deploy, "HOME", Path(tmp)), \
                mock.patch.object(deploy.urllib.request, "urlopen", urlopen), mock.patch.object(deploy, "log", lambda m: None):
            deploy.notify("x")
            self.assertEqual(posts, [])
            with redirect_stdout(io.StringIO()) as out:
                deploy.cmd_notify(SimpleNamespace(action="on", server="https://ntfy.example/"))
            topic = json.loads(deploy.auto_file("NOTIFY").read_text())["topic"]
            self.assertRegex(topic, "^[0-9a-f]{40}$")
            self.assertEqual(deploy.auto_file("NOTIFY").stat().st_mode & 0o777, 0o600)
            self.assertIn(f"https://ntfy.example/{topic}", out.getvalue())
            self.assertEqual(posts, [(f"https://ntfy.example/{topic}", b"test notification", "POST")])
            deploy.notify("fail")
            with redirect_stdout(io.StringIO()):
                deploy.cmd_notify(SimpleNamespace(action="off", server=""))
            deploy.notify("y")
            self.assertEqual(len(posts), 2)


class Records(unittest.TestCase):
    def test_up_starts_old_and_new_records(self):
        started = []
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(deploy, "HOME", Path(tmp)), \
                mock.patch.object(deploy, "log", lambda m: None), \
                mock.patch.object(deploy, "is_live", lambda s, i: False), \
                mock.patch.object(deploy, "start", lambda s, i: started.append(i)):
            spec = {"name": "a", "commit": SHA}
            deploy.save_state({"failed": {}, "apps": {
                "old": {"spec": spec, "image": "one"},  # from before "images"
                "new": {"spec": spec, "image": "two", "images": {"APP_IMAGE": "two", "X_IMAGE": "x"}}}})
            deploy.cmd_up(None)
        self.assertEqual(started, [{"APP_IMAGE": "one"}, {"APP_IMAGE": "two", "X_IMAGE": "x"}])


class Commits(unittest.TestCase):
    def test_every_file_is_checked(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "remote" / "app.git"

            def git(*a):
                return subprocess.run(["git", "-C", str(src), "-c", "user.name=t", "-c", "user.email=t@localhost", *a],
                                      check=True, capture_output=True, text=True).stdout.strip()

            def commit(**files):
                for f, text in {"main/Containerfile": f"FROM x{D}", "extra/Containerfile": f"FROM x{D}",
                                "bin/wb": "", **files}.items():
                    path = src / f
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.unlink(missing_ok=True)
                    path.symlink_to("x") if text is None else path.write_text(text)
                git("add", "-A")
                git("commit", "-q", "--allow-empty", "-m", "x")
                return {"name": "app", "commit": git("rev-parse", "HEAD"), "containerfile": "main/Containerfile",
                        "images": {"X_IMAGE": "extra"}, "tool": "bin/wb"}

            src.mkdir(parents=True)
            git("init", "-q", "-b", "main")
            with mock.patch.object(deploy, "HOME", Path(tmp)), mock.patch.object(deploy, "GIT_BASE", f"{tmp}/remote"):
                deploy.verify(commit())
                for f in ("main/Containerfile", "extra/Containerfile"):
                    with self.assertRaisesRegex(deploy.DeployError, f"{f}.*isn't pinned"):
                        deploy.verify(commit(**{f: "FROM x:latest"}))
                for f in ("main/Containerfile", "extra/Containerfile", "bin/wb"):
                    with self.assertRaisesRegex(deploy.DeployError, f"{f} must be a regular file"):
                        deploy.verify(commit(**{f: None}))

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


class RefreshingReleasePRs(unittest.TestCase):
    def test_logs_the_bot_and_never_fails(self):
        logged = []
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(deploy, "HOME", Path(tmp)), \
                mock.patch.object(deploy, "log", logged.append), \
                mock.patch.object(deploy, "run", lambda *c, **k: SimpleNamespace(returncode=1, stdout="#27: moved\n", stderr="")):
            deploy.refresh_release_prs()
        self.assertEqual(logged, ["release PRs: #27: moved"])
        with mock.patch.object(deploy, "log", logged.append), \
                mock.patch.object(deploy, "run", side_effect=deploy.DeployError("took too long")):
            deploy.refresh_release_prs()
        self.assertEqual(logged[-1], "release PRs: took too long")
