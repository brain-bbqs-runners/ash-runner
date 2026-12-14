#!/usr/bin/env bash
# Shares the tracking dataset between ingest jobs that run at the same time.
#
#   tracking.sh update [-- CMD...]  bring the hub up to date, run CMD in it, push what CMD committed
#   tracking.sh start KEY           give project KEY its worktree, on top of the hub's records branch
#   tracking.sh finish KEY          put KEY's commits on records and push them
#   tracking.sh disk                record the work drive's usage and push the disk-usage branch
#                                   (git and python3 only, so it needs no runner tools once the
#                                   hub exists; TRACKING_LOCK_WAIT seconds bounds its wait for
#                                   the lock, after which it skips this reading)
#
# The hub, $WORK_ROOT/ember-tracking, is one DataLad clone of the tracking
# dataset per host. It holds the annexed images and the records branch.
# Each project commits in its own git worktree,
# $WORK_ROOT/ember-tracking-jobs/<key>, on its own branch ingest/<key>, so
# the long datalad runs of different projects never share a git index. Its
# commits touch only records/<key>/ and state/<key>.json, so they always
# rebase cleanly onto records. Every step that changes the hub or a shared
# branch holds $WORK_ROOT/ember-tracking.lock, and every push retries over a
# fresh fetch, so several hosts can push to the one records branch.
#
# WORK_ROOT comes from the repository variable of that name and defaults to
# the job's workspace (see the README).
set -euo pipefail

root="${WORK_ROOT:-${GITHUB_WORKSPACE:?WORK_ROOT or GITHUB_WORKSPACE must be set}}"
hub="$root/ember-tracking"
url="${TRACKING_URL:-https://github.com/brain-bbqs/data-ingest-runner-tracking}"
scripts="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# hold_lock [SECONDS]: waits for the lock, at most SECONDS when given.
hold_lock() {
  mkdir -p "$root"
  exec 9> "$root/ember-tracking.lock"
  flock ${1:+-w "$1"} 9
}

ensure_hub() {
  # A clone without git-annex set up commits the .sif images to git
  # itself. Nothing in it was pushed (pushing fails without a git-annex
  # branch), so starting over loses nothing on GitHub.
  if [ -d "$hub" ] && ! git -C "$hub" config --get annex.uuid > /dev/null; then
    echo "::warning::ember-tracking had no git-annex set up, so it was re-cloned."
    rm -rf "$hub"
  fi
  [ -d "$hub" ] || datalad clone "$url" "$hub"
  # Set on every run, so a clone made under the runner's earlier name follows it.
  git -C "$hub" config user.name "ash-runner"
  git -C "$hub" config user.email "ash-runner@users.noreply.github.com"
  # datalad clone only sets up git-annex when the remote already has a
  # git-annex branch, which a brand-new tracking repo lacks.
  git -C "$hub" config --get annex.uuid > /dev/null || git -C "$hub" annex init "ember runner"
  # The runner commits to records, not main, so main's history holds only
  # the docs. The very first run branches records off main.
  git -C "$hub" fetch -q origin
  if ! git -C "$hub" rev-parse -q --verify refs/heads/records > /dev/null; then
    local start=HEAD
    git -C "$hub" rev-parse -q --verify refs/remotes/origin/records > /dev/null && start=refs/remotes/origin/records
    git -C "$hub" branch records "$start"
  fi
  [ "$(git -C "$hub" symbolic-ref -q --short HEAD)" = records ] || git -C "$hub" checkout -q records
  save_leftovers "$hub" "Saved what an interrupted step left in the hub"
}

# A killed job can leave files it never committed. They are kept as a
# commit of their own, since a clean tree is what lets a rebase run.
save_leftovers() {
  local dir="$1" message="$2"
  if [ -n "$(git -C "$dir" status --porcelain)" ]; then
    echo "::warning::$dir held uncommitted changes, saved as \"$message\"."
    datalad save -d "$dir" -m "$message" > /dev/null
  fi
}

# Puts the hub's own unpushed commits on top of what GitHub has. Unpushed
# commits are kept, as a failed push leaves them here for the next run.
catch_up() {
  git -C "$hub" fetch -q origin
  git -C "$hub" annex merge > /dev/null
  git -C "$hub" rev-parse -q --verify refs/remotes/origin/records > /dev/null || return 0
  if ! git -C "$hub" -c advice.skippedCherryPicks=false rebase -q refs/remotes/origin/records; then
    git -C "$hub" rebase --abort || true
    echo "::error::The hub's records branch no longer rebases onto GitHub's. Two hubs changed the same file, most likely one image. Resolve it in $hub by hand."
    return 1
  fi
}

