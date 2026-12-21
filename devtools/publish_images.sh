#!/usr/bin/env bash
# The pipeline images of a released version, on GitHub's container registry as ghcr.io/<GitHub owner>/<image>:<version>.
#   ./devtools/publish_images.sh push v1.0.0   # images built here (.github/workflows/release-images.yml does this)
#   ./devtools/publish_images.sh pull v1.0.0   # instead of building: fetch them, tagged as build_images.sh tags them
# Not gwashub/gwama and gwashub/metal: METAL's source may not be passed on without its author's written permission, and
# GWAMA's gives no licence. Everyone builds those two (a few minutes); pull does it at the end.
# ONLY_PLATFORM=linux/amd64 takes just the images for one platform. REGISTRY overrides ghcr.io/ihi-comp-med.
set -euo pipefail
cd "$(dirname "$0")/.."
NOT_PUBLISHED="gwashub/gwama gwashub/metal"
ACTION=${1:-}; VERSION=${2:-}; REGISTRY=${REGISTRY:-ghcr.io/ihi-comp-med}
if [[ ! "$ACTION" =~ ^(push|pull)$ ]] || [ -z "$VERSION" ]; then
  echo "Usage: publish_images.sh push|pull <version>" >&2; exit 2
fi
ALL=$(.venv/bin/python -c "from pipeline.runner.catalog import load_images; print(' '.join(f'{r}={i[\"platform\"]}' for r, i in sorted(load_images().items())))")
for LINE in $ALL; do
  REF=${LINE%%=*}; PLATFORM=${LINE#*=}
  if [ -n "${ONLY_PLATFORM:-}" ] && [ "$ONLY_PLATFORM" != "$PLATFORM" ]; then continue; fi
  if [[ " $NOT_PUBLISHED " == *" $REF "* ]]; then continue; fi
  echo "== $ACTION $REGISTRY/$REF:$VERSION ($PLATFORM)"
  if [ "$ACTION" = push ]; then
    docker tag "$REF" "$REGISTRY/$REF:$VERSION"
    docker push -q "$REGISTRY/$REF:$VERSION"
  else
    docker pull -q --platform "$PLATFORM" "$REGISTRY/$REF:$VERSION"
    docker tag "$REGISTRY/$REF:$VERSION" "$REF"
  fi
done
if [ "$ACTION" = pull ]; then ./devtools/build_images.sh $NOT_PUBLISHED; fi
