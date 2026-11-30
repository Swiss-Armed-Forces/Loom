# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

**Loom** is an open-source document search engine that automates indexing of data sources, performs OCR,
extracts content and metadata, and offers powerful search capabilities with RAG chatbot functionality.
It's designed for ephemeral, secure, task-specific deployments - not as a long-running production service.

Key architectural principles:

- No upgrade path guarantees (deploy fresh, analyze, shut down)
- No user management (all users fully trusted)
- Not suitable for public exposure (trusted environment only)
- Modular, extensible toolkit approach

## Architecture

Loom uses a microservices architecture running on Kubernetes (via minikube for single-node deployments):

### Backend Services (Python)

The backend is organized into four Poetry-managed packages in `backend/`:

1. **common** - Shared infrastructure used by all other packages:
    - Celery app configuration and task infrastructure
    - Repository patterns (Elasticsearch via `es_repository.py`)
    - Services: file storage, encryption, queuing
    - Models and domain objects
    - Message queue integration (RabbitMQ via `pubsub_service.py`)

2. **api** - FastAPI REST API (`backend/api/api/`):
    - Entry point: `main.py` and `api.py`
    - Routes in `routers/` directory
    - OpenAPI schema generation for frontend TypeScript types
    - Prometheus metrics integration

3. **worker** - Celery worker for file processing (`backend/worker/worker/`):
    - `index_file/` - File content extraction and indexing pipeline
    - `ai/` - AI-powered summarization, RAG, and translation
    - `create_archive/` - Archive generation tasks
    - `periodic/` - Scheduled background tasks
    - Entry point: `main.py` with Celery tasks in `tasks.py`

4. **crawler** - Watches S3 buckets and schedules file processing:
    - Monitors uploaded files via polling and triggers worker tasks

### Task Queue Architecture

Loom uses **Celery** with **RabbitMQ** as the message broker. Tasks flow through a dead-letter chain:

- Regular queues for task execution
- Graveyard queue for tasks that exceeded the regular delivery limit
- Dead queue for tasks that exceeded the graveyard delivery limit
- Abyss queue for unprocessable tasks (no worker consumes; messages expire via TTL)
- Delivery limits are configurable via `settings.py`; queue wiring in `common/celery_app.py`

### Frontend (TypeScript/React)

Located in `Frontend/`:

- Built with Vite + React + TypeScript
- API types auto-generated from backend OpenAPI schema
- Uses pnpm for package management (via corepack)

### Data Storage

- **Elasticsearch** - Full-text search and document indexing
- **Redis** - Caching layer
- **SeaweedFS** - S3-compatible object storage for uploaded files

### External Services

- **Apache Tika** - Content extraction engine
- **Gotenberg** - Document rendering to PDF
- **Ollama** - AI inference server for LLM features
- **Traefik** - Reverse proxy and ingress controller

All services accessible via `*.loom` domains (configured in /etc/hosts by `up.sh`).

## Development Environment

Loom uses **devenv** (Nix-based) for reproducible development environments. When you `cd` into the repo,
direnv automatically loads the environment.

**Run every nix command through the devenv shell** (`devenv shell -- …`, or `direnv exec <tree> …`).
`devenv.nix` sets `NIX_CONFIG` from `cachix.pull` there, and that is the only thing *in this
repository* pointing nix at `loom.cachix.org` — devenv applies `cachix.pull` to the invocations it
drives itself and to nothing else. A bare `nix-build ./nixos` outside the shell rebuilds the whole
appliance closure from source rather than fetching it, which under `--allow-cross` means emulating
an aarch64 kernel under qemu.

That `NIX_CONFIG` only takes effect for a caller in nix's `trusted-users`. The supported setup
instead names the caches in the machine's own `/etc/nix/nix.conf`, where the daemon reads them and
no account needs privilege — `./cicd/setup-devenv` writes it, and
`Documentation/devenv-setup.md` has the block. On a machine with neither, nix prints
`ignoring untrusted substituter 'https://loom.cachix.org'` and builds from source.

### Common Commands

All commands below are provided by devenv scripts (run `devenv-help` to see full list):

**Application lifecycle:**

- `up` - Start Loom (wraps `./up.sh`). `kubernetes.api` in `charts/values.yaml` is the minikube node
  address and the single authority for it: `vars.sh` reads it as `LOOM_MINIKUBE_IP`, `up.sh` pins the node
  with `minikube start --static-ip` and stops if the node lands elsewhere, and the same value is the
  `ipBlock` in the `-allow-k8s-api` NetworkPolicy. It has to be the *node's* address, not the API server's
  ClusterIP, because a NetworkPolicy is matched after kube-proxy has rewritten `10.96.0.1:443` to the node.
  Overriding it in `values-overwrites.yaml` moves the policy but not the node
- `up --resume-if-deployed` - Skip `install_third_party` and `run_skaffold` when the cluster already
  carries this checkout's chart versions, compared against the `helm.sh/chart` label on the live
  Deployments (`helm list` cannot answer: the loom and traefik skaffold configs render with
  `helm template` and apply with kubectl, so no helm release is recorded). For a host that runs
  `up.sh` at every boot — `loom.service` on the appliance passes it in run mode, and nothing else
  does, because a developer running `up` expects their working tree to reach the cluster. `minikube
  start` is never skipped. The check cannot see an edit under `charts/templates/` with no version
  bump in `charts/Chart.yaml`. Without it, `skaffold run`'s fresh `skaffold.dev/run-id` per
  invocation rolls every Deployment on every boot
- `down` - Stop Loom
- `build` - Build all Docker images

**Backend testing:**

- `backend-test` - Run all backend tests with pytest and coverage (always runs from `backend/` directory)
- `backend-test api/tests/test_foo.py` - Run specific test file (paths are relative to `backend/`)
- `backend-test worker/tests/test_bar.py::test_function` - Run specific test function
- Scope tests to the packages or files you changed — e.g. `backend-test api/` to run only API
  tests. A whole suite says nothing about a change that the part covering it does not. The
  agent prompts carry this as `RUNNING_TESTS` in `cicd/aitools/prompts.py`, which also tells an
  agent that the pre-commit hooks run on commit so `prek` needs no running by hand, and that
  `run-integrationtest` and the appliance VM builds are CI's to run and not an agent's — the
  integration tests in particular drive the cluster of whichever checkout last entered devenv,
  and there is one cluster per machine

**Ollama wrapper:**

- `ollama-test` - Run the tests for the entrypoint of the Ollama container image (`ollama/tests`).
  Its own script because `backend-test` cds into `backend/` and cannot reach it, and because
  `appliance-pytest` is the appliance's suites sharing one pytest session. Also runs as a git hook
  on any change to `ollama/*.py`, so `devenv test` covers it and there is no CI job of its own.
  Extra arguments go to pytest. What the entrypoint decides and why is in `ollama/README.md`

**aitools testing:**

- `aitools-test` - Run all `aitools` tests and the `cicd/tests/` tests covering the scripts
  beside it, with pytest (always runs from `cicd/` directory). `cicd/tests/` is also where the
  shell scripts under `charts/files/` are tested from, there being no other pytest root that can
  reach them
- `aitools-test aitools/tests/test_git_helpers.py` - Run specific test file (paths relative to `cicd/`)

**Frontend:**

- `frontend-test` - Run frontend tests
- `frontend-build` - Build frontend bundle
- `generate-frontend-api` - Regenerate TypeScript API types from backend OpenAPI schema

**Integration tests:**

- `run-integrationtest` - Run full integration test suite

**Data management:**

- `wipe-data` - Clear all indexed data from Loom

**Kubernetes/Docker:**

- `kubernetes-pause` - Pause cluster (saves resources)
- `kubernetes-stop` - Stop cluster
- `kubernetes-delete` - Delete cluster entirely
- `kubernetes-fetch-all-pod-logs` - Dump all pod logs to `logs/` directory
- `docker-minikube` - Docker CLI wrapper to communicate with minikube's Docker daemon

**Appliance image:**

- `build-appliance-image` - Build (and optionally flash) a NixOS appliance USB installer.
  `--platform` picks the box: `spark` (DGX Spark, aarch64), `evo-x2` (GMKtec EVO-X2, x86_64) or
  `nuc12` (Intel NUC 12 Pro, x86_64). The build host must match the platform's architecture unless
  `--allow-cross` is given. See `Documentation/appliance.md`
- `build-appliance-image --include-rc` - Let the default tag pick take a release candidate. Without
  `--tag`, the build takes the newest `X.Y.Z` in the checkout and skips every `X.Y.Z-rcN` above it,
  because between releases an rc is the newest thing tagged and a stick built from one looks exactly
  like the right one until somebody boots it. With no release to fall back to the build stops and
  names the rc it declined, rather than shipping it — the confirmation prompt is no guard here,
  since `--yes` skips it and both CI and `appliance-vm installer` always pass `--yes`. `--tag` takes
  any tag, rc included, with no flag needed. `appliance-vm installer` forwards this flag
- `build-appliance-image --no-gpu` - Build CPU-only for a platform that offloads to a GPU:
  `evo-x2` (Radeon 8060S via ROCm) or `spark` (GB10 Blackwell via CUDA). There is no `--gpu`: the
  GPU is declared per platform in `nixos/platforms/<id>.nix`. Use this when a box turns out not to
  enumerate its own GPU, which otherwise stops Loom from starting at all. Note it also drops the
  AI services, since those follow the GPU. On `spark` it keeps `hardware.nvidia` — that driver also
  runs the box's console — so it means "no offload", not "no NVIDIA"
- `build-appliance-image --interface NAME` - Pin the appliance NIC by the name the box reports
  (`enp2s0`, not `eth0`). Only needed when no platform matches the hardware; without it a wired
  port is claimed automatically
- `build-appliance-image --vm-serial` - Add a getty on ttyS0 to the installer and to the box it
  installs, so a VM can be driven from a terminal that copies and pastes. For
  `appliance-vm installer --serial`; refused alongside `--flash`, because the result is one unit
  different from a real stick
- `build-appliance-image --wifi` - Additionally run a bridged WiFi access point on the appliance.
  Radios are disabled in every other image. Related flags: `--wifi-ssid`, `--wifi-psk`,
  `--wifi-country`, `--wifi-interface`. Changes the appliance threat model - see
  `SECURITY.md`
