"""Tests for bin/propose with a fake GitHub."""

import base64
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parent.parent
loader = importlib.machinery.SourceFileLoader("propose", str(ROOT / "bin" / "propose"))
bot = importlib.util.module_from_spec(importlib.util.spec_from_loader("propose", loader))
loader.exec_module(bot)

OLD, LIVE, GOOD, NEWEST, BRANCH = (c * 40 for c in "abcde")
MAIN = [NEWEST, GOOD, LIVE, OLD]  # newest first; BRANCH isn't on main
BASE = "f" * 40


def check(conclusion="success", status="completed", app=bot.ACTIONS_APP, name=bot.CHECKS["hello"]):
    return {"name": name, "status": status, "conclusion": conclusion, "app": {"id": app}}


class FakeGitHub:
    def __init__(self, live=LIVE):
        self.release = {"version": 1, "probe": "p", "apps": {"hello": live, "other": OLD} if live else {}}
        self.checks = {OLD: [check()], LIVE: [check()], GOOD: [check()], NEWEST: [check("failure")], BRANCH: [check()]}
        self.refs, self.prs, self.writes, self.fail = set(), [], [], None

    def call(self, method, path, body=None, missing_ok=False):
        if method != "GET":
            self.writes.append((method, path, body))
        if self.fail and self.fail == (method, path):
            raise bot.ProposeError("down")
        path, _, query = path.partition("?")
        tail = path.removeprefix(f"/repos/{bot.DEPLOY}")
        if path.endswith("/check-runs"):
            return {"check_runs": self.checks[path.split("/")[-2]]}
        if path == "/repos/BooperNet/hello/commits":
            return [{"sha": s, "commit": {"message": "EVIL @everyone"}} for s in MAIN]
        if "/compare/" in path:
            base, head = (NEWEST if x == "main" else x for x in path.split("/")[-1].split("..."))
            if BRANCH in (base, head):
                return {"status": "diverged"}
            d = MAIN.index(base) - MAIN.index(head)
            return {"status": "ahead" if d > 0 else "behind" if d < 0 else "identical"}
        if tail == "/git/ref/heads/main":
            return {"object": {"sha": BASE}}
        if method == "GET" and tail.startswith("/git/ref/heads/release/"):
            return {} if tail.removeprefix("/git/ref/heads/") in self.refs else None
        if method == "GET" and tail == "/contents/release.json":
            assert query == f"ref={BASE}"
            return {"sha": "blob", "content": base64.encodebytes(json.dumps(self.release).encode()).decode()}
        if tail.startswith("/contents/apps/"):
            return {} if tail == "/contents/apps/hello/app.json" else None
        if method == "GET" and tail == "/pulls":
            return self.prs
        if method == "POST" and tail == "/git/refs":
            self.refs.add(body["ref"].removeprefix("refs/heads/"))
        if method == "DELETE" and tail.startswith("/git/refs/heads/"):
            self.refs.discard(tail.removeprefix("/git/refs/heads/"))
        return {"html_url": "PR-URL"}


