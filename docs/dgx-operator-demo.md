# Run the synthetic operator demo on DGX Spark

This tutorial installs the operator prototype from draft PR #4 on an NVIDIA DGX Spark for a
local, synthetic-only demonstration. It does not install the full call-center pilot.

**Scope:** run these steps in a terminal on the DGX Spark and use a browser on that same machine.
Every listener must remain on loopback. Access from another PC, a LAN binding, a tunnel, real
providers, real credentials, real citizen data, and production cutover are outside this guide.

The startup fix in commit `49e2296` is required. The guide has not been executed on DGX hardware;
the Docker builds below are the required on-device smoke test and remain **NOT RUN** until you run
them successfully.

## Automated installation

Instead of the manual steps below, paste this once in your SSH session on the Spark:

```bash
git clone --branch vibe/dda-operator-webui-c9bf98 --single-branch \
  https://github.com/mohammedkhodr-ux/inbound-call-workflow.git \
  "$HOME/dda-operator-demo" && \
cd "$HOME/dda-operator-demo" && \
bash tools/dgx_operator_demo_up.sh
```

The installer performs the ARM64 checks and builds, starts loopback-only Postgres, migrates and
seeds the synthetic data, starts the app, and rejects any new non-loopback listener. It leaves the
demo running and prints its log and stop commands. It is non-interactive: Docker access and Mistral
CLI authentication are prerequisites, and it stops with exact instructions instead of prompting for
credentials. Existing Postgres containers are reused only after exact image, command, network,
volume, and port checks. Rerun the same script from the repository directory for an installation
health check that verifies the recorded process, readiness, database ownership, and loopback
listeners. It does not enable LAN access.

## Prerequisites

- A DGX Spark with its existing NVIDIA DGX OS or another NVIDIA-supported Ubuntu installation.
- A user account that can run Docker, Git, and curl. NVIDIA documents Docker and the NVIDIA
  Container Toolkit as preinstalled on DGX Spark. The installer uses Docker directly or non-
  interactive `sudo -n`; configure group membership or run `sudo -v` beforehand if needed.
- An authenticated Mistral CLI. Run `mistral login` yourself before the installer if
  `mistral context show` fails; the installer never starts an interactive login.
- Access to the GitHub repository. If it is private, authenticate with your own GitHub credentials;
  do not paste tokens into chat or command output.
- Internet access for the pinned tools and container images.

NVIDIA specifies a 20-core ARM64 processor. Canonical and Arm independently confirm the ARM
platform, so select `linux/arm64` images, not `linux/amd64` images.

## 1. Verify the host and Docker

```bash
uname -m
. /etc/os-release && printf '%s\n' "$PRETTY_NAME"
docker version
docker buildx version
git --version
curl --version | head -1
```

Continue only when `uname -m` returns `aarch64` and both Docker client and server respond. Do not
reinstall or upgrade the operating system as part of this demo. If Docker is missing or fails,
resolve that using NVIDIA's DGX Spark documentation before continuing.

Confirm that the dedicated demo port is unused:

```bash
ss -ltnp | grep ':55432' || true
```

If the command returns a listener, stop and choose a different loopback port throughout this guide.

## 2. Clone the prototype

```bash
git clone --branch vibe/dda-operator-webui-c9bf98 --single-branch \
  https://github.com/mohammedkhodr-ux/inbound-call-workflow.git \
  "$HOME/dda-operator-demo"
cd "$HOME/dda-operator-demo"
git merge-base --is-ancestor 49e2296 HEAD
printf 'Prototype commit: '; git rev-parse HEAD
```

The ancestor check must exit successfully. Record the printed commit for your installation notes.

## 3. Install the pinned tools

Install the Mistral CLI if it is not already available:

```bash
curl -fsSL https://mistral.ai/cli/install.sh | MISTRAL_INSTALL_BUN=1 bash
export PATH="$HOME/.mistral/bin:$HOME/.bun/bin:$HOME/.local/bin:$PATH"
mistral login
mistral context show
```

Confirm that the organization and workspace are the ones you intend to use. Install `uv` 0.13.7 if
it is not already available; that release publishes an ARM64 Linux binary:

```bash
curl --proto '=https' --tlsv1.2 -LsSf \
  https://releases.astral.sh/github/uv/releases/download/0.13.7/uv-installer.sh | sh
export PATH="$HOME/.local/bin:$PATH"
uv --version
```

From the repository root, install both workspaces with the repository wrapper:

```bash
bun run install-all
bunx nx run web:gen-routes
```

The wrapper selects Bun 1.4.4 and maps `aarch64` to its ARM64 Linux package. Do not substitute a
bare `bun install` or `uv sync`.

## 4. Check ARM64 manifests and build every image

Docker Hub blocked automated reading during preparation of this guide, so do not assume that a
familiar tag supports ARM64. Inspect every exact tag on the DGX Spark:

```bash
(
for image in \
  python:3.14-slim \
  ghcr.io/astral-sh/uv:0.13.7 \
  node:26-slim \
  oven/bun:1.4.4 \
  postgres:17
do
  printf '\n%s\n' "$image"
  if ! docker buildx imagetools inspect "$image" | grep -q 'Platform:.*linux/arm64'; then
    printf 'Missing linux/arm64 manifest: %s\n' "$image" >&2
    exit 1
  fi
done
)
```