- `build-appliance-image --debug` - Additionally run an SSH server on the box, keyed to an ed25519
  pair generated for that image and left in a temp directory the build prints, along with two
  ready-made `ssh_config` files. This is the one flag that takes back the appliance's "no remote
  access" guarantee, so the box announces it in red at the bottom of its login screen, in the motd,
  in the console status line and on the second line of its boot menu entry (the title stays `Loom`,
  as it does for `first-time-setup`), and the image file is named `-debug`. It
  also boots without the splash and downgrades the USB key guard to a warning, so it does not behave
  like a real stick. Both boot modes run the sshd, first-time setup included - that mode is the one
  most worth reaching remotely, since its fetch needs the internet and takes hours, and the cost is
  that the port is then open on whatever network the box was plugged into rather than on the
  appliance segment. Refused when `$CI` is set; adds `loom-debug-bundle` to the box.
  It also makes the box a **nix remote builder** - the operator account goes into
  `nix.settings.trusted-users`, without which the daemon refuses `nix-store --serve --write` - so an
  aarch64 appliance can build for an x86_64 host natively where `--allow-cross` would mean qemu (47
  minutes against hours, for a kernel). The build writes the invocation to `nix-builder` beside the
  ssh configs; `NIX_SSHOPTS=-F <dir>/ssh_config` is the part that is not guessable. Debug images run
  `nix.gc` daily with a 7-day window, because an appliance disk is sized for Loom and a full one is
  not recoverable from the console.
  Read the threat-model section in `SECURITY.md` before using it
- `build-appliance-image --lock-key` - Put the stick's 4096 LUKS key bytes inside a LUKS2 container
  on the same `loom-key` partition, under a generated word passphrase (`diceware`, EFF list) that is
  printed once and stored nowhere else. The stick stops being a bearer token - holding it is no
  longer enough - which is the one assumption `SECURITY.md`'s threat model otherwise
  has to make. It costs unattended boot: stage 1 stops at a prompt, so the box does not come back on
  its own after a power cut, and the installer refuses to run unattended (`decision.py`'s
  `KEY_LOCKED`). The recovery passphrase is deliberately unchanged and remains a single-factor way
  in. Stage 1 asks three times (`loom.keyStore.attempts`, matching the installer's
  `PASSPHRASE_ATTEMPTS`), echoes what it is given, folds the count into the next prompt because the
  splash hides anything else, and offers a blank answer on the last try as the way to the recovery
  passphrase - falling into that prompt silently is what made a mistyped passphrase unreadable.
  Failures retyping cannot fix (not a container, busy, out of memory for argon2id) are named on the
  spot and do not burn a try. Related flags: `--lock-key-words N` (default 7, minimum 6),
  `--lock-key-out FILE` (refused if it names the same file as `--key-backup`). Only meaningful with
  `--flash`, and `appliance-vm installer` cannot boot such an image - it writes the key partition
  with a plain `dd`. Read the `## Locking the stick's key` section in `Documentation/appliance.md`
- `build-appliance-image --require-client-cert` - Deploy Loom with mutual TLS, so reaching the
  appliance segment is no longer enough to use Loom: every route *the chart renders* refuses a
  client that presents no certificate, and `generate-client-certificate` is what issues one. That
  qualifier is exact rather than cautious. The requirement rides on a `router.tls.options`
  annotation pasted into each Ingress template, not on the entrypoint, so a router can terminate TLS
  and demand nothing; `cicd/check_chart_hostnames.sh` renders the chart with the requirement set and
  fails if an Ingress on `websecure` lacks that annotation or an `IngressRouteTCP` sits where no TLS
  is terminated. **The sibling traefik chart is outside the claim and one route in it escapes
  today**: `traefik/values.yaml` routes `traefik.loom` to the dashboard on `web` and `websecure`
  with no `tls:` block and `--api.insecure=true`, so it answers unauthenticated on 443 — see the
  `## Requiring a client certificate` section in `Documentation/appliance.md`. The flag sets
  `certificate.requireClientCert` through `loom.applianceValues` **and** gives the box's own two
  clients a way through, which is the half that cannot be left out: `opencode` (the assistant pane)
  and `mc` (USB ingest) can both be handed a CA and neither can be handed an identity, so nginx —
  already on the box for the captive portal — reverse-proxies `ollama.loom` and `s3.loom` on two
  loopback ports and attaches the certificate itself. A program that *can* hold an identity needs no
  proxy port and uses `loom-curl`, which every image carries, instead. Those identities are issued
  **on the box**, since
  the CA lives in the cluster: `loom-mtls-identity.service` waits for the secret, runs the same
  script an operator runs, and a daily timer reissues it; `loom-mtls-placeholder.service` writes a
  throwaway certificate first so nginx starts without waiting out a bring-up and the captive portal
  is not held up. `loom-mtls-identity.service` issues **two**: nginx's, and `loom-console` in
  `/var/lib/loom/console` for `loom-curl` — separate because nginx's key must stay readable by
  nginx's group, and sharing one pair would mean putting the operator into that group. Traefik has
  no CRL, so neither is revocable short of rolling the CA. A visitor is refused at the handshake
  until they hold an identity. Which they get **from that page**: this is the one image whose portal
  carries a password field, and the password is on the box's own login screen and rotates daily
  (`nixos/portal.nix`), so "stood in front of the box" becomes the authorisation for getting into
  Loom. It also gains a TLS listener on the portal address, because a PKCS#12 carries an
  unencrypted private key and the appliance segment is a wire. See the
  `## Requiring a client certificate` section in `Documentation/appliance.md`, including what the
  password does to the threat model
- `build-appliance-image --values FILE` / `--set PATH=VALUE` - Deploy the box with custom Helm
  values, so tuning a stick for the data it will index (OCR languages, pipeline limits, sizing)
  needs no flag per knob. `--values` is repeatable and merged in order; `--set` lands after it and
  reads its value as JSON where it parses as JSON. They are written into
  `charts/values-user.yaml` of the seeded checkout, which skaffold applies **before**
  `values-up-flags.yaml` - the lowest layer on purpose, so nothing here can break a decision the
  platform or an `up.sh` flag made. The box's own facts are a layer above it in
  `charts/values-appliance.yaml` (`loom.applianceValues`), and `charts/values-overwrites.yaml`
  stays the operator's last word that **nothing in `nixos/` ever writes**. Refused before the build
  starts: a path the embedded tag's `charts/values.yaml` does not carry (there is no values schema,
  so helm would take a typo in silence - `--values-allow-new-keys` for the chart's free-form maps),
  values the chart cannot render (`helm template` dry-run, `--skip-values-check`), and
  `kubernetes.api`, `hostnames` or `image.registry`, each of which something outside the chart is
  built from. See the `## Custom Helm values` section in `Documentation/appliance.md`
- `build-appliance-image --keymap NAME` - Set the console keymap for the box, the installer **and
  stage 1**, as `loadkeys` names it (`de_CH-latin1`, `fr`, `uk`). Default is the kernel's built-in US
  QWERTY, which is what every image was before this existed. It matters for the three prompts nobody
  can see themselves type: the `--lock-key` passphrase and the LUKS recovery passphrase, both in
  stage 1, and the installer's `INSTALL`/`WIPE` interlocks. Under a US map a Swiss `-` arrives as
  `/` and `y`/`z` swap, so a generated passphrase was mistyped on QWERTZ hardware every time - hence
  also the `.` separator and the y/z-free wordlist, which make a default stick typeable on QWERTZ
  with no flag at all. AZERTY still needs this. A name that does not resolve fails the image build
  with a list of valid ones, rather than falling back to US on the box. See the
  `## Keyboard layout` section in `Documentation/appliance.md`
- `appliance-test` - Run the NixOS appliance tests (`nixos/tests/`). Takes any of `hardware`,
  `units`, `skills`, `appliance`, `install`, `dhcp`, `portal`, `wifi`, `mouse`, `usb-ingest`,
  `interface-fallback`, `key-store`, `debug`;
  with no argument it runs all of them, cheapest first. Defaults to the platform matching the host architecture — the VM tests boot
  a real kernel, so they cannot be cross-built. `--gc` collects garbage afterwards and
  `--min-free GB` sets how much space nix should free mid-build; see the disk budget section in
  `nixos/README.md`
- `appliance-test hardware units skills` - The three tests that boot nothing.
  `hardware` asserts what `nixos-hardware` gives each platform and that the Loom overrides still take
  the desktop userspace back off; `units` asserts the unit edges that put the appliance address on
  the interface before dnsmasq and nginx bind it — `network.target` does not imply a static address
  under this nixpkgs pin, and the default build once shipped with dnsmasq racing it; `skills`
  asserts what the assistant pane was given to read — that a GPU platform got skills and `nuc12` got
  none, that their frontmatter is what opencode will actually register, and that every `loom-*`
  command they name is one that image carries. None needs KVM, and `units` and `skills` build
  the `--wifi` configuration themselves so they cover a build a given machine may not be able to
  boot. `hardware units --platform all` checks those two for all three platforms from one machine in
  seconds; **`skills` cannot take `--platform all`** on a foreign architecture, because the skills
  directory and the instructions file it inspects are store paths of the *platform's* own nixpkgs,
  so an x86_64 host asking about the Spark gets a platform mismatch rather than a verdict — run it
  without `--platform`, which picks the platform matching the host. Run `hardware` after every
  renovate bump of the `nixos-hardware` pin, `units` after one of
  `nixpkgs-stable`, and `skills` after an `opencode` bump — its discovery rules and the frontmatter
  it accepts are undocumented and have changed between releases. `all` is refused for any selection
  that includes a VM test
- `appliance-test portal` - The captive portal page on a booted `--require-client-cert` box with no
  cluster behind it, which is the state every box is in for its first hours - and the one image
  nothing else boots. It is the only test that **sends** a probe rather than reading the decision
  about one off a configuration: which nginx server block answers is taken from two `server_name`
  values and a `default_server` flag together, and getting it wrong means every probe path answers
  200, Android stops offering "Sign in to network", and a phone silently falls back to mobile data.
  Also the daily password, the spool's permissions and that nginx started at all
- `appliance-test dhcp` - The default (non-`--wifi`) build actually serving DHCP on `loom0`. The
  only VM test where dnsmasq runs on a renamed physical port rather than on a bridge the
  configuration creates, which is the combination that shipped broken; the interface fallback
  renames the NIC during boot, so the start-ordering race is reproduced rather than simulated
- `appliance-test --no-kvm` - Build the VM tests without the `kvm` system feature, so qemu falls
  back to software emulation — correct, and five to ten times slower. With neither this nor
  `--kvm` (which fails rather than taking the slow path) the script probes `/dev/kvm` and says
  which way it went. This is what lets the tests run on a CI runner with no nested virtualisation