# push REFSPEC...: pushes to the tracking dataset, retrying over a fresh
# fetch when another host pushed first.
push() {
  if [ -z "${TRACKING_TOKEN:-}" ]; then
    echo "::error::TRACKING_TOKEN is not set, so these records were committed on the runner but not pushed."
    return 1
  fi
  # Passed as git config through the environment, so the token is never
  # written to disk or put on a command line.
  local header attempt
  header="$(printf 'x-access-token:%s' "$TRACKING_TOKEN" | base64 -w0)"
  echo "::add-mask::$header"
  for attempt in 1 2 3 4 5; do
    if GIT_CONFIG_COUNT=1 \
      GIT_CONFIG_KEY_0="http.https://github.com/.extraheader" \
      GIT_CONFIG_VALUE_0="AUTHORIZATION: basic $header" \
      git -C "$hub" push -q origin "$@"; then
      return 0
    fi
    # Another host pushed first.
    echo "Push attempt $attempt failed, fetching and retrying."
    sleep $((attempt * 15))
    # Only records needs rebasing onto what the other host pushed.
    case " $* " in *" records "*) catch_up ;; esac
  done
  echo "::error::Could not push the tracking dataset after 5 attempts. Its commits stay on the runner and go up with the next push."
  return 1
}

unpushed() {
  [ -n "$(git -C "$hub" rev-list refs/heads/records --not --remotes=origin -- 2> /dev/null | head -1)" ] ||
    [ -n "$(git -C "$hub" rev-list refs/heads/git-annex --not --remotes=origin -- 2> /dev/null | head -1)" ]
}

worktree_of() {
  echo "$root/ember-tracking-jobs/${1//\//__}"
}

command="${1:-}"
shift || true
case "$command" in
  update)
    [ "${1:-}" != "--" ] || shift
    hold_lock
    ensure_hub
    catch_up
    if [ $# -gt 0 ]; then
      "$@"
    fi
    # Not fatal: what stays unpushed goes up with the job's own push.
    if unpushed && ! push records git-annex; then
      echo "::warning::The hub's new commits were not pushed yet."
    fi
    ;;
  start)
    key="${1:?usage: $0 start KEY}"
    worktree="$(worktree_of "$key")"
    branch="ingest/${key//\//__}"
    hold_lock
    ensure_hub
    git -C "$hub" worktree prune
    if ! git -C "$worktree" rev-parse --git-dir > /dev/null 2>&1; then
      mkdir -p "$(dirname "$worktree")"
      if git -C "$hub" rev-parse -q --verify "refs/heads/$branch" > /dev/null; then
        git -C "$hub" worktree add -q "$worktree" "$branch"
      else
        git -C "$hub" worktree add -q -b "$branch" "$worktree" records
      fi
    fi
    save_leftovers "$worktree" "[$key] Saved what an interrupted run left behind"
    if ! git -C "$worktree" -c advice.skippedCherryPicks=false rebase -q records; then
      git -C "$worktree" rebase --abort || true
      echo "::error::$branch does not rebase onto records. Resolve it in $worktree by hand."
      exit 1
    fi
    [ -z "${GITHUB_OUTPUT:-}" ] || echo "worktree=$worktree" >> "$GITHUB_OUTPUT"
    echo "Tracking worktree for $key: $worktree"
    ;;
  finish)
    key="${1:?usage: $0 finish KEY}"
    worktree="$(worktree_of "$key")"
    branch="ingest/${key//\//__}"
    # Nothing to put up when the start step never made a worktree.
    git -C "$worktree" rev-parse --git-dir > /dev/null 2>&1 || exit 0
    hold_lock
    ensure_hub
    catch_up
    save_leftovers "$worktree" "[$key] Saved what an interrupted run left behind"
    if ! git -C "$worktree" -c advice.skippedCherryPicks=false rebase -q records; then
      git -C "$worktree" rebase --abort || true
      echo "::error::$branch does not rebase onto records. Its commits stay there. Resolve it in $worktree by hand."
      exit 1
    fi
    git -C "$hub" merge -q --ff-only "$branch"
    push records git-annex
    ;;
  disk)
    # Touches only the disk-usage branch, never records, so it runs with
    # git and python3 alone and never waits on a rebase or git-annex.
    if ! hold_lock "${TRACKING_LOCK_WAIT:-}"; then
      echo "::notice::Skipped this disk usage reading: another job held $root/ember-tracking.lock for ${TRACKING_LOCK_WAIT:-}s."
      exit 0
    fi
    # Only a brand-new host lacks the hub, and making one needs the runner tools.
    if ! git -C "$hub" rev-parse --git-dir > /dev/null 2>&1; then
      if ! command -v datalad > /dev/null; then
        echo "::notice::Skipped this disk usage reading: $hub does not exist yet. The first ingest creates it."
        exit 0
      fi
      ensure_hub
    fi
    # Rewrites the disk-usage branch as one commit, so it is force-pushed
    # (the + refspec), and only it.
    # Named after the machine, not the runner, so a host's drive keeps one
    # line in the chart whichever of its runners measures it.
    python3 "$scripts/update_disk_usage.py" "$hub" "$root" \
      --threshold "${DISK_ALERT_PERCENT:-50}" --runner "$(hostname -s)"
    push +refs/heads/disk-usage:refs/heads/disk-usage
    ;;
  *)
    sed -n '2,7p' "$0" >&2
    exit 2
    ;;
esac
