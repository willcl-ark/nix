{ lib, pkgs, ... }:
let
  defaultPackage = pkgs.callPackage ../../../pkgs/ralph-service {
    ralph = pkgs.callPackage ../../../pkgs/ralph { };
  };
in
{
  options.services.ralph = {
    enable = lib.mkEnableOption "ralph pull request reviewer";

    repositories = lib.mkOption {
      default = { };
      description = "Repositories handled by the shared coordinator. Keys are stable repository IDs.";
      type = lib.types.attrsOf (
        lib.types.submodule {
          options = {
            enable = lib.mkOption {
              type = lib.types.bool;
              default = true;
              description = "Accept and process work for this repository.";
            };
            strategy = lib.mkOption {
              type = lib.types.enum [
                "core"
                "gui"
              ];
              default = "core";
              description = "Review strategy, independent of default/high compute settings.";
            };
            provider = lib.mkOption {
              type = lib.types.enum [
                "forgejo"
                "github"
              ];
              default = "forgejo";
              description = "Source forge protocol for webhooks and PR metadata reads.";
            };
            submodules = lib.mkOption {
              type = lib.types.attrsOf lib.types.str;
              default = { };
              description = "Allowed submodule paths mapped to trusted Git remotes; disabled by default.";
            };
            workers = lib.mkOption {
              type = lib.types.ints.positive;
              default = 1;
              description = "Concurrent review limit within the shared worker pool.";
            };
            writeVerifierEnvironment = lib.mkOption {
              type = lib.types.nullOr lib.types.package;
              default = null;
              description = "Repository-specific isolated experiment launcher; defaults to the global environment.";
            };
            engine = lib.mkOption {
              type = lib.types.str;
              default = "current";
              description = "Trusted local Ralph engine module to run. The default selects the current review pipeline.";
            };

            engineConfig = lib.mkOption {
              type = lib.types.attrsOf lib.types.anything;
              default = { };
              description = ''
                JSON-serializable configuration object passed to the selected engine.
                For the current engine, this can pin resolved prompts and model settings.
              '';
            };

            origin = lib.mkOption {
              type = lib.types.str;
              description = "Git remote URL used to fetch base branches and pull request heads.";
            };

            repository = lib.mkOption {
              type = lib.types.str;
              example = "owner/repo";
              description = "Forgejo repository full name accepted from webhook payloads.";
            };

            forgejoApi = lib.mkOption {
              type = lib.types.str;
              example = "https://git.example.org/api/v1/repos/owner/repo";
              description = "Forgejo repository API URL.";
            };

            githubPublication = lib.mkOption {
              type = lib.types.enum [
                "off"
                "major-only"
                "full"
              ];
              default = "off";
              description = "Publication destinations: off posts only to Forgejo; major-only also posts verified Critical and Major findings to GitHub; full posts the full review summary only to GitHub.";
            };

            githubTokenFile = lib.mkOption {
              type = lib.types.nullOr lib.types.str;
              default = null;
              description = "Runtime GitHub token file for authenticated upstream reads and optional posting.";
            };

            githubRepository = lib.mkOption {
              type = lib.types.nullOr (lib.types.strMatching "[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+");
              default = null;
              description = "Upstream GitHub owner/repo. PR numbers must match the Forgejo mirror. Report and stats pages link here instead of the mirror.";
            };

            repositoryUrl = lib.mkOption {
              type = lib.types.nullOr lib.types.str;
              default = null;
              example = "https://git.example.org/owner/repo";
              description = "Expected repository HTML URL in webhook payloads. Unset derives it from forgejoApi.";
            };

            commentMarker = lib.mkOption {
              type = lib.types.nullOr lib.types.str;
              default = null;
              defaultText = lib.literalExpression "\"<!-- ralph:\${repo.repository} -->\"";
              description = "Hidden marker used to find and update ralph's existing comment.";
            };

            agentsDir = lib.mkOption {
              type = lib.types.nullOr lib.types.path;
              default = null;
              description = "Optional directory of review agent settings and prompts. Unset uses the core package defaults.";
            };

            routingMode = lib.mkOption {
              type = lib.types.enum [
                "enabled"
                "shadow"
                "full"
              ];
              default = "enabled";
              description = ''
                Select audits with conservative Luna routing, record routing decisions
                while running the full review in shadow mode, or always run the full
                review. All modes respect the review allowance.
              '';
            };

            webhookSecretFile = lib.mkOption {
              type = lib.types.str;
              description = "Path to a file containing the Forgejo webhook secret.";
            };

            forgejoTokenFile = lib.mkOption {
              type = lib.types.str;
              description = "Path to a file containing the Forgejo API token.";
            };

            botLogin = lib.mkOption {
              type = lib.types.str;
              description = "Forgejo account login that owns the review comment.";
            };
          };
        }
      );
    };

    package = lib.mkOption {
      type = lib.types.package;
      default = defaultPackage;
      defaultText = lib.literalExpression "pkgs.callPackage ../../../pkgs/ralph-service { ralph = pkgs.callPackage ../../../pkgs/ralph { }; }";
      description = "ralph-service companion package to run.";
    };

    writeVerifierEnvironment = lib.mkOption {
      type = lib.types.nullOr lib.types.package;
      default = null;
      description = ''
        Build environment launcher for isolated Major-finding experiments.
        The flake module defaults to the pinned Bix environment. A replacement
        must set up its build environment and execute the command arguments.
        Direct module imports can supply this package or use the service
        package's environment.
      '';
    };

    telegram = {
      enable = lib.mkEnableOption "Telegram review publication and monitoring";

      botTokenFile = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        description = "Runtime file containing the Telegram bot token. Keep the token out of the Nix store.";
      };

      chatId = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        example = "@ralph_reviews";
        description = "Telegram channel username prefixed with @, or numeric chat ID as a string.";
      };
    };

    postMortem = {
      enable = lib.mkEnableOption "weekly comparison of merged pull requests with saved reviews";

      repository = lib.mkOption {
        type = lib.types.str;
        default = "core";
        description = "Repository ID to compare.";
      };

      metadataDir = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        description = "github-metadata-backup pulls directory, mounted read-only for this service.";
      };

      weeklyTokens = lib.mkOption {
        type = lib.types.ints.positive;
        default = 500000;
        description = "Input and output tokens allowed in any seven days. Unfinished work waits for a later run.";
      };
    };

    workers = lib.mkOption {
      type = lib.types.ints.positive;
      default = 3;
      description = "Maximum concurrent PR reviews. Reviews of the same PR run serially.";
    };

    followupPromptFile = lib.mkOption {
      type = lib.types.nullOr lib.types.path;
      default = null;
      description = "Optional addressed-finding prompt override. Unset uses the companion package default.";
    };

    followupModel = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "Optional addressed-finding model override. Independent of the main review agents.";
    };

    subscriptionUsage = {
      enable = lib.mkEnableOption "Codex, Claude and, with agyPackage, Gemini subscription quota reporting";

      managementUrl = lib.mkOption {
        type = lib.types.str;
        default = "http://127.0.0.1:8317";
        description = "CLIProxyAPI v8 management server URL, without embedded credentials.";
      };

      managementKeyFile = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        description = ''
          Runtime file containing the separate CLIProxyAPI management key.
          Loaded only into the stats service through a systemd credential.
          Public reports contain sanitized quotas, never account identities or keys.
        '';
      };
    };

    listenAddress = lib.mkOption {
      type = lib.types.str;
      default = "127.0.0.1";
      description = "Address for the webhook and review badge HTTP server.";
    };

    port = lib.mkOption {
      type = lib.types.port;
      default = 8765;
      description = "Port for the webhook and review badge HTTP server.";
    };

    stateDir = lib.mkOption {
      type = lib.types.str;
      default = "/var/lib/ralph";
      description = "Private directory containing Git objects, durable jobs, review traces and the usage ledger.";
    };

    reportDir = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "Public directory for run archives and JSON records; human reports are in its reports subdirectory. Keep it separate from stateDir.";
    };

    reportBaseUrl = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "Public HTTP URL serving reportDir/reports. Used for Review report links.";
    };

    archiveBaseUrl = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "Public HTTP URL serving reportDir. Used for Run archive links.";
    };

    openaiKeyFile = lib.mkOption {
      type = lib.types.str;
      description = "Path to a file containing the OpenAI API key or the configured proxy's access key.";
    };

    openaiApiBase = lib.mkOption {
      type = lib.types.str;
      default = "https://api.openai.com/v1";
      example = "http://127.0.0.1:8317/v1";
      description = "OpenAI-compatible Responses API base URL for the current engine, including Claude adversarial review, and follow-up assessments.";
    };

    agyPackage = lib.mkOption {
      type = lib.types.nullOr lib.types.package;
      default = null;
      description = "Optional Antigravity CLI package (`agy`) used by `backend = \"agy\"` review stages.";
    };

    formal = {
      enable = lib.mkEnableOption "async 1-worker TLA+ formal verification pipeline";
      environment = lib.mkOption {
        type = lib.types.nullOr lib.types.package;
        default = null;
        description = "Pinned TLA+ and Bitcoin Core build shell package (ralph-formal-shell).";
      };
      formalMethodsRepo = lib.mkOption {
        type = lib.types.str;
        default = "https://github.com/sedited/bitcoin-core-formal-methods.git";
        description = "Git URL of the bitcoin-core-formal-methods repository.";
      };
      formalMethodsTokenFile = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        description = "Optional file containing a GitHub read token for private formal-methods repository access.";
      };
      repository = lib.mkOption {
        type = lib.types.str;
        default = "core";
        description = "Ralph repository ID eligible for automatic formal verification.";
      };
      pass1Model = lib.mkOption {
        type = lib.types.str;
        default = "gemini-4-neon-high";
        description = "agy model used for Pass 1 formal modeling and tlac verification.";
      };
      pass2Model = lib.mkOption {
        type = lib.types.str;
        default = "claude-opus-5-6";
        description = "Model used for Pass 2 hostile adversarial reachability audit.";
      };
      autoEnqueue = lib.mkOption {
        type = lib.types.bool;
        default = true;
        description = "Automatically queue newly completed eligible PR reviews matching models/*/scope.";
      };
      reportBaseUrl = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        example = "https://review.fish.foo/formal";
        description = "Public HTTP URL serving reportDir/formal.";
      };
      baselineCheck = {
        enable = lib.mkOption {
          type = lib.types.bool;
          default = true;
          description = "Run a periodic zero-LLM baseline compile and DoS manifest check against Core master.";
        };
        onCalendar = lib.mkOption {
          type = lib.types.str;
          default = "*-*-* 05:00:00 UTC";
          description = "systemd OnCalendar schedule for the baseline drift check.";
        };
      };
    };

    user = lib.mkOption {
      type = lib.types.str;
      default = "ralph";
      description = "System user running ralph.";
    };

    group = lib.mkOption {
      type = lib.types.str;
      default = "ralph";
      description = "System group running ralph.";
    };
  };
}
