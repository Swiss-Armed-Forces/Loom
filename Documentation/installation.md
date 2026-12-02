# Installation

This page provides instructions for setting up Loom in a production-like environment.

[[_TOC_]]

## Dependencies

Before you begin, please ensure the following dependencies are installed on your system.
This will help make the setup process smooth and easy!

- `git`
- `git-lfs`
- `curl`
- `docker`
- `minikube` (>= [v1.33.1](https://minikube.sigs.k8s.io/docs/start/?arch=%2Flinux%2Fx86-64%2Fstable%2Fbinary+download))
- `helm` (>= [v3.14.0](https://helm.sh/docs/intro/install/))
- `kubectl` (>= [v1.30.0](https://kubernetes.io/de/docs/tasks/tools/install-kubectl/))
- `skaffold` (>= [v2.12.0](https://skaffold.dev/docs/install/))
- `yq` (>= [v3.0.0](https://github.com/kislyuk/yq#installation))
- `nvidia-smi` (for NVIDIA GPU users: part of NVIDIA CUDA toolkit)
- `rocm-smi-lib` (for AMD GPU users: `sudo apt install rocm-smi-lib`)

The cluster itself has to run Kubernetes **1.30 or newer**: the vendored Traefik chart
(`traefik/traefik-*.tgz`) declares `kubeVersion: '>=1.30.0-0'`, which Helm enforces by refusing to
render at all. `up.sh` runs `minikube start` without `--kubernetes-version`, so the node comes up on
whatever the installed minikube defaults to — v1.33.1 defaults to exactly 1.30.0, and a newer
minikube leaves more room. Pointing `up.sh` at a pre-existing cluster below 1.30 fails the same way.

## Supported architectures

Loom builds and runs on **`linux/amd64`** and **`linux/arm64`** (aarch64). `up.sh` detects the host
architecture with `uname -m`, exports `DOCKER_DEFAULT_PLATFORM` and `SKAFFOLD_PLATFORM` to match,
and aborts on anything else rather than silently producing images the host cannot run.

Three environment variables control this and can be set before calling `up.sh` or `build`:

| Variable | Default | Effect |
| --- | --- | --- |
| `SKAFFOLD_PLATFORM` | `linux/<host arch>` | Platforms skaffold builds for. Accepts a comma-separated list (`linux/amd64,linux/arm64`) for multi-platform publishes, which CI uses. Read by skaffold directly, so it applies to the application and third-party builds alike. |
| `DOCKER_DEFAULT_PLATFORM` | `linux/<host arch>` | Platform Docker resolves base images to. `up.sh` overwrites whatever you had set. |
| `DOCKER_BUILDKIT` | `1` | Forced on by `up.sh`; BuildKit is what resolves multi-arch base image manifests reliably. |

Building for a platform the host cannot execute needs QEMU registered in `binfmt_misc`
(`docker run --privileged --rm tonistiigi/binfmt --install arm64`) and is several times slower.
`up.sh` never does this - it only ever builds for the host.

### ARM64 feature gaps

Everything Loom deploys works on ARM64 with three exceptions:

- **ripsecrets is not available.** Upstream publishes no `linux/arm64` release artifact, so the
  worker image cannot ship the binary. The worker detects this at startup, logs a warning, and
  records every file as _not scanned by ripsecrets_ - distinct from _scanned, no secrets found_.
  trufflehog runs normally, so secret scanning is degraded rather than absent.
- **AMD/ROCm GPUs are not supported.** The `ollama/ollama:<version>-rocm` base image is amd64
  only, so `ollama-runtime-rocm` is pinned to `linux/amd64` and `--gpus amd` cannot be used on an
  ARM64 host. NVIDIA GPUs (`--gpus nvidia`) work on both architectures.
- **Development images are published for amd64 only.** The frontend's node stages build for the
  build host's architecture, because `pnpm install` dies under QEMU emulation, so a cross-built
  `dev` image would hold amd64 binaries behind an ARM64 tag. `publish_dev_images` therefore builds
  amd64 alone. This costs nothing in practice: `up --development` builds its images locally and
  natively. The production images CI publishes are multi-platform as usual.

## System Requirements

Loom's resource profile spans two boundaries: what it needs to start, and what it could consume at
peak. Both matter depending on your deployment context.

### Minimum Deployment Resources

The minimum resources required to deploy and run Loom:

- **RAM:** 25Gi
- **CPU:** 8 Cores
- **Disk Space:** 200 GiB
- **GPU (Optional):** For enhanced performance with certain features, we recommend using at least 1 GPU(s).
  Please see the list of supported GPUs here: [https://docs.ollama.com/gpu](https://docs.ollama.com/gpu)

> ℹ️ The figures above are the resources Loom itself needs. `up.sh` additionally configures
> kubelet reservations (system-reserved, kube-reserved, eviction thresholds) on the minikube node,
> which are carved out of the host before Loom workloads are scheduled. The exact values are defined
> in `up.sh` and add several GiB of RAM and ephemeral storage overhead on top of Loom's own needs.
> If your machine is close to the minimum, pass `--no-resources` to `up.sh` to deploy without
> resource requests or limits and skip the host resource check.

### Maximum Resource Limits

The combined resource limits of all Loom containers — i.e., the maximum that could be consumed if
every container simultaneously hits its limit. In a cluster with
[Kubernetes ResourceQuotas](https://kubernetes.io/docs/concepts/policy/resource-quotas/#compute-resource-quota)
enforced, your namespace quota must be at least:

- **RAM:** 90Gi
- **CPU:** 66 Cores
- **Disk Space:** 200 GiB
- **GPU (Optional):** 1

For further scaling beyond a single node, see [Multi Node Deployment](#multi-node-deployment),
which supports enabling HPAs to scale services horizontally under load.

## Deployment Schemas

You have a couple of options for deploying Loom, depending on your needs:

- **Single Node Deployment:** This is a straightforward way to get Loom running on a single machine
  using the `up.sh` script. It's perfect for evaluation or smaller setups.
- **Multi Node Deployment:** For more extensive or production environments, you can deploy Loom
  on top of your existing Kubernetes cluster using our Helm chart.
- **Appliance Deployment:** A standalone, air-gapped box provisioned from a single USB stick. It
  serves its own network and resolves every `*.loom` name to itself, so a visitor plugs in a laptop
  and browses Loom with nothing to configure. See [Appliance Deployment](appliance.md).

## Single Node Deployment

This method is designed for simplicity and is a great starting point!

### Single Node Installation Steps

> ℹ️ Always install from the latest release tag. The `main` branch is for development only and may be unstable.

1. Clone the repository and check out the latest release:

    ```bash
    git clone https://gitlab.com/swiss-armed-forces/cyber-command/cea/loom.git
    cd loom
    git checkout tags/<tag-name>  # replace with the tag from the latest release
    ```

    Find the latest release tag on the [releases page](https://gitlab.com/swiss-armed-forces/cyber-command/cea/loom/-/releases/permalink/latest).

2. Run the setup script:
    - For a standard deployment (without GPU support):

      ```bash
      ./up.sh
      ```

    - If you have compatible GPUs and want to enable GPU support:

      ```bash
      ./up.sh --gpus nvidia    # For NVIDIA GPUs
      # or
      ./up.sh --gpus amd       # For AMD GPUs
      ```

> 💡 `up.sh` supports many more options (custom encryption keys, CA bundles, resource tuning,
> development mode, and more). Run `./up.sh --help` to see the full list.

After the up process is complete, you can open your web browser
and navigate to [https://frontend.loom](https://frontend.loom) to access Loom.

### Single Node Offline usage

If you want to use loom fully offline, you need to start Loom using `./up.sh --offline --delete`
at least once **while connected to the internet** before you can disconnect your host
and re-start Loom in full offline mode: `./up.sh --offline`.

> ⚠️ Offline mode only works when you have checked out a specific Git tag (not on a branch like `main`).
> If you followed the installation steps above, you are already on a release tag.

### Single Node Remote usage

If you want to access the loom UIs remotely, you need to start loom using `./up.sh --expose 0.0.0.0`.
Note that with IP 0.0.0.0 loom will listen on all available network interfaces. Replace 0.0.0.0 with an IP of a specific network interfaces to make loom listen only on that interface.

This flag runs `minikube tunnel`, which with the docker driver forwards each port over the system `ssh` client
rather than installing a route — so an `ssh` binary has to be on the `PATH`. Without one the tunnel starts,
logs `error starting ssh tunnel`, and binds nothing at all, which looks like a firewall problem rather than a
missing package.

On the remote machine you want to access loom from, you must make the `.loom` domain resolvable.
For example, via setting in `/etc/hosts`:

```bash
# Hosts for 'loom' domain
<serverip> frontend.loom
<serverip> api.loom
```

with `<serverip>` replaced with the IP of the machine running loom, and doing so for all loom services you require.

Note that the browser used to access loom running on the remote machine must support local domain resolution, under using `/etc/hosts` to define the `.loom` domain.

Some browsers allow to set directly host resolution rules via command line arguments, see for example `cicd/chrome_wrapped.sh` for chromium.
It takes the IP of the machine running loom and needs no `/etc/hosts` entry at all:

```bash
chrome-loom-wrapped <serverip>
```

Note that it maps `http` and `https` separately, to the standard ports of `<serverip>`. Pass the ports
explicitly — `chrome-loom-wrapped <serverip> <httpport> <httpsport>` — when loom is reached through a
port-forward or a tunnel rather than directly. Mapping both schemes onto a single port does not work:
every ingress is served on Traefik's `websecure` entrypoint, so the redirect out of `http` has to be
able to land on the port that actually serves `https`.

### Overriding Helm Values

To customize the deployment configuration, add your value
overrides to `charts/values-overwrites.yaml`. This file is intentionally left empty and
is automatically included during Skaffold deployments.

To deploy without resource requests or limits, pass `--no-resources` to `up.sh`. Elasticsearch and
Tika still bound their JVM heaps in that mode — without a limit to read they would size themselves
from the whole node — using the budget each declares as `memoryFallback` in `charts/values.yaml`.
Lower `elasticsearch.memoryFallback` or `tika.memoryFallback` in your overrides on a small machine.

## Multi Node Deployment

For a more scalable setup, you can deploy Loom using its Helm chart on your Kubernetes cluster.

> ⚠️ We currently only support Traefik as the ingress controller. We are tracking progress on
> integrating Nginx in issue #161.

### Multi Node Installation Steps

1. You can find and deploy the Helm chart from our official package registry:

    ```bash
    helm repo add loom-prod https://gitlab.com/api/v4/projects/68343701/packages/helm/prod
    ```

2. To customize your deployment, we provide a set of value files located in the
    [`./charts`](../charts) directory of this repository. These files document all the available
    deployment variables, allowing you to tailor the installation to your specific needs.

3. For a true multi-node setup, apply the scaling and distribution values files:

    ```bash
    helm install loom loom-prod/loom \
      --values charts/values-scaling.yaml \
      --values charts/values-distribution.yaml
    ```

    `values-scaling.yaml` enables autoscaling (KEDA/HPA) and resource quotas.
    `values-distribution.yaml` enables data replication and service redundancy across nodes.

### Multi Node Offline usage

To run Loom in an offline Kubernetes cluster, you need at least
one container image registry that mirrors `registry.gitlab.com/swiss-armed-forces/cyber-command/cea/loom`
within your offline network. Then, override the `image.registry` value in your
deployment scripts to point to your internal image registry.

## Helm Values Reference

All values files are located in the [`./charts`](../charts) directory. They can be combined with
`--values` (Helm) or added to `charts/values-overwrites.yaml` (Skaffold) to tailor your deployment.

Skaffold applies five of them on every deploy, in this order — later wins:

1. `values.yaml` — the defaults.
2. `values-user.yaml` — values that should lose to an `up.sh` flag.
3. `values-up-flags.yaml` — generated by `up.sh` from whichever flags you passed.
4. `values-appliance.yaml` — empty unless this is a Loom appliance, which writes its own facts here.
5. `values-overwrites.yaml` — your last word.

Under `up -d` and `up --integrationtest` there is a sixth: skaffold's dev profile inserts
`values-development.yaml` directly above the defaults — so it loses to all four layers above, including
`values-user.yaml`.

- **[`values-overwrites.yaml`](../charts/values-overwrites.yaml)** — Your personal override file.
  Skaffold picks it up automatically on every deploy and applies it last, so put any local
  customisations here rather than editing the defaults. Nothing else ever writes it.
- **[`values-user.yaml`](../charts/values-user.yaml)** — The same idea one layer down: applied
  _before_ every values file an `up.sh` flag turns on, so `up --scaling` and friends still win over
  it. Use it for values you want as a baseline rather than as a final answer. On a Loom appliance
  this is what `build-appliance-image --values` and `--set` write.
- **[`values-appliance.yaml`](../charts/values-appliance.yaml)** — Written by a Loom appliance when
  it seeds its own checkout, with the handful of values that are true of that box rather than of
  Loom. Empty everywhere else; do not put local overrides in it.
- **[`values-nvidia-gpu.yaml`](../charts/values-nvidia-gpu.yaml)** — Use this when your nodes have NVIDIA GPUs
  and you want faster AI inference and translation. Without it, all AI workloads run on CPU only.
- **[`values-amd-gpu.yaml`](../charts/values-amd-gpu.yaml)** — Use this when your nodes have AMD
  GPUs (ROCm) and you want faster AI inference and translation. Model images are GPU-agnostic and
  work with both NVIDIA and AMD runtime images.
- **[`values-scaling.yaml`](../charts/values-scaling.yaml)** — Enable autoscaling (KEDA for
  queue-driven services, HPA for CPU/memory-driven services) and cluster-wide resource quotas.
  Use with `up --scaling` or pass via `--values` to Helm.
- **[`values-distribution.yaml`](../charts/values-distribution.yaml)** — Enable data replication
  and service redundancy across nodes: Elasticsearch shard replicas, SeaweedFS volume replication,
  and Prometheus cluster-metrics handoff to central monitoring infrastructure.
- **[`values-disable-ai-services.yaml`](../charts/values-disable-ai-services.yaml)** — Use this when
  you want to skip AI features entirely. It stops deploying Ollama **and** switches off the
  indexing steps that would otherwise call it — embedding, auto-tagging, OCR language detection
  and document language detection — so nothing retries against an inference service that is not
  there. The language ones matter most, because they default to on and retry before they
  give up: `infer_language_via_llm_task` heads the tika chain, so without
  `pipeline.skip_ocr_language_detection_while_indexing` every image and PDF would wait out
  `TIKA_MAX_RETRIES` backed-off calls before being OCR'd with `pipeline.tika_ocr_languages`
  alone — which is what it would have been OCR'd with anyway — and without
  `pipeline.skip_language_detection_while_indexing` every document would wait out its own budget
  before being indexed with no `detected_language`.
  The remaining decision models either are not reached while indexing or cannot fail what they
  are part of: `rag_rerank` runs in the chatbot, and `index_prioritization` runs in the
  **crawler**, which asks once per intake object, and in the **worker**, which asks once per
  extracted attachment. Neither can fail the file it is part of: both end up dispatching at the
  default priority, the crawler straight away and the worker after
  `DEDUCE_ATTACHMENT_PRIORITY_MAX_RETRIES` backed-off attempts, which is the one budget this
  profile has no switch for. The worker's half is reached by any container Tika finds attachments
  in, so a deployment that indexes archives or e-mail pays that budget per attachment.
  **It is not how you point Loom at an external endpoint**: with embedding skipped, RAG
  retrieves from an empty set and nothing says so. That case wants `ollama.enabled: false` on its
  own — see
  [External services](external-services.md#inference-endpoints-outside-the-cluster).
- **[`values-external-tls-certificates.yaml`](../charts/values-external-tls-certificates.yaml)** —
  Use this when your cluster manages TLS certificates centrally via Vault and you do not
  want Loom to provision its own ClusterIssuer.
- **[`values-no-resources.yaml`](../charts/values-no-resources.yaml)** — Use this when resource
  requests are causing scheduling issues or limits are causing OOM kills or CPU throttling and you
  want containers to burst freely. Note that without requests, the Kubernetes scheduler has no
  resource information to base placement decisions on. Without limits, a single runaway container
  can starve other workloads on the same node. Elasticsearch and Tika are the exception: their
  heaps stay bounded by the `memoryFallback` budget each declares in `charts/values.yaml`.
- **[`values-development.yaml`](../charts/values-development.yaml)** — Use this when actively
  developing Loom locally. It trades model quality for fast iteration: lightweight models, hot
  reload, and all internal services exposed via ingress. Not suitable for production.
- **[`values-debug-probes.yaml`](../charts/values-debug-probes.yaml)** — Development only, and
  applied automatically by `up --development`; there is no reason to pass it by hand. It stops
  Kubernetes restarting a pod that is parked on a breakpoint, by stretching the api's probe
  timeouts and switching liveness off for the celery components. Deliberately kept out of
  `values-development.yaml`, because `up --integrationtest` loads that file too and integration
  tests have to run with production probe behaviour.
- **[`values-development-http.yaml`](../charts/values-development-http.yaml)** — Development only,
  and applied automatically wherever `up.sh` selects the `dev` profile (`--development` and
  `--integrationtest`); **there is no flag that applies it and no deployment uses it.** Every
  ingress is served on Traefik's `web` entrypoint as well as `websecure`, and the global
  http-to-https redirect is switched off, so `http://elasticsearch.loom/` answers directly.

  It exists for the integration tests, which run on the host and reach Loom through the ingress
  with the defaults in `backend/common/common/settings.py` — `http://elasticsearch.loom`,
  `http://guest:guest@rabbit.loom`, `http://api.loom`, `ws://api.loom` and `s3.loom` with
  `secure_connection: false`. None of those clients is given the cluster's self-signed CA, so a
  redirect to https would end each request in a verification failure.

  **It gives up transport security for the whole stack** — Elasticsearch, Grafana, RedisInsight,
  S3 and Prometheus included — so anyone who can see the network can read what is on it. A local
  minikube is the only network ever asked to carry it.

### Hostnames and the self-signed certificate

Loom serves every service under one domain (`domain`, `loom` by default), and `hostnames` in
`charts/values.yaml` lists every name it answers to — `ingress` for the services behind a route that
names them, `extra` for the ones Traefik tells apart by entrypoint and for the one this deployment does not
serve at all (`portal`, the NixOS appliance's own captive portal page, which presents this certificate on a
listener of its own):

```yaml
domain: loom

hostnames:
  ingress:
    - api
    - frontend
    # ...
  extra:
    - rabbit-amqp
    # ...
```

Three things are built from that list: the self-signed certificate, which has to name each host individually
(a `*.loom` wildcard is compared literally by OpenSSL and everything built on it, so it covers nothing), the
`dnsNames` of the cert-manager `Certificate` used when `certificate.enabled` is set, and the `/etc/hosts`
entries `up.sh` writes. **If you add your own Ingress to this chart, add its host here** — otherwise clients
get a hostname mismatch on it.

Overrides reach some of those and not others, and the gap is silent either way:

- A `domain` overridden in `values-overwrites.yaml` reaches the chart but not `/etc/hosts`, and not the
  Traefik dashboard route either — `traefik/values.yaml` hardcodes `Host("traefik.loom")`.
- `hostnames` overridden the same way reaches the certificate Job, but not `/etc/hosts` and not the
  `hostnames.ingress` check `cicd/check_chart_hostnames.sh` runs — both read `charts/values.yaml` directly.
- `kubernetes.api` overridden the same way reaches the NetworkPolicy but not `up.sh`, which pins the
  minikube node from `charts/values.yaml` — so the policy moves and the node does not, and `up.sh` stops
  right after `minikube start` saying the two disagree.

A certificate you installed yourself, including via `up.sh --certificate`, is never replaced.

Nothing issues the generated certificate, so a client that trusts it trusts it as a root rather than
following a chain to one — the appliance's assistant pane and its USB ingest both do exactly that. A root has
to be allowed to have signed something, so the certificate carries **no `keyUsage`** at all, and the
cert-manager `Certificate` used when `certificate.enabled` is set names `cert sign` among its `usages`,
because cert-manager always emits a `keyUsage` extension and defaults it to one that disqualifies the
certificate. Without that, OpenSSL-based clients (`curl`, Python) and Go accept the certificate while
BoringSSL-based ones reject it with "unable to verify the first certificate" — so the breakage shows up in
one client and nowhere else.

> ℹ️ That is the certificate Loom _serves_. For CAs Loom has to _trust_ when it dials something
> outside the cluster — an external S3 endpoint or an external inference endpoint behind a
> corporate CA — see
> [External services](external-services.md#a-private-ca-trustedcertificates).

### Mutual TLS and client certificates

`certificate.requireClientCert` in `charts/values.yaml` (off by default) makes every route this chart
serves by name require a client certificate. Traefik then refuses a connection that presents none
during the handshake, before any request is read — no page, no 403, nothing a browser can explain.

Two certificate authorities are in play, and mixing them up is the usual mistake:

| Secret | What it is | What it does |
| --- | --- | --- |
| `self-signed-mtls-cert` | A CA keypair | Verifies clients. Signs every client certificate; signs nothing a client has to trust. |
| `self-signed-cert` | The certificate Traefik serves | Nothing issued it, so a client that trusts this deployment trusts this certificate itself, as its own anchor. |

Both come from pre-install hook Jobs, which create them once and leave an existing one alone.

#### Issuing an identity

```bash
generate-client-certificate --name alice --out-dir ./certs
```

On a NixOS appliance there is a second route that needs no operator: a box built with
`--require-client-cert` serves a page at `https://portal.loom` where a visitor who can read a daily
password off the box's own console issues one for themselves, in seven-day increments. The script below
is what runs behind it, so the files are the same ones. See
[appliance.md](appliance.md#visitors-get-their-own-certificate-from-the-portal) — including what it means
for the threat model, since the password is as sensitive as standing in front of the box.

It reads the CA out of the cluster, signs a certificate against it, and writes five files:

| File | What it is |
| --- | --- |
| `alice.p12` | The identity for browsers: certificate and private key, **no password** |
| `alice.crt`, `alice.key` | The same pair as PEM, for `curl --cert/--key`, `mc`, nginx |
| `loom-server-ca.pem` | The trust anchor — `self-signed-cert`, exported |
| `README.txt` | What each file is, and the per-OS import steps |

Useful flags: `--days N` (default 60), `--namespace`, `--force`, and `--legacy-pbe`, which encrypts
the `.p12` with 3DES instead of OpenSSL 3's AES-256 for importers that reject the newer algorithm
outright rather than prompting.

#### The bundle carries no trust

**Importing the `.p12` does not make Loom's own certificate trusted.** PKCS#12 is a bag of
certificates with no notion of trust: a CA put into one is stored, handed back by `-cacerts`, and
granted nothing by any browser, keystore or system store on the strength of having been in the bag.

So the anchor is a separate file with a deliberate install step, and that step is the one people skip:

- **Firefox** — Certificate Manager, _Authorities_, Import, and tick "Trust this CA to identify
  websites". Without the tick the certificate is stored and trusted for nothing.
- **Chrome** — on Linux the same NSS database; on Windows and macOS the system store, below.
- **Windows** — `certutil -user -addstore Root loom-server-ca.pem`, and confirm the prompt.
- **macOS** — `security add-trusted-cert -r trustRoot -k ~/Library/Keychains/login.keychain-db loom-server-ca.pem`
- **Linux CLI** — copy it to `/usr/local/share/ca-certificates/loom-server-ca.crt` (**the `.crt`
  extension is required**: `update-ca-certificates` only picks up `.crt` files there, and skips a
  `.pem` while still exiting 0) and run `update-ca-certificates`. Or pass it per call with
  `curl --cacert`.

Check both halves at once, and check that the negative fails too:

```bash
curl --cacert certs/loom-server-ca.pem --cert certs/alice.crt --key certs/alice.key https://frontend.loom/
curl --cacert certs/loom-server-ca.pem https://frontend.loom/   # must fail in the handshake
curl -sS -o /dev/null -w '%{http_code}\n' http://frontend.loom/  # expect 301
```

If the second call succeeds, mutual TLS is not actually on.

The third is about plain HTTP, and it is written as a status code on purpose. `globalHttpRedirect`
is on by default, so a correctly configured deployment answers port 80 with a **301** to https —
and a bare `curl` exits 0 on a redirect, which would read as "bypassed" on a deployment that is
working exactly as intended. What must not happen is a `200`: that means the route is served in
cleartext, where no certificate is asked for at all. `curl -L http://frontend.loom/` is the other
way to check it — following the redirect has to end in the same refused handshake as the second
call.

#### Plain HTTP goes around it, it does not weaken it

The client-certificate requirement is attached as
`traefik.ingress.kubernetes.io/router.tls.options`, which constrains the TLS handshake and nothing
else. A route that also answered on Traefik's `web` entrypoint would therefore ask for no
certificate at all, and every host the chart serves would be open to anyone who can reach port 80 —
not a weaker requirement, no requirement.

No deployment can reach that state: every ingress is on `websecure` alone and port 80 carries the
global redirect, with `cicd/check_https_only.sh` asserting both. The one layer that does widen the
routes is `charts/values-development-http.yaml`, which only the `dev` Skaffold profile applies.

The chart refuses the combination outright: `templates/common/assertions.yaml` fails the render when
`certificate.requireClientCert` is set while `globalHttpRedirect.enabled` is off, so it is caught
whether the deploy comes from `up.sh --development`, from Skaffold, from
`build-appliance-image --values` or from `helm` by hand.

#### The Traefik dashboard is switched off, not covered

One HTTP route is rendered outside this chart: the Traefik dashboard, an `IngressRoute` from the
sibling traefik chart (`traefik/values.yaml`). The requirement cannot reach it — the TLSOption and
the annotation naming it are both this chart's — so instead of being served open, the route is not
served. `up.sh` reads `certificate.requireClientCert` out of the merged values and deploys the
traefik chart with `ingressRoute.dashboard.enabled` off, deleting a dashboard route an earlier
deployment may have left behind. `https://traefik.loom` then answers every request with a 404 after
a handshake that demands nothing — and serves nothing. `cicd/check_chart_hostnames.sh` renders the
traefik chart the same way and fails if it still routes anything.

#### The CA rotates, and takes every certificate with it

The pre-install Job replaces the mTLS CA once it is within 30 days of expiring, and the replacement
verifies none of the certificates the old one signed. The usable life of an identity therefore ends a
month before the date printed on the CA, not on it. `generate-client-certificate` refuses to issue a
certificate that would outlive its issuer and says how many days are left; when the CA does roll,
every client has to be reissued.

Nothing renews a client certificate either. The 60-day default is a reminder, not a schedule.

#### Clients that cannot present one

Switching this on locks out anything with no way to hold a certificate. On the appliance that is two
things on the box itself — the assistant pane (`opencode` under Bun) and USB ingest (`mc`) — both of
which can be handed a CA and neither of which can be handed an identity. Build the image with
`build-appliance-image --require-client-cert` and they go through a local proxy that holds one for
them; set the value by hand on an appliance that was not built that way and the box refuses itself.
See [appliance.md](appliance.md).

### The minikube node address

`kubernetes.api` in `charts/values.yaml` is the address the minikube node itself comes up on — not the
API server's ClusterIP. Two things read it, and they have to agree:

- `up.sh` pins the node to it (`minikube start --static-ip`) and then checks `minikube ip` against it,
  stopping if they differ. The check runs before any image is pulled into the node, so the `minikube delete`
  it suggests is still cheap at that point.
- The chart renders it into the `-allow-k8s-api` NetworkPolicy as an `ipBlock`. A NetworkPolicy is matched
  _after_ kube-proxy has rewritten `10.96.0.1:443` to the node, so the node's own address — not the
  ClusterIP — is what a pod's packet carries by the time the policy sees it. The rewrite moves the port
  too, to whatever the API server listens on (`8443` on minikube), which is why the rule names an address
  and no port.

If the two disagree, every pod in the namespace is denied the API server. Calico drops rather than
rejects, so the symptoms are timeouts far downstream: secret-generation Jobs that never finish, and the
pods waiting on those secrets stuck in `CreateContainerConfigError`. Nothing in the failure names an
address.

Minikube's docker driver defaults to `192.168.49.0/24` and silently steps the third octet by 9 when that
subnet is taken, which is why the node is pinned rather than discovered. **On a host that already routes
`192.168.49.0/24`, change the value in `charts/values.yaml`** — an override in `values-overwrites.yaml`
moves the policy but not the node, and `up.sh` will stop on the disagreement.

### Translation target language

`pipeline.translate_target` is the language every translation is rendered into, as the inference
model names it — `en` by default. It is deployment-wide: no API call, archive CLI command or
frontend dialog names a language, so this value alone decides what a translation is. Changing it
does not retranslate what is already indexed.

### Worker concurrency

`worker.concurrency` pins the worker to a fixed concurrency. (See also [#211](https://gitlab.com/swiss-armed-forces/cyber-command/cea/loom/-/issues/211).)

### YARA rules

Loom scans each indexed file's **original uploaded bytes** with whatever YARA rules the operator
supplies, and writes the name of every rule that matched to the file's `yara_tags` field, with
`yara_scanned` recording that the file was scanned at all. Both are stats in the Statistics view
and queryable in the search bar (`yara_tags: "Embedded_PE" AND extension: ".docx"`).

The scan deliberately reads the original bytes rather than Tika's extracted text, which is what the
other classifiers see. Byte patterns, magic headers and PE-section rules only exist in the original
bytes, and for a binary the fallback extractor has already thrown away everything but printable
runs.

**Rules are supplied through `pipeline.yara_rules`**, a map of file name to rule source. The chart
refuses any key that is not a plain file name ending in `.yar` or `.yara`:

```yaml
# charts/values-overwrites.yaml
pipeline:
  yara_rules:
    indicators.yar: |
      rule Embedded_PE
      {
          strings:
              $mz = { 4D 5A }
          condition:
              $mz
      }
```

The chart renders those entries into a ConfigMap mounted read-only at `/etc/loom/yara-rules` in
each worker, which is also what `yara_rules_directory` in the settings ConfigMap names. **A
ConfigMap caps at roughly 1 MiB across all of its keys**, so a large published rule set does not
fit; cut it down to the rules the corpus actually needs, or bake it into the worker image
alongside `backend/worker/docker/email.magic` and point `pipeline.yara_rules_directory` at where
it put them. The chart stops the render rather than letting the API server refuse the apply.

**`pipeline.yara_rules_directory` is what hands the directory over.** Unset, the chart owns
`/etc/loom/yara-rules`, mounts the rules ConfigMap there and names it as `yara_rules_directory`.
Set, the chart mounts nothing at all and the worker reads the path given — which is the only way a
rule set baked into the image is read, because a ConfigMap volume replaces the directory it is
mounted at and would otherwise shadow it. The two are mutually exclusive: rules supplied through
`pipeline.yara_rules` alongside a directory of your own would be rendered and never read, and the
chart refuses that combination.

Each key has to be a plain file name ending in `.yar` or `.yara`, and its value has to be the rule
source as a string. The chart refuses to render anything else, because the worker would mount the
file and skip it, leaving a deployment that looks exactly like one with no rules configured. A rule
set baked into the image is read by the same rule, except that there the suffix may be in any case.
It has to be UTF-8 — a byte-order mark is accepted and dropped, while a rule file in another
encoding is named in the worker log and left out rather than decoded into patterns over replacement
characters that would never fire.

**Editing the rules rolls the worker and reaper Deployments.** The rule set is compiled once per
worker process, so a re-projected ConfigMap alone would never reach a running worker; the pod
template carries a `checksum/yara-rules` annotation over `pipeline.yara_rules` so that `helm
upgrade` restarts the pods whenever the rules change.

On a Loom appliance the same map is set with `build-appliance-image --values FILE`. It needs
`--values-allow-new-keys` as well, because `pipeline.yara_rules` is an empty map in
`charts/values.yaml` and every rule file name is therefore a key the tag's values do not carry.

**With no rules configured the feature is inert**: nothing is compiled, no file is scanned, and
every file reports _not scanned_. That is a different state from _scanned, and nothing matched_,
and only the second means the corpus has been checked against the rules.

**`yara_scanned` is what tells the two apart**, because `yara_tags` cannot: Elasticsearch stores
an empty array as no value at all, so a file that was scanned and matched nothing carries the same
absent `yara_tags` as a file nothing ever looked at. `yara_scanned` is set alongside the tags and
is a stat and a query term of its own, so `yara_scanned: true AND NOT yara_tags:*` asks for the
files that were checked and came back clean.

The `pipeline` values in `charts/values.yaml` that govern the scan:

- `pipeline.skip_yara_scan_while_indexing` — switch scanning off without removing the rules.
  Defaults to off, so rules take effect as soon as they are set.
- `pipeline.yara_scan_timeout_seconds` — how long one file's scan may run, 60 seconds by default.
  A scan that runs past it is abandoned and the file is reported as not scanned, so a pathological
  rule cannot occupy a worker indefinitely. It bounds the scan alone, not the fetch and temp-file
  write that precede it.
- `pipeline.yara_scan_max_file_size_bytes` — the size above which a file is reported as not
  scanned, 1 GiB by default. This is what bounds the fetch: the decision is taken while the
  indexing chain is being built, so an outsized file is never transferred to a worker for a scan
  at all, and the worker asserts it again before it fetches so that a replayed task cannot go
  around a lowered bound.
- `pipeline.yara_rules_directory` — where the worker reads its rule files, for a rule set baked
  into the image rather than supplied through `pipeline.yara_rules`.

All of those reach the pods through the settings ConfigMap, which is consumed with `envFrom`: a
changed value does **not** restart anything, so it takes effect on the next roll of the worker and
reaper Deployments. Only `pipeline.yara_rules` rolls them by itself, through the
`checksum/yara-rules` annotation. This is how every `pipeline` setting behaves, not only these.

A further bound is not a value but a constant, `MAX_MATCHES_PER_PATTERN` in
`backend/worker/worker/index_file/tasks/yara_scan.py`: a pattern stops recording matches after
1,000 of them. Only rule names are ever read, while the scanner holds an offset and a length per
match, so a repetitive file near the size cap against a short pattern would otherwise spend the
worker's memory to produce a list of strings. It is not free for rules that count — a condition
such as `#a > N` is decided on what was recorded, so one with an `N` at or above the cap never
fires.

Rules are compiled with [yara-x](https://virustotal.github.io/yara-x/), VirusTotal's Rust
implementation, whose dialect drops some constructs the original YARA accepts. A rule file that
does not compile is named in the worker log and left out; the rest of the set still loads, and
anything the compiler warns about — a pathologically slow pattern above all — is named in the log
too.

**`include` statements are refused.** An include resolves against the worker's working directory,
so honouring one would make what matches a property of the worker's filesystem rather than of the
rules. The compiler therefore runs with includes disabled, and each `include` is named in the
worker log the way any other source error is. It costs nothing in practice, because every rule file
in the directory is compiled on its own whether or not another one includes it — a multi-file rule
set whose `index.yar` is nothing but includes still loads in full. The file holding the include
keeps contributing its own rules.

Scanning covers archive members and email attachments with no special handling, because each is
indexed as a `File` of its own and is therefore scanned on its own bytes.

### Crawling external S3 sources

Moved to [External services](external-services.md#s3-buckets-outside-the-cluster), alongside the
other half of the same subject — pointing Loom at an inference endpoint it does not run. Both need
`egress.enabled`, both may need a private CA trusted, and both are documented there.

### External Secrets Operator (ESO)

Loom supports [External Secrets Operator](https://external-secrets.io/) to pull sensitive
configuration from an external secret store (Vault, AWS Secrets Manager, Azure Key Vault, etc.)
instead of inlining secrets in Helm values or Kubernetes manifests.

> ℹ️ ESO itself must be installed in your cluster separately. Loom only ships the `ExternalSecret`
> resources; it does not deploy the ESO operator.

#### Shared store reference

All `ExternalSecret` resources created by the chart share one `SecretStore` (or
`ClusterSecretStore`) reference. Configure it once in your values override:

```yaml
externalSecrets:
  secretStoreRef:
    name: my-vault-store   # name of the SecretStore / ClusterSecretStore in your cluster
    kind: SecretStore      # or ClusterSecretStore
  refreshInterval: "1h"   # how often ESO re-reads from the store
```

#### Application credentials

Individual application settings (S3 credentials, LLM API keys, etc.) can each be sourced from
the external store instead of the settings ConfigMap. Every entry in `externalSecrets.secrets`
maps an environment-variable name to a path in the secret store:

```yaml
externalSecrets:
  secrets:
    # SeaweedFS / S3 credentials
    file_storage__access_key:
      enabled: true
      name: loom-file-storage-access-key
      remoteRef:
        key: secret/loom/s3
        property: access_key
    file_storage__secret_key:
      enabled: true
      name: loom-file-storage-secret-key
      remoteRef:
        key: secret/loom/s3
        property: secret_key

    # External LLM API key
    llm__rag_synthesize__api_key:
      enabled: true
      name: loom-llm-synthesize-api-key
      remoteRef:
        key: secret/loom/llm
        property: chat_api_key
```

When a secret is enabled, ESO creates a Kubernetes Secret named by `name` with the
environment-variable name as the data key. Loom pods automatically prefer such secrets over
the corresponding entry in the settings ConfigMap.

The full list of supported keys is documented in `charts/values.yaml` under
`externalSecrets.secrets`. There is one `llm__<client>__api_key` entry per LLM client; see
[External services](external-services.md#inference-endpoints-outside-the-cluster) for which clients
exist and what else each of them needs.

### Ollama GPU Configuration

> ℹ️ This section is about the Ollama this chart deploys, on a GPU attached to one of your nodes.
> To use inference that runs outside the cluster — another host, or a hosted service — see
> [External services](external-services.md#inference-endpoints-outside-the-cluster).

Ollama runs on the CPU unless you tell it otherwise. With `up.sh` there is nothing to configure —
`--gpus nvidia` or `--gpus amd` applies the right values file, enables the matching device plugin
and checks the host for you.

Deploying the chart directly, set three things: the GPU vendor, the Ollama image for it, and the
resource key its device plugin advertises. Your cluster needs that device plugin already installed.
[`values-nvidia-gpu.yaml`](../charts/values-nvidia-gpu.yaml) and
[`values-amd-gpu.yaml`](../charts/values-amd-gpu.yaml) are the single source of truth for what each
vendor needs — what follows is what they contain.

```yaml
# NVIDIA GPUs -- charts/values-nvidia-gpu.yaml
# runtimeImage.repository is not set: values.yaml already defaults it to the NVIDIA image.
ollama:
  gpuVendor: nvidia
  resources:
    requests:
      nvidia.com/gpu: 1
    limits:
      nvidia.com/gpu: 1

# AMD GPUs (ROCm) -- charts/values-amd-gpu.yaml
ollama:
  gpuVendor: amd
  runtimeImage:
    repository: swiss-armed-forces/cyber-command/cea/loom/ollama-runtime-rocm
  resources:
    requests:
      amd.com/gpu: 1
    limits:
      amd.com/gpu: 1
```

> ⚠️ ROCm is **amd64 only**. Upstream publishes no `ollama/ollama:<version>-rocm` image for
> arm64, so `ollama-runtime-rocm` is always built for `linux/amd64` and `--gpus amd` is not
> usable on an ARM64 host. See [Supported architectures](#supported-architectures).

`gpuVendor` reaches the container as `LOOM_GPU_VENDOR` and does two jobs. It picks how the
container reads the GPU's memory — NVML for NVIDIA, amdgpu's sysfs attributes for AMD, since the
ROCm image carries no `rocm-smi` — and it makes a pod that was deployed as a GPU
workload **refuse to start** when the device never arrived, rather than quietly falling back to
the CPU. If the pod logs `LOOM_GPU_VENDOR=... but /dev/... is absent` and exits, the device plugin
is missing or the wrong values file was applied. Leave `gpuVendor` empty and the container
autodetects instead, with a silent CPU fallback.

What it reads the memory _for_ is `OLLAMA_NUM_PARALLEL`, which Ollama defaults to 1 and which
multiplies the context to give the KV cache — so the container sizes it against the memory it can
actually see. Set `OLLAMA_NUM_PARALLEL` in the environment yourself and it is honoured untouched.

Do not size a GPU node for that concurrency, though: on the two models the production image
carries, Ollama's scheduler forces a single slot whatever this variable says — an embedding model
has no completion capability, and the chat model's architecture is on the server's no-parallel
list. The value computed here only buys anything for a model whose architecture supports batching.
See [**Raising `OLLAMA_NUM_PARALLEL` is not the other option**](ai.md#thinking) in `ai.md` for what
the real options are.
`OLLAMA_CONTEXT_LENGTH` is deliberately left alone: Ollama sizes the context from its own VRAM
measurement and will walk it back down if a load fails, and setting the variable turns that off.

### CPU threads

The container also sets **`LLAMA_ARG_THREADS`** from the CPU quota its cgroup enforces, less one
core for the runtime, and holds `OLLAMA_NUM_PARALLEL` to the same budget. llama.cpp otherwise sizes
its thread pool from the node's core count and ignores the limit, which on a 192-core node under
`ollama.resources.limits.cpu: "10"` costs roughly thirty times the prompt-processing throughput.

What this asks of you: set `ollama.resources.limits.cpu` to the cores Ollama should actually get.
Where no quota is enforced nothing is set and llama.cpp keeps its own sizing. Set
`LLAMA_ARG_THREADS` through `ollama.extraEnv` and it is honoured untouched, as
`OLLAMA_NUM_PARALLEL` is; verify either with `system_info: n_threads = N` in the pod log.

Models are shipped in a separate image from the Ollama runtime and copied into Ollama's storage
when the pod starts, so switching between CPU, NVIDIA and AMD never re-downloads them. Keep
`ollama.pvc.enabled: true` (the default) and that copy happens once — with it off, every pod
restart repeats it.

The production chat model is ~18 GB of weights, so that image is correspondingly large and
`ollama.pvc.storage` (default `50Gi`) is sized to hold it beside the blobs of a model it
supersedes — the copy takes whatever the volume does not already carry at the source's size, and
never prunes.

The models the production target of `ollama/Dockerfile.models` pulls are listed in its
`ARG LLM_MODELS`, and they are not all the same size: the chat model dominates, the embedding
model is small, and the decision model (`llm_system_one`) is small too. **Size the GPU for the
chat model and the decision model resident at once.** The chat model alone wants a card with at
least 20 GB of VRAM; with less, Ollama offloads layers to the CPU and generation slows down
sharply. The indexing path then alternates between the two within a single document —
`ocr_language_detection` → tika → `translation_language_detection`, summarize and translate — so on
a card that cannot hold both, every alternation evicts one and reloads the other off the models
volume. `keepAlive` does not prevent that: it governs idle unloading, not eviction under memory
pressure.

`OLLAMA_MAX_LOADED_MODELS` is the knob for how many may be resident at once, and it goes in
`ollama.extraEnv` (see below). Ollama's own default already allows more than one; naming it is how
you _cap_ residency on a card that cannot afford the chat model beside anything else, at the cost
of the eviction churn above.

### Tuning the Ollama server

Ollama is configured entirely through its server's environment, and two values reach it:

| Value | Renders as | Default |
| ----- | ---------- | ------- |
| `ollama.keepAlive` | `OLLAMA_KEEP_ALIVE` | `24h` |
| `ollama.extraEnv` | one variable per key | `{}` |

`keepAlive` is how long a model stays in memory after its last request: a duration (`30m`, `24h`), a
number of seconds, `0` to unload as soon as the response is finished, or a negative value to hold it
until the pod restarts. Set it to `null` and the variable is not rendered at all, which leaves
Ollama's own default of five minutes. The chart asks for a day because the production chat model is
~18 GB and the request that finds it unloaded waits for the reload off the models volume — on a
deployment that spends its life over one corpus, that is a cost with nothing to show for it. The
memory is not held hostage: Ollama evicts a loaded model when another one needs the room.

`extraEnv` is a map, and it is where every other server knob goes — the chart has no named value for
them because they are decisions about a particular box rather than about Loom:

```yaml
ollama:
  extraEnv:
    OLLAMA_FLASH_ATTENTION: "1"
    OLLAMA_KV_CACHE_TYPE: q8_0
```

A name this map carries replaces the chart's own rather than being added beside it, so `OLLAMA_HOST`,
`OLLAMA_MODELS`, `LOOM_GPU_VENDOR` and `OLLAMA_KEEP_ALIVE` can all be overridden here — the first
three at your own risk, since the chart derives them from the Service port, the volume mount and the
GPU request.

Two of those knobs come with conditions worth knowing before reaching for them. `OLLAMA_KV_CACHE_TYPE`
is honoured only while flash attention is on, so `q8_0` without `OLLAMA_FLASH_ATTENTION: "1"` is
either ignored or refused depending on the backend. And `OLLAMA_CONTEXT_LENGTH`, which this map can
set, is the one the container deliberately leaves alone — see above.

This is unrelated to the top-level `extraEnv`, which lands in the settings ConfigMap that the backend
services read and never reaches the Ollama container.

## Troubleshooting

This section covers known issues and their solutions. If you encounter a problem not listed here,
check the pod logs with `kubectl logs -n loom <pod-name>` or open an issue on the
[issue tracker](https://gitlab.com/swiss-armed-forces/cyber-command/cea/loom/-/issues).

For a deployment that works but feels slow, see [Performance](performance.md).

### RabbitMQ CrashLoops onto an older broker's data directory

Loom guarantees no upgrade path, and a fresh deployment is unaffected. What is affected is a
cluster that was already running: `up` redeploys over it, and the rabbit StatefulSet's
`volumeClaimTemplates` PVC survives a `helm upgrade` and a `down`/`up` alike. `wipe-data` does not
touch it either — it clears indexed data, not the broker's own state.

A RabbitMQ node reads a metadata store written by its own release or by one of the two minors
before it. Started on a directory older than that — which is what skipping minors produces — it
refuses to boot, and the pod CrashLoops until the startupProbe in
`charts/templates/rabbit/statefulset.yaml` gives up on it. The logs name the store rather than the
version, so the symptom reads as corruption.

Delete the volume and let the node start blank. Nothing in it is worth keeping: the queues are
declared on worker startup, and a broker with no persisted deployment behind it holds no messages
anybody can still use. That goes for the queue contents as much as the metadata — a task argument
is pickled, so an `IndexingPriority` enqueued by the previous deployment decodes against the new
workers' enum and raises before the task body runs, dead-lettering the message rather than
indexing it.

```bash
down
kubectl get pvc -n loom | grep rabbit
# delete every PVC the previous command listed
kubectl delete pvc -n loom <name>
up
```

`kubernetes-delete` removes the cluster and every volume with it, which answers the same problem
with a longer rebuild.

### KEDA DNS resolution

The KEDA autoscaler metrics-server requires DNS resolution to the keda-operator in the cluster.local domain.
In some unfortunate setups this may not work properly as the request may be forwarded and resolved upstream
before the keda-operator is registered in local DNS. If this occurs in your setup, one possible solution
would be to switch off fallthrough for cluster.local domains by changing the corresponding CoreDNS
configuration via

```bash
kubectl edit configmap coredns -n kube-system
```

followed by restarting CoreDNS

```bash
kubectl rollout restart deployment coredns -n kube-system
```

### Ollama answers 500 and never loads the model

Every completion fails, and the pod logs a GGUF parse error naming a tensor rather than anything
about the request:

```text
level=INFO source=sched.go:578 msg="failed to load model metadata" model=/ollama-models/blobs/sha256-...
  error="read GGUF metadata \"/ollama-models/blobs/sha256-...\": unsupported tensor \"blk.8.attn_qkv.weight\"
  offset+size exceeds file size"
```

The model is not corrupt in the image — the blob on the volume is **short**, and the tensor table
points past the end of the file. Nothing upstream of this notices: all three probes are `/api/ps`,
which answers 200 on an empty model store, and `ollama list` reads manifests, so the model is
reported as present right up to the moment it is loaded.

Confirm it by comparing the file against the size its manifest declares. The manifest is JSON under
`/ollama-models/manifests/registry.ollama.ai/library/<model>/<tag>`; the layer with mediaType
`application/vnd.ollama.image.model` carries the digest and the expected `size`:

```bash
kubectl exec -n loom deploy/<release>-loom-ollama -c ollama -- \
  sh -c 'cat /ollama-models/manifests/registry.ollama.ai/library/qwen3.8/27b'
kubectl exec -n loom deploy/<release>-loom-ollama -c ollama -- \
  stat -c %s /ollama-models/blobs/sha256-<digest>
```

The blob's filename is its own SHA-256, so `sha256sum` on it is the definitive check once the sizes
agree.

Deleting the short blob and restarting the pod makes the init container fetch it again:

```bash
kubectl exec -n loom deploy/<release>-loom-ollama -c ollama -- \
  rm /ollama-models/blobs/sha256-<digest>
kubectl rollout restart -n loom deploy/<release>-loom-ollama
```

If it comes back short, the copy is being killed rather than failing. Check the init container for
an OOM kill — `kubectl get pod -n loom <pod> -o jsonpath='{.status.initContainerStatuses}'`, and
`dmesg` on the node for `Killed process ... (cp)` — and raise
`ollama.initContainer.resources.limits.memory`. That budget holds the dirty page cache of a
multi-gigabyte write, not the copying process, so it has to scale with the model rather than with
the number of files.
