# CICD

`.gitlab-ci.yml` declares four stages:

1. `buildenv`: rebuilds the nix-in-docker image the other jobs run in. `main` and tags only.
2. `generate`: regenerates the files the repository keeps committed — the frontend's static
    bundle, its API types, the Python API client, `THIRD-PARTY.md` and the SBOMs — and pushes
    whatever changed back to the merge request's branch.
3. `test`: the unit suites, the chart render checks, the appliance checks, and the integration and
    `bats` suites. Linting runs here too, as `devenv test`, which is the same hook set a commit
    runs.
4. `publish`: the container images, the Helm charts and the demo pages.

## The `cicd/` Python root

`cicd/` is a linted Python root like any backend package: black, isort, autoflake, docformatter,
flake8, pylint and mypy, the last configured by `cicd/mypy.ini` because mypy reads its settings
from the directory a tool runs in. Tests live in `cicd/tests/`, which is also the only pytest root
that can reach the shell scripts under `charts/files/`. `aitools-test` runs both roots'
suites — `aitools/tests/` and `tests/` — always from `cicd/`.

`cicd/aitools` is a root nested inside this one — see
[`cicd/aitools/README.md`](aitools/README.md) — and `nestedSubdirExcludes` in `devenv.nix` keeps
each file linted by the innermost root that contains it, so adding a Python root under another one
needs no further wiring. A long shell script in `cicd/` is better rewritten in Python than grown;
the tools above only cover the Python.

## The `GITLAB_TOKEN` CI/CD variable

The jobs in the `generate` stage regenerate committed files and end in
`devenv shell -- git-file-changed`, which pushes whatever changed to the merge request's
branch and then fails the job, because the commit the pipeline ran against is not the one
that passes. `cicd/git_file_changed.py` reads `GITLAB_TOKEN` for the two parts of that it
cannot do with the job token: pushing to a fork, and creating the follow-up merge request
pipeline. `cicd/aitools/config.py` takes the same variable as its API token. The scripts
also accept `PROJECT_ACCESS_TOKEN` as a second name for the same credential.

**It has to be the personal access token of a [service account][service-accounts].** The
`api` scope is enough on its own: for a personal access token, `api` also grants push over
Git-over-HTTP, so `write_repository` adds nothing. Give the account a role in this project
that may *merge* to the merge request's target branch — `main` grants merge to Maintainers,
so Maintainer — and add it to the project rather than to the group, which would hand it
every project in the group. Store the variable **masked and not protected**: merge request
pipelines run on `refs/merge-requests/<iid>/head`, which is not a protected ref, so a
protected variable is missing exactly when the fork push needs it.

**A project access token cannot do this job.** Its repository scope is "the repository in
the project", and it [cannot be used to access resources in other projects][pat-scopes]. A
fork is another project, so its push is refused with
`403 You are not allowed to push code to this project` no matter what the merge request
allows, and no scope widens that.

A service account in a role below the one that may merge — Developer, while `main` grants
merge to Maintainers — is refused with that same line, so the message does not say which of
the two is wrong. The account's role is the half to check first, because the pipeline
trigger needs only Developer and keeps working either way.

The push into a fork needs all of:

- the author enabled "Allow commits from members who can merge to the target branch" on the
  merge request (`allow_collaboration`)
- neither project is private
- the fork's source branch is not protected
- the token's account may merge to the target branch in this project

When any of them is missing the job writes `changed-files/fork-update.patch` into its
artifacts, prints the `git apply` line and fails, leaving the commit to the contributor.

The token is in the environment of a job whose `.gitlab-ci.yml` and scripts come from the
contributor's branch whenever a fork's merge request pipeline is run in this project, which
`ci_allow_fork_pipelines_to_run_in_parent_project` permits. Masking keeps it out of the job
log and does nothing else, so run a fork's pipeline here only for a contribution that may
hold the token.

[service-accounts]: https://docs.gitlab.com/user/profile/service_accounts/
[pat-scopes]: https://docs.gitlab.com/security/tokens/access_token_scopes/

## Gitlab Runner installation

