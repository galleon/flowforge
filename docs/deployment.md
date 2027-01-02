# Upgrading the voice installation behind Caddy

Use this for the existing Linux Compose project named `flowforge` with one API,
worker, UI and Whisper container. Docker Compose must support the !reset tag.
Keep Caddy pointing at the UI on port 3000. Use the same Docker context and
user for every release. Keep the existing checkout with its .env file on disk.
Check for migrations and back up the database before upgrading. This script
does not run or reverse migrations. Only use it across compatible schemas and
unchanged environment settings. Expect a short interruption during recreation.

From the release checkout, with HEAD set to the commit to deploy, run

    export FLOWFORGE_ROOT=/home/galleon/code/flowforge
    export FLOWFORGE_URL=https://flowforge.altamind.io
    scripts/deploy.sh deploy

The script builds from a Git archive, ignoring uncommitted changes. It tags
local images by commit, uses the API image for the worker and tests the UI
proxy before switching. Keep these tags intact. The first run captures the
four running images and assumes the original Compose file in FLOWFORGE_ROOT
with no overrides except image tags. Kokoro, storage, Temporal and other
services stay running. The sidebar shows the UI package version and commit.

Each release retains its Compose file, pins and image IDs under
~/.local/state/flowforge (override with FLOWFORGE_STATE). Use the saved script
even after deleting the build checkout. It reads the original .env in place.

    ~/.local/state/flowforge/deploy.sh check
    ~/.local/state/flowforge/deploy.sh rollback

Checks compare running image IDs, fetch the home page and API health over
HTTPS, and verify revision.txt, OAuth preflight and rejection of an unknown
MCP origin. The unversioned baseline skips the last three probes. Failed
activation attempts restore the prior release. A successful rollback swaps
current and previous. Run scripts/test-deploy.sh to simulate failed and
successful rollback locally. Avoid plain Compose rebuilds of these services
or pruning release images. If interrupted mid-switch, inspect the current
link and container IDs before re-running the deployment.

After deployment open the customer service chat in a microphone-enabled
browser. Check English transcription, spoken captions, mute and interruption.
The automated deployment probes cannot evaluate the quality of lip sync.
