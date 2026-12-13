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
  config = lib.mkIf (cfg.enable && cfg.telegram.enable) {
    assertions = [
      {
        assertion = cfg.telegram.botTokenFile != null && cfg.telegram.chatId != null;
        message = "services.ralph.telegram.enable requires telegram.botTokenFile and telegram.chatId.";
      }
      {
        assertion = cfg.reportDir != null && cfg.reportBaseUrl != null;
        message = "services.ralph Telegram publication requires reportDir and reportBaseUrl.";
      }
    ];

    systemd.services.ralph-telegram = {
      description = "Publish Ralph reviews and monitor service status on Telegram";
      wantedBy = [ "multi-user.target" ];
      after = [ "network-online.target" ];
      wants = [ "network-online.target" ];
      serviceConfig = {
        ExecStart = "${lib.getExe' cfg.package "ralph-telegram"} ${
          lib.escapeShellArgs [
            "--state-dir"
            cfg.stateDir
            "--report-dir"
            cfg.reportDir
            "--report-base-url"
            cfg.reportBaseUrl
            "--archive-base-url"
            cfg.archiveBaseUrl
            "--repositories"
            registryFile
            "--telegram-token-file"
            cfg.telegram.botTokenFile
            "--telegram-chat-id"
            cfg.telegram.chatId
          ]
        }";
        User = cfg.user;
        Group = cfg.group;
        StateDirectory = lib.removePrefix "/var/lib/" cfg.stateDir;
        StateDirectoryMode = "0700";
        WorkingDirectory = cfg.stateDir;
        Restart = "always";
        RestartSec = "10s";
        ProtectSystem = "strict";
        ProtectHome = true;
        ReadWritePaths = [
          cfg.stateDir
        ];
        ReadOnlyPaths = [
          cfg.reportDir
          "-${cfg.stateDir}/jobs.sqlite3"
          "-${cfg.stateDir}/usage.sqlite3"
          "-${cfg.stateDir}/followup"
        ];
        NoNewPrivileges = true;
        PrivateTmp = true;
      };
    };
  };
}