- `appliance-test --log-dir DIR` - Write each target's full output to `DIR/<test>-<platform>.log`
  and cut the stream down to the test driver's own milestones — the `[*] Running:` headers,
  `subtest:`, `(finished: …, in N seconds)`, the heartbeat it prints while waiting for a guest's
  root shell, the verdicts and the summary — plus the last 200 lines
  of any target that failed, so a failure is diagnosable without opening a file. What this is for
  is a CI trace: the driver mirrors every guest's console, and a complete run passes the runner's
  `output_limit` (4 MiB by default) partway through the boot-and-test targets, taking the end of
  the run with it — the later targets, every verdict after the cut and the summary. `appliance_test`
  passes `--log-dir appliance-logs` and collects that directory as an artifact. Without the flag
  everything streams, which is what an operator watches
- `appliance-vm box` - Boot the appliance in a VM for manual testing. Fast (a minute, no tag, no
  image build) and shows everything above the disk: the console session, the branding, the units,
  the banner. Not the bootloader, the LUKS root or the installer — nixpkgs' qemu-vm module
  overrides those away. Opens a window and exposes a serial socket
- `appliance-vm box --debug` - The same VM built with `--debug`'s sshd, forwarding `localhost:2222`
  to the guest's port 22. The keypair lives in the VM's state directory rather than `/tmp`, so it is
  the same key across runs and `appliance-vm reset` deletes it with the disks. The cheapest way to
  try debug access, and the way to point an agent at an appliance with no hardware. `box` only
- `appliance-vm installer` - The real stick image, virtually flashed onto a file and booted under
  UEFI against emulated NVMe. Runs the actual installer onto an actual pool, reboots into what it
  installed, and persists across runs. Needs a tag, since the image embeds a tagged checkout — the
  newest release by default, or `--include-rc` to let a `-rcN` win, or `--tag` to name one.
  `--serial` adds a getty on ttyS0 so the VM can be driven from a terminal that copies and pastes —
  one unit more than a real stick carries, so it refuses to be flashed. Related flags: `--disks`,
  `--disk-size`, `--usb DIR`, `--memory`, `--cores`, `--no-gui`, `--force`
- `appliance-vm attach` - Connect to a running VM's serial port. Lands in the same tmux session
  tty1 is showing, as the only client
- `appliance-vm reset` - Delete a platform's VM state (`.appliance-vm/<platform>/`): the disks, the
  flashed stick and the UEFI variables. Gigabytes
- `appliance-check` - The appliance checks that boot nothing, in about a minute: `appliance-pytest`
  then `appliance-eval`, both of them below. Runs both even when the first fails. Needs neither KVM
  nor a matching architecture, which is why this is the appliance job that runs on every CI pipeline
  while the VM tests are gated on what the MR touched
