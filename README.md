# BooperNet releases

What may run in production. **Merging a pull request that changes a release
here approves it.** The deployer on the Mac only deploys what is on this
repository's `main`.

Agents and the control plane must never have write access here, so don't install
their GitHub App. This repository is public: no secrets, email addresses or
private details. Compose files may only name Podman secrets, never hold values.

| File | What it holds |
| --- | --- |
| `release.json` | The exact commit of each app, and the image used for health checks |
| `apps/<name>/compose.yaml` | How the app runs. It must use `${APP_IMAGE}`. |
| `apps/<name>/app.json` | The port and path that must answer 200, and any made-up settings the app needs to start in its test (`test_env`) |
| `bin/deploy` | The deployer |
| `bin/propose` | The release bot, which opens release pull requests |

An app has the same name as its repository. The deployer starts one container
for each app. Some need [more than that](#more-complex-apps). The
release bot also needs to know which check the app's ruleset requires: see
`CHECKS` in `bin/propose`.

## Approving a release

1. Open a pull request. For a new commit, use [`propose`](#the-release-bot).
   Change files in `apps/` in a pull request of their own.
2. The `result` check confirms that each commit is on its app's `main` and that
   all its outside images are pinned by digest. The run's summary links to the
   changes, and says if a release goes back to an older commit. It uses the
   deployer on `main`, so a pull request can't change how it's checked.
   On release PRs, it also runs the [review rules](#review-rules).
3. Review those changes **and any changes to `apps/`**, then approve and merge.
   Later commits in the app aren't included. GitHub doesn't let you approve your
   own pull requests, so use the release bot where you can.

To roll back, use `propose` with `--rollback`, then approve and deploy that
release. **Data isn't rolled
back.**

## Review rules

[`bin/review`](bin/review) reads every commit between the live release and the
proposed one, and writes its findings to the check's summary. Like the
deployer, it and [`review.json`](review.json) come from `main`, so a release PR
can't change how it's reviewed. It only runs on PRs, so merging past a failed
review doesn't turn `main` red. Rollbacks aren't reviewed.

**The check fails** if a commit didn't come through a merged PR, a PR was
merged by someone not in `review.json`, tests were deleted or fewer remain, a
test was skipped or focused, a dependency gets an install script or comes
from outside the npm registry, or a `package.json` sets an install script.

**Listed, never failing:** changes to each app's sensitive paths (first), new
and updated packages, new hosts in the code, new ways to run commands, long
opaque strings, long lines and binary files.

A failed check means "stop and look". You can still approve and merge.

## The release bot

```sh
propose hello --dry-run                 # show what it would propose
propose hello                           # the newest commit on main that passed CI
propose hello --commit SHA              # a specific commit
propose hello --commit SHA --rollback   # go back to an older one
propose --refresh [--dry-run]           # move open release PRs onto main
```

It opens a pull request that changes one app's commit in `release.json`. The
commit must be on the app's `main` and have passed the app's required check from
GitHub Actions. It never goes back to an older commit without `--rollback`. It looks
for the newest passing commit among the latest 30.

It uses the GitHub App `boopernet-release`, which can only write to this
repository. **Never let this App bypass a ruleset.** It must not be able to
approve or merge releases. The pull request leaves out commit messages, because
agents can write those.

Its key is the Podman secret `release_bot_key`. The script only mounts it in a
temporary, locked-down container, with no files from the Mac. There, it creates
a token that only works for this repository, and revokes it at the end.

## The deployer

```sh
deploy apply --dry-run   # show what would change
deploy apply             # deploy the approved release
deploy apply --retry     # also try a release that failed before
deploy up                # start what is recorded, with nothing fetched or built
deploy status
```

For each app that changed, `deploy apply`:

1. Checks the commit again, then builds it from its own clean copy, without
   secrets or cached layers.
2. Starts the new image on an isolated network with no way out, and checks its
   health. It gets `test_env` from `app.json`, but never the app's real secrets,
   volumes or ports. **`test_env` is public, so only use made-up values.** If that fails, the live container isn't touched.
3. Starts that exact image by its ID, then checks that container. If that fails,
   it restores the earlier image and config. The first release of an app has
   nothing to restore.

A release that failed or was interrupted isn't tried again until there is a new
one, or you use `--retry`. State is kept in
`~/.local/share/boopernet-deploy/state.json`. If that file is broken, the
deployer stops, because it couldn't roll back.

Because of that, step 2 doesn't check the real secrets. If one is missing or
wrong, the new container can fail in step 3, after the old one has stopped. Apps
that need a database or another service to start aren't supported yet.

### Automatic deploys

`deploy auto` asks GitHub for the commit on this repository's `main`. It only
deploys when that changed, or when a release is waiting for something to
finish, such as a workbench run. A LaunchAgent runs it every 5 minutes
(`infra/ops/install-deploy-agent.sh`), so **merging a release PR is the only
step**. It goes live within about 5 minutes.

```sh
deploy pause             # stop automatic deploys, for example while you use something
deploy resume            # start them again
deploy notify on         # phone notifications through ntfy; shows the topic to subscribe to
deploy notify test|off
```

A release that failed isn't tried again until there's a new one. Notifications
only say which app went live, failed or is waiting. Anyone who knows the topic
can read them, and it's only shown when you turn them on.

### Several release PRs at once

Each release PR changes one line of `release.json`, and those lines are next to
each other. Once one PR merges, git sees the others as conflicting. So after
`main` changes, `deploy auto` runs `propose --refresh`, which goes through the
bot's open release PRs:

- If the PR's app is unchanged on `main`, the PR is rebuilt as one new commit on
  `main` with only that app changed. It's the same release and the same diff,
  and the checks run again.
- If `main` changed that app since the PR was opened, the PR is closed with a
  comment, because what you'd approve is no longer what the PR showed.
  Propose again.
- PRs that aren't plain release PRs by the bot (another author, more than one
  commit, or other changes) are left alone and logged.

### Requests from the control plane

The workbench control plane's Services page can ask for a release PR. It never
gets the release bot's key and never writes here. Instead, it drops a small file
in `~/.local/share/boopernet-workbench/ops/requests/`. `deploy auto` runs
the installed `propose` for each valid request (at most 5 each run), even while
automatic deploys are paused. Its answer goes in `ops/results/`. The
LaunchAgent also runs `deploy auto` when that folder changes. A request can
only name an app and, optionally, a full commit. Rollbacks stay in the
terminal. **Merging the PR is still the approval.** At worst, a broken control
plane could open release PRs.

Each run also writes `ops/status.json`: what is live, what failed, the
approved release on `main`, and whether automatic deploys are paused. There are
no secrets in it.

### More complex apps

`app.json` can also have these settings. workbench uses all of them:

| Setting | What it does |
| --- | --- |
| `project` | The Compose project, if it isn't the app's name. If an app already runs under another name, **set this, or both versions will run** |
| `containerfile` | Where the app's Containerfile is, if it isn't at the top |
| `images` | More images to build from the same commit: a variable ending in `_IMAGE`, and a folder with a Containerfile. The compose file and the tool get the image IDs |
| `live_check` | A command that must work inside the live container, besides the health check |
| `tool` | A script in the app's repository that moves everything the deployer doesn't start itself |

The tool runs **on the Mac**, as you, from the approved commit. Its steps are
`<tool> release <step>`:

1. `test`: tests the new images. If it fails, nothing is changed. It must not
   use any secrets.
2. `busy`: exits with code 3 if a deployment would interrupt something. Nothing
   is changed, and you can run `deploy apply` again later. The deployer stops the
   app and asks again, as it could have started something in the meantime.
3. `backup`: saves a copy of its data. **The deployer never restores it**, as
   that could undo newer approvals.
4. `switch`: moves everything to the new images. The app stays stopped until
   this is done, so it can't start anything that would be interrupted. For
   workbench, this **restarts interactive sessions**.

Then the new app starts. If it's healthy, the tool is installed as
`bin/<tool's name>` next to `deploy`, and always uses the release's images. Use
that one, not one from a checkout.

If something fails after `switch` has started, the deployer stops the app, runs
the earlier release's `switch`, and starts the earlier app. If it's interrupted
(for example by a restart of the Mac), the app may be stopped, and some parts
may have moved. Check `deploy status`, then use `deploy apply --retry`.

### Installing and updating it

This also installs the release bot. Always run installed copies from an approved
commit, never ones from a checkout. Review the changes to `bin/` first, then:

```sh
commit=<full SHA on main>
home=~/.local/share/boopernet-deploy
mkdir -p -m 700 "$home/bin"
git fetch origin main && git merge-base --is-ancestor "$commit" origin/main &&
  for f in deploy propose; do
    git show "$commit:bin/$f" > "$home/bin/$f.new" &&
      chmod 755 "$home/bin/$f.new" && mv "$home/bin/$f.new" "$home/bin/$f" || break
  done
```

They don't update themselves.

## Tests

```sh
python3 -m unittest discover -s tests
```