class Propose(unittest.TestCase):
    def setUp(self):
        self.gh = FakeGitHub()

    def go(self, commit=None, rollback=False, dry_run=False, app="hello"):
        return bot.propose(self.gh, app, commit, rollback, dry_run)

    def refused(self, pattern, **kw):
        with self.assertRaisesRegex(bot.ProposeError, pattern):
            self.go(**kw)
        self.assertEqual(self.gh.writes, [])

    def test_newest_passing_commit(self):
        self.assertIn("PR-URL", self.go())
        branch = f"release/hello-{GOOD[:12]}-{BASE[:7]}"
        (_, _, ref), (_, _, put), (_, path, pr) = self.gh.writes
        self.assertEqual(ref, {"ref": f"refs/heads/{branch}", "sha": BASE})
        self.assertEqual((put["branch"], put["sha"]), (branch, "blob"))
        # Only this app's commit changes.
        self.assertEqual(json.loads(base64.b64decode(put["content"])),
                         {"version": 1, "probe": "p", "apps": {"hello": GOOD, "other": OLD}})
        self.assertEqual((path, pr["head"], pr["base"]), (f"/repos/{bot.DEPLOY}/pulls", branch, "main"))
        self.assertIn(f"compare/{LIVE}...{GOOD}", pr["body"])
        self.assertIn("Leaves out 1 newer commit", pr["body"])
        self.assertNotIn("EVIL", json.dumps(self.gh.writes))
        self.assertFalse(any("merge" in p or "reviews" in p for _, p, _ in self.gh.writes))

    def test_only_the_real_check_counts(self):
        for fake in ([], [check(app=1)], [check(name="result")], [check("skipped")], [check("neutral")],
                     [check(None, "in_progress")], [check(), check("failure")], [{**check(), "app": None}]):
            self.gh.checks[GOOD] = fake
            self.assertFalse(bot.passed_ci(self.gh, "BooperNet/hello", GOOD), fake)
            self.refused("hasn't passed", commit=GOOD)
        self.gh.checks = {s: [] for s in MAIN}
        self.refused("none of the last")

    def test_already_released_or_proposed(self):
        self.gh.checks[GOOD] = []
        self.assertIn("nothing to propose", self.go())
        self.gh.checks[GOOD] = [check()]
        self.gh.prs = [{"html_url": "OPEN-PR"}]
        self.assertIn("OPEN-PR", self.go())
        self.assertEqual(self.gh.writes, [])

    def test_never_goes_back_by_accident(self):
        self.refused("--rollback", commit=OLD)
        self.gh.checks[GOOD] = self.gh.checks[LIVE] = []
        self.refused("--rollback")
        self.gh.checks[GOOD] = [check()]
        self.refused("is ahead", commit=GOOD, rollback=True)
        self.refused("isn't on hello's main", commit=BRANCH)
        self.refused("isn't on hello's main", commit=BRANCH, rollback=True)
        self.go(commit=OLD, rollback=True)
        pr = self.gh.writes[-1][2]
        self.assertTrue(pr["title"].startswith("Roll back hello"))
        self.assertIn(f"compare/{OLD}...{LIVE}", pr["body"])

    def test_first_release(self):
        self.gh = FakeGitHub(live=None)
        self.refused("no release to go back from", commit=OLD, rollback=True)
        self.go()
        self.assertIn("First release", self.gh.writes[-1][2]["body"])

    def test_dry_run_and_unknown_apps_change_nothing(self):
        self.assertIn(f"would propose {GOOD[:12]}", self.go(dry_run=True))
        self.assertEqual(self.gh.writes, [])
        self.refused("no apps/workbench", app="workbench")
        self.gh.release["version"] = 2
        self.refused("unknown format")

    def test_failures_leave_no_branch(self):
        for failing in (("PUT", f"/repos/{bot.DEPLOY}/contents/release.json"), ("POST", f"/repos/{bot.DEPLOY}/pulls")):
            self.gh = FakeGitHub()
            self.gh.fail = failing
            with self.assertRaisesRegex(bot.ProposeError, "down"):
                self.go()
            self.assertEqual(self.gh.refs, set())

    def test_leftover_branch_is_replaced(self):
        self.gh.refs.add(f"release/hello-{GOOD[:12]}-{BASE[:7]}")
        self.assertIn("PR-URL", self.go())
        self.assertEqual([m for m, _, _ in self.gh.writes], ["DELETE", "POST", "PUT", "POST"])