1. Install `docker` and `docker-compose`
2. Ensure that the host can pull docker images (maybe via a mirror), especially `gitlab/gitlab-runner`
3. `sudo CI_REGISTRATION_TOKEN=XXXXXXXXXX ./install_runner.sh`

The script also writes the two cleanup cronjobs the host needs to keep its disk
in check. The hourly one skips its run while the host has a job in flight, so it
cannot collect a layer an image pull is still writing - a host registered before
that was added keeps the old cronjob until `install_runner.sh` is run again.

## `setup-devenv`

`./cicd/setup-devenv` is the interactive first-time setup of a development machine. Run it
directly, not through devenv: it is what installs devenv, so it is **stdlib-only Python with no
Nix dependency**, and Python 3.9 is its floor (Debian 11, RHEL 9).

**Do not copy its step list or its flags into prose, here or anywhere else.** `--help` lists them
in order, each step prints what it is for and the exact thing it will do before asking, and
`--dry-run` walks the whole run touching nothing. A copy in prose is a copy that drifts, and
nothing checks it.

What an operator has to know *before* running it — why the binary caches go in the daemon's
configuration rather than in `trusted-users`, and what that leaves them with on NixOS — is in
[`Documentation/devenv-setup.md`](../Documentation/devenv-setup.md), the operator-facing page and
the only place it is written down.

### A step splits into `assess` and an `Action`

That split is the design. `assess` reads local state only — the filesystem, `git config`, PATH —
and never prompts, writes or opens a socket. Everything that changes the machine is a frozen
`Action` value (`cicd/setup_devenv/actions.py`) that can `describe()` itself before it is consented
to and `perform()` itself after. That is what keeps the promise that the operator reads the real
thing first, and it is why effects that are *not* commands — writing a file at a mode, appending to
a dotfile, registering a key — are typed values rather than generated `bash -c` strings.

**Adding a new kind of effect means adding an `Action`, never a shell string.** The only `bash -c`
that changes anything is the Nix installer's process substitution; the other reads a shell
profile's `PATH` back, and changes nothing.

The single carve-out to the purity rule: a step may make a read-only GitLab call while assessing
when a token is already stored, since "what is this account called" has no local answer. It is
skipped under `--dry-run`, so a dry run still opens no socket. GitLab is reached through
`cicd/setup_devenv/gitlab.py`, a typed stdlib client, so a token is never an argument vector and a
401 is never mistaken for a network failure.

## What entering devenv configures per checkout

Git and minikube both have state that is one thing per repository or per machine while a developer
has several checkouts of it, so entering the environment settles two of those per checkout. Until
a worktree has been entered once, neither has happened in it.

**Git hooks: `cicd/set_worktree_hooks_path.sh`.** Git shares `.git/hooks` across every worktree and
git-hooks.nix pins `core.hooksPath` at it on each install, so the hooks would belong to whichever
checkout last entered devenv — and every commit made anywhere would be validated by that tree's
hook set, excludes and pinned tool versions. The script enables the `extensions.worktreeConfig`
repository extension and writes `core.hooksPath` into the **per-worktree** config, pointing at the
tree's own git directory (`.git/hooks` in the primary checkout, `.git/worktrees/<name>/hooks` in a
linked one). Per-worktree config outranks the `--local` value git-hooks.nix writes back, and the
task runs before `devenv:git-hooks:install` so the first entry already installs into the right
place. A checkout that is not a repository — an export tarball, a CI checkout — is left alone.

**Minikube: `MINIKUBE_HOME`.** It is set to the *primary* checkout's `.minikube`, from every
worktree. There is one cluster per machine and every checkout talks to it, and the kubeconfig
minikube writes is the shared `~/.kube/config`, which records certificate paths absolutely. A
per-checkout home would leave `kubectl` working everywhere while `minikube` saw no profile in the
worktree it ran from, and `up` there would try to build a second cluster on top of the first one's
docker container.

`cicd/set_generated_file_merge_driver.sh` runs on entry too, and goes to `--local` rather than
`--worktree` for the opposite reason: the merge driver is the same answer in every checkout.

## `setup-ai-home`

A coding assistant keeps its account and its session state in one directory under the machine
account's home, so it holds one login at a time and every checkout on the machine follows whichever
login is current. Switching between accounts means logging out and back in, for all of them at
once.