- `appliance-pytest` - The appliance's own pytest suites: `nixos/installer/tests`,
  `nixos/ready/tests`, `nixos/portal/tests`, `nixos/usb-ingest/tests`,
  `nixos/console-mouse/tests`, `nixos/tests/scripts/tests` (the VM tests' own helpers) and
  `nixos/skills/tests`. Each also runs
  in its package's `checkPhase`, so a mistake fails an image build too; running them here needs
  nothing built. `nixos/skills/tests` is the exception and runs here alone: it checks the assistant
  pane's skills against the headings they cite in `Documentation/`, and no derivation's `src` holds
  both. The half that has to fail an image build is `nixos/tests/appliance-skills.nix` instead.
  Extra arguments go to pytest
- `appliance-eval` - Instantiates the stick image for all three platforms — six times each: plain,
  `--debug`, `--lock-key`, `--require-client-cert`, `--values` and `--keymap`, since
  `nixos/debug.nix`, `nixos/key-store.nix`, `nixos/mtls.nix` and `repo.nix`'s user values layer are
  inert otherwise and would rot unevaluated — and the
  tests for this one, building nothing. Catches a module that no longer evaluates, a renamed option, a failed
  assertion and a typo in a test file. `--platform` (repeatable), `--verbose`
- `loom-platform-info` - Report this box's hardware — wired ports with their drivers, PCI ids and
  multi-port ids, radios and whether they do AP mode, GPU with the firmware VRAM carve-out beside
  the GTT pool, whether the GPU reaches a container (CDI specs, `nvidia-ctk`, docker runtimes),
  CPU frequency driver, firmware version with any pending `fwupd` update, and Secure Boot / Setup
  Mode read from the EFI variables — and, on an appliance, how that compares with what
  `nixos/platforms/<id>.nix` declared. Plain bash with no Nix dependency
  (`nixos/scripts/platform_info.sh`), so it also runs on a box that is not running Loom yet — a
  DGX Spark still on DGX OS included, which is where its firmware and Secure Boot checks have to
  happen. This is how the guessed values in a platform file get checked against real hardware.
  `--json` (everything but the `fwupd` block, which shells out to a daemon), `--output`
- `build-ingest-test-stick --device /dev/disk/by-id/usb-...` - Prepare any USB stick of 4 GiB or
  more as a USB-ingest test fixture: 26 partitions, one filesystem each, so that plugging it into an
  appliance takes every branch of `nixos/usb-ingest`'s `plan_mount` at once — the sixteen `KNOWN`
  types, the six `REFUSED` signatures, three tier-3 candidates and a deliberately blank partition —
  with `integrationtest/assets` on every mountable one. Nothing about the device is baked in: the
  table is a fixed 2976 MiB whatever the capacity, so any stick gives the identical layout and the
  remainder is left unallocated. **Destructive, and runs under sudo**; `sudo` resets `PATH`, so
  invoke it as `sudo "$(command -v build-ingest-test-stick)"`. Prints the plan and writes nothing
  until `--i-know-this-erases <serial>` repeats the serial it printed, and refuses outright anything
  that is not a `by-id` USB whole disk, is mounted, or carries `/`, `/boot` or `/nix/store`. It does
  not inspect what is already on the stick — a retired Loom key or installer stick is a valid
  fixture, and the serial is the authorisation. Related flags: `--only N[,N...]` / `--skip N[,N...]` (reformat some rows
  without re-cutting the table), `--assets DIR`, `--keep-work`. See the ingest test stick section in
  `nixos/README.md`, which also records the three bugs building it turned up

**Utilities:**

- `./cicd/setup-devenv` - Interactive first-time setup of a development machine. **Do not
  enumerate its steps or flags here or in `Documentation/devenv-setup.md`** — `--help` lists them
  in order, each step prints what it is for and the exact thing it will do before asking, and
  `--dry-run` walks the whole run touching nothing. A copy in prose is a copy that drifts, and
  nothing checks it. Run it directly, not through devenv: it is what installs devenv, so it is
  **stdlib-only Python with no Nix dependency**, and for the same reason Python 3.9 is its floor
  (Debian 11, RHEL 9). The entry point is dash-named because `cicd/setup_devenv/` is a package and
  a module of the same name would shadow it for pylint. The `nix-caches` step is the one that
  matters: it writes `extra-substituters` and `extra-trusted-public-keys` into `/etc/nix/nix.conf`
  between managed markers, which makes the Loom cache reachable **without anyone being in
  `trusted-users`** — a client may name a substituter when either it is trusted or the daemon
  already names the cache, and only the second avoids handing out what the nix manual calls the
  equivalent of root. On NixOS that file is generated, so the step prints a `configuration.nix`
  snippet instead of writing. `--only verify` answers "does this machine actually have the
  caches?"

  **A step splits into `assess` and an `Action`, and that split is the design.** `assess` reads
  local state only — the filesystem, `git config`, PATH — and never prompts, writes or opens a
  socket; everything that changes the machine is a frozen `Action` value
  (`cicd/setup_devenv/actions.py`) that can `describe()` itself before it is consented to and
  `perform()` itself after. That is what keeps the promise that the operator reads the real thing
  first, and it is why effects that are *not* commands — writing a file at a mode, appending to a
  dotfile, registering a key — are typed values rather than generated `bash -c` strings.
  **Adding a new kind of effect means adding an `Action`, never a shell string**; the one
  `bash -c` in the package is the Nix installer's process substitution. The single carve-out to
  the purity rule: a step may make a read-only GitLab call while assessing when a token is already
  stored, since "what is this account called" has no local answer — and it is skipped under
  `--dry-run`, so a dry run still opens no socket. GitLab is reached through
  `cicd/setup_devenv/gitlab.py`, a typed stdlib client, so a token is never an argument vector and
  a 401 is never mistaken for a network failure
- `poetry-lock` - Regenerate all Poetry lockfiles (run after adding dependencies to `common`).
  Discovers projects by walking every tracked `pyproject.toml`, so a newly added package is locked
  without editing a list — `backend/common` first, the root project last, the rest in between.
  This covers every appliance package under `nixos/` as well; see the lockfile section in
  `nixos/README.md` for why their locks do not govern what an image ships
- `generate-openapi-schema` - Print OpenAPI schema JSON
- `generate-client-certificate --name NAME --out-dir DIR` - Issue a client identity for the mutual
  TLS that `certificate.requireClientCert` switches on, signing it against the CA the chart's
  pre-install hook puts in the `self-signed-mtls-cert` secret. Writes four things plus a `README.txt`:
  `NAME.p12` (certificate and key, **no password**, for a browser), `NAME.crt` and `NAME.key` (the
  same pair as PEM, for `curl --cert/--key`, `mc`, nginx), and `loom-server-ca.pem` — which is the
  separate half that matters. **A PKCS#12 bundle carries certificates, not trust**: a CA put inside
  one is stored, handed back by `-cacerts`, and granted nothing by any browser or system store, so
  importing the `.p12` does not stop the `*.loom` certificate warning. The anchor is a file of its
  own with a deliberate per-OS install step, and it is `self-signed-cert` — the certificate Traefik
  serves — not the mTLS CA. Refuses to issue a certificate that would outlive its issuer: the
  pre-install Job replaces that CA within 30 days of expiry and the replacement verifies nothing the
  old one signed, so the usable life ends a month before the date on the CA. Other flags: `--days N`
  (default 60), `--namespace`, `--force`, and `--legacy-pbe` for importers that reject OpenSSL 3's
  AES-256 PKCS#12 outright. See the mutual TLS section in `Documentation/installation.md`
- `chrome-loom-wrapped [SERVER [HTTP_PORT [HTTPS_PORT]]]` - Open the frontend in a chromium that
  resolves every `*.loom` name to `SERVER` via `--host-rules`, so a remote Loom needs no `/etc/hosts`
  entry. With no arguments it points at `127.0.0.1:8080`/`8443`, the pair `appliance-vm` forwards;
  with a server named, at its `80`/`443`. The two ports are mapped **separately and must be given as
  a pair** - a single catch-all rule rewrites the port as well as the host, so it sends the `https`
  that every ingress redirects to (all of them are on Traefik's `websecure` entrypoint; only
  `charts/values-development-http.yaml` widens that to `web`, which `up -d` and
  `up --integrationtest` apply implicitly and nothing else applies at all) back at the http port,
  where Traefik answers 404 on a perfectly healthy stack. Expect one self-signed certificate
  interstitial
- `generate-third-party` - Regenerate `THIRD-PARTY.md`, its `Frontend/public/` copy,
  `THIRD-PARTY.lock` and one CycloneDX SBOM per image under `sbom/`. The same syft scan writes an
  image's section and its SBOM, so both are reused or rescanned together, and an image with no
  committed SBOM is rescanned. An SBOM is **read, edited and written as `cyclonedx-python-lib`'s
  `Bom`**, so what the generator states about a CycloneDX document is checked by that library's
  model rather than by dictionary lookups of its own, and every file is validated against the
  schema before it is written - the model represents more than the schema admits, and this file is
  committed for tools to read. What the serialiser decides rather than syft has to be pinned or the
  file is rewritten on every run: `normalise_sbom` derives the serial number from the image and the
  lock key, replaces the image's build-derived bom-ref with the image's own name (the model holds a
  dependency's ref as the component's `BomRef`, so the rename follows it everywhere), drops the
  scan timestamp, the image's Skaffold tag and each package's layer digest, and refuses a component
  carrying no bom-ref, for which the serialiser would mint a random one.
  A section is a syft scan of an image's *package inventory*, so the lock keys
  it on the inputs that can change that inventory and on nothing else: the image's Dockerfile
  (where every `FROM` pins its base by digest, and the apt, apk, plugin and model versions are
  pinned too), the build arguments its Skaffold configuration declares, and whatever
  `cicd/third_party_inputs.yaml` adds for it - dependency lockfiles and installer scripts. A
  section is reused byte-for-byte while that key is unchanged, so a change to application source,
  configuration or documentation scans nothing, builds nothing and leaves the lock alone.
  **The generated file must depend on the repository alone** - it is committed by CI, and a
  generator that answers differently on two runners pushes a commit per pipeline forever, which is
  why build arguments are hashed as written rather than as resolved (`DOCKER_REGISTRY` expands to a
  dependency-proxy prefix in CI and to `docker.io` elsewhere). **Adding an image, or a `COPY` that
  installs something, means declaring it in `cicd/third_party_inputs.yaml`** - the tests in
  `cicd/tests/test_third_party_inputs.py` fail until every image has an entry and every `COPY`
  source is either keyed or listed as `not_keyed`, because the alternative fails silently: a
  licence document that no longer describes what the image ships. Pass `--refresh` to rescan every
  image regardless of the lock, which is the only way to notice inventories no file hash can track
  - `alpine` uses `~=` apk pins, `worker` and `tika` use apt version wildcards, and
  `ollama-models` pulls mutable model tags.
  **The generated files are merged by keeping the copy of the branch being merged into**, through the
  `keep-ours` driver `.gitattributes` names and `cicd/set_generated_file_merge_driver.sh`
  configures on devenv entry. A pipeline commits them on every branch, so two branches that have
  each run one differ in files nobody edited, and both sides are right for the branch that
  produced them - there is nothing to review in that conflict. The next pipeline recomputes the
  keys, rescans whatever the merge actually changed and commits the correction, which is what
  resolving by hand was doing anyway. git runs the driver only for a file both sides changed, so an
  image's SBOM can come from the other side while the lock stays: each SBOM records the lock key it
  was written for (the `loom:lock-key` property), and an SBOM recording another key is rescanned
  like a stale key. A checkout that has never entered devenv has no such driver and conflicts the
  way it always did. `generate-third-party --check` writes nothing and fails if a run would rescan
  an image or remove an SBOM; the `check_third_party` job runs it on main and on tags, where the
  generator itself does not run and a merge made by GitLab uses no driver
- `cicd/check_chart_hostnames.sh` - Assert that `hostnames.ingress` in `charts/values.yaml` is
  exactly the set of hosts the chart routes by name - `spec.rules[].host` on an Ingress and
  HostSNI(`<name>.<domain>`) on an IngressRouteTCP - and that each Ingress's `spec.tls[].hosts` is a
  subset of its own rules. Runs as a git hook on any change under `charts/`, to the checker itself or
  to `vars.sh`, and needs no cluster (`helm template` is client-side). **Adding a service with an
  Ingress means adding its name to `hostnames.ingress`** - that list is what the pre-install Job puts
  in the TLS certificate's `subjectAltName` and what `charts/templates/common/certificate.yaml`
  renders into `dnsNames`, one entry per host, and a wildcard cannot stand in for it (`*.loom` has
  one dot, and OpenSSL will not expand a wildcard under a single-label parent). A host served by
  entrypoint rather than by a route that names it goes in `hostnames.extra` instead. See the
  `## Hostnames and the self-signed certificate` section in `Documentation/installation.md`
- `cicd/check_https_only.sh` - Assert that **no deployment serves Loom in cleartext**: rendered with
  the chart's defaults, every Ingress is on Traefik's `websecure` entrypoint alone and the
  `globalHttpRedirect` objects do render, so port 80 answers every `*.<domain>` host with a redirect
  to https and nothing else. The Traefik dashboard is checked too, read straight out of
  `traefik/values.yaml` because that route is in the sibling chart and no render of this one can see
  it. The same script asserts the inverse for the one layer that is allowed cleartext:
  `charts/values-development-http.yaml` has to move *every* Ingress onto `web` and switch the
  redirect off, so **adding a component with an ingress means adding its path there too** - a
  component missed stays on `websecure` and 404s over http in the development profile for no visible
  reason (note `rabbit`'s path is `rabbit.ingress.http`, a level deeper than the rest). That file is
  applied by `up.sh` wherever it selects the `dev` profile - `--development` and `--integrationtest`
  - and by nothing else; there is no flag for it, because the integration tests are the only thing
  that needs it and they are not a deployment. Runs as a git hook on any change under `charts/`, to
  `traefik/values.yaml` or to the checker itself, and needs no cluster
- `cicd/check_nix_inline_shell.sh` - Cap how much shell a `.nix` file under `nixos/` may inline,
  so the appliance's shell stays inside `shellcheck -x -o all`'s reach. Twenty effective lines per
  block, counting neither blanks, comments, prologue assignments, the `builtins.readFile` line nor
  heredoc bodies - so the extracted shape passes by construction and a page of prose in a failure
  report is not mistaken for a long program. Runs as a git hook on any change under `nixos/` or to
  the checker itself, and builds nothing: a line scan is enough because `nixfmt` is also a hook and
  normalises where an indented string may open. `--list` reports every block it found with its
  size, `--max-lines` moves the cap. See the Nix bullet in `## Code Style and Conventions`

- `.shellcheckrc` - Repository-wide shellcheck settings, read by the hook and by anyone running
  the tool by hand from the checkout. It turns two optional checks off for the whole tree:
  SC2310 (a predicate function in an `if` disables `set -e` inside it) and SC2312 (a command
  substitution in a condition masks its status). Both fire on idioms used everywhere here; the
  file carries the reasoning, including which of the two was already the decision and which is
  new. Anything else stays on, so `-o all` still means `-o all` for every other check

**AI developer tools (`aitools` subcommands):**

- `aitools implement <issue>` - Take one GitLab issue from open to a **merged merge request**,
  with no
  user interaction anywhere: find or create its branch and merge request, run the implementation
  agent, push, take the MR out of Draft, start exactly one pipeline for the head commit, run one
  AI review pass that posts its findings as inline comments, fixes them, replies to each thread
  saying what changed and resolves it, and poll until CI passes, fixing failures as they come.
  **Waiting for a pipeline is the run's job and never an agent's.** An agent may retry one —
  `aitools pipeline-retry` is in the CI-fix prompt for a transient failure — but every prompt
  that pushes forbids polling a status, sleeping until a pipeline finishes or watching a job.
  An agent asleep beside a pipeline is a turn, a context and a quota spent on something the
  run is already watching.
  **Putting the MR in order comes before any of that, on every poll**: a branch that cannot
  merge, or that has review threads nobody has answered, is made no readier by another pipeline
  — or by another review heaped on top of the findings already standing.
  **The review pass runs only for a merge request that has never been reviewed**, asked of the
  MR's own threads and of nothing else — a branch can reach green having been reviewed by
  nobody, and treating green as reviewed left such an MR unable to be reviewed and, since the
  approval wants the same evidence, unable ever to be approved. It runs before the merge wait
  for the same reason. In practice it means one this run just opened: an MR already carrying review threads has had its
  pass, resolved or not, and a second one adds fresh findings beside the old. That is what a
  restarted run used to do, a pass at a time, and it is why one MR ended up under 21 of them.
  An MR whose threads cannot be read counts as reviewed — skipping a pass costs a review,
  running a redundant one costs a merge request nobody can read.
  The reply and the resolve happen **only when the fix agent actually committed something**, and
  a thread whose reply cannot be written is left open — an unexplained resolution is worse than
  an unanswered finding. Resolving is confined to threads this tool opened itself; a reviewer's
  thread is theirs to close.
  **A merge left open by a stopped run is concluded first of all**, before the checkout is read
  for anything else: git refuses every later merge with "You have not concluded your merge",
  which reads as the branch being unmergeable, and the half-merged files make the checkout
  dirty, which reads as the implementation agent having left work behind — so a branch in that
  state is sent back to the agent for ever and its merge is never finished.
  **Every push a run makes takes what origin carries for the branch first**, through one
  helper that all of them go through: CI commits to the branch on every pipeline (the jobs
  that regenerate `THIRD-PARTY.md`, the SBOMs and the frontend API types push a `chore(ci)`
  commit), so a push that has not integrated origin is refused as a non-fast-forward, on
  every branch, every pipeline.
  **Anything about to change the code brings the branch up to its own remote and then to
  its target** — CI commits to the branch on every pipeline (the jobs that regenerate
  `THIRD-PARTY.md`, the SBOMs and the frontend API types push a `chore(ci)` commit), so a
  checkout that reads only its target falls behind what origin carries and every push after
  that is refused as a non-fast-forward.
  **Anything about to change the code brings the branch up to its target** — implementing
  an issue, fixing a failed pipeline, answering a review thread — so what the agent writes is
  written against the tree the branch will land in, and the pipeline that follows builds that
  rather than something older. A branch already carrying its target costs one fetch.
  **A run that is only watching does not merge**: a branch nobody is about to touch gains
  nothing from a merge commit, and the pipeline it would start builds the same code twice. The
  one exception is a branch that cannot merge at all, which is repaired whenever it is seen,
  because nothing else about it can make progress until it is.
  **A conflicted branch is settled before its pipeline is even read** — it is behind its target,
  which is as often as not why CI is failing, so waiting for green first would wait forever.
  **A green pipeline is a checkpoint, not the end.** The run then waits for a human to merge,
  and while it waits it keeps the MR ready, in two ways.
  **It merges an up-to-date `origin/<target>` back in**, resolving conflicts with an agent,
  whenever GitLab reports the MR unmergeable in a way that fixes — `has_conflicts`, a
  `detailed_merge_status` of `conflict` or `broken_status`, or, where that field is absent, a
  `merge_status` of `cannot_be_merged`. Nothing else, since a missing approval or an open
  thread is somebody else's to clear. `has_conflicts` is asked **first and on its own**:
  `detailed_merge_status` names a single blocker in GitLab's order of precedence, so an MR that
  both conflicts and has an open thread reports `discussions_not_resolved` and says nothing
  about the conflict — and since a review pass leaves threads of its own, reading that field
  alone leaves such a branch conflicted indefinitely.
  **It addresses every unresolved review thread whose last note is somebody else's**, together
  with the findings it posted itself and never came back to. **Every open thread goes to the
  agent to be fixed**, ours included, before any of them is answered: a review pass posts its
  findings before it fixes them, so a run stopped between the two leaves findings nobody acted
  on, and a thread answered while the code still says what the finding complained about is an
  answer that is not true. Every one of them is then **replied to**, ours and a reviewer's
  alike, because having replied is what marks a thread dealt with — a thread the run never
  answers is picked up again on the next poll and handed to a fresh agent for the life of the
  MR. Only our own are **resolved**; a reviewer's stays open until they are satisfied, and a
  reviewer answering back puts the thread up again, which is why nothing re-fixes one in a
  loop. Ours are answered and closed **only when the fix agent committed something** — a
  finding closed with a reply describing a change nobody made is worse than one left standing —
  and a reviewer's thread that produced no change is told exactly that rather than being
  handed a model-written account of a change that was never made. When the token has no user
  to compare against (a CI job token), no thread is touched at all. Each of those pushes, so
  the branch goes back through CI before the wait resumes.
  **It approves an MR for exactly as long as the MR itself meets every criterion**, asked of the
  merge request rather than inferred from what a poll happened to do: a review pass has run on
  it — asked of the MR's own threads, not of the run's review counter, which is also set when
  a run resumes onto a branch an earlier one took green and so says nothing about whether a
  pass ever happened — no discussion is open, **its pipeline passed on the commit the MR is on**,
  the description says something about the branch, it merges into its
  target, its title is a conventional commit subject, and its checkout holds no open merge, no
  uncommitted work and nothing unpushed with the MR on the branch's head commit. "Nothing was
  pushed this poll" is not the same thing — a fix agent that changed
  nothing, a thread answered without a code change and a failed API read all push nothing. The
  approval is withdrawn, naming what is missing, as soon as any of it stops holding, since one
  left on a branch that has moved says a pipeline passed on code nobody built. The approval is the signal to read when deciding what to merge. It needs
  `merge_requests_author_approval` enabled on the project: every MR a run opens is authored by
  the user it runs as, and a project that forbids self-approval refuses this with a 401, which
  is reported once and remembered against the project rather than retried every poll.
  **It never merges.** **The clock bounds the work and never the waiting**: a run whose
  merge request is still open keeps waiting however long that takes, because the moment it
  needs attending is the one after it would have stopped — the target moves, the branch stops
  merging, and nobody is there to merge it back. `--timeout-minutes` bounds a stretch of work,
  and a push that sends the run back to work starts that budget again. The run ends when the MR
  is merged (`merged`), when somebody closes it (`mr_closed`), or when a stretch of work runs
  out of clock (`timed_out`). **On `merged`, and only then, the branch's worktree is removed** — see the
  worktree bullet below for what that refuses to do — `merged` is the only outcome that exits zero, which is what
  `milestone-implement` reads back.
  **The MR's title and description are rewritten from the branch whenever it gains a commit** —
  the implementation, a review fix, a CI fix, a merge of the target — so what the MR says is
  what the MR contains. Keyed on the head commit, so a branch nobody is touching is never
  reworded under its reviewers, and a run resuming onto a branch an earlier one described
  leaves it alone.
  **The issue and its MR are both assigned to the user the run speaks as**, added to whoever is
  already assigned rather than replacing them — a person assigned by hand is assigned for a
  reason. The issue matters for its own sake: `--assigned-to` reads exactly that, so an issue
  nothing assigns is invisible to it.
  **The MR is put in its issue's milestone**, checked on every run rather than only at creation,
  since an MR opened through the API inherits nothing from the issue it closes and a milestone
  board would otherwise show the issues being worked and none of the merge requests doing the
  work. GitLab takes `milestone_id` as the project-wide id, not the iid its URL and board are
  numbered by — the two are different numbers for the same milestone.
  Related flags: `--max-fix-rounds N` (default 5),
  `--timeout-minutes N` (default 240), `--no-review`, `--no-resume`. The caps matter — they are
  the only brakes on a loop that pushes to branches and can close and reopen merge requests
  unattended; `AutopilotLimits.max_merge_rounds` is the one bounding the merge wait, and it
  bounds the *work*, not the waiting — past it the MR is still watched for being merged, it just
  stops being rewritten to keep it ready. It counts every poll that acted on the MR, not only
  the ones that reached a commit: an agent run costs a turn and a context whether or not
  anything came of it, so a reviewer asking something nobody can act on would otherwise be met
  with a fresh agent every poll for as long as the MR stayed open.
  **A rerun starts at the first step the branch and its MR have not already got past**, so an
  interrupted run is carried on rather than begun again. The step is read back off git and GitLab
  each time rather than recorded as the run goes along, because a file saying where a run stopped
  describes a run that a crash, a `git reset` or a hand-edited branch has since made a fiction:
  a dirty checkout or a branch with no commits of its own goes back to the agent, committed work
  origin does not have resumes at the push, a pushed branch with nothing running its head resumes
  at the pipeline, and a passed pipeline on an undrafted MR is already done and returns green
  without running anything. Every other step was already idempotent — the open MR is found rather
  than created, the worktree reused, a pipeline for the head adopted rather than duplicated — and
  the implementation agent was the one that was not: handed an issue whose work is already
  committed it finds nothing to do, and the run ends as `no_commits` with a finished branch
  sitting untouched. `--no-resume` runs the agent whatever state the branch is in
- `aitools milestone-implement <milestone> [--parallel N]` - The same thing for every open issue
  in a milestone, `N` at a time (default 1), each strand in its own **tmux window** on a private
  socket, with per-strand logs under `$XDG_STATE_HOME/loom/aitools-logs/`. The parent prints the
  attach command, blocks until every strand finishes and exits non-zero if any did not finish;
  **the session does not outlive the parent** — `Ctrl-C`, `SIGTERM` and `SIGHUP` all take the
  strands down with it, because a strand that commits, pushes and comments as itself is a loose
  end rather than a background job once nothing is watching it, and it holds the milestone's
  session against the next run. Stopping one costs the agent's working time and nothing else:
  what it committed is on the branch, what it did not is in its worktree, and the next run reads
  both and carries on. Only `SIGKILL` can still strand a session, and the next run clears that.
  **A strand lives
  until its MR is merged**, so a milestone run is long-lived by design and `--parallel` is how
  many MRs are kept ready at once, not how many are built at once. tmux is required —
  `--no-tmux` runs the issues in-process one after another instead.
  `--assigned-to USERNAME` narrows the run to the milestone's issues that user is an assignee of,
  which is how two people split a milestone without each other's issues. An issue with several
  assignees matches on any of them, a leading `@` and any casing are accepted, and the match is
  made here rather than by GitLab's `assignee_username` query parameter — that one is an array,
  and a scalar sent where an array is expected is ignored rather than refused, which would hand
  this command every issue in the milestone to implement unattended. A username nobody is
  assigned therefore runs nothing and says so. Takes the same caps and the
  same `--no-resume` as `implement`, and each strand resumes its own issue, so rerunning the
  milestone picks up every issue where it stopped and goes straight to the merge wait for the
  ones already green — without re-reviewing them or rewriting their descriptions. A rerun
  **clears a session a `SIGKILL` left behind by itself**, and only refuses while strands are
  actually still running, naming them. What those windows held is
  already in the strand logs. A session that goes away under a running parent — killed by
  hand, or a tmux server that died — ends the run rather than leaving it polling a session
  that is not there; the strands it was watching are reported as unknown. To end live strands
  by hand:
  `tmux -S $XDG_RUNTIME_DIR/aitools-milestone-<iid>.sock kill-server`.
  **A running strand takes instructions** — `aitools tell <issue> "..."` — handed to the **next**
  agent that run starts, under an `## Instructions from the operator` heading telling the agent
  it outranks the task description. Not the agent already going: one is a subprocess handed its
  whole prompt when it began. Every agent a run starts picks them up, not only the
  implementation one, because they are attached where the backend is invoked. They travel
  through a file per branch under `$XDG_STATE_HOME/loom/aitools/<branch>/`, **not** through the
  pane's stdin: a tmux pane is a terminal shared with every child a run starts — `direnv`,
  `git`, the backend — and a second reader on it is a race over who gets a keystroke, which
  leaves a strand blocked on a read nobody knew it had made until somebody presses enter
- `aitools mr-review [<MR URL or IID>] [--fix]` - Run a multi-agent AI review of an MR and
  post findings as inline GitLab comments; omit the MR argument to auto-detect the MR for
  the current branch; pass `--fix` to auto-apply findings instead of posting them as comments
- `aitools mr-watch [<MR URL or IID>]` - Watch an MR's pipeline and auto-fix CI failures
- `aitools mr-fix [<MR URL or IID>]` - Address unresolved MR review comments using Claude
  in agentic mode; omit the argument to fix the MR for the current branch
- `aitools mr-create` / `mr-describe` / `mr-update` - MR lifecycle helpers
- `aitools job-diagnose <job-id>` - Diagnose a specific CI job failure, against a checkout of the
  branch the job ran on
- `aitools issue-update <issue>` / `release` / `pipeline-retry <pipeline>` - Rewrite an issue
  description, cut a release with AI-generated notes, retry a pipeline
- **Every subcommand that touches a branch works in a checkout dedicated to it**, added at
  `../loom-worktrees/<branch>` and reused on later runs, so no subcommand moves the invoking
  tree's branch and two runs can share a machine. A branch already checked out in the invoking
  tree is used in place, since git refuses to check one out twice. The exception is `mr-create`,
  whose input is the uncommitted work already sitting in the invoking tree. **The one thing that
  removes a worktree is `implement`, and only once its MR has been merged** — every other ending
  leaves work the branch's checkout is the place to pick up from. It refuses rather than forces
  three cases: the invoking checkout, a path git does not list as a worktree of the repository,
  and anything `git worktree remove` declines — which includes a dirty or locked tree, and
  `--force` is never passed, so uncommitted work is reported and kept. The branch itself is left
  alone; `cicd/git_cleanup_worktrees.py` is what prunes the rest
- **The agent always runs inside that worktree's own devenv environment** (`direnv exec`), and a
  run fails rather than falling back when the environment cannot be entered. Without it `python`,
  `pytest`, `black` and `aitools` itself resolve to the *primary checkout's* sources, so the agent
  tests code that is not the code it just wrote, and a worktree that has never been entered has no
  `core.hooksPath`, so `git commit` skips the whole pre-commit set. Set `AITOOLS_SKIP_DEVENV=1`
  only where the environment is baked in and there is no direnv
- **No subcommand hands over the terminal.** The backend runs headlessly, bounded by silence on
  its output stream (`AI_AGENT_IDLE_TIMEOUT`, 600s) rather than by wall clock
  (`AI_AGENT_TIMEOUT`, 7200s, a backstop), with a JSONL transcript per run under
  `$XDG_STATE_HOME/loom/aitools/<branch>/`. Nothing prunes those either. Whether an agent did any
  work is still read from git, never from its exit code

## Development Workflow

### Making Code Changes

**Backend (Python):**

- Code is organized by domain in each package's subdirectory
- All Python uses **Poetry** for dependency management
- When adding dependencies to `common`, run `poetry add <package>` in `backend/common/`, then `poetry-lock` to update all dependent packages
- Tests use pytest with fixtures; configuration in `pytest.ini`
- Type hints enforced via mypy
- Code style: black (formatter), isort (import sorting), autoflake (unused imports)
- Pre-commit hooks auto-format on commit

**Frontend (TypeScript):**

- Use `cd Frontend && pnpm <command>` or run via corepack
- API types regenerated with `generate-frontend-api` - don't manually edit `src/app/api/generated/`
- ESLint requires staged files (uses `git ls-files`), so stage deletions/renames before committing
- Changes auto-reload when `up --development` is running

### Testing

**When to write tests:**

- Before adding a test, ask yourself: will this test actually test critical functionality, and will
  it add real value? Since we have types, tests that merely verify type constraints or trivially
  re-test what types already enforce are not valuable. Focus on behaviour, edge cases, and logic
  that types cannot capture.
- **Keep the test proportional to the change it covers.** A six-line fix does not get a
  hundred-line harness. When the test code dwarfs the code under test, the surplus is almost
  always asserting the *language* rather than the behaviour — a shell test proving that `==`
  compares strings, a Python test restating a type hint. Write the one or two cases that would
  actually have caught the bug, and stop. Reviewers read every line of this, and a long test says
  "this is intricate" about code that is not.
- **Add the test to the harness that already covers the thing.** Each area has one: `backend/*/tests/`
  for the backend packages, `Frontend/` for the frontend, `cicd/tests/` for the scripts in `cicd/`
  and `charts/files/`, `nixos/<package>/tests/` for the appliance packages, `integrationtest/` and
  `integrationtest/bats/` for workflows and for `up.sh` against a real cluster. Inventing a second
  way to reach the same code — extracting a shell function out of a script to drive it from pytest,
  say — is a new and fragile precedent rather than coverage, and it couples the test to the source's
  formatting.
- All new backend features require unit tests
- Integration tests for user-facing workflows

**Running tests:**

- Backend unit tests: `backend-test` (runs all tests in `backend/*/tests/`)
- Frontend unit tests: `frontend-test`
- `aitools` unit tests: `aitools-test` (runs all tests in `cicd/aitools/tests/` and
  `cicd/tests/`, the latter covering the scripts at the root of `cicd/`) — always from
  `cicd/`, not from `cicd/aitools/`, where the `aitools.py` module shadows the `aitools` package
  and every import fails
- Integration tests: `run-integrationtest` — simulates full workflows against a running Loom instance
- Tests create temp artifacts in `.pytest_tmp` (not `/tmp`) to avoid RAM usage
- CI/CD pipeline runs the full test suite and linting via git-hooks

**Integration test design — class vs. no class:**

The `wipe_data` fixture in `conftest.py` is `scope="class"` and `autouse=True`. It purges all
queues, terminates running Celery tasks, and waits for the worker to be idle before the test runs.
The scope controls how often that cleanup happens:

- **No class (module-level functions):** `wipe_data` runs before *every* test function. Use this
  when each test needs a clean slate — e.g. it uploads files, dispatches tasks, or calls anything
  that leaves queues non-empty or state dirty for subsequent tests.
- **Class:** `wipe_data` runs once before the first test in the class, then the class shares that
  state. Use a class only when tests genuinely share a common dataset and none of them contaminate
  state for the others (e.g. a read-only search test suite that loads a fixed corpus once).

**Key rule:** if a test uploads a file, triggers a Celery pipeline, or leaves RabbitMQ queues
non-empty, it must not share a class with tests that depend on an idle worker — particularly any
test that calls a task which internally calls `wait_for_idle`. When in doubt, use module-level
functions (no class).

**When to use `disable_periodic_tasks`:**

Apply `pytestmark = pytest.mark.usefixtures("disable_periodic_tasks")` (or the fixture directly)
when periodic beat tasks would interfere with what the test is asserting. Specifically:

- The test calls a task that uses `wait_for_idle` — beat tasks continuously add messages to queues,
  which prevents `wait_for_idle` from ever returning `True`.
- The test inspects queue depths, task counts, or file storage contents and needs a stable
  background with no surprise writes or deletions from periodic jobs.
- The test is sensitive to the `flush_file_storage_service_task` or similar maintenance tasks
  removing objects the test just created.

You do **not** need it for tests that simply upload a file and wait for it to be indexed — those
are not affected by periodic tasks running in the background.

**Monkey patching:**

Avoid monkey patching (`monkeypatch`, `unittest.mock.patch`, etc.) by default. Patching replaces
things at runtime behind the code's back, which couples tests to implementation details.
Using `MagicMock` or other test doubles is fine — the issue is *how* they reach the code under
test: pass them in via dependency injection rather than patching them into place.

Before reaching for a patch, ask yourself:

- **Is this test actually valuable?** If the only way to test something is to patch out most of its
  internals, the test may be asserting implementation details rather than behaviour.
- **Can the code be restructured for better testability?** Prefer dependency injection, small
  focused functions, and clear boundaries so that test doubles can be passed in directly.

Only patch when there is no reasonable alternative (e.g. a global external side effect that cannot
be injected). If you find yourself patching, treat it as a signal to reconsider the design first.

**Retry classification:**

A Celery task's `autoretry_for` must name exactly the exception the code below it raises for a
*transient* failure — nothing wider, nothing narrower. Getting it wrong is silent in both
directions: too narrow and a service outage is treated as a property of the document, too wide and
a deterministic failure occupies a worker for the whole backoff budget (with `retry_backoff=True`
and `max_retries=15`, roughly an hour, multiplied by the chunk count of every affected document).

- **The service layer classifies**, because it is the only layer that sees the status code. It
  raises a distinct type per outcome under one base — see `TikaTransientError` /
  `TikaPermanentError` in `worker/services/tika_service.py`, and the matching pairs in
  `rspamd_service.py` and `common/llm/exceptions.py`. A service that wraps an exception
  (`raise XError from exc`) has to be checked against what the task declares: `TikaError` wrapping
  `requests.HTTPError` while the task declared `RequestException` is what made every Tika 5xx
  degrade a PDF to the strings extractor without a single retry.
- **Classify from what the service actually reports, not from the status class.** The default for
  an unrecognised failure is transient, because a wasted retry budget is cheaper than silently
  discarding work that would have succeeded — but check each 5xx before assuming it. Gotenberg
  answers `500` on a document's own route when LibreOffice cannot open the file, so there it is a
  verdict and only `503`/`502`/`429`/`408` are worth retrying; Tika answers `5xx` when its forked
  parser was killed and keeps refusals to `4xx`, so there the whole `5xx` range is transient.
  Misreading a verdict as transient is not a wasted budget — it holds the file out of the index for
  the entire backoff before degrading to the same answer.
- **The task decides degrade-vs-fail with `BaseTask.is_last_attempt`**, never by comparing
  `self.request.retries` against the limit by hand.
- **A task that degrades logs a warning.** Degrading silently is why the Tika defect went unnoticed
  for so long: the only trace it left was `tika_handled_by` on the indexed document.

### Issue and Merge Request Templates

Both templates are tracked in this repo. **Read the file at the moment you write the issue or MR
description** — do not reproduce its structure from memory, it changes.

**Issues** → `.gitlab/issue_templates/Default.md`. One combined form for bug reports and feature
requests: tick exactly one `📝 Issue Type` box (`[ ]` → `[x]`), fill the section matching that
type, and delete the section that does not apply along with the `<!-- -->` hint comments. Keep the
headings and their emoji verbatim — they are what makes issues scannable.

**Merge requests** → `.gitlab/merge_request_templates/Default.md`. `# 📌 Summary` gets a short
paragraph followed by `Added:` / `Changed:` / `Removed:` / `Fixed:` bullet lists; `## 🔗 Issue
Reference` gets `Closes #<issue-number>`.

**The MR title and description are not commentary about the change — they become the title and
message of the squashed commit on `main`.** Write both as the commit message you want in the
history, and nothing else.

That has two consequences, and both are gotten wrong by default:

- **The title is a conventional commit subject**, `type(scope): description`, max 72 characters,
  lowercase after the colon, describing *what* changed — exactly the rule in `### Git Commit
  Format` below, because it ends up being that commit's subject. Use the same types the history
  uses: `feat`, `fix`, `refactor`, `docs`, `chore`, with the scope naming the area
  (`feat(api): serve chart metadata from the cluster on /v1/about`,
  `fix(worker): retry on the exceptions services actually raise`). A sentence-style title like
  "Add X and port Y to Python" is wrong, however descriptive it reads.
- **The description contains the template's headings and nothing else.** Do not add sections of
  your own — no "Notes for review", "Testing", "Background", "Implementation notes", no trailing
  summary of what you did. Anything extra becomes permanent commit message on `main`. Review
  commentary belongs in an MR *comment*, which is not part of the commit.

The `%{...}` placeholder under the Summary heading is a GitLab expansion variable that only fires
when an MR is created through the **web UI**. Sent through the REST API it stays in the
description verbatim, so replace it with the real summary text whenever you write a description
any other way.

This applies no matter how the issue or MR is created — GitLab UI, REST API, `glab`, or
`aitools mr-create` / `mr-describe` / `mr-update`.

### Documentation Check Before Committing

Before committing any implementation, review whether the changes affect user-facing behaviour,
configuration, or deployment — and if so, update the relevant documentation:

- **New Helm values files** (`charts/values-*.yaml`) → add an entry to the `## Helm Values Reference`
  section in `Documentation/installation.md`
- **New settings or configuration knobs** → check `Documentation/` for any guide that covers
  configuration and update it
- **New CLI flags, scripts, or devenv commands** → update `CLAUDE.md` (Common Commands) and any
  relevant `Documentation/` page
- **Changed defaults or behaviour** → update any doc that describes the old behaviour

**Do not write a count of something the repository can grow.** "the twelve `llm.<client>`
clients", "nine values files", "three platforms" — each is correct on the day it is written and
wrong the first time someone adds one, and nothing checks it. The thirteenth client then arrives
with six paragraphs to find and renumber, and the one that gets missed reads as a bug report
against working code. Name the set and point at where it is defined ("every `llm.<client>` in
`charts/values.yaml`"), or describe the shape ("one line per client"). A number is fine when it is
a constant the code actually fixes — a port, a retry limit, a cap with a name — and when the doc
says which constant it is.

If none of the documentation files need updating, proceed directly to the commit.

### Implementing Plans in a Git Worktree

Implementation work that ends in a commit belongs in a dedicated git worktree.
**Never implement directly in the primary checkout.** That checkout is where the user runs the
cluster and keeps their own branch checked out. `aitools` acquires a worktree per branch for
itself, so running one there no longer moves the user's branch — but your own edits, commits and
test runs still belong somewhere the user is not working.

- Create the issue and let GitLab's "Create Merge Request" button name the branch (see
  `### Git Workflow` below), then `git worktree add ../loom-worktrees/<branch> <branch>`
- Place worktrees **outside** the repo — there is no `.dockerignore`, so a nested worktree leaks
  into Docker build contexts, pytest collection and Skaffold watches
- Run `direnv allow` once in the new worktree; devenv files are tracked, but direnv trust is
  per directory
- `direnv allow` only marks the directory trusted — it builds nothing. **Enter the environment
  once with `direnv exec <worktree> true`**, which creates the worktree's own `.venv`, `.devenv`
  and `.pre-commit-config.yaml`, then run every command there as
  `direnv exec <worktree> <command>`. Until that happens the worktree has no environment of its
  own and inherits the primary checkout's `PATH`, so `python`, `pytest` and the linters resolve
  editable path dependencies — `aitools` among them — to the *primary checkout's* sources and
  report on code that is not the code under test
- Each checkout installs its git hooks into its own git directory — `.git/hooks` in the main
  worktree, `.git/worktrees/<name>/hooks` in a linked one — pointed there by
  `cicd/set_worktree_hooks_path.sh` before devenv installs them. The hook *set*, its excludes and
  its pinned tools therefore come from the `devenv.nix` of the tree you commit in, and deleting a
  worktree cannot break committing in the others. A worktree has no hooks of its own until devenv
  is entered in it once
- A branch cannot be checked out twice → on "already checked out", ask the user to move the
  primary checkout off that branch rather than working in place

**State that does not follow into a worktree:**

- `devenv.local.nix` → gitignored, holds `GITLAB_TOKEN`; copy it across or every `aitools` GitLab
  command fails (see `Documentation/devenv-setup.md`)
- `charts/values-overwrites.yaml`, `charts/values-up-flags.yaml` and `charts/values-user.yaml` →
  tracked but flagged `--skip-worktree` in the primary index, so a worktree silently gets the
  near-empty committed versions; copy them if local Helm overrides matter
- `.claude/settings.local.json` → untracked, so expect extra permission prompts; never edit
  settings files to silence them

**Keep cluster work in the primary checkout:** `up`, `down`, `build`, `wipe-data`,
`run-integrationtest` and all `kubernetes-*` commands. There is one cluster per machine and every
checkout talks to it — `MINIKUBE_HOME` resolves to the main worktree, matching the `~/.kube/config`
that minikube writes — so these commands do not fail in a worktree, they succeed *against the
primary checkout's running system*: `up` redeploys it from the worktree's sources, and `wipe-data`
and `kubernetes-delete` destroy it. Safe in a worktree: `backend-test`, `frontend-test`,
`frontend-build`, `generate-frontend-api`, `poetry-lock`, and all `git` and `aitools` commands.

**The appliance commands in a worktree:** `appliance-check`, `appliance-pytest`, `appliance-eval`,
`appliance-test`, `ollama-test` and `aitools-test` are safe — they read the worktree's own sources,
build nothing outside the nix store and never touch the cluster. `appliance-vm` is safe but keeps
its state in `.appliance-vm/` *of the tree it ran in*, so a worktree gets its own disks and its own
gigabytes, and `appliance-vm reset` in one does nothing for the other. `build-appliance-image` is
safe in the sense that matters here and misleading in another: it seeds the image from a **git tag**,
never from the working tree, so uncommitted worktree changes do not reach the stick however many
times it is rebuilt. `build-ingest-test-stick` ignores the checkout entirely and erases a USB
device under sudo — which worktree it is run from is the least of what to check first.

**Finishing up:** commit and push from the worktree — git config and refs are shared. Then
**take the MR out of Draft and start a pipeline for it** (see `### Finishing an MR` below), and
report the worktree path, the branch, the MR and the pipeline so the user can review the diff
there. Leave the worktree in place. **Never merge, rebase the primary checkout, or remove the
worktree on your own.** Remove one only when asked, with `git worktree remove <path>` and never
`--force`.

### Git Workflow

Per `CONTRIBUTING.md`:

- Implement in a dedicated worktree, not the primary checkout (see the section above)
- Always create an issue first, filling `.gitlab/issue_templates/Default.md` (see
  `### Issue and Merge Request Templates` above)
- Use GitLab's "Create Merge Request" button from the issue (auto-links and names branch)
- Open MR early as **Draft**, with the description following
  `.gitlab/merge_request_templates/Default.md`
- MR title is a conventional commit subject (`type(scope): description`, max 72 chars) and
  becomes the release note entry — see `### Issue and Merge Request Templates` above
- Squash merging used - individual commit messages don't matter, but the **MR title and
  description do**: they become the squashed commit on `main`. Keep the description to the
  template's headings and add no sections of your own
- Use `Closes #issue-number` under the MR description's `## 🔗 Issue Reference` heading
- Remove Draft status when the work is done, and start a pipeline yourself (see below)

### Finishing an MR

**When you are done working — the change is committed, pushed and its tests pass — undraft the
MR and start a pipeline for it.** Do both, in that order, without waiting to be asked. A Draft MR
is invisible to CI, so leaving one behind means nobody finds out whether the change builds.

Why both steps are needed, per the `workflow:rules:` in `.gitlab-ci.yml`:

- Merge request pipelines only run when the title does **not** start with `Draft`, and branch
  pipelines are skipped outright while an MR is open (`$CI_COMMIT_BRANCH && $CI_OPEN_MERGE_REQUESTS`
  → `when: never`). So **a Draft MR runs no pipeline at all**, however often you push.
- Undrafting is a title change, and a title change does not create a pipeline. Removing the
  `Draft:` prefix therefore leaves the MR with the *stale* pipeline status it already had — the
  pipeline has to be created explicitly.

Undraft by stripping the `Draft:` prefix from the title (`mr.title`, then `mr.save()`), then
create the pipeline with `mr.pipelines.create()` — the MR-pipelines endpoint, not
`project.pipelines.create()`, whose branch pipeline the rules above discard. Afterwards
`aitools mr-watch` follows that pipeline and fixes what fails.

**When the MR stops tracking its branch, close and reopen it.** GitLab sometimes leaves an MR
stuck on an old head commit, and everything downstream then misbehaves:
`mr.pipelines.create()` answers **405** while `mr.detailed_merge_status` is `preparing`, `mr.sha`
keeps reporting a commit the branch has long moved past, and `generate_frontend_static` fails on
purpose rather than run CI on what it sees as a stale commit. Pushing again does not clear it.
Closing and reopening the MR (`state_event`) does, within seconds: the status becomes `unchecked`,
`mr.sha` catches up with the branch, and the pipeline can be created. Compare `mr.sha` against
`project.branches.get(<branch>).commit` to tell this apart from a real failure.

Keep the MR in Draft only while it is deliberately unfinished — an MR opened early for discussion
before the work exists, or one the user asked you to leave alone.

### Git Commit Format

- First line: conventional commit format — `type(scope): description`, max 72 characters
- Blank line after the title
- Body in markdown (headers with `#`, bullet points with `-`)
- Describe **what** changed, not why
- Do **not** add `Co-Authored-By` or any self-referencing author trailer

### Debugging

- Check pod logs: `kubectl logs <pod-name> -n loom`
- Or dump all logs: `kubernetes-fetch-all-pod-logs`
- RabbitMQ UI shows queue depths and message routing

**Attaching a debugger.** `up --development` runs `skaffold dev` and forwards exactly the ports
listed under `portForward` in the `dev` profile of `skaffold.yaml` — nothing is discovered
automatically. Each one matches an attach configuration in `.vscode/launch.json`, so the two lists
have to be changed together:

| Component | Port | Listener declared in |
| --------- | ---- | -------------------- |
| api | 4401 | `backend/api/Dockerfile` (dev stage `CMD`) |
| worker | 5500 | `charts/values-development.yaml` (`worker.command`) |
| reaper | 5501 | `charts/values-development.yaml` (`reaper.command`) |
| persister | 5502 | `charts/values-development.yaml` (`persister.command`) |
| beat | 5503 | `charts/values-development.yaml` (`beat.command`) |
| crawler | 6601 | `backend/crawler/Dockerfile` (dev stage `CMD`) |

Two things to know when a debugger will not attach:

- **`localPort` is a request, not a reservation.** If anything already holds 4401 — a leftover
  `kubectl port-forward` from a previous run is the usual culprit — skaffold forwards on the next
  free port instead and says so. Read its `Port forwarding ... -> 127.0.0.1:<port>` lines rather
  than assuming the configured port.
- **Only one pod per workload is forwarded.** Scale a component past one replica (`replicaCount`,
  HPA or KEDA) and the other replicas have no forward at all.

A pod paused on a breakpoint would normally be restarted by its probes;
`charts/values-debug-probes.yaml` prevents that and is applied automatically by `--development`.

## Important Technical Details

### Python Package Dependencies

The overarching `pyproject.toml` at repo root is dev-only and references all backend packages as path
dependencies. This enables IDE tooling (Pylance) to see across packages.

Each backend package has its own `pyproject.toml` and `poetry.lock`. After changing `common` dependencies,
you **must** run `poetry-lock` to update all lockfiles.

Editing the root `pyproject.toml` stales **two** lockfiles, not one: `integrationtest` takes the root
project as a path dependency (`loom-overarching-dev = {path = "../"}`), so its lock carries the root
manifest too. The `poetry-check_root` and `poetry-check_root-integrationtest` git hooks check one project each,
both firing on the root manifest, and fail the commit if either has drifted — `poetry-lock` is the
fix. A stale lock is not cosmetic: `poetry install` refuses to run against one, so
committing it breaks `devenv` for everyone until it is regenerated.

### File Processing Pipeline

1. Files uploaded to SeaweedFS bucket (via S3 API)
2. Crawler detects and schedules processing
3. Worker tasks (Celery):
    - Extract content via Tika
    - Perform OCR on images/PDFs
    - Extract metadata
    - Index in Elasticsearch
4. Frontend queries Elasticsearch via API

### Deployment Customization

Override Helm values in `charts/values-overwrites.yaml` (empty by default, automatically included by Skaffold).

## Code Style and Conventions

**Always ask the user before:**

- Adding linter-disabling rules (e.g. `# noqa`, `# type: ignore`, `# pylint: disable`, `# flake8: noqa`)

### Comments describe the code as it is, never how it got there

**A comment states the current behaviour and the reasons that are still true. It never narrates
history. The history lives in git.** This applies to every commented language in the tree — Python
comments and docstrings, TypeScript, shell, Nix, Helm templates and values, CSS — and to commit
messages only in the sense that the history belongs *there* instead.

A comment about the past is wrong the moment the code moves again, and nothing checks it. The
reader is then left deciding which of the two stories is current, which is worse than no comment
at all. `git log` and `git blame` answer "why did this change", correctly, forever.

**Do not write:**

- Past-tense narration about the code — "previously", "used to", "formerly", "originally",
  "historically", "no longer", "we changed this to", "this was X but now Y", "after the refactor",
  "this used to break", "once shipped broken"
- Changelog or diff commentary — "added in 1.4", "removed the fallback", "new in this MR",
  "see !853", "fixes #366", "per the review comment", "as discussed"
- A line justified by the incident that produced it, where the incident is a past event rather
  than a live property of the system
- An explanation of why something is *absent* — "we don't call X here anymore"
- Attribution of a decision to a person, a meeting or a review round

**Do write** — the same knowledge, in the present tense, as a property of the system:

| Instead of | Write |
| ---------- | ----- |
| `# We used to read this from the env, but that broke under systemd` | `# systemd does not pass this through the environment` |
| `# Raised from 30s because Tika timed out on large PDFs` | `# Large PDFs need well over 30s in Tika` |
| `# Keep this before dnsmasq — it once raced the address` | `# dnsmasq must not bind before the address is on the interface` |
| `# Fixed in !853` | *(delete — `git blame` says so)* |

If dropping the chronology leaves a comment that only restates the code, delete the comment.

These stay, and are not history: `TODO`/`FIXME` about outstanding work, the justification attached
to a `# noqa` / `# type: ignore` / `# shellcheck disable=` / `eslint-disable`, a link to an
**open** upstream bug the code works around (phrased as "upstream X is open, so …", not "upstream
fixed this in …"), licence headers and tooling directives, and ordinary doc comments describing
what a function does.

**The place for the story is the issue and the merge request**, where it is dated, attributed and
reachable from `git blame`. When a change replaces an approach, say so there — at length if it
helps — and leave the code describing only what it now does.

**NEVER put imports inside functions.** All imports must be at the top of the file. This is a hard rule
with almost no exceptions. Putting an import inside a function hides dependencies, makes code harder to
read and refactor, and is never necessary for normal code. If you think you need an import inside a
function, **stop and ask the user first** — there is almost certainly a better way.

- Python: Follow PEP 8, enforced by black + flake8 + pylint
- Use type hints everywhere (mypy enforced)
- **EXTREMELY IMPORTANT: Never use `dict`, `tuple`, or other generic collection types as function
  return types — not even for private helpers.** Always define and use a proper named type (Pydantic
  model, dataclass, `TypedDict`, or `NamedTuple`). Define a new type if one does not already exist.
  Raw `tuple[str, str]`, `tuple[X, Y]`, etc. are forbidden as return types. Callers should not need
  to remember what position 0 or 1 means — use a named type with descriptive field names instead.
- Pydantic models for validation and serialization
- **`cicd/` is a linted Python root like any backend package.** Its scripts go through black,
  isort, autoflake, docformatter, flake8, pylint and mypy, with mypy configured by
  `cicd/mypy.ini` because mypy reads its settings from the directory a tool runs in. Tests for
  them live in `cicd/tests/`. `cicd/aitools` is a root nested inside it; `nestedSubdirExcludes`
  in `devenv.nix` keeps each file linted by the innermost root that contains it, so adding a
  python root under another one needs no further wiring. A long shell script in `cicd/` is
  better rewritten in Python than grown - the tools above only cover the Python
- Repository pattern for data access (see `common/models/`)
- Dependency injection via FastAPI dependencies and Celery task context
- Async/await where appropriate (FastAPI routes)
- **Helm: a container's shell script belongs in `charts/files/<component>/*.sh`, not inline in the
  template.** Anything past a couple of lines is a file mounted through a ConfigMap - see
  `charts/templates/pre-install/` for the pattern (a short `until nc -vz ...; do sleep 2; done` wait
  loop can stay inline). A script inlined into a template is a YAML string that shellcheck never
  sees, and the repo runs shellcheck with `-o all` (less the two checks `.shellcheckrc` turns
  off for the whole tree). Values reach the script through the container's
  `args:` as long options, and the script parses them in a `while`/`case` loop and asserts each one
  is set
- **Nix: an appliance script belongs in `nixos/scripts/*.sh`, not inline in a `.nix` file.** Same
  rule as the Helm one above and for the same reason — a Nix string is not a file, so the
  `shellcheck -x -o all` hook cannot see it, and a `systemd.services.<n>.script` is checked by
  nothing whatsoever. `cicd/check_nix_inline_shell.sh` caps an inline block at 20 effective lines;
  blanks, comments, prologue assignments, the `readFile` line and heredoc bodies do not count, so
  the shape below passes by construction. A block that genuinely has to stay inline takes
  `# nix-inline-shell: allow <reason>` on the line above it.

  The `.nix` file keeps only the values, as `LOOM_*` assignments, and ends with the `readFile`
  hugging the closing `''` — on a line of its own it would add a trailing newline to the script:

  ```nix
  text = ''
    LOOM_STATE_DIR=${lib.escapeShellArg cfg.stateDir}

    ${builtins.readFile ./scripts/loom_thing.sh}'';
  ```

  The `.sh` file has **no shebang and no executable bit** — it is inlined by Nix, not run from the
  checkout — opens with `# shellcheck shell=bash`, and then **restates the `set` line its host
  applies**, so the linter reads the program that actually runs: `set -euo pipefail` under
  `writeShellApplication` and in a `runCommand` builder, `set -e` alone under a systemd `script`,
  which is all nixpkgs' `makeJobScript` wraps one in. Each value is read through `:?`, which
  asserts it the way the Helm rule asserts a long option, and is also what keeps the name out of
  SC2154:

  ```sh
  readonly STATE_DIR="${LOOM_STATE_DIR:?nixos/thing.nix must set this}"
  ```

## Additional Documentation

- `Documentation/devenv-setup.md` - Development environment setup
- `Documentation/external-services.md` - Running Loom against an S3 bucket or an inference
  endpoint it did not deploy. The `llm.<client>` clients and the fact that an unset
  `endpoint` means the in-cluster Ollama rather than "unset", so a client nobody named stays
  pointed at an Ollama that is about to be removed; `extraS3Sources`, where objects are copied
  into SeaweedFS rather than read in place; and the two mechanisms both halves need -
  `egress.enabled`, which deletes every NetworkPolicy in the namespace rather than adding a
  rule, and `trustedCertificates`
- `Documentation/appliance.md` - NixOS appliance image and air-gapped deployment
- `nixos/README.md` - The appliance Nix code and how to build/test it
- `ollama/README.md` - The Ollama container images and their entrypoint: what it decides about the
  GPU, `OLLAMA_NUM_PARALLEL` and `LLAMA_ARG_THREADS`, and what it deliberately leaves alone
- `Documentation/performance.md` - Finding out what is slow
- `Documentation/frontend-debugging.md` - Driving the running frontend with Playwright, which is
  a devDependency of `Frontend/` for this purpose. Covers getting past the guided tour, the data
  attributes to select on, and CDP profiling. **Debug scripts go in a scratch directory, never
  in the repository** - they are not tests, nothing runs them, and they rot in place; port what
  you learn to a vitest test instead
- `CONTRIBUTING.md` - Full Git workflow and collaboration guidelines
- `README.md` - Project overview and features
