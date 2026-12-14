{
  config,
  lib,
  pkgs,
  ...
}:
let
  inherit (import ./common.nix { inherit config lib pkgs; })
    cfg
    registryFile
    ;
in
{
  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion =
          !cfg.subscriptionUsage.enable
          || (
            cfg.subscriptionUsage.managementKeyFile != null
            && cfg.reportDir != null
            && cfg.reportBaseUrl != null
          );
        message = "services.ralph.subscriptionUsage requires a managementKeyFile and public report configuration.";
      }
      {
        assertion =
          !cfg.postMortem.enable
          || (cfg.postMortem.metadataDir != null && cfg.repositories ? ${cfg.postMortem.repository});
        message = "services.ralph.postMortem requires metadataDir and a configured repository.";
      }
    ];

    systemd.services.ralph-stats = lib.mkIf (cfg.reportDir != null && cfg.reportBaseUrl != null) {
      description = "Publish ralph review statistics";
      after = [ "ralph.service" ];
      requires = [ "ralph.service" ];
      serviceConfig = {
        Type = "oneshot";
        User = cfg.user;
        Group = cfg.group;
        ExecStart = "${cfg.package}/bin/ralph-stats ${
          lib.escapeShellArgs (
            [
              "--state-dir"
              cfg.stateDir
              "--report-dir"
              cfg.reportDir
              "--repositories"
              registryFile
              "--report-base-url"
              cfg.reportBaseUrl
              "--archive-base-url"
              cfg.archiveBaseUrl
            ]
            ++ lib.optionals cfg.subscriptionUsage.enable [
              "--proxy-management-url"
              cfg.subscriptionUsage.managementUrl
              "--proxy-management-key-file"
              "%d/proxy-management-key"
            ]
            ++ lib.optionals (cfg.subscriptionUsage.enable && cfg.agyPackage != null) [
              "--agy-executable"
              (lib.getExe cfg.agyPackage)
            ]
          )
        }";
        LoadCredential = lib.optionals cfg.subscriptionUsage.enable [
          "proxy-management-key:${cfg.subscriptionUsage.managementKeyFile}"
        ];
        ProtectSystem = "strict";
        ProtectHome = true;
        ReadWritePaths = [
          cfg.reportDir
          "${cfg.stateDir}/stats"
        ]
        # agy writes logs and refreshed credentials under its home directory.
        ++ lib.optional (cfg.subscriptionUsage.enable && cfg.agyPackage != null) "${cfg.stateDir}/.gemini";
        NoNewPrivileges = true;
        PrivateTmp = true;
      };
    };

    systemd.timers.ralph-stats = lib.mkIf (cfg.reportDir != null && cfg.reportBaseUrl != null) {
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnBootSec = "1m";
        OnUnitActiveSec = "5m";
      };
    };

    systemd.services.ralph-followup = lib.mkIf (cfg.reportDir != null && cfg.reportBaseUrl != null) {
      description = "Assess changes addressing published Ralph findings";
      after = [
        "network-online.target"
        "ralph.service"
      ];
      wants = [ "network-online.target" ];
      requires = [ "ralph.service" ];
      serviceConfig = {
        Type = "oneshot";
        ExecStart = "${cfg.package}/bin/ralph-followup ${
          lib.escapeShellArgs (
            [
              "--state-dir"
              cfg.stateDir
              "--repositories"
              registryFile
              "--openai-key-file"
              cfg.openaiKeyFile
              "--openai-api-base"
              cfg.openaiApiBase
            ]
            ++ lib.optionals (cfg.followupPromptFile != null) [
              "--prompt-file"
              cfg.followupPromptFile
            ]
            ++ lib.optionals (cfg.followupModel != null) [
              "--model"
              cfg.followupModel
            ]
          )
        }";
        User = cfg.user;
        Group = cfg.group;
        StateDirectory = "${lib.removePrefix "/var/lib/" cfg.stateDir}/followup";
        StateDirectoryMode = "0700";
        WorkingDirectory = "${cfg.stateDir}/followup";
        ReadOnlyPaths = [ cfg.stateDir ];
        ReadWritePaths = [ "${cfg.stateDir}/followup" ];
        ProtectSystem = "strict";
        ProtectHome = true;
        NoNewPrivileges = true;
        PrivateTmp = true;
        Nice = 10;
        IOSchedulingClass = "idle";
        TimeoutStartSec = "30m";
      };
    };

    systemd.timers.ralph-followup = lib.mkIf (cfg.reportDir != null && cfg.reportBaseUrl != null) {
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnBootSec = "2m";
        OnUnitInactiveSec = "5m";
      };
    };

    systemd.services.ralph-post-mortem = lib.mkIf cfg.postMortem.enable {
      description = "Compare merged pull requests with saved Ralph reviews";
      after = [ "network-online.target" ];
      wants = [ "network-online.target" ];
      serviceConfig = {
        Type = "oneshot";
        ExecStart = "${cfg.package}/bin/ralph-post-mortem ${
          lib.escapeShellArgs [
            "--state-dir"
            cfg.stateDir
            "--metadata-dir"
            "/run/ralph-post-mortem-pulls"
            "--repositories"
            registryFile
            "--repository"
            cfg.postMortem.repository
            "--openai-key-file"
            cfg.openaiKeyFile
            "--openai-api-base"
            cfg.openaiApiBase
            "--weekly-tokens"
            (toString cfg.postMortem.weeklyTokens)
          ]
        }";
        User = cfg.user;
        Group = cfg.group;
        StateDirectory = "${lib.removePrefix "/var/lib/" cfg.stateDir}/post-mortem";
        StateDirectoryMode = "0700";
        # The metadata group can also read backup tokens, so mount only this directory.
        BindReadOnlyPaths = [ "${cfg.postMortem.metadataDir}:/run/ralph-post-mortem-pulls" ];
        ReadOnlyPaths = [ cfg.stateDir ];
        ReadWritePaths = [ "${cfg.stateDir}/post-mortem" ];
        ProtectSystem = "strict";
        ProtectHome = true;
        NoNewPrivileges = true;
        PrivateTmp = true;
        Nice = 10;
        IOSchedulingClass = "idle";
        TimeoutStartSec = "2h";
      };
    };

    systemd.timers.ralph-post-mortem = lib.mkIf cfg.postMortem.enable {
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnCalendar = "Mon *-*-* 03:00:00 UTC";
        Persistent = true;
      };
    };
  };
}