`setup-ai-home` creates `.ai-home/<tool>` in the main worktree, and `devenv.nix` points that tool
at it: `CLAUDE_CONFIG_DIR` for `--claude`, `OPENCODE_CONFIG_DIR` and `OPENCODE_DB` for
`--opencode`. The login made there serves the checkout and its worktrees, which share the
directory the way they share `MINIKUBE_HOME`, and a login made anywhere else leaves it alone.
[`Documentation/devenv-setup.md`](../Documentation/devenv-setup.md) has it from the using end.

**The directory is the opt-in.** `devenv.nix` sets a tool's variables only while
`.ai-home/<tool>/.devenv-opt-in` is there, so a checkout nobody has run this in has no variable
set and every tool goes on using its machine-wide home. Removing the directory opts back out. The
gate is the point: without it every developer, including the ones who use none of these tools,
would be pointed at an empty configuration directory and silently signed out — and so would the
agents `aitools` runs.

It probes the marker file rather than the directory because devenv records every path an
evaluation reads and hashes a directory by its contents. An assistant rewrites its own directory
as it works, so probing the directory would re-evaluate the whole of `devenv.nix` whenever one was
running.

**`direnv reload` is what makes a change visible, in both directions and in every checkout.** The
marker is read when devenv evaluates, and the eval cache and the direnv environment are per
checkout while the home is shared across them — so a developer with three loaded worktrees gets
the variable in the one they ran the command in and, until each is reloaded, silently not in the
others. This reaches the agents directly, since every branch-touching `aitools` subcommand runs
one through `direnv exec` in `<checkout>-worktrees/<branch>`. Removing a home needs the same
reload: until then the cached environment still names a directory that is gone, and the tool makes
a fresh empty one there rather than falling back.

The home is a live credential kept in the tree rather than outside it, which costs three things.
`git clean -xdf` deletes it — nothing in this repository's own tooling runs that, but a hand-run
one takes the account with it. `junkNames` in `nixos/default.nix` is what keeps it out of a
locally built appliance image, where the store would publish it to every local user. And the root
`.dockerignore` and a tmpfs over the mount in `cicd/nix-dind.sh` are what keep it out of the
container that script builds and runs.

`OPENCODE_CONFIG` is not part of this. It names a config *file* that is tracked and is the same
for everyone, which is the opposite of an account; this repository authenticates OpenCode through
`INFOMANIAK_API_KEY` and friends rather than through a stored credential, so `--opencode` isolates
state rather than binding an account. Note what that isolation takes with it:
`OPENCODE_CONFIG_DIR` replaces OpenCode's configuration directory outright, so `~/.config/opencode`
leaves its search path and a developer's own agents, commands, themes and plugins stop being read
inside this repository.

## `generate-third-party`

`generate-third-party` regenerates `THIRD-PARTY.md`, its `Frontend/public/` copy,
`THIRD-PARTY.lock` and one CycloneDX SBOM per image under `sbom/`. The same syft scan writes an
image's section and its SBOM, so both are reused or rescanned together, and an image with no
committed SBOM is rescanned.

**Adding an image, or a `COPY` that installs something, means declaring it in
`cicd/third_party_inputs.yaml`.** The tests in `cicd/tests/test_third_party_inputs.py` fail until
every image has an entry and every `COPY` source is either keyed or listed as `not_keyed`, because
the alternative fails silently: a licence document that no longer describes what the image ships.

### What the lock keys on

A section is a syft scan of an image's *package inventory*, so the lock keys it on the inputs that
can change that inventory and on nothing else:

- the image's Dockerfile, where every `FROM` pins its base by digest and the apt, apk, plugin and
  model versions are pinned too
- the build arguments its Skaffold configuration declares
- whatever `cicd/third_party_inputs.yaml` adds for it — dependency lockfiles and installer scripts

A section is reused byte-for-byte while that key is unchanged, so a change to application source,
configuration or documentation scans nothing, builds nothing and leaves the lock alone.

**The generated file must depend on the repository alone.** It is committed by CI, and a generator
that answers differently on two runners pushes a commit per pipeline forever — which is why build
arguments are hashed as written rather than as resolved (`DOCKER_REGISTRY` expands to a
dependency-proxy prefix in CI and to `docker.io` elsewhere).

