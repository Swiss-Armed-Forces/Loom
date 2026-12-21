{
  pkgs,
  lib,
  config,
  inputs,
  ...
}:

let
  nixpkgsWithConfig = nixpkgs: pkgs.callPackage (import nixpkgs) { };

  pkgs-stable = nixpkgsWithConfig inputs.nixpkgs-stable;
  pkgs-unstable = nixpkgsWithConfig inputs.nixpkgs-unstable;

  # fix locale
  use-locale = "C.UTF-8";
  custom-locales = pkgs.pkgs.glibcLocalesUtf8.override {
    allLocales = false;
    locales = [ "${use-locale}/UTF-8" ];
  };

  # btop with aarch64 GPU support - see the header of the patch for its origin,
  # what each hunk does and when it can be dropped.
  btop-with-gpu-patch =
    (pkgs.btop.override {
      cudaSupport = true;
      rocmSupport = pkgs.stdenv.hostPlatform.isx86_64;
    }).overrideAttrs
      (old: {
        patches = (old.patches or [ ]) ++ [
          ./nixos/patches/btop-aarch64-gpu.patch
        ];
      });

  # Every directory of first-party Python, and whether it is a Poetry project.
  # The hooks are generated per directory -- there is no repository-wide Python
  # hook -- so a directory missing from this list has no formatter, no linter
  # and no type checker at all.
  #
  # A root may contain another one: "cicd" holds the scripts the pipeline runs,
  # and "cicd/aitools" is a poetry package of its own inside it. Each file is
  # linted by the innermost root that contains it -- see nestedSubdirExcludes --
  # because the tools run from the root's directory and resolve imports and
  # configuration relative to it.
  #
  # The appliance's own packages are here too: Nix builds them through
  # poetry-core and resolves their dependencies from nixpkgs, so the lockfile
  # beside each one is what keeps `poetry lock` honest about the versions the
  # devenv's virtualenv gets.
  #
  # "backend/generated/client" is deliberately absent. It is written by
  # `generate-python-api` from the generator's templates, so a formatter here
  # would rewrite the tree on every run and the next regeneration would undo it;
  # the whitespace hooks that do apply to it are run by the `lint --directory`
  # call at the end of cicd/generate_python_api.sh, and that script also imports
  # the result, which is the check a linter would otherwise stand in for.
  pythonSubdirs = [
    { subdir = "backend/api"; }
    { subdir = "backend/common"; }
    { subdir = "backend/crawler"; }
    { subdir = "backend/worker"; }
    { subdir = "integrationtest"; }
    { subdir = "cicd"; }
    { subdir = "cicd/aitools"; }
    { subdir = "ollama"; }
    { subdir = "tika-server"; }
    { subdir = "nixos/banner"; }
    { subdir = "nixos/console-mouse"; }
    { subdir = "nixos/installer"; }
    { subdir = "nixos/portal"; }
    { subdir = "nixos/ready"; }
    { subdir = "nixos/tests/scripts"; }
    { subdir = "nixos/usb-ingest"; }
    # Tests and a parser, with no package around them: the skill tree is data in
    # Markdown, and what is checked here is the Python that reads it.
    {
      subdir = "nixos/skills";
      poetry = false;
    }
  ];

  # Where the appliance's own pytest suites live, for `appliance-check`.
  #
  # nixos/skills/tests is the one that is not also a package's `checkPhase`, and
  # cannot be: it checks the skill sources against `Documentation/`, and no
  # derivation's `src` holds both. So it runs here alone. The half that does have
  # to fail an image build -- that a shipped skill names a command this platform
  # actually has -- is nixos/tests/appliance-skills.nix instead.
  appliancePytestPaths = [
    "nixos/banner/tests"
    "nixos/console-mouse/tests"
    "nixos/installer/tests"
    "nixos/portal/tests"
    "nixos/ready/tests"
    "nixos/skills/tests"
    "nixos/tests/scripts/tests"
    "nixos/usb-ingest/tests"
  ];

  # Files of a nested root, as regexes excluding them from the outer root.
  nestedSubdirExcludes =
    subdir:
    map (nested: "^${nested}/.*") (
      builtins.filter (other: other != subdir && lib.hasPrefix "${subdir}/" other) (
        map (entry: entry.subdir) pythonSubdirs
      )
    );

  # JavaScript/TypeScript subdirectories
  jsSubdirs = [
    "Frontend"
  ];

  # Helm subdirectories
  helmSubdirs = [
    "charts"
  ];

  # The checkout that owns the shared .git directory.
  #
  # In a linked worktree `.git` is a regular file reading
  # `gitdir: <main>/.git/worktrees/<name>`; anywhere else it is a directory and
  # the main worktree is this tree. Machine state that several checkouts must
  # agree on -- the minikube home, whose certificate paths ~/.kube/config
  # records absolutely -- is anchored here rather than at config.devenv.root.
  #
  # `.git` being a file is not on its own proof of a worktree: `git clone
  # --separate-git-dir` writes one too. The shape git uses for a worktree is
  # what is matched, so the gitdir target must end in `.git/worktrees/<name>`.
  #
  # Resolution failing is not an error. Builds run from export tarballs, CI
  # checkouts and containers where `.git` is absent or truncated, and must never
  # fail because a convenience value could not be computed -- those fall back to
  # the tree itself.
  mainWorktreeRoot =
    let
      dotGit = "${config.devenv.root}/.git";

      isWorktreeFile = builtins.pathExists dotGit && builtins.readFileType dotGit == "regular";

      firstLine = lib.head (lib.splitString "\n" (builtins.readFile dotGit));
      gitdir = lib.removePrefix "gitdir: " firstLine;

      parts = lib.splitString "/" gitdir;
      count = builtins.length parts;

      # .../<main>/.git/worktrees/<name> -- the two components before <name>.
      isWorktreeGitdir =
        lib.hasPrefix "gitdir: " firstLine
        && count >= 4
        && lib.elemAt parts (count - 2) == "worktrees"
        && lib.elemAt parts (count - 3) == ".git";
    in
    if isWorktreeFile && isWorktreeGitdir then
      lib.concatStringsSep "/" (lib.take (count - 3) parts)
    else
      config.devenv.root;

  # Where an AI assistant keeps its account and session state for this
  # repository, one subdirectory per tool, rather than in the home directory it
  # shares with every other checkout on the machine. `setup-ai-home` creates
  # them; the "setup-ai-home" section of cicd/README.md says why, and what the
  # opt-in costs.
  #
  # Anchored at the main worktree, like MINIKUBE_HOME: the linked worktrees
  # under <checkout>-worktrees/ are the same repository and share one account.
  aiHomeDir = "${mainWorktreeRoot}/.ai-home";

  aiHomeFor = tool: "${aiHomeDir}/${tool}";

  # The marker rather than the directory holding it: devenv records every path
  # an evaluation reads, hashing a directory by its contents, and an assistant
  # rewrites its own directory as it works. Probing the directory would make
  # ordinary assistant activity invalidate the evaluation of this whole file.
  aiHomeWanted = tool: builtins.pathExists "${aiHomeFor tool}/.devenv-opt-in";

  # Helper function to create a hook entry that runs a tool from inside a subdirectory,
  # with the hook's file list rewritten relative to it.
  #
  # The work is done by cicd/run_hook_tool.sh rather than by a script generated here,
  # so that shellcheck covers it. Each entry is an argv for that script: prek splits
  # the entry the way a shell would, then appends the hook's file names.
  #
  # The repository root is resolved by the script, at run time, in the tree the hook
  # was invoked in -- never interpolated here. A commit made from a git worktree runs
  # the hooks installed in the shared .git/hooks, which belong to whichever tree last
  # entered devenv, so a root fixed at build time sends the tools at a different
  # checkout than the files they are linting. Write %ROOT% in a command or an argument
  # to reach the root of the tree the hook ran in; use createToolWrapper for a tool on
  # PATH and createRepoScriptWrapper for a script inside the repository.
  # The one hook that must not be addressed through the tree it runs in. It runs
  # at pre-push and `always_run`, so it fires on every push from every branch --
  # including branches cut before the script existed, which a %ROOT%-relative
  # entry cannot reach and prek fails outright rather than skipping. A store path
  # is the same file whatever is checked out, and nothing it does depends on the
  # tree: it reads the ref being pushed out of the environment and asks the
  # remote the rest. `runtimeInputs` because git hands a hook whatever PATH the
  # pushing shell had.
  #
  # readFile runs while this file is evaluated, so the script has to be in every
  # context devenv.nix is evaluated in: nix-dind/Dockerfile copies the few cicd/
  # scripts that qualify, and without it that build fails on a derivation it
  # cannot name.
  pushLfsObjects = pkgs.writeShellApplication {
    name = "push-lfs-objects";
    runtimeInputs = [
      pkgs.git
      pkgs.git-lfs
    ];
    text = builtins.readFile ./cicd/push_lfs_objects.sh;
  };

  createCommandWrapper =
    command: subdir: additionalArgs:
    lib.escapeShellArgs (
      [
        "./cicd/run_hook_tool.sh"
        "--subdir"
        subdir
        "--command"
        command
      ]
      ++ lib.concatMap (arg: [
        "--arg"
        arg
      ]) additionalArgs
    );

  # A tool resolved from PATH, e.g. `black`.
  createToolWrapper = createCommandWrapper;

  # A script shipped in the repository, addressed relative to the repository root.
  createRepoScriptWrapper = scriptPath: createCommandWrapper "%ROOT%/${scriptPath}";

  # Generate hooks for each subdirectory
  createPythonHooksForSubdir =
    # `poetry`: whether this directory is a Poetry project. False for a
    # directory of Python that is not packaged at all -- nixos/skills is tests
    # and nothing else -- where the two lockfile hooks have nothing to check and
    # `poetry check` would fail on the missing manifest. Everything else, which
    # is every formatter and linter, applies either way, so an unpackaged
    # directory is still held to the typing rules the rest of the repository is
    # held to.
    {
      subdir,
      poetry ? true,
    }:
    let
      subdirName = builtins.replaceStrings [ "/" ] [ "-" ] subdir;
      # %ROOT% is substituted by the wrapper script, not by Nix -- see
      # createCommandWrapper.
      top_pyproject_toml = "%ROOT%/pyproject.toml";
      top_flake8 = "%ROOT%/.flake8";
      top_pylintrc = "%ROOT%/.pylintrc";
    in
    {
      "isort_${subdirName}" = {
        enable = true;
        entry = createToolWrapper "isort" subdir [
          "--config-root"
          "%ROOT%"
          "--resolve-all-configs"
        ];
        files = "^${subdir}/.*\\.py$";
        excludes = nestedSubdirExcludes subdir;
        types = [ "python" ];
      };

      "autoflake_${subdirName}" = {
        enable = true;
        entry = createToolWrapper "autoflake" subdir [
          "--config"
          top_pyproject_toml
        ];
        files = "^${subdir}/.*\\.py$";
        excludes = nestedSubdirExcludes subdir;
        types = [ "python" ];
      };

      "docformatter_${subdirName}" = {
        enable = true;
        entry = createToolWrapper "docformatter" subdir [
          "--config"
          top_pyproject_toml
        ];
        files = "^${subdir}/.*\\.py$";
        excludes = nestedSubdirExcludes subdir;
        types = [ "python" ];
      };

      "black_${subdirName}" = {
        enable = true;
        entry = createToolWrapper "black" subdir [
          "--config"
          top_pyproject_toml
          "--preview"
        ];
        files = "^${subdir}/.*\\.py$";
        excludes = nestedSubdirExcludes subdir;
        types = [ "python" ];
      };

      "flake8_${subdirName}" = {
        enable = true;
        entry = createToolWrapper "flake8" subdir [
          "--config"
          top_flake8
        ];
        files = "^${subdir}/.*\\.py$";
        excludes = nestedSubdirExcludes subdir;
        types = [ "python" ];
      };

      "pylint_${subdirName}" = {
        enable = true;
        entry = createToolWrapper "pylint" subdir [
          "--rcfile"
          top_pylintrc
        ];
        files = "^${subdir}/.*\\.py$";
        excludes = nestedSubdirExcludes subdir;
        types = [ "python" ];
        # pylint must be run in serial, otherwise code duplication
        # checks don't properly work.
        require_serial = true;
      };

      "mypy_${subdirName}" = {
        enable = true;
        entry = createToolWrapper "mypy" subdir [ ];
        files = "^${subdir}/.*\\.py$";
        excludes = nestedSubdirExcludes subdir ++ [ "^${subdir}/tests/.*\\.py$" ];
        types = [ "python" ];
        # mypy must be run in serial, otherwise we hit the
        # following issue:
        # - https://github.com/python/mypy/issues/14521
        require_serial = true;
      };

    }
    // lib.optionalAttrs poetry {
      "poetry-check_${subdirName}" = {
        enable = true;
        entry = createToolWrapper "poetry" subdir [ "check" ];
        files = "^${subdir}/((pyproject\\.toml)|(poetry\\.lock))$";
        types = [ "toml" ];
        pass_filenames = false;
      };

      "poetry-lock_${subdirName}" = {
        enable = true;
        entry = createToolWrapper "poetry" subdir [ "lock" ];
        files = "^${subdir}/((pyproject\\.toml)|(poetry\\.lock))$";
        types = [ "toml" ];
        pass_filenames = false;
      };

    };

  createJsHooksForSubdir =
    subdir:
    let
      subdirName = builtins.replaceStrings [ "/" ] [ "-" ] subdir;
    in
    {
      "eslint_${subdirName}" = {
        enable = true;
        entry = createToolWrapper "eslint" subdir [
          "--max-warnings"
          "0"
          "--fix"
          "./."
        ];
        files = "^${subdir}/.*$";
        pass_filenames = false;
      };

      "prettier_${subdirName}" = {
        enable = true;
        entry = createToolWrapper "prettier" subdir [
          "--write"
          "./."
        ];
        files = "^${subdir}/.*$";
        pass_filenames = false;
      };

      "tsc_${subdirName}" = {
        enable = true;
        entry = createToolWrapper "tsc" subdir [ ];
        files = "^${subdir}/.*$";
        pass_filenames = false;
      };

      "tsc-node_${subdirName}" = {
        enable = true;
        entry = createToolWrapper "tsc" subdir [
          "--project"
          "tsconfig.node.json"
        ];
        files = "^${subdir}/.*$";
        pass_filenames = false;
      };

      "vite-build_${subdirName}" = {
        enable = true;
        entry = createToolWrapper "vite" subdir [ "build" ];
        files = "^${subdir}/.*$";
        pass_filenames = false;
        stages = [ "manual" ];
      };

      "vitest_${subdirName}" = {
        enable = true;
        entry = createToolWrapper "pnpm" subdir [
          "test"
          "run"
        ];
        files = "^${subdir}/.*$";
        pass_filenames = false;
        stages = [ "manual" ];
      };
    };

  createHelmHooksForSubdir =
    subdir:
    let
      subdirName = builtins.replaceStrings [ "/" ] [ "-" ] subdir;
    in
    {
      "helm-lint_${subdirName}" = {
        enable = true;
        entry = createToolWrapper "helm" subdir [
          "lint"
          "./."
        ];
        files = "^${subdir}/.*$";
        pass_filenames = false;
      };
      "check-resources_${subdirName}" = {
        enable = true;
        entry = createRepoScriptWrapper "cicd/check_resources.sh" subdir [ "./." ];
        files = "^${subdir}/.*$";
        pass_filenames = false;
      };

    };

  # Merge all hooks
  pythonHooks = builtins.foldl' (
    acc: entry: acc // (createPythonHooksForSubdir entry)
  ) { } pythonSubdirs;
  # The root project cannot go through createPythonHooksForSubdir: `subdir = "."`
  # renders `files = "^./.*\.py$"`, where the dot is a regex wildcard, so the
  # pattern would claim every Python file in the repository. Its lockfile check is
  # spelled out here instead.
  #
  # integrationtest is checked alongside it, because it takes the root project as
  # a path dependency (`loom-overarching-dev = {path = "../"}`). A change to the
  # root manifest therefore stales two lockfiles, and its own hooks do not fire on
  # a file outside its directory.
  #
  # `poetry check` reports a lockfile that no longer matches its manifest, so this
  # fails the commit and points at `poetry-lock`; it deliberately does not
  # regenerate anything itself, because the fix spans both projects.
  #
  # One hook per project rather than a loop in a generated script: the entry has
  # to leave the repository root to cicd/run_hook_tool.sh (see
  # cicd/check_devenv_hook_roots.sh), and that script runs one command in one
  # directory. Both fire on the *root* manifest, which is what distinguishes
  # poetry-check_root-integrationtest from the poetry-check_integrationtest
  # generated above -- that one only sees integrationtest's own files.
  rootPoetryHooks = {
    poetry-check_root = {
      enable = true;
      entry = createToolWrapper "poetry" "." [ "check" ];
      files = "^(pyproject\\.toml|poetry\\.lock)$";
      pass_filenames = false;
    };

    poetry-check_root-integrationtest = {
      enable = true;
      entry = createToolWrapper "poetry" "integrationtest" [ "check" ];
      files = "^(pyproject\\.toml|poetry\\.lock)$";
      pass_filenames = false;
    };
  };

  jsHooks = builtins.foldl' (acc: subdir: acc // (createJsHooksForSubdir subdir)) { } jsSubdirs;
  helmHooks = builtins.foldl' (acc: subdir: acc // (createHelmHooksForSubdir subdir)) { } helmSubdirs;

  cicd-config = builtins.path { path = ./nix-dind/devenv.local.nix; };

  # The public key each Cachix cache in `cachix.pull` signs with. devenv's
  # cachix module carries no keys -- its Rust core fetches them from the API at
  # shell build time -- so they are stated here, and `cachix use <name>` prints
  # one. A cache never rotates its key: rotating means re-signing every path.
  cachixPublicKeys = {
    # devenv's own module appends this to `cachix.pull` whatever this file says.
    devenv = "devenv.cachix.org-1:w1cLUi8dv3hnoSPGAuibQv+f9TZLr6cv/Hm9XgU50cw=";
    loom = "loom.cachix.org-1:qK4ugmN5g4Pvhv45OLcXTwG53ZnSauwrHLVA0A7Y0rs=";
    nixpkgs-python = "nixpkgs-python.cachix.org-1:hxjI7pFxTyuTHn2NkvWCrAUcNZLNS3ZAvfYNuYifcEU=";
  };

  cachixPublicKey =
    name:
    cachixPublicKeys.${name}
      or (throw "devenv.nix: no public key for the '${name}' Cachix cache -- add it to cachixPublicKeys (`cachix use ${name}` prints it)");

  # `unique`, because the list is assembled from several modules that each
  # append what they need: devenv adds its own cache and the nixpkgs-python
  # input adds the one this file also names, so a cache would otherwise be
  # queried twice per path.
  cachixPullCaches = lib.unique config.cachix.pull;

  # One nix.conf fragment, which is what NIX_CONFIG is parsed as: one setting
  # per line, values space separated.
  #
  # devenv applies `cachix.pull` to the nix invocations it drives itself and to
  # nothing else -- it writes no nix.conf and exports nothing -- so a nix-build
  # run inside this shell would otherwise see cache.nixos.org alone and rebuild
  # paths sitting in loom.cachix.org: for `spark`, a qemu-emulated aarch64
  # kernel, hours against a 32 MB download.
  #
  # `extra-` rather than plain, so this adds to /etc/nix/nix.conf and
  # ~/.config/nix/nix.conf rather than replacing what they say.
  #
  # This is the second of the two ways a cache reaches nix, and the one that
  # needs no privilege on the machine: a client may name a substituter when
  # either it is in `trusted-users` or the daemon's own nix.conf already names
  # the cache. `cicd/setup-devenv` writes the latter, which is what a
  # developer should have; these lines are what makes the caches work for
  # somebody who is trusted instead, and what keeps the list versioned with the
  # code rather than only in each machine's /etc.
  #
  # The two lines are not treated alike when neither holds. A substituter is
  # filtered per URL (`ignoring untrusted substituter '<url>'`), while
  # `extra-trusted-public-keys` is refused outright as a restricted setting --
  # so the keys only ever take effect for a trusted caller, and have to be in
  # the daemon's nix.conf for everyone else. Either way the warning is the
  # point: without it a misconfigured machine rebuilds the closure in silence.
  # See Documentation/devenv-setup.md.
  cachixNixConfig = ''
    extra-substituters = ${
      lib.concatMapStringsSep " " (name: "https://${name}.cachix.org") cachixPullCaches
    }
    extra-trusted-public-keys = ${lib.concatMapStringsSep " " cachixPublicKey cachixPullCaches}
  '';
