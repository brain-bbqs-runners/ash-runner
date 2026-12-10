# ASH Runner

Self-hosted runner for BBQS [ASH (Automated Standardization Helper)](https://github.com/brain-bbqs/bbqs-ash). Each run checks out that repository and runs its `dispatch/dispatch.py`, which downloads each lab's incoming dandiset, converts new sessions and uploads the standardized output.

## Workflows

- **Scheduled Ingest** (`scheduled_ingest.yml`) runs daily on its cron.
- **Manual Ingest** (`manual_ingest.yml`) runs from the Actions tab. Its inputs are `dry_run`, `only` (one or more names, separated by spaces or commas, each a project key such as `talmo/slap-2m` or a lab name such as `talmo` for all of that lab's projects) and `ash_ref` (a branch, tag or SHA of the ASH repo, `main` by default).
- **Rebuild Runner Tools** (`rebuild_tools.yml`) installs the latest runner tools.
- **Runner Watchdog** (`runner_watchdog.yml`) emails when the ingest runners all go offline or one comes back.

The reusable `ingest.yml` lists the projects in the ASH repo's `dispatch/projects.json` and starts one job per project (`ingest_project.yml`), all at once. As many run at a time as there are idle runners. Each project has its own `concurrency` group, `ingest-<project>`, shared by both entry points. A project never overlaps itself, and a project that runs for days holds up no other. While a project runs, the next run of it waits, and a newer one replaces the waiting one. Dry runs never wait.

A failed or cancelled project job sends an email naming the project, as soon as that job ends. Once per real run, a `Disk` job records the work drive's usage on the tracking repository's `disk-usage` branch, beside the project jobs rather than after them, and Scheduled Ingest emails when it is at or above the threshold. Rows are tagged with the machine's hostname, whichever of its runners measured. The chart draws one line per host, so swapping hosts does not look like lost data, and the disk alert only looks at the host that just measured.

Rebuild Runner Tools has its own group and is safe while ingests run. Each install is its own folder under `~/ember-tools.d`. A job keeps the install it started with until it ends, a rebuild points new jobs at a new install, and an old install is deleted only once no job holds it.

### Running projects side by side

Projects share the host, so each job keeps out of the others' way.

- **Tracking dataset.** Each host keeps one clone, `$WORK_ROOT/ember-tracking`, which holds the images. Each project commits in its own git worktree of it, `$WORK_ROOT/ember-tracking-jobs/<project>`, on its own branch, so two long DataLad runs never share a git index. At its end a job rebases its commits onto `records` and pushes, retrying over a fresh fetch when another host pushed first. Its commits touch only that project's records and state, so the rebase never conflicts. Every step that changes the clone holds `$WORK_ROOT/ember-tracking.lock`. See `.github/scripts/tracking.sh`.
- **Images.** A job updates its project's images in the host's clone under that lock, so two jobs never pull one image at once. Dispatch then runs with `--pinned` and never changes them.
- **Disk.** Before each download a project claims the session's size under `$WORK_ROOT/ember-incoming/.claims`. A download goes ahead only when the free space, less the other projects' claims and `DISK_RESERVE_GB`, still holds it.
- **Shared dandisets.** Projects that share an incoming or standardized dandiset (`suthana/*`, `talmo/*`) keep a local copy per project, since each empties its copy between sessions.

## Runner setup

Everything below runs as one ordinary account, without sudo. All runners on a host run as that account, so they share its tools and can all write to the work folder.

The host needs `python3` (3.10+), `git`, `curl` and `flock` (util-linux). It also needs unprivileged user namespaces, so `unshare --user --map-root-user true` must succeed. Those are the only parts that may need an admin. Nothing else is installed by hand. The first job installs Apptainer, git-annex, DataLad, datalad-container and con-duct under `~/ember-tools.d`, without root.

### Work folder

Pick a folder that account owns on the big disk, keep other accounts out of it, and set the `WORK_ROOT` repository variable to its absolute path. On the current host:

```bash
mkdir -p /vol/storage/ember/ash-work
chmod 700 /vol/storage/ember/ash-work
```

with `WORK_ROOT` set to `/vol/storage/ember/ash-work`. It holds `ember-tracking`, `ember-tracking-jobs`, `ember-incoming` and `ember-standardized`. Without the variable, each runner keeps its own copies in its own workspace: another clone of the tracking dataset with its own copy of every image, and disk claims the other runners cannot see. The variable applies to every runner, so the folder must exist at that path on each host that runs ingests.

### Runners

A runner process runs one job at a time, so a host runs as many projects at once as it has runner processes. Each needs its own folder and registration:

```bash
# Registration token: Settings -> Actions -> Runners -> New self-hosted runner.
# One token registers any number of runners within its hour.
TOKEN=<REGISTRATION_TOKEN>
NAME=ember-pennbrains
# The version that settings page shows, e.g. 2.330.0.
VERSION=<RUNNER_VERSION>
for n in 1 2 3 4; do
  mkdir -p /vol/storage/ember/$NAME-$n && cd /vol/storage/ember/$NAME-$n
  curl -fsSL -o runner.tar.gz \
    "https://github.com/actions/runner/releases/download/v$VERSION/actions-runner-linux-x64-$VERSION.tar.gz"
  tar xzf runner.tar.gz && rm runner.tar.gz
  ./config.sh --url https://github.com/brain-bbqs-runners/ash-runner --token "$TOKEN" \
    --name "$NAME-$n" --labels ember,ingest --unattended
  nohup "$PWD/run.sh" >> runner.log 2>&1 &
done
```

The runners register with `--labels ember,ingest` and get `self-hosted` on their own, the three labels every job asks for. They auto-update themselves after that.

`nohup` keeps them running after logout, but not across a reboot. To start them again after one, add a line per runner with `crontab -e`:

```
@reboot cd /vol/storage/ember/ember-pennbrains-1 && "$PWD/run.sh" >> runner.log 2>&1
@reboot cd /vol/storage/ember/ember-pennbrains-2 && "$PWD/run.sh" >> runner.log 2>&1
@reboot cd /vol/storage/ember/ember-pennbrains-3 && "$PWD/run.sh" >> runner.log 2>&1
@reboot cd /vol/storage/ember/ember-pennbrains-4 && "$PWD/run.sh" >> runner.log 2>&1
```

Each is started by its full path, so `pkill -f /vol/storage/ember/ember-pennbrains-1/` stops that one and its listener. Stopping a runner ends the job it is running. Where an admin can set it up, `sudo ./svc.sh install && sudo ./svc.sh start` in each folder runs them as system services instead.

How many: 4 runners in all is a good start, and 6 the most worth having. There are 13 projects, but most finish in minutes on a day with nothing new, so only the few with real work hold a runner for long. Each busy job holds one session's inputs and output on disk, keeps a few cores busy in its conversion, and shares the host's network with the others' downloads and uploads. With about 57 TB free on `/vol/storage`, the disk is not the limit. Check `nproc` and `free -g` before going past 4: allow about 4 cores and 32 GB of RAM per runner, more if a lab's conversion is known to be heavy. `DISK_RESERVE_GB` (1000 by default) is the room kept free for conversion output.

What the shared paths mean when several runners run as one account:

- `~/ember-tools.d` is shared by every runner of that account. The first job to need it installs it while the others wait on its lock. A job keeps the install it started with, and Rebuild Runner Tools adds a new install beside the old ones. The `~/ember-tools` folder older versions of this workflow used is no longer read, and can be deleted once no job from before this change is running.
- `$WORK_ROOT/ember-tracking` is the host's one clone of the tracking dataset, shared by all its runners. The worktrees under `$WORK_ROOT/ember-tracking-jobs` are one per project, and a project's worktree is only ever used by one job at a time, since the project never overlaps itself. They stay between runs. A worktree whose push failed keeps its commits for the next run.
- Each runner's own `_work` folder holds only its checkouts of this repository and ASH.

### Replacing a runner that holds ingest data

Move its data out of its folder first, since that folder goes when the runner does. Wait until it runs no job, stop its `run.sh`, then in its folder:

```bash
./config.sh remove --token <REMOVAL_TOKEN>   # from that runner's page under Settings -> Actions -> Runners
ls -d _work/*/*/ember-*                      # where its data is
mv _work/<repo>/<repo>/ember-* /vol/storage/ember/ash-work/
```

Check with `df` that the runner folder and the work folder are on the same filesystem first, so `mv` is a rename rather than a copy. git-annex keeps its stored files read-only, so deleting the old folder afterwards needs `chmod -R u+w` on it first. Then set `WORK_ROOT`, register the new runners, and delete `~/ember-tools`.

## Why doesn't this repository allow pull requests from external forks?

A pull request from a fork could run hostile code on this self-hosted runner and reach its secrets. Please raise an issue instead.
