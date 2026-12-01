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
| `apps/<name>/app.json` | The port and path that must answer 200 |
| `bin/deploy` | The deployer |

An app has the same name as its repository. Each app has one container.

## Approving a release

1. Change a commit in `release.json` or a file in `apps/` in a pull request.
2. The `result` check confirms that each commit is on its app's `main` and that
   all its outside images are pinned by digest. The run's summary links to the
   changes, and says if a release goes back to an older commit. It uses the
   deployer on `main`, so a pull request can't change how it's checked.
3. Review those changes **and any changes to `apps/`**, then merge. Later
   commits in the app aren't included.

To roll back, approve a release with the older commit. **Data isn't rolled
back.**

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
   health. If that fails, the live container isn't touched.
3. Starts that exact image by its ID, then checks that container. If that fails,
   it restores the earlier image and config. The first release of an app has
   nothing to restore.

A release that failed or was interrupted isn't tried again until there is a new
one, or you use `--retry`. State is kept in
`~/.local/share/boopernet-deploy/state.json`. If that file is broken, the
deployer stops, because it couldn't roll back.

Apps that need secrets or a database to start aren't supported yet, because the
health check in step 2 runs without them.

### Installing and updating it

Always run an installed copy from an approved commit, never one from a checkout.
Review the changes to `bin/deploy` first, then:

```sh
commit=<full SHA on main>
home=~/.local/share/boopernet-deploy
mkdir -p -m 700 "$home/bin"
git fetch origin main && git merge-base --is-ancestor "$commit" origin/main &&
  git show "$commit:bin/deploy" > "$home/bin/deploy.new" &&
  chmod 755 "$home/bin/deploy.new" && mv "$home/bin/deploy.new" "$home/bin/deploy"
```

It doesn't update itself.

## Tests

```sh
python3 -m unittest discover -s tests
```