`--refresh` rescans every image regardless of the lock, which is the only way to notice inventories
no file hash can track: `alpine` uses `~=` apk pins, `worker` and `tika` use apt version wildcards,
and `ollama-models` pulls mutable model tags.

### How an SBOM is written

An SBOM is **read, edited and written as `cyclonedx-python-lib`'s `Bom`**, so what the generator
states about a CycloneDX document is checked by that library's model rather than by dictionary
lookups of its own, and every file is validated against the schema before it is written — the model
represents more than the schema admits, and this file is committed for tools to read.

What the serialiser decides rather than syft has to be pinned or the file is rewritten on every
run. `normalise_sbom` derives the serial number from the image and the lock key, replaces the
image's build-derived bom-ref with the image's own name (the model holds a dependency's ref as the
component's `BomRef`, so the rename follows it everywhere), drops the scan timestamp, the image's
Skaffold tag and each package's layer digest, and refuses a component carrying no bom-ref, for
which the serialiser would mint a random one.

### Merging the generated files

**They are merged by keeping the copy of the branch being merged into**, through the `keep-ours`
driver `.gitattributes` names and `cicd/set_generated_file_merge_driver.sh` configures on devenv
entry. A pipeline commits them on every branch, so two branches that have each run one differ in
files nobody edited, and both sides are right for the branch that produced them — there is nothing
to review in that conflict. The next pipeline recomputes the keys, rescans whatever the merge
actually changed and commits the correction, which is all a hand resolution can do.

git runs the driver only for a file both sides changed, so an image's SBOM can come from the other
side while the lock stays. Each SBOM records the lock key it was written for (the `loom:lock-key`
property), and an SBOM recording another key is rescanned like a stale key. A checkout that has
never entered devenv has no such driver and conflicts the ordinary way.

`generate-third-party --check` writes nothing and fails if a run would rescan an image or remove an
SBOM. The `check_third_party` job runs it on main and on tags, where the generator itself does not
run and a merge made by GitLab uses no driver.

## The checkers that run as git hooks

Each needs no cluster and builds nothing, and each fires on a change to the area it covers.

### `check_chart_hostnames.sh`

Asserts that `hostnames.ingress` in `charts/values.yaml` is exactly the set of hosts the chart
routes by name — `spec.rules[].host` on an Ingress and HostSNI(`<name>.<domain>`) on an
IngressRouteTCP — and that each Ingress's `spec.tls[].hosts` is a subset of its own rules. It also
renders the chart with `certificate.requireClientCert` set and fails if an Ingress on `websecure`
lacks the `router.tls.options` annotation, or if an `IngressRouteTCP` sits where no TLS is
terminated.

The sibling traefik chart is rendered too, from the vendored tarball with its dashboard switched
off — the shape `up.sh` deploys when the requirement is on, since no route from that chart can
carry it — and the check fails if that render still routes anything. Runs on any change under
`charts/`, to the vendored traefik chart or its values, to the checker itself or to `vars.sh`.

**Adding a service with an Ingress means adding its name to `hostnames.ingress`.** That list is
what the pre-install Job puts in the TLS certificate's `subjectAltName` and what
`charts/templates/common/certificate.yaml` renders into `dnsNames`, one entry per host. A wildcard
cannot stand in for it: `*.loom` has one dot, and OpenSSL will not expand a wildcard under a
single-label parent. A host served by entrypoint rather than by a route that names it goes in
`hostnames.extra` instead. See
[Hostnames and the self-signed certificate](../Documentation/installation.md#hostnames-and-the-self-signed-certificate).

### `check_image_versions.sh`

Asserts that **the version a third-party image is tagged with is the version it contains**. `vars.sh`
decides the first: `cicd/skaffold` reads `<COMPONENT>_IMAGE_VERSION` from it and hands it to the
component's `skaffold.yaml` as `IMAGE_VERSION`, which is the published tag and the chart's
`image.tag`. The component's Dockerfiles decide the second, each pinning its upstream base with an
`ARG <NAME>_IMAGE_VERSION` and a digest. The build arg skaffold passes is named `IMAGE_VERSION` and
reaches none of those ARGs, so nothing makes the two agree — and renovate's dockerfile manager moves
only the Dockerfile.

Every `ARG *_IMAGE_VERSION` in the component's directory is held to the one value, because
`skaffold.yaml` tags every artifact it builds there with it: `keda` publishes the operator and the
metrics apiserver under a single `KEDA_IMAGE_VERSION`. **Fix a mismatch by moving `vars.sh`** — the
Dockerfile and its digest decide what is built, and `vars.sh` only names it. Runs on any change to
`vars.sh`, to a component's `Dockerfile*` or to the checker itself.

For traefik the mismatch is no longer cosmetic: chart 42.x derives `traefik.proxyVersion` from
`image.tag` and refuses to render a version outside its `proxy-min-version`/`proxy-max-version`
annotations, so a `vars.sh` left behind fails the deploy.

### `check_https_only.sh`

Asserts that **no deployment serves Loom in cleartext**: rendered with the chart's defaults, every
Ingress is on Traefik's `websecure` entrypoint alone and the `globalHttpRedirect` objects do render,
so port 80 answers every `*.<domain>` host with a redirect to https and nothing else. The Traefik
dashboard is checked too, read straight out of `traefik/values.yaml` because that route is in the
sibling chart and no render of this one can see it.

The same script asserts the inverse for the one layer that is allowed cleartext, so **adding a
component with an ingress means adding its path to `charts/values-development-http.yaml` too**. A
component missed stays on `websecure` and 404s over http in the development profile for no visible
reason. Note `rabbit`'s path is `rabbit.ingress.http`, a level deeper than the rest. That file is
applied by `up.sh` wherever it selects the `dev` profile — `--development` and `--integrationtest` —
and by nothing else. Runs on any change under `charts/`, to `traefik/values.yaml` or to the checker
itself.

### `check_markers.sh`

Asserts that **nothing committed carries a marker** — a token placed to be recognised later rather
than to serve the code. The rule itself is `CLAUDE.md`'s "Nothing committed carries a marker"; this
covers the part of it a machine can see.

Two shapes are checked. A comment whose entire body is one bare lowercase word, in every commented
language in the tree at once — markdown is read for `<!-- -->` comments only, since `# word` there
is a heading. And invisible or confusable characters: zero-width spaces, bidi controls, word
joiners, byte order marks, non-breaking spaces, and any word mixing Latin letters with Greek or
Cyrillic ones. A fixture that is Cyrillic throughout is a word in one script and passes.

A word the tree legitimately uses as a one-word label — the package a block of a Dockerfile
installs, the component a configMap section configures, an arrange/act/assert divider — is in
`ALLOWED_LABELS` in the script. There is no in-file opt-out comment, because an opt-out sitting on
a marker is indistinguishable from the marker; adding a word to that list is a line in a diff, and
that review is the whole of the exception mechanism.

It runs on every commit rather than on a path pattern, and reads the tracked files itself. A marker
that moves from one file to another is the same marker, and a run scoped to the staged files would
call that move a clean change. What it cannot see is a marker chosen to read as a plausible
identifier — a mock named after a word that stands for nothing, a sample path recurring across
unrelated fixtures — so the rule binds whether or not the hook passes.

### `check_nix_inline_shell.sh`

Caps how much shell a `.nix` file under `nixos/` may inline — see
[`nixos/README.md`](../nixos/README.md), which has the cap, the shape that passes and the reasoning
behind both. The hook fires on any change to a `.nix` file under `nixos/` or to either half of the
checker (`check_nix_inline_shell.sh` and `check_nix_inline_shell.py`); a change to a `.sh` file
under `nixos/scripts/` does not fire it, because there is no inline block to count there.

### `.shellcheckrc`

Repository-wide shellcheck settings, read by the hook and by anyone running the tool by hand from
the checkout. It turns optional checks off for the whole tree: SC2310 (a predicate function in an
`if` disables `set -e` inside it) and SC2312 (a command substitution in a condition masks its
status). Both fire on idioms used everywhere here, and the file carries the reasoning. Anything
else stays on, so `-o all` still means `-o all` for every other check.
