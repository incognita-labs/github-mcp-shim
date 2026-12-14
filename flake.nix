{
  description = "GitHub App MCP shim";

  inputs = {
    devshell = {
      url = "github:numtide/devshell";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    nixpkgs.url = "nixpkgs";
    treefmt-nix = {
      url = "github:numtide/treefmt-nix";
      inputs.nixpkgs.follows = "nixpkgs";
    };
  };

  outputs =
    {
      devshell,
      nixpkgs,
      treefmt-nix,
      ...
    }@inputs:
    let
      projectName = "github-mcp-shim";
      packageDir = "github_mcp_shim";
      supportedSystems = [
        "x86_64-linux"
        "aarch64-linux"
        "x86_64-darwin"
        "aarch64-darwin"
      ];
      forAllSystems = f: nixpkgs.lib.genAttrs supportedSystems (system: f system);
      mkPkgs =
        system:
        import nixpkgs {
          inherit system;
          config.allowUnfree = true;
          overlays = [
            devshell.overlays.default
          ];
        };
      mkTreefmt =
        pkgs:
        treefmt-nix.lib.evalModule pkgs {
          projectRootFile = "flake.nix";
          programs = {
            nixfmt.enable = true;
            prettier.enable = true;
          };
          settings.formatter.python = {
            command = "${pkgs.bash}/bin/bash";
            options = [
              "-euc"
              ''
                ${pkgs.ruff}/bin/ruff check --select I --fix -q "$@" && ${pkgs.ruff}/bin/ruff format -q "$@"
              ''
              "--"
            ];
            includes = [ "*.py" ];
            excludes = [ "*/typings/*" ];
          };
        };
      mkPackage =
        pkgs:
        pkgs.python313Packages.buildPythonApplication {
          pname = projectName;
          version = "0.3.0";
          pyproject = true;
          src = inputs.self;

          build-system = with pkgs.python313Packages; [
            hatchling
          ];

          dependencies = with pkgs.python313Packages; [
            cryptography
            httpx
            pyjwt
          ];

          nativeCheckInputs = with pkgs.python313Packages; [
            pytestCheckHook
          ];

          pythonImportsCheck = [ packageDir ];

          meta = {
            description = "A stdio-to-http shim for using GitHub Apps with the GitHub MCP server";
            mainProgram = projectName;
          };
        };
    in
    {
      overlays = {
        default = final: _prev: {
          github-mcp-shim = mkPackage final;
        };
        github-mcp-shim = inputs.self.overlays.default;
      };

      packages = forAllSystems (
        system:
        let
          pkgs = mkPkgs system;
          pkg = mkPackage pkgs;
        in
        {
          default = pkg;
          github-mcp-shim = pkg;
        }
      );

      apps = forAllSystems (
        system:
        let
          pkg = inputs.self.packages.${system}.default;
        in
        {
          default = {
            type = "app";
            program = "${pkg}/bin/${projectName}";
            meta = pkg.meta;
          };
        }
      );

      formatter = forAllSystems (system: (mkTreefmt (mkPkgs system)).config.build.wrapper);

      checks = forAllSystems (
        system:
        let
          pkgs = mkPkgs system;
        in
        {
          formatting = (mkTreefmt pkgs).config.build.check inputs.self;
          package = inputs.self.packages.${system}.default;
        }
      );

      devShells = forAllSystems (
        system:
        let
          pkgs = mkPkgs system;
          lib = pkgs.lib;
        in
        {
          default = pkgs.devshell.mkShell {
            name = "${projectName}-dev";
            motd = "{32}${projectName} activated{reset}\n$(type -p menu &>/dev/null && menu)\n";

            env = with pkgs; [
              {
                name = "XDG_STATE_HOME";
                eval = "$PRJ_ROOT/.state";
              }
              {
                name = "DATA_HOME";
                eval = "$PRJ_ROOT/.data";
              }
              {
                name = "XDG_CACHE_HOME";
                eval = "$PRJ_ROOT/.cache";
              }
              {
                name = "ANSIBLE_HOME";
                eval = "$XDG_CACHE_HOME/ansible";
              }
              {
                name = "ANSIBLE_LOCAL_TMP";
                eval = "$ANSIBLE_HOME/tmp";
              }
              {
                name = "CODEX_HOME";
                eval = "$XDG_STATE_HOME/codex";
              }
              {
                name = "CLAUDE_CONFIG_DIR";
                eval = "$XDG_STATE_HOME/claude";
              }
              {
                name = "LD_LIBRARY_PATH";
                value = lib.makeLibraryPath [
                  file
                  stdenv.cc.cc.lib
                ];
              }
              {
                name = "NPM_CONFIG_CACHE";
                eval = "$XDG_CACHE_HOME/npm";
              }
              {
                name = "PRE_COMMIT_HOME";
                eval = "$XDG_CACHE_HOME/pre-commit";
              }
            ];

            packages = with pkgs; [
              (python313.withPackages (
                pypkgs: with pypkgs; [
                  cryptography
                  httpx
                  isort
                  pip
                  pyjwt
                  pytest
                ]
              ))
              bubblewrap
              claude-code
              codex
              nodejs_latest
              poetry
              pre-commit
              process-compose
              pyright
              typescript
              ruff
            ];

            commands = [
              {
                name = "sandbox-claude";
                command = ''
                  bwrap=${lib.getExe pkgs.bubblewrap}
                  GIT_SSH_COMMAND='ssh -F /dev/null -o IdentitiesOnly=yes -i ~/.ssh/id_ed25519' \
                  $bwrap --bind / / \
                  --remount-ro / \
                  --ro-bind /nix /nix \
                  --bind "$(pwd)" "$(pwd)" \
                  --chdir "$(pwd)" \
                  --proc /proc \
                  --dev /dev \
                  --tmpfs /tmp \
                  -- \
                  ${lib.getExe pkgs.claude-code} --dangerously-skip-permissions'';
              }

              {
                name = "install-hooks";
                command = ''
                  pushd $PRJ_ROOT
                  if [[ -f ".pre-commit-config.yaml" ]]; then
                    ${lib.getExe pkgs.pre-commit} install --overwrite --install-hooks
                  fi
                  popd
                '';
                help = "install or update pre-commit hooks";
              }

              {
                name = "format";
                command = ''
                  pushd $PRJ_ROOT
                  ${lib.getExe pkgs.ruff} check --select I --fix -q ${packageDir}/ tests/
                  ${lib.getExe pkgs.ruff} format -q ${packageDir}/ tests/
                  popd
                '';
                help = "apply ruff formatting and import sorting";
              }

              {
                name = "check";
                command = ''
                  ruff=${lib.getExe pkgs.ruff}
                  pyright=${lib.getExe pkgs.pyright}
                  pushd $PRJ_ROOT
                  echo "${packageDir}"
                  $ruff check ${packageDir}/ tests/
                  $pyright ${packageDir}/ tests/
                  pytest
                  popd
                '';
                help = "run ruff linter, pyright type checker, and pytest";
              }

              {
                name = "up";
                command = ''
                  pushd $PRJ_ROOT
                  ${lib.getExe pkgs.process-compose} up
                  popd
                '';
                help = "bring up services stack";
              }
            ];
          };
        }
      );
    };
}