Stop if any image lacks an ARM64 manifest. Do not emulate an AMD64 image. Authenticate to the
relevant registry yourself if a pull is denied or rate-limited.

Build all three application images natively for ARM64. These builds are mandatory before any real
deployment and are the currently unexecuted Docker smoke test:

```bash
docker buildx build --platform linux/arm64 --load \
  -f deploy/docker/Dockerfile.api --target api \
  -t dda-operator-api:arm64 .

docker buildx build --platform linux/arm64 --load \
  -f deploy/docker/Dockerfile.worker --target workflows \
  -t dda-operator-worker:arm64 .

docker buildx build --platform linux/arm64 --load \
  -f deploy/docker/Dockerfile.web --target runtime \
  --build-arg VITE_API_URL= \
  -t dda-operator-web:arm64 .
```

Confirm the resulting images:

```bash
for image in dda-operator-api:arm64 dda-operator-worker:arm64 dda-operator-web:arm64; do
  docker image inspect "$image" --format '{{.Os}}/{{.Architecture}}'
done
```

Every result must be `linux/arm64`. This guide builds but does not run these images; the local demo
below uses the supported `mistral dev` composition.

## 5. Start disposable loopback-only Postgres

The following uses host networking only so Postgres can bind explicitly to IPv4 loopback. It does
not publish a port on the LAN. The credentials are disposable demo values, not reusable secrets.

```bash
docker run -d --name dda-operator-demo-postgres \
  --network host \
  -e POSTGRES_USER=postgres \
  -e POSTGRES_PASSWORD=postgres \
  -e POSTGRES_DB=postgres \
  -v dda-operator-demo-pgdata:/var/lib/postgresql/data \
  postgres:17 postgres -c listen_addresses=127.0.0.1 -c port=55432

timeout 60 bash -c 'until docker exec dda-operator-demo-postgres \
  pg_isready -h 127.0.0.1 -p 55432 -U postgres; do sleep 2; done'

ss -ltnp | grep ':55432'
```

The listener must be `127.0.0.1:55432`. Stop immediately if it is bound to `0.0.0.0`, `*`, `::`, or
`192.168.86.95`:

```bash
docker stop dda-operator-demo-postgres
```

## 6. Migrate and seed synthetic data

```bash
export DATABASE_URL='postgresql+asyncpg://postgres:postgres@127.0.0.1:55432/postgres'
export OPERATOR_DEMO_ENABLED=true
export OPERATOR_SESSION_TTL_SECONDS=3600
export TELEMETRY_ENABLED=false
export MISTRAL_SDK_TELEMETRY=false
export MISTRAL_SECRETS_ENABLED=false
export TEMPORAL_PAYLOAD_ENCRYPTION=null
export HOST=127.0.0.1
export VITE_API_URL=

bunx nx run db:migrate
bash tools/uv.sh run --no-sync --all-packages \
  python -m dda_call_center.operator.demo
```

The first seed reports `created=true`. A repeated seed must report `created=false` and change
nothing. All identities, contact values, calls, and tickets are synthetic; ServiceNow is an
in-memory mock.

## 7. Start the app and verify every listener

```bash
mistral dev --filter web,api --no-open --json
```

Leave this process in the foreground. In a second terminal on the DGX Spark, inspect all new
listeners:

```bash
ss -ltnp
```

Every new API, web, and gateway listener must be on `127.0.0.1` or `::1`. Stop the app with Ctrl+C
if any listener uses `0.0.0.0`, `*`, `::`, or the LAN address `192.168.86.95`. Do not open the
console through the LAN address and do not create a tunnel.

When every listener is loopback-only, open the loopback gateway URL printed by `mistral dev` in a
browser on the DGX Spark. Complete any Mistral gateway sign-in prompt, then choose the operator
**Sign in** action and use the allowlisted identity:

```text
synthetic-operator
```

Verify that:

- the queue contains three synthetic calls, including English and Arabic examples;
- call detail and the delivery-failure review example open correctly;
- contact details appear only after the explicit audited reveal;
- work notes and escalation require reasons and behave idempotently on retry;
- Arabic switches to RTL; and
- no close-ticket action exists.

## 8. Stop the demo

Press Ctrl+C in the `mistral dev` terminal, then run:

```bash
docker stop dda-operator-demo-postgres
```

The named volume preserves the disposable demo data for a later restart. Delete the container or
volume only when you explicitly intend to discard that data.

## References

- [NVIDIA DGX Spark hardware overview](https://docs.nvidia.com/dgx/dgx-spark/hardware.html)
- [NVIDIA DGX Spark porting guide: system overview](https://docs.nvidia.com/dgx/dgx-spark-porting-guide/latest/overview.html)
- [NVIDIA Container Runtime for Docker on DGX Spark](https://docs.nvidia.com/dgx/dgx-spark/nvidia-container-runtime-for-docker.html)
- [Canonical: DGX Spark on an Ubuntu base](https://ubuntu.com/blog/nvidia-dgx-spark-ubuntu-base)
- [Arm-powered AI workstations](https://www.arm.com/markets/consumer-technologies/ai-workstations)
- [Docker multi-platform builds](https://docs.docker.com/build/building/multi-platform/)
- [Docker buildx imagetools inspect](https://docs.docker.com/reference/cli/docker/buildx/imagetools/inspect/)
- [uv 0.13.7 release and ARM64 assets](https://github.com/astral-sh/uv/releases/tag/0.13.7)