class Running(unittest.TestCase):
    def test_arguments(self):
        for argv in ([], ["../x"], ["Hello"], ["hello", "--commit", "main"], ["hello", "--commit", "a" * 12],
                     ["hello", "--rollback"], ["hello;ls"]):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                bot.parse(argv)

    def test_token_is_limited_and_always_revoked(self):
        calls = []

        def call(self, method, path, body=None, missing_ok=False):
            calls.append((method, path, body))
            return {"token": "t"}

        with mock.patch.object(bot.GitHub, "call", call), mock.patch.object(bot, "app_jwt", lambda p: "jwt"), \
                mock.patch.object(bot, "propose", side_effect=bot.ProposeError("x")):
            with self.assertRaises(bot.ProposeError):
                bot.in_container(bot.parse(["hello"]))
        self.assertEqual(calls[0][2], {"repositories": ["deploy"],
                                       "permissions": {"contents": "write", "pull_requests": "write"}})
        self.assertEqual(calls[-1][:2], ("DELETE", "/installation/token"))

    def test_container_is_locked_down(self):
        cmd = bot.container_command(["hello"])
        for flag in ("--read-only", "--cap-drop", "no-new-privileges"):
            self.assertIn(flag, cmd)
        self.assertNotIn("-v", cmd)
        self.assertEqual([cmd[i + 1].split(",")[0] for i, a in enumerate(cmd) if a == "--secret"], [bot.SECRET])
        self.assertRegex(bot.CONTAINERFILE, r"\AFROM \S+@sha256:[0-9a-f]{64}\n")


class RequiredChecks(unittest.TestCase):
    def test_each_app_needs_its_own_check(self):
        for app, right, wrong in (("hello", "ci / result", "result"), ("phone-remote", "result", "ci / result"),
                                  ("workbench", "result", "ci / result")):
            for name, want in ((right, True), (wrong, False)):
                gh, asked = mock.Mock(), []
                gh.call.side_effect = lambda m, p, name=name: asked.append(p) or {"check_runs": [check(name=name)]}
                self.assertEqual(bot.passed_ci(gh, f"BooperNet/{app}", GOOD), want, (app, name))
                self.assertIn("check_name=" + right.replace(" / ", "+%2F+") + "&", asked[0])

    def test_other_apps_are_refused(self):
        self.assertEqual(bot.parse(["phone-remote"]).app, "phone-remote")
        with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
            bot.parse(["docs"])
        self.assertIn("no required check", err.getvalue())


if __name__ == "__main__":
    unittest.main()


class RefreshGitHub:
    """deploy with main at M2, and release PRs opened on M1."""
    M1, M2 = "1" * 40, "2" * 40
    P = "p@sha256:" + "0" * 64

    def __init__(self):
        rel = lambda **apps: {"version": 1, "probe": self.P, "apps": {"hello": OLD, "phone-remote": OLD, "workbench": OLD, **apps}}
        # main moved on: hello was released in another PR.
        self.files = {self.M1: rel(), self.M2: rel(hello=GOOD)}
        self.commits = {self.M2: {"tree": {"sha": "tree-m2"}, "parents": [{"sha": self.M1}], "message": "main"}}
        self.prs, self.writes = [], []

    def pr(self, number, app, commit, base=None, login=bot.BOT_LOGIN, extra=None, parents=None, ref=None):
        base = base or self.M1
        head = f"{number:040x}"
        self.files[head] = {**self.files[base], "apps": {**self.files[base]["apps"], app: commit, **(extra or {})}}
        self.commits[head] = {"parents": [{"sha": p} for p in (parents or [base])], "message": f"Release {app} {commit[:12]}"}
        self.prs.append({"number": number, "user": {"login": login},
                         "head": {"ref": ref or f"release/{app}-{commit[:12]}-{base[:7]}", "sha": head, "repo": {"full_name": bot.DEPLOY}}})

    def call(self, method, path, body=None, missing_ok=False):
        if method != "GET":
            self.writes.append((method, path.removeprefix(f"/repos/{bot.DEPLOY}"), body))
        path, _, query = path.partition("?")
        tail = path.removeprefix(f"/repos/{bot.DEPLOY}")
        if tail == "/git/ref/heads/main":
            return {"object": {"sha": self.M2}}
        if tail == "/contents/release.json":
            doc = self.files[query.removeprefix("ref=")]
            return {"sha": "blob", "content": base64.encodebytes(json.dumps(doc).encode()).decode()}
        if method == "GET" and tail.startswith("/git/commits/"):
            return self.commits[tail.split("/")[-1]]
        if tail == "/pulls":
            return self.prs
        if tail == "/git/trees":
            self.tree = json.loads(body["tree"][0]["content"])
            return {"sha": "new-tree"}
        if tail == "/git/commits":
            return {"sha": "new-commit"}
        return {}


