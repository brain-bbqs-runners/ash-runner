#!/usr/bin/env bash
# Installs the runner's tools (Apptainer and git-annex from conda-forge via
# micromamba, DataLad, datalad-container and con-duct from PyPI) under
# ~/ember-tools.d, with no root needed.
#
#   setup-tools.sh            install only if no complete install exists yet
#   setup-tools.sh --rebuild  install the latest versions as a new install
#
# Each install is its own folder, ~/ember-tools.d/<UTC stamp>, and
# ~/ember-tools.d/current points at the newest. Inside a GitHub Actions job
# the script puts that install's bin on PATH for the job's later steps and
# holds a shared lock on it until the job ends. A rebuild points `current`
# at a new install and deletes only the old installs no job holds, so it
# never pulls the tools out from under a running ingest. Every runner
# process of one account on one host shares these installs.
#
# ~/ember-tools.d/.lock serializes the install and cleanup only. It is
# released before the script exits, and nothing left running in the
# background may hold it, or every other job's setup waits for this job.
set -euo pipefail

base="$HOME/ember-tools.d"
rebuild=false
case "${1:-}" in
  "") ;;
  --rebuild) rebuild=true ;;
  *) echo "usage: $0 [--rebuild]" >&2; exit 2 ;;
esac

mkdir -p "$base"
exec 9> "$base/.lock"
if ! flock -w 1800 9; then
  echo "::error::Waited 30 minutes for $base/.lock, which another job's tools setup still holds. Check that job, or the host for a stuck setup-tools.sh, then re-run this one." >&2
  exit 1
fi

install() {
  # Built in place: a conda environment hardcodes its own prefix, so it
  # can't be built elsewhere and moved here.
  local prefix scratch status=0
  prefix="$base/$(date -u +%Y%m%dT%H%M%SZ)"
  scratch="$(mktemp -d)"
  {
    curl -fsSL -o "$scratch/micromamba" \
      https://github.com/mamba-org/micromamba-releases/releases/latest/download/micromamba-linux-64 &&
      chmod +x "$scratch/micromamba" &&
      "$scratch/micromamba" create -y -q -r "$scratch/root" -p "$prefix" \
        -c conda-forge apptainer git-annex python=3.12 pip &&
      "$prefix/bin/pip" install -q datalad datalad-container con-duct
  } || status=$?
  rm -rf "$scratch"
  if [ "$status" -ne 0 ]; then
    rm -rf "$prefix"
    return "$status"
  fi
  ln -sfn "$(basename "$prefix")" "$base/current.new"
  mv -T "$base/current.new" "$base/current"
}

if $rebuild || [ ! -x "$base/current/bin/duct" ]; then
  install
fi

tools="$(readlink -f "$base/current")"

# Older installs that no running job holds.
for old in "$base"/2*; do
  if [ -d "$old" ] && [ "$old" != "$tools" ] && flock -xn "$old/.in-use" true 2> /dev/null; then
    rm -rf "$old"
  fi
done

if [ -n "${GITHUB_PATH:-}" ]; then
  # Held by a background process that the runner ends with the job. Taken
  # while the install lock is still held, so no rebuild can delete this
  # install before the hold starts. 9>&- keeps the install lock out of it.
  nohup flock -s "$tools/.in-use" sleep infinity 9>&- > /dev/null 2>&1 &
  held=false
  for _ in $(seq 100); do
    if ! flock -xn "$tools/.in-use" true 2> /dev/null; then
      held=true
      break
    fi
    sleep 0.1
  done
  if ! $held; then
    echo "::error::Could not hold $tools/.in-use, so a rebuild could delete the tools under this job." >&2
    exit 1
  fi
  echo "$tools/bin" >> "$GITHUB_PATH"
fi

# Setup is done: let other jobs' setup steps in.
exec 9>&-
echo "Runner tools: $tools"
