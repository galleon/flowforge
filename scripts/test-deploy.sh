#!/usr/bin/env bash
# Exercise recovery without touching Docker or the network.
set -euo pipefail
export FLOWFORGE_STATE
FLOWFORGE_STATE=$(mktemp -d)
trap 'rm -rf -- "$FLOWFORGE_STATE"' EXIT
cd "$(dirname "$0")"
state=$FLOWFORGE_STATE
export state
echo "$PWD" > "$state/root"
echo https://test.invalid > "$state/url"
for release in old new; do
  mkdir "$state/$release"
  echo "$release" > "$state/$release/revision"
  for service in api worker ui whisper; do echo "$release" > "$state/$release/$service.id"; done
done
ln -s "$state/new" "$state/current"
ln -s "$state/old" "$state/previous"
docker() {
  case "$1" in
    image) return 0;;
    compose)
      if [[ "$*" == *"/old/base.yml"* ]]; then echo old; else echo new; fi > "$state/live";;
    inspect) echo "true $(cat "$state/live")";;
  esac
}
curl() {
  case "$*" in
    */api/health) echo '{"status":"ok"}';;
    */revision.txt) cat "$state/live";;
    */oauth/token) echo 204;;
    */api/mcp) if [[ -f $state/fail && $(cat "$state/live") == old ]]; then echo 200; else echo 403; fi;;
    *) echo /assets/;;
  esac
}
sleep() { :; }
export -f docker curl sleep
touch "$state/fail"
if ./deploy.sh rollback; then exit 1; else test "$?" = 1; fi
test "$(cat "$state/live")" = new
./deploy.sh check
rm "$state/fail"
./deploy.sh rollback
test "$(cat "$state/live")" = old
./deploy.sh check
test "$(readlink "$state/previous")" = "$state/new"
