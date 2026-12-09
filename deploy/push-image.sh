#!/usr/bin/env bash
# Build the executor image from the commit at HEAD and push it to OCIR, tagged with that
# commit. Run it off the VM (README "Deploying"): building the toolchains must not compete
# with Redis for the VM's memory. Arguments go to docker build, e.g. --network=host.
#
#   docker login <region>.ocir.io     # once; user <namespace>/<user name>, an auth token
#   EXECUTOR_REPO=<region>.ocir.io/<namespace>/codinglemons-executor deploy/push-image.sh
#
# The build context is `git archive HEAD`, a clean checkout of the commit, never the
# working tree. A tag is pushed once: the VM's image for a commit can't change under it.
set -euo pipefail
: "${EXECUTOR_REPO:?set EXECUTOR_REPO to <region>.ocir.io/<namespace>/<repository>}"
cd "$(git rev-parse --show-toplevel)"
image="$EXECUTOR_REPO:$(git rev-parse HEAD)"

git diff --quiet HEAD || echo "Uncommitted changes are not in the image: it is built from HEAD." >&2
# Only a registry that answers "no such manifest" lets the push go on: an error that
# hides the answer (login, network) refuses, rather than risk pushing a tag twice.
if found=$(docker manifest inspect "$image" 2>&1); then
    echo "$image is already in the registry, and a tag is never pushed twice. Deploy it as it is." >&2
    exit 1
elif [[ $found != *"no such manifest"* ]]; then
    echo "Can't tell whether $image is in the registry: $found" >&2
    exit 1
fi
git archive HEAD | docker build --platform=linux/amd64 -t "$image" "$@" -
docker push "$image"
echo "Pushed $image"
