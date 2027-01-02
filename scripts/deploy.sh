#!/usr/bin/env bash
# Upgrade an existing single-replica Compose voice stack. See docs/deployment.md.
set -euo pipefail
state=${FLOWFORGE_STATE:-$HOME/.local/state/flowforge}
mkdir -p "$state"
exec 9>"$state/lock"
flock -n 9 || { echo "Another deployment is running" >&2; exit 1; }
services=(api worker ui whisper)

compose() {
  local dir=$1
  shift
  docker compose -p flowforge --project-directory "$root" --env-file "$root/.env" \
    --profile voice -f "$dir/base.yml" -f "$dir/images.yml" "$@"
}

probe() {
  curl --silent --max-time 8 "$@"
}

healthy() {
  local dir=$1 service
  for service in "${services[@]}"; do
    [[ $(docker inspect -f '{{.State.Running}} {{.Image}}' "flowforge-$service-1") == "true $(cat "$dir/$service.id")" ]] || return 1
  done
  probe -f "$url/api/health" | grep -Eq '"status" *: *"ok"' || return 1
  probe -f "$url/" | grep -q '/assets/' || return 1
  [[ -f $dir/revision ]] || return 0 # initial, unversioned installation
  [[ $(probe -f "$url/revision.txt") == "$(cat "$dir/revision")" ]] || return 1
  local headers=(-H 'Origin: https://inspector.invalid' -H 'Access-Control-Request-Method: POST' -X OPTIONS -o /dev/null -w '%{http_code}')
  [[ $(probe "${headers[@]}" "$url/oauth/token") == 204 ]] || return 1
  [[ $(probe "${headers[@]}" "$url/api/mcp") == 403 ]]
}

activate() {
  local dir=$1
  compose "$dir" up -d --no-deps --no-build --pull never "${services[@]}" || return 1
  for attempt in {1..20}; do
    if healthy "$dir"; then return 0; fi
    sleep 3
  done
  return 1
}

pin() {
  local dir=$1 service=$2 image=$3
  docker image inspect -f '{{.Id}}' "$image" > "$dir/$service.id"
  printf '  %s:\n    image: %s\n    build: !reset null\n' "$service" "$image" >> "$dir/images.yml"
}

case ${1:-} in
  deploy)
    cd "$(git rev-parse --show-toplevel)"
    root=$(realpath "${FLOWFORGE_ROOT:-$PWD}")
    url=${FLOWFORGE_URL:?Set FLOWFORGE_URL to the public HTTPS origin}
    [[ -f $root/.env && $url == https://* ]] || exit 1
    url=${url%/}
    sha=$(git rev-parse HEAD)
    target=$(mktemp -d "$state/$sha.XXXXXXXX")
    src=$(mktemp -d)
    trap 'rm -rf -- "$src"' EXIT
    git archive "$sha" docker-compose.yml backend frontend services/whisper | tar -x -C "$src"
    cp "$src/docker-compose.yml" "$target/base.yml"
    echo services: > "$target/images.yml"
    echo "$sha" > "$target/revision"
    for service in api ui whisper; do
      case $service in api) context=backend;; ui) context=frontend;; whisper) context=services/whisper;; esac
      image=flowforge-$service:$sha
      if ! docker image inspect "$image" >/dev/null 2>&1; then
        docker build --build-arg VITE_GIT_SHA="$sha" -t "$image" "$src/$context"
      fi
      pin "$target" "$service" "$image"
    done
    pin "$target" worker "flowforge-api:$sha"
    sh frontend/test-proxy.sh "flowforge-ui:$sha"
    compose "$target" config -q
    if [[ ! -L $state/current ]]; then
      initial=$(mktemp -d "$state/baseline.XXXXXXXX")
      cp "$root/docker-compose.yml" "$initial/base.yml"
      echo services: > "$initial/images.yml"
      for service in "${services[@]}"; do
        id=$(docker inspect -f '{{.Image}}' "flowforge-$service-1")
        image=flowforge-$service:baseline-${id#sha256:}
        docker tag "$id" "$image"
        pin "$initial" "$service" "$image"
      done
      compose "$initial" config -q
      healthy "$initial"
      ln -s "$initial" "$state/current"
    fi
    printf '%s\n' "$root" > "$state/root"
    printf '%s\n' "$url" > "$state/url"
    install -m 755 scripts/deploy.sh "$state/deploy.sh"
    ;;
  rollback|check)
    root=$(cat "$state/root")
    url=$(cat "$state/url")
    if [[ $1 == check ]]; then healthy "$state/current"; readlink "$state/current"; exit; fi
    target=$(readlink -e "$state/previous")
    ;;
  *) echo "Usage: $0 deploy|check|rollback" >&2; exit 2;;
esac

old=$(readlink -e "$state/current")
for dir in "$old" "$target"; do
  for service in "${services[@]}"; do
    docker image inspect "$(cat "$dir/$service.id")" >/dev/null
  done
done
if activate "$target"; then
  ln -sfnT "$old" "$state/previous"
  ln -sfnT "$target" "$state/current"
  echo "Healthy at $url ($target)"
else
  echo "Deployment failed, restoring $old" >&2
  activate "$old" || { echo "Recovery failed, inspect docker compose logs" >&2; exit 2; }
  exit 1
fi