in
{
  env = {
    # toggle CI/CD mode
    cicd = lib.mkDefault false;

    # set do not track
    # see:
    # - https://consoledonottrack.com/
    DO_NOT_TRACK = 1;

    # Point OpenCode to the project's config file
    OPENCODE_CONFIG = "${config.devenv.root}/cicd/opencode.json";

    # Prevent corepack from downloading the "latest" pnpm when invoked
    # outside Frontend/ (where no packageManager field exists).  Without
    # this, corepack fetches the newest pnpm (12.x) whose Rust-native
    # binary fails on Alpine/musl CI runners.
    COREPACK_DEFAULT_TO_LATEST = 0;

    # Every nix command run inside this shell -- the appliance scripts above
    # all -- sees the caches `cachix.pull` names. See cachixNixConfig.
    NIX_CONFIG = cachixNixConfig;

    # fix locale
    LOCALE_ARCHIVE = "${custom-locales}/lib/locale/locale-archive";
    LC_ALL = use-locale;
    LC_CTYPE = use-locale;
    LC_ADDRESS = use-locale;
    LC_IDENTIFICATION = use-locale;
    LC_MEASUREMENT = use-locale;
    LC_MESSAGES = use-locale;
    LC_MONETARY = use-locale;
    LC_NAME = use-locale;
    LC_NUMERIC = use-locale;
    LC_PAPER = use-locale;
    LC_TELEPHONE = use-locale;
    LC_TIME = use-locale;
    LC_COLLATE = use-locale;

    # poetry might fallback to query a keyring backend which might or might not exist.
    # this is bad. We don't want that. We don't need any keys.
    # https://www.reddit.com/r/learnpython/comments/zcb95y/comment/kdh0aka
    PYTHON_KEYRING_BACKEND = "keyring.backends.fail.Keyring";

    # Make minikube store all its metadata in the main worktree.
    #
    # There is one cluster per machine and every checkout talks to it. The
    # kubeconfig that minikube writes is ~/.kube/config, which is shared and
    # records the certificate paths absolutely, so a per-checkout home would
    # leave `kubectl` working everywhere while `minikube` saw no profile in the
    # worktree it ran from -- and `up` there would try to build a second cluster
    # on top of the first one's docker container.
    MINIKUBE_HOME = "${mainWorktreeRoot}/.minikube";

    # Make skaffold store all its metadata in the project root
    SKAFFOLD_HOME = "${config.devenv.root}/.skaffold";

    # The models image is only reproducible if its config is. BuildKit reads
    # this as a build arg and stamps `created` and every history entry with it,
    # and a fresh `created` is a fresh config digest, hence a fresh manifest
    # that the digest Skaffold recorded for the tag never matches -- so the
    # 22 GB model layer is re-exported and re-pushed on every pipeline. nixpkgs'
    # stdenv happens to set the same value, which is not a thing to depend on;
    # see ollama/README.md.
    SOURCE_DATE_EPOCH = "315532800";
  }
  # Point each assistant at this repository's home for it, for as long as that
  # home is set up. A tool without one is not configured here at all and goes
  # on using the home it shares machine-wide -- see cicd/README.md.
  #
  # OPENCODE_CONFIG above stays where it is, so this is the one place in the
  # repository where it and OPENCODE_CONFIG_DIR name different directories:
  # the first is a tracked config file that is the same for everyone, the
  # second a home that is not. Setting the second also takes
  # ~/.config/opencode out of OpenCode's search path, which is a developer's
  # own agents, commands, themes and plugins.
  // lib.optionalAttrs (aiHomeWanted "claude") {
    CLAUDE_CONFIG_DIR = aiHomeFor "claude";
  }
  // lib.optionalAttrs (aiHomeWanted "opencode") {
    OPENCODE_CONFIG_DIR = aiHomeFor "opencode";
    OPENCODE_DB = "${aiHomeFor "opencode"}/opencode.db";
  };

  overlays = [
    (
      # we have to disable the chromium
      # sandbox otherwise some (mostly electron)
      # apps won't run in containers and ubuntu (AppArmor)
      final: prev: {
        chromium = prev.chromium.override {
          commandLineArgs = "--no-sandbox";
        };
      })
  ];

  # https://devenv.sh/packages/
  packages =
    with pkgs;
    [
      # git
      git
      git-lfs
      # GSSAPI-enabled build: plain `openssh` is compiled without GSSAPI and
      # aborts on the `GSSAPIKexAlgorithms` keyword that crypto-policies
      # distributions (Fedora, RHEL, Qubes) put in
      # /etc/crypto-policies/back-ends/openssh.config, breaking every ssh
      # (and therefore every git-over-ssh) call inside the devenv shell.
      openssh_gssapi

      bash-completion
      (pkgs.writeTextFile {
        name = "aitools-bash-completion";
        text = ''
          eval "$(aitools completions 2>/dev/null)"
        '';
        destination = "/share/bash-completion/completions/aitools";
      })

      # utils
      sysctl
      coreutils
      procps
      util-linux
      diffutils
      jq
      yq
      dos2unix
      curl
      pv
      openssl

      # testing
      bats

      # appliance image building / flashing
      gptfdisk
      # `partprobe`, which build_appliance_image.sh's validate_environment
      # requires and which util-linux does not carry.
      parted
      # `--lock-key`: the container that goes on the stick's key partition, and
      # the word passphrase over it. diceware carries its own EFF wordlist, which
      # is why there is none in this repository.
      cryptsetup
      diceware

      # appliance VMs (`appliance-vm`)
      qemu
      # The serial side-channel: `appliance-vm attach` speaks to a unix socket,
      # and socat is what puts a terminal on the other end of one in raw mode.
      socat
      # `mkfs.vfat` and `mcopy`, for building the extra USB stick `--usb` hands
      # to a VM. mtools writes into the image without mounting it, which is the
      # only way to do this without root.
      dosfstools
      mtools

      # k8s
      minikube
      kubectl
      skaffold
      kubernetes-helm

      # what openapi-generator-cli runs on, for generate-frontend-api and
      # generate-python-api
      jre

      # for software bill of materials (SBOM)
      syft

      # for dependency tracking & renovate-config-validator
      renovate

      # for unit testing
      libpst
      tshark
      trufflehog
      ripsecrets

      # What UnarExtractor shells out to, matching the worker image.
      unar
      imagemagick
      file
    ]
    #
    # The following dependencies are made available
    # for interactive devenv's only. Which means they
    # won't be available in the cicd pipeline
    #
    ++ (pkgs.lib.optionals (!config.env.cicd) [
      # for Frontend debugging
      chromium

      # utils
      vim

      # k8s
      k9s

      # storage
      minio-client
      seaweedfs

      # for promtool (promQL cli)
      prometheus.cli

      # inspect docker images
      dive

      # connect to CiCd runners
      tailscale
      dig

      # GitLab from the shell (issues, MRs, pipelines). A developer convenience
      # only - nothing in cicd/ may call it, so it stays out of the pipeline's
      # package set.
      glab

      # monitoring
      btop-with-gpu-patch

      # for some reason, this is needed to make
      # the terminal in VScode work (or not ..)
      bashInteractive

      # A.I
      opencode
      claude-code

      (vscode-with-extensions.override {
        vscodeExtensions =
          with vscode-extensions;
          [
            mkhl.direnv
            editorconfig.editorconfig

            gitlab.gitlab-workflow

            ms-vscode.hexeditor

            bbenoist.nix

            ms-python.python
            ms-python.vscode-pylance
            ms-python.isort
            ms-python.black-formatter
            ms-python.debugpy
            ms-python.pylint
            ms-python.flake8
            ms-python.mypy-type-checker

            ms-azuretools.vscode-docker
            ms-kubernetes-tools.vscode-kubernetes-tools
            redhat.vscode-yaml # required for vscode-kubernetes-tools
            tim-koehler.helm-intellisense

            dbaeumer.vscode-eslint
            esbenp.prettier-vscode

            timonwong.shellcheck
            jetmartin.bats

            davidanson.vscode-markdownlint

            jebbs.plantuml
          ]
          ++ vscode-utils.extensionsFromVscodeMarketplace [
            {
              # https://marketplace.visualstudio.com/items?itemName=mikoz.autoflake-extension
              name = "autoflake-extension";
              publisher = "mikoz";
              version = "1.0.6";
              sha256 = "sha256-y0tJsKhz1JR7jBPl+TChtdb3B8xpu7Qh8KpGHuSVZM4=";
            }
            {
              # https://marketplace.visualstudio.com/items?itemName=exiasr.hadolint
              name = "hadolint";
              publisher = "exiasr";
              version = "1.1.2";
              sha256 = "sha256-6GO1f8SP4CE8yYl87/tm60FdGHqHsJA4c2B6UKVdpgM=";
            }
            {
              # https://marketplace.visualstudio.com/items?itemName=vitest.explorer
              name = "explorer";
              publisher = "vitest";
              version = "1.50.8";
              sha256 = "sha256-LkfCnEELkdj1BRlHZpphM+bTSh/U7oE11U/E+Hx/8sU=";
            }
          ];
      })
    ]);

  # Configure Cachix
  cachix.pull = [
    "loom"
    "nixpkgs-python"
  ];

  # https://devenv.sh/languages/
  languages.nix.enable = true;
  languages.python = {
    enable = true;
    # We pin the python version to the same version as
    # we use in the python container images, this is so
    # that the debugger (when attached) can resolve
    # python libraries. When you update this, you probably
    # also need to update quite a few Dockerfiles.
    version = "3.14";
    # Note: we have to disable manylinux here,
    # because otherwise when using cli tools
    # from within python will segfault
    # more details:
    # https://github.com/cachix/devenv/issues/1469
    manylinux.enable = false;
    poetry = {
      enable = true;
      activate.enable = true;
      # Run this to update the .venv always:
      # This is to avoid version and library conflicts.
      install.enable = true;
    };
  };

  languages.javascript = {
    enable = true;
    directory = "${config.devenv.root}/Frontend";
    package = pkgs.nodejs;
    # Use corepack so that the pnpm version is controlled by the
    # "packageManager" field in Frontend/package.json.  This keeps
    # local dev, CI, and Renovate on the same pnpm version.
    corepack.enable = true;
    # Install the Frontend dependencies on shell entry, so that the tools
    # in Frontend/node_modules/.bin (prettier, eslint, tsc, vite) are
    # available to the git hooks and the frontend scripts.
    # install.enable requires pnpm.enable, which puts the nixpkgs pnpm on
    # PATH as well.  That is fine: every pnpm invocation in this repo runs
    # inside Frontend/, where the "packageManager" field decides the
    # version.
    pnpm.enable = true;
    pnpm.install.enable = true;
  };
  languages.typescript.enable = true;

  # Give this checkout its own hooks directory before the hooks are installed
  # into it -- see cicd/set_worktree_hooks_path.sh.
  tasks."loom:git-hooks:worktree-hooks-path" = {
    exec = "${config.devenv.root}/cicd/set_worktree_hooks_path.sh";
    before = [ "devenv:git-hooks:install" ];
  };

  # Give git a driver for the files CI generates, which .gitattributes names --
  # see cicd/set_generated_file_merge_driver.sh.
  tasks."loom:git:generated-file-merge-driver" = {
    exec = "${config.devenv.root}/cicd/set_generated_file_merge_driver.sh";
    before = [ "devenv:enterShell" ];
  };

  tasks."devenv:git-hooks:run" = {
    # Print the output of the git hooks that "devenv test" runs, otherwise a
    # failing hook only reports that it failed.
    showOutput = true;
    # The python hooks call the tools from .venv, which the poetry task puts
    # on the PATH.  That task only exists when the install is enabled, which
    # the nix-dind image build turns off.
    after = lib.optional config.languages.python.poetry.install.enable "devenv:python:poetry";
  };

  # https://devenv.sh/git-hooks/
  git-hooks.hooks = {
    # Recommended by git-hooks.nix
    git-hooks.package = pkgs.prek;

    dos2unix = {
      enable = true;
      entry = "dos2unix";
      args = [
        "--info=c"
      ];
      excludes = [
        ".*/assets/.*"
      ];
    };

    # `*.patch` and `*.diff` are excluded from both, and that is not cosmetic: a
    # unified diff's context line for a blank source line is a single space, and
    # these hooks strip it. The patches in the tree carry such lines --
    # nixos/patches/btop-aarch64-gpu.patch two, the two Frontend patches five
    # between them -- so a stripped patch shows spurious noise and anyone
    # comparing against upstream sees a mismatch that has nothing to do with the
    # change. (`patch` and `git apply` both accept a wholly empty line as blank
    # context, so the hunks still apply.)
    trim-trailing-whitespace = {
      enable = true;
      excludes = [
        "\\.patch$"
        "\\.diff$"
      ];
    };
    end-of-file-fixer = {
      enable = true;
      excludes = [
        ".*/assets/.*"
        "\\.patch$"
        "\\.diff$"
      ];
    };

    check-executables-have-shebangs.enable = true;
    check-shebang-scripts-are-executable.enable = true;

    check-symlinks.enable = true;

    editorconfig-checker = {
      enable = true;
      excludes = [
        # Vendored swagger-ui and redoc bundles, which the checker reads as
        # binary because of their very long lines.
        "^backend/api/static/.*\\.(js|css)$"
        # The generated Python client. Its layout comes from the generator's
        # templates, which align continuation lines and docstring bodies under
        # what they continue -- an indent this file's settings read as wrong and
        # that `generate-python-api` would reintroduce on every run.
        "^backend/generated/client/.*"
      ];
    };

    nixfmt.enable = true;

    shellcheck = {
      enable = true;
      args = [
        "-x"
        "-o"
        "all"
      ];
    };

    hadolint.enable = true;

    "check-celery-group-import" = {
      enable = true;
      entry = "./cicd/check_celery_group_import.sh";
      types = [ "python" ];
    };

    "check-dockerfile-run-flags" = {
      enable = true;
      entry = "./cicd/check_dockerfile_run_flags.sh";
      types = [ "dockerfile" ];
    };

    # Stands in for the pre-push hook git-lfs installs for itself, which this
    # repository has no room for: prek owns core.hooksPath and writes one
    # pre-push hook, so `git lfs install` runs with --skip-repo below. Without
    # this a branch adding a file any .gitattributes tracks pushes pointers
    # whose objects stay on the machine, and the server declines the ref.
    #
    # The entry is a store path rather than a path in the tree -- see
    # pushLfsObjects above for why this hook in particular cannot be addressed
    # through the checkout it runs in.
    #
    # `always_run`: which files a push carries says nothing about which LFS
    # objects the remote is missing, and the hook asks the remote that itself.
    #
    # `pass_filenames = false`: it reads the ref being pushed, not a file list.
    "push-lfs-objects" = {
      enable = true;
      entry = "${pushLfsObjects}/bin/push-lfs-objects";
      stages = [ "pre-push" ];
      always_run = true;
      pass_filenames = false;
    };

    # A hook entry that interpolates config.devenv.root points at whichever tree
    # last entered devenv, because git shares .git/hooks across all worktrees.
    # CI runs a single checkout where the two coincide, so this is the only place
    # the regression can be caught.
    #
    # `pass_filenames = false`: the script reads devenv.nix itself.
    #
    # The checker is in the pattern alongside devenv.nix so a change to it is
    # exercised by its own hook.
    "check-devenv-hook-roots" = {
      enable = true;
      entry = "./cicd/check_devenv_hook_roots.sh";
      files = "^(devenv\\.nix$|cicd/check_devenv_hook_roots\\.sh$)";
      pass_filenames = false;
    };

    # How much shell a `.nix` file under nixos/ may inline. The shellcheck hook
    # above reads every .sh file in the tree and cannot see into a .nix one, so
    # without this the appliance's shell drifts out of its coverage one unit
    # `script` at a time.
    #
    # A cap rather than a ban: the prologue of `LOOM_FOO=${...}` assignments
    # above a `builtins.readFile` is the shape being encouraged, and a one-line
    # `exec` is better inline than in a file of its own.
    #
    # `pass_filenames = false`: the checker walks nixos/ itself, so a block that
    # moves between files is still counted.
    "check-nix-inline-shell" = {
      enable = true;
      entry = "./cicd/check_nix_inline_shell.sh";
      files = "^(nixos/.*\\.nix$|cicd/check_nix_inline_shell\\.(py|sh)$)";
      pass_filenames = false;
    };

    # `hostnames.ingress` in charts/values.yaml against the hosts the chart's
    # Ingress rules render. The list is what the TLS certificate is built from
    # and a Helm template cannot enumerate its siblings' output, so a service
    # added without an entry here gets an ingress nothing can verify.
    #
    # `pass_filenames = false`: the script checks the chart as a whole and
    # rejects arguments it does not know.
    #
    # The checker itself and vars.sh are in the pattern alongside the chart:
    # both participate in the invariant -- vars.sh reads the same list to write
    # /etc/hosts -- so a regression in either would otherwise land unchecked.
    #
    # The traefik chart and its values are in it too: the script also renders
    # that chart with its dashboard off, the way up.sh deploys it when the
    # requirement is on, and fails if it still routes anything -- a route from
    # it is one certificate.requireClientCert cannot reach.
    "check-chart-hostnames" = {
      enable = true;
      entry = "./cicd/check_chart_hostnames.sh";
      files = "^(charts/|cicd/check_chart_hostnames\\.sh$|vars\\.sh$|traefik/(values\\.yaml|traefik-.*\\.tgz)$)";
      pass_filenames = false;
    };

    # No deployment serves Loom in cleartext: every Ingress is on `websecure`
    # alone and port 80 carries the global http-to-https redirect and nothing
    # else. Neither half is visible in the file being edited -- an ingress
    # annotation added to one component, or globalHttpRedirect switched off,
    # reads as a local change and is a cluster-wide one.
    #
    # The same script covers the inverse for the one layer that is allowed
    # cleartext: charts/values-development-http.yaml has to name every component
    # carrying an ingress, and nothing about adding one to values.yaml points at
    # it. A component missed there stays on `websecure` in the development
    # profile and 404s over http for no visible reason.
    #
    # Renders the chart and reads the annotation each Ingress ends up with,
    # rather than comparing key sets: rabbit's path is a level deeper than the
    # rest, so a textual comparison has to special-case it.
    #
    # `traefik/` is in the pattern because the dashboard route is declared
    # there, outside the chart this renders, and is read straight out of its
    # values.
    #
    # `pass_filenames = false`: the script checks the chart as a whole and
    # rejects arguments it does not know.
    "check-https-only" = {
      enable = true;
      entry = "./cicd/check_https_only.sh";
      files = "^(charts/|traefik/values\\.yaml$|cicd/check_https_only\\.sh$)";
      pass_filenames = false;
    };

    # Nothing committed carries a marker -- a token placed to be recognised
    # later rather than to serve the code. A marker is invisible by
    # construction: it is a plausible-looking comment or an identifier that
    # reads as a word, so review is exactly what does not catch it.
    #
    # Two shapes are mechanical and this is all it claims to cover: a comment
    # whose whole body is one bare lowercase word, and invisible or confusable
    # characters. The checker's own header says what it cannot see.
    #
    # `always_run` with `pass_filenames = false`: the check is tree-wide. A
    # marker that moves from one file to another is the same marker, and a run
    # scoped to the staged files would call that move a clean change. It reads
    # tracked files through git grep and takes no arguments.
    "check-markers" = {
      enable = true;
      entry = "./cicd/check_markers.sh";
      always_run = true;
      pass_filenames = false;
    };

    # vars.sh names the tag cicd/skaffold publishes a third-party component
    # under, and the component's Dockerfiles pin what that image actually
    # contains. The build arg skaffold passes is IMAGE_VERSION and reaches
    # neither, so renovate rewrites the Dockerfile ARG and its digest together
    # and leaves vars.sh behind -- an image whose tag names a version it does
    # not carry. Under traefik chart 42.x that is a refused render rather than a
    # mislabel, because the chart derives proxyVersion from image.tag.
    "check-image-versions" = {
      enable = true;
      entry = "./cicd/check_image_versions.sh";
      files = "^(vars\\.sh$|[^/]+/Dockerfile[^/]*$|cicd/check_image_versions\\.sh$)";
      pass_filenames = false;
    };

    # ollama/Dockerfile.models hardcodes the models the production image bakes,
    # and charts/values.yaml names the ones Loom asks for. Nothing structural
    # holds the two together, and a drift is invisible until an air-gapped box
    # is in front of somebody with a console pane that cannot answer. vars.sh's
    # LOOM_CHAT_MODEL reads the chart precisely so there is no second literal;
    # this is what keeps the Dockerfile from being one.
    "check-ollama-models" = {
      enable = true;
      entry = "./cicd/check_ollama_models.sh";
      # `ollama_wrapper.py` and the deployment template too: the script also
      # holds HOST_RESERVE_BYTES to vars.sh's LOOM_MIN_MEMORY, and the
      # Dockerfile's COPY destination to the initContainer's `--source`.
      files = "^(charts/values\\.yaml$|charts/templates/ollama/_deployment\\.yaml$|ollama/Dockerfile\\.models$|ollama/ollama_wrapper\\.py$|cicd/check_ollama_models\\.sh$|vars\\.sh$)";
      pass_filenames = false;
    };

    # The Ollama image's entrypoint wrapper decides OLLAMA_NUM_PARALLEL from the
    # GPU it finds, which is arithmetic no type can check. The suite is stdlib
    # only and runs in well under a second, so it rides the hook set -- and so
    # `devenv test` -- rather than earning a CI job of its own.
    #
    # `pass_filenames = false`: pytest gets the directory, because a change to
    # ollama_wrapper.py has to run every test rather than none of them.
    #
    # Spelled out rather than calling the `ollama-test` script: devenv's scripts
    # are not on PATH for a `git commit` run outside `devenv shell`, while the
    # virtualenv's `python` is -- which is the same assumption every hook above
    # makes about `isort`, `black` and the rest.
    #
    # Run from the repository root (`--subdir .`) so that pytest.ini applies;
    # the wrapper is what resolves that root in the tree the hook ran in.
    "ollama-test" = {
      enable = true;
      entry = createToolWrapper "python" "." [
        "-m"
        "pytest"
        "ollama/tests"
      ];
      files = "^ollama/.*\\.py$";
      types = [ "python" ];
      pass_filenames = false;
    };

    # The Tika image's scratch reaper deletes by default, so what holds it back is
    # an entry's age and whether a process is using it -- neither of which a type
    # can check, and both of which are invisible in a healthy deployment until
    # /tmp fills. Rides the hook set for the same reasons as ollama-test above:
    # stdlib only, well under a second, and pytest gets the directory because a
    # change to tmp_reaper.py has to run every test rather than none of them.
    "tika-test" = {
      enable = true;
      entry = createToolWrapper "python" "." [
        "-m"
        "pytest"
        "tika-server/tests"
      ];
      files = "^tika-server/.*\\.py$";
      types = [ "python" ];
      pass_filenames = false;
    };

    markdownlint = {
      enable = true;
      settings.configuration = {
        MD013 = {
          line_length = 200;
          tables = false;
        };
      };
    };

    yamllint = {
      enable = true;
      excludes = [
        "pnpm-lock.yaml"
        "charts/templates/"
        "charts/charts/"
      ];
      settings = {
        strict = true;
        configData = "{ extends: default, rules: { document-start: disable, line-length: {max: 165} } }";
      };
    };

    check-json.enable = true;

    renovate-config-validator = {
      enable = true;
      files = "renovate\\.json$";
      entry = "renovate-config-validator";
    };

    check-toml.enable = true;

    "check-values-local-overrides" = {
      enable = true;
      entry = "./cicd/check_values_local_overrides.sh";
      # `appliance` too: it is tracked, committed empty, part of skaffold's default
      # valuesFiles and written with real content by nixos/repo.nix -- and unlike
      # the other three it is deliberately *not* skip-worktree'd, so without this
      # it would be the one override layer that is neither ignored nor checked,
      # and box-specific values staged from a seeded checkout would commit
      # silently.
      files = "charts/values-(overwrites|user|up-flags|appliance)\\.yaml$";
      types = [ "file" ];
    };

    # trufflehog disable for now;
    # we do get "files were modified by this hook"
    # when there are changes and we run: git commit -a
    # trufflehog.enable = true;
    ripsecrets.enable = true;

    typos = {
      enable = true;
      excludes = [
        "backend/api/static/swagger-ui.css"
        "backend/api/static/redoc.standalone.js"
        "backend/api/static/swagger-ui-bundle.js"
        "THIRD-PARTY.md"
        "Frontend/public/THIRD-PARTY.md"
        "sbom/.*\\.cdx\\.json"
        "Redis/redis.conf"
        ".test_durations"
        ".*/assets/.*"
        ".*/\\.gitignore"
      ];
      exclude_types = [
        "svg"
      ];
    };
  }
  // pythonHooks
  // rootPoetryHooks
  // jsHooks
  // helmHooks;

  dotenv = {
    enable = true;
    disableHint = true;
  };

  enterShell = ''
    init(){
      (
        set -euo pipefail
        cd '${config.devenv.root}'

        # pull lfs artifacts: required for gitlab cicd pipelines
        #
        # --skip-repo: prek owns core.hooksPath and writes a single hook per
        # type, so git-lfs's own hooks have nowhere to go. The pre-push one is
        # the half that matters, and the push-lfs-objects hook above stands in
        # for it.
        git lfs install --skip-repo
        git lfs pull

        # Local-override values files: values-overwrites.yaml and values-user.yaml
        # are edited by hand, values-up-flags.yaml is generated by up.sh. None of
        # them may ever be committed.
        #
        # charts/values-appliance.yaml is deliberately not here: nothing on a
        # developer machine writes it, and on a box it is written into the seeded
        # checkout rather than into this one.
        local_override_values=(
          charts/values-overwrites.yaml
          charts/values-user.yaml
          charts/values-up-flags.yaml
        )
        if [ "${builtins.toJSON config.env.cicd}" = true ]; then
          # Drop the skip-worktree bit and restore the committed content. Runner
          # build directories are reused across jobs and git refuses to update
          # skip-worktree files on checkout, so generated content (up.sh appends
          # the whole trusted CA bundle to values-up-flags.yaml) would otherwise
          # survive into later jobs and fail the check-values-local-overrides and
          # typos hooks.
          git \
            update-index \
              --no-skip-worktree \
              "''${local_override_values[@]}"
          git \
            checkout \
              -- \
              "''${local_override_values[@]}"
        else
          # Ignore local changes so that each developer can customize them
          # without polluting git status.
          git \
            update-index \
              --skip-worktree \
              "''${local_override_values[@]}"
        fi

        # is interactive shell?
        if tty -s; then
          # print help
          devenv-help
        fi

        echo "CI/CD mode: ${builtins.toJSON config.env.cicd}"
      )
    }
    if ! init; then
      echo "[!] Failed initializing shell!"
      exit 1
    fi

    # use dependency proxy
    CI_DEPENDENCY_PROXY_SERVER="''${CI_DEPENDENCY_PROXY_SERVER:-gitlab.com}"
    if docker-login-noninteractive "''${CI_DEPENDENCY_PROXY_SERVER}" &>/dev/null; then
      CI_DEPENDENCY_PROXY_DIRECT_GROUP_IMAGE_PREFIX="''${CI_DEPENDENCY_PROXY_SERVER}/swiss-armed-forces/cyber-command/cea/dependency_proxy/containers"
      export CI_DEPENDENCY_PROXY_DIRECT_GROUP_IMAGE_PREFIX
      echo "Using docker image dependency proxy: ''${CI_DEPENDENCY_PROXY_DIRECT_GROUP_IMAGE_PREFIX}"
    else
      echo "WARNING: Could not login to dependency proxy at ''${CI_DEPENDENCY_PROXY_SERVER}. You may face Docker Hub rate limit issues when pulling images"
    fi

  '';

  scripts.devenv-help = {
    description = "Print this help";
    exec = ''
      set -euo pipefail
      cd '${config.devenv.root}'

      echo
      echo "Helper scripts provided by the devenv:"
      echo
      sed -e 's| |XXXXXX|g' -e 's|=| |' <<EOF | column -t | sed -e 's|^|- |' -e 's|XXXXXX| |g'
      ${lib.generators.toKeyValue { } (lib.mapAttrs (name: value: value.description) config.scripts)}
      EOF
      echo
    '';
  };

  scripts.up = {
    description = "Start the application";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'

        ./up.sh "''${@}"
      )
    '';
  };

  scripts.setup-ai-home = {
    description = "Give an AI assistant an account of its own for this repository";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'

        ./cicd/setup_ai_home.sh \
          --ai-home ${lib.escapeShellArg aiHomeDir} \
          "''${@}"
      )
    '';
  };

  scripts.down = {
    description = "Stop the application";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'

        ./up.sh --down "''${@}"
      )
    '';
  };

  scripts.build = {
    description = "Build the application";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'

        ./cicd/build.sh "''${@}"
      )
    '';
  };

  scripts.build-helm = {
    description = "Build the helm chart and push it to package registry";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'

        ./cicd/build_helm.sh "''${@}"
      )
    '';
  };

  scripts.generate-openapi-schema = {
    description = "Print the openapi-schema.json";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'

        ./cicd/generate_openapi_schema.py \
          "''${@}"
      )
    '';
  };

  scripts.frontend-test = {
    description = "Test the frontend";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}/Frontend'

        pnpm test run \
          "''${@}"
      )
    '';
  };

  scripts.frontend-build = {
    description = "Build the frontend";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}/Frontend'

        pnpm run build \
          "''${@}"
      )
    '';
  };

  scripts.frontend-dev-demo = {
    description = "Start the frontend dev server in demo mode with live reloading (no stack required)";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}/Frontend'

        pnpm run dev:demo --port 5173 \
          "''${@}"
      )
    '';
  };

  scripts.build-demo-pages = {
    description = "Build the frontend demo for GitLab Pages";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'

        ./cicd/build_demo_pages.sh \
          "''${@}"
      )
    '';
  };

  scripts.generate-demo-previews = {
    description = "Capture demo preview assets from a running Loom stack";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'

        python ./cicd/generate_demo_previews.py \
          "''${@}"
      )
    '';
  };

  scripts.frontend-audit = {
    description = "Audit the frontend";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}/Frontend'

        pnpm audit \
          "''${@}"
      )
    '';
  };

  scripts.backend-test = {
    description = "Test the backend";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}/backend'

        python -m pytest \
          --cov=. \
          --cov-config=.coveragerc \
          --cov-report=term \
          --cov-report=xml \
            "''${@}"
      )
    '';
  };

  scripts.ollama-test = {
    description = "Test the Ollama container image's entrypoint wrapper";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'

        # Its own script rather than a line in backend-test (which cds into
        # backend/ and so can never reach this) or in appliance-pytest (which is
        # the appliance's suites, and shares one pytest session with them).
        #
        # No PYTHONPATH: the top-level pyproject.toml path-depends on ollama/, so
        # devenv's virtualenv already imports ollama_wrapper by name. Run from the
        # repository root so that pytest.ini applies.
        python -m pytest ollama/tests "''${@}"
      )
    '';
  };

  scripts.tika-test = {
    description = "Test the Tika container image's scratch reaper";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'

        # As ollama-test: its own script, and no PYTHONPATH, because the top-level
        # pyproject.toml path-depends on tika-server/ and the devenv's virtualenv
        # already imports tmp_reaper by name. Run from the repository root so that
        # pytest.ini applies.
        python -m pytest tika-server/tests "''${@}"
      )
    '';
  };

  scripts.aitools-test = {
    description = "Test the aitools CLI and the cicd scripts beside it";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}/cicd'

        if [[ ''$# -gt 0 ]]; then
          python -m pytest "''${@}"
        else
          python -m pytest aitools/tests/ tests/
        fi
      )
    '';
  };

  scripts.poetry-lock = {
    description = "Regenerate all poetry lockfiles";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'

        ./cicd/update-poetry-lock.sh \
          "''${@}"
      )
    '';
  };

  scripts.wipe-data = {
    description = "Wipe all data stored in loom";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'

        poetry run \
          integrationtest/utils/wipe_data.py \
          "''${@}"
      )
    '';
  };

  scripts.kubernetes-image-backup-restore = {
    description = "Backup/Restore kubernetes images";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'

        ./cicd/docker_image_backup_restore.py \
          --minikube \
          "''${@}"
      )
    '';
  };

  scripts.kubernetes-pause = {
    description = "Pause kubernetes cluster";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'

        ./cicd/kubernetes_pause.sh \
          "''${@}"
      )
    '';
  };

  scripts.kubernetes-stop = {
    description = "Stop kubernetes cluster";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'

        ./cicd/kubernetes_stop.sh \
          "''${@}"
      )
    '';
  };

  scripts.kubernetes-delete = {
    description = "Delete kubernetes cluster";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'

        ./cicd/kubernetes_delete.sh \
          "''${@}"
      )
    '';
  };

  scripts.kubernetes-delete-namespace = {
    description = "Delete namespace in kubernetes";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'

        ./cicd/kubernetes_delete_namespace.sh \
          "''${@}"
      )
    '';
  };

  scripts.kubernetes-prune = {
    description = "Remove unused data in kubernetes";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'

        ./cicd/kubernetes_prune.sh \
          "''${@}"
      )
    '';
  };

  scripts.kubernetes-fetch-all-pod-logs = {
    description = "Fetch all logs from all pods and write them to logs/";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'

        ./cicd/fetch_all_pod_logs.sh \
          "''${@}"
      )
    '';
  };

  scripts.docker-minikube = {
    description = "Docker cli wrapper communicating to the minikube docker daemon";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'

        MINIKUBE_EVAL=$(minikube -p minikube docker-env)
        eval "''${MINIKUBE_EVAL}"

        docker \
          "''${@}"
      )
    '';
  };

  scripts.docker-minikube-dive = {
    description = "Inspect docker images in minikube images layer by layer";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'

        MINIKUBE_EVAL=$(minikube -p minikube docker-env)
        eval "''${MINIKUBE_EVAL}"

        dive \
          "''${@}"
      )
    '';
  };

  scripts.docker-login-noninteractive = {
    description = "Calling docker login without user interaction";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'

        ./cicd/docker_login_noninteractive.sh \
          "''${@}"
      )
    '';
  };

  scripts.docker-image-backup-restore = {
    description = "Backup/Restore docker images";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'

        ./cicd/docker_image_backup_restore.py \
          "''${@}"
      )
    '';
  };

  scripts.docker-container-stop = {
    description = "Stop all docker containers";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'

        ./cicd/docker_container_stop.sh \
          "''${@}"
      )
    '';
  };

  scripts.docker-prune-stale-tags = {
    description = "Remove docker image tags that differ from the latest tag of the same repository";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'

        ./cicd/docker_prune_stale_tags.py \
          "''${@}"
      )
    '';
  };

  scripts.build-appliance-image = {
    description = "Build and optionally flash a Loom appliance USB installer image";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'

        # Hand the pinned sources to the build so nixos/ needs no flake and
        # devenv.lock stays the only pin in this repository. Passed ahead of
        # "$@" so an explicit --nixpkgs or --nixos-hardware still wins.
        ./cicd/build_appliance_image.sh \
          --nixpkgs '${inputs.nixpkgs-stable}' \
          --nixos-hardware '${inputs.nixos-hardware}' \
          "''${@}"
      )
    '';
  };

  scripts.appliance-test = {
    description = "Run the NixOS appliance VM tests";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'

        # As build-appliance-image: the pinned sources go in ahead of "$@", so
        # an explicit --nixpkgs or --nixos-hardware still wins.
        ./cicd/run_appliance_tests.sh \
          --nixpkgs '${inputs.nixpkgs-stable}' \
          --nixos-hardware '${inputs.nixos-hardware}' \
          "''${@}"
      )
    '';
  };

  scripts.appliance-vm = {
    description = "Boot a Loom appliance in a VM, for testing by hand";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'

        # As appliance-test, plus the UEFI firmware the installer rig boots.
        # `OVMF.fd` is the split CODE/VARS pair -- the script copies the vars
        # half into its state directory so the firmware can keep the boot entry
        # the installer writes. On aarch64 the same attribute produces AAVMF,
        # which is why the script probes for both names rather than being told.
        ./cicd/run_appliance_vm.sh \
          --nixpkgs '${inputs.nixpkgs-stable}' \
          --nixos-hardware '${inputs.nixos-hardware}' \
          --firmware '${pkgs.OVMF.fd}/FV' \
          "''${@}"
      )
    '';
  };

  scripts.appliance-pytest = {
    description = "Run the appliance's own pytest suites (nixos/*/tests)";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'

        # No PYTHONPATH: the top-level pyproject.toml path-depends on every
        # appliance package, so devenv's virtualenv already imports them by name.
        # Run from the repository root so that pytest.ini applies -- above all
        # `--basetemp=.pytest_tmp`, which is what keeps the scratch out of RAM.
        # One invocation, so the suites in `appliancePytestPaths` share a
        # session. Their module basenames are unique across all of them for that
        # reason -- however many there come to be: pytest imports them into one
        # namespace, so a second `test_devices.py` anywhere in that list collides
        # with the first.
        python -m pytest ${lib.concatStringsSep " " appliancePytestPaths} "''${@}"
      )
    '';
  };

  scripts.appliance-eval = {
    description = "Instantiate the appliance image for every platform, building nothing";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'

        # As appliance-test, and for the same reason.
        ./cicd/appliance_eval.sh \
          --nixpkgs '${inputs.nixpkgs-stable}' \
          --nixos-hardware '${inputs.nixos-hardware}' \
          "''${@}"
      )
    '';
  };

  scripts.appliance-check = {
    description = "Run the appliance checks that boot nothing: pytest, then evaluation";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'

        # Both, whatever the first one does: a failing test suite and a module that
        # no longer evaluates are different mistakes, and a run that stopped at the
        # first would hide the second until the next pipeline.
        failed=()

        appliance-pytest || failed+=(pytest)
        appliance-eval "''${@}" || failed+=(eval)

        if [ "''${#failed[@]}" -gt 0 ]; then
          echo >&2 "[!] appliance checks failed: ''${failed[*]}"
          exit 1
        fi
        echo "[*] appliance checks passed: pytest, eval"
      )
    '';
  };

  scripts.loom-platform-info = {
    description = "Report this box's hardware, and how it compares with its Loom platform";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'

        # No pinned inputs to hand over: this one is plain bash on purpose, so
        # that it also runs on a box that is not running Loom yet -- a Spark on
        # DGX OS, an EVO-X2 on whatever it shipped with. It lives beside the
        # appliance rather than in cicd/ because that box is where it belongs;
        # nixos/box.nix wraps the very same file, where it also knows what was
        # declared.
        ./nixos/scripts/platform_info.sh \
          "''${@}"
      )
    '';
  };

  scripts.build-ingest-test-stick = {
    description = "Prepare a USB stick as a USB-ingest test fixture, one filesystem per partition";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'

        # Every mkfs the table needs, handed over as one environment rather than
        # taken from the host's PATH -- the whole point of the stick is that two
        # people building one get the same 26 filesystems. Passed ahead of "$@"
        # so an explicit --tools still wins.
        #
        # udevadm is deliberately NOT in here: it talks to the running system's
        # udevd, so it has to be that system's binary rather than a pinned one.
        ./nixos/scripts/make_ingest_test_stick.sh \
          --tools '${
            pkgs.buildEnv {
              name = "ingest-stick-tools";
              paths = with pkgs; [
                # Partitioning, probing and the payload copy.
                gptfdisk
                util-linux
                coreutils
                findutils
                gnused
                gnugrep
                rsync
                # The KNOWN filesystems, in filesystems.py's order.
                dosfstools
                exfatprogs
                ntfs3g
                e2fsprogs
                xfsprogs
                btrfs-progs
                f2fs-tools
                hfsutils
                hfsprogs
                xorriso
                udftools
                apfsprogs
                # Tier 3, and the refusal signatures that have a real tool.
                squashfsTools
                erofs-utils
                lvm2
                mdadm
                cryptsetup
              ];
              pathsToLink = [
                "/bin"
                "/sbin"
              ];
              ignoreCollisions = true;
            }
          }' \
          "''${@}"
      )
    '';
  };

  scripts.nix-dind = {
    description = "Build nix-dind image";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'

        ./cicd/nix-dind.sh \
          "''${@}"
      )
    '';
  };

  scripts.lint = {
    description = "Run linting and formatting hooks on all files";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'

        prek run "''${@:---all-files}"
      )
    '';
  };

  scripts.generate-frontend-api = {
    description = "Generate frontend api typescript files";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'

        ./cicd/generate_frontend_api.sh \
          "''${@}"
      )
    '';
  };

  scripts.generate-python-api = {
    description = "Generate the python api client in backend/generated/client";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'

        ./cicd/generate_python_api.sh \
          "''${@}"
      )
    '';
  };

  scripts.generate-third-party = {
    description = "Generate THIRD-PARTY.md, its Frontend copy, THIRD-PARTY.lock and sbom/";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'

        ./cicd/generate_third_party.py \
          "''${@}"
      )
    '';
  };

  scripts.generate-frontend-static = {
    description = "Generate static assets for Frontend";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'

        ./cicd/generate_frontend_static.sh \
          "''${@}"
      )
    '';
  };

  scripts.git-file-changed = {
    description = "Test if a git file was changed";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'

        ./cicd/git_file_changed.py \
          "''${@}"
      )
    '';
  };

  scripts.git-delete-merged-branches = {
    description = "Delete all merged branches";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'

        ./cicd/git_delete_merged_branches.py \
          "''${@}"
      )
    '';
  };

  scripts.git-cleanup-worktrees = {
    description = "Remove worktrees whose merge request is finished";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'

        ./cicd/git_cleanup_worktrees.py \
          "''${@}"
      )
    '';
  };

  scripts.aitools = {
    description = "Loom AI developer tools (mr-review, mr-watch, mr-update, mr-fix, ...)";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'
        poetry run python -m cicd.aitools "''${@}"
      )
    '';
  };

  scripts.run-integrationtest = {
    description = "Run integrationtest";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'

        ./cicd/run_integrationtest.sh \
          "''${@}"
      )
    '';
  };

  scripts.run-bats-integrationtest = {
    description = "Run BATS integration tests. Extra args are forwarded to bats (e.g. --verbose-run, --print-output-on-failure).";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'
        bats "$@" integrationtest/bats/
      )
    '';
  };

  scripts.cicd-mode-enter = {
    description = "Enter devenv CI/CD mode";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'

        cp "${builtins.toString cicd-config}" devenv.local.nix
      )
    '';
  };

  scripts.cicd-mode-leave = {
    description = "Leave devenv CI/CD mode";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'

        rm \
          --force \
          devenv.local.nix
      )
    '';
  };

  scripts.install-runner = {
    description = "Installing a new CI/CD runner on this system";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'

        ./cicd/install_runner.sh \
          "''${@}"
      )
    '';
  };

  scripts.chrome-loom-wrapped = {
    description = "Start a wrapped chrome version";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'

        ./cicd/chrome_wrapped.sh \
          "''${@}"
      )
    '';
  };

  scripts.update-keda = {
    description = "Update the keda helm charts in this repo";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'

        ./keda/update.sh \
          "''${@}"
      )
    '';
  };

  scripts.update-traefik = {
    description = "Update the traefik helm charts in this repo";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'

        ./traefik/update.sh \
          "''${@}"
      )
    '';
  };

  scripts.generate-client-certificate = {
    description = "Generate client certificates";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'

        ./cicd/generate_client_certificate.sh \
          "''${@}"
      )
    '';
  };

  scripts.sync-devenv-renovate = {
    description = "Sync devenv.yaml renovate tracking comments with current devenv.lock revisions";
    exec = ''
      (
        set -euo pipefail
        cd '${config.devenv.root}'

        ./cicd/sync_devenv_renovate.sh
      )
    '';
  };

  # See full reference at https://devenv.sh/reference/options/
}