class Refresh(unittest.TestCase):
    def test_moves_a_conflicting_pr_onto_main_with_only_its_app(self):
        gh = RefreshGitHub()
        gh.pr(27, "phone-remote", GOOD)
        out = bot.refresh(gh, dry_run=False)
        self.assertIn("#27: moved onto main 2222222", out)
        self.assertEqual(gh.tree["apps"], {"hello": GOOD, "phone-remote": GOOD, "workbench": OLD})
        self.assertEqual(gh.tree["probe"], gh.files[gh.M2]["probe"])
        trees, commits, refs = (w for w in gh.writes)
        self.assertEqual(trees[2]["base_tree"], "tree-m2")
        self.assertEqual(commits[2], {"message": f"Release phone-remote {GOOD[:12]}", "tree": "new-tree", "parents": [gh.M2]})
        self.assertEqual(refs[:2], ("PATCH", f"/git/refs/heads/release/phone-remote-{GOOD[:12]}-1111111"))
        self.assertEqual(refs[2], {"sha": "new-commit", "force": True})

    def test_closes_a_pr_whose_app_changed_on_main(self):
        gh = RefreshGitHub()
        gh.pr(30, "hello", LIVE)  # hello moved to GOOD meanwhile: this diff isn't what you'd approve
        gh.pr(31, "hello", GOOD)  # the same commit was approved elsewhere
        out = bot.refresh(gh, dry_run=False)
        self.assertIn("#30: closed; main changed hello", out)
        self.assertIn("#31: closed; hello cccccccccccc is already the approved release", out)
        self.assertEqual([(m, p) for m, p, _ in gh.writes], [
            ("POST", "/issues/30/comments"), ("PATCH", "/pulls/30"), ("DELETE", f"/git/refs/heads/release/hello-{LIVE[:12]}-1111111"),
            ("POST", "/issues/31/comments"), ("PATCH", "/pulls/31"), ("DELETE", f"/git/refs/heads/release/hello-{GOOD[:12]}-1111111")])

    def test_leaves_alone_what_isnt_the_bots_plain_release(self):
        gh = RefreshGitHub()
        gh.pr(40, "phone-remote", GOOD, login="someone")
        gh.pr(41, "phone-remote", GOOD, ref="feature/x")
        gh.pr(42, "phone-remote", GOOD, extra={"workbench": NEWEST})
        gh.pr(43, "phone-remote", GOOD, parents=[gh.M1, gh.M2])
        gh.pr(44, "workbench", NEWEST, ref=f"release/workbench-{GOOD[:12]}-1111111")  # branch says another commit
        gh.pr(45, "phone-remote", GOOD, base=gh.M2)  # already on main
        out = bot.refresh(gh, dry_run=False)
        self.assertEqual(gh.writes, [])
        self.assertEqual(out.splitlines(), ["#42: left alone; it changes more than phone-remote's commit",
                                            "#43: left alone; its branch isn't one commit by the bot",
                                            "#44: left alone; it changes more than workbench's commit"])

    def test_dry_run_and_errors(self):
        gh = RefreshGitHub()
        gh.pr(27, "phone-remote", GOOD)
        gh.pr(30, "hello", LIVE)
        self.assertEqual(bot.refresh(gh, dry_run=True).splitlines()[0], "#27: would move onto main 2222222")
        self.assertEqual(gh.writes, [])
        gh.commits.pop(f"{27:040x}")
        gh.call, real = (lambda m, p, b=None, missing_ok=False: real(m, p, b) if "/git/commits/" + f"{27:040x}" not in p
                         else (_ for _ in ()).throw(bot.ProposeError("GitHub 500"))), gh.call
        self.assertIn("#27: GitHub 500", bot.refresh(gh, dry_run=True))
        self.assertEqual(bot.refresh(RefreshGitHub(), dry_run=False), "open release PRs are all on main")

    def test_arguments(self):
        self.assertTrue(bot.parse(["--refresh"]).refresh)
        for argv in (["--refresh", "hello"], ["--refresh", "--commit", GOOD], ["--refresh", "--rollback"]):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                bot.parse(argv)
