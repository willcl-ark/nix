{
  config,
  lib,
  pkgs,
  ...
}:
let
  inherit (import ./common.nix { inherit config lib pkgs; })
    cfg
    jobLauncher
    registryFile
    ;
  experimentCgroup = "/sys/fs/cgroup/system.slice/ralph-job@%i.service";
  args = [
    "--listen"
    cfg.listenAddress
    "--port"
    (toString cfg.port)
    "--workers"
    (toString cfg.workers)
    "--state-dir"
    cfg.stateDir
    "--repositories"
    registryFile
    "--openai-key-file"
    cfg.openaiKeyFile
  ]
  ++ lib.optionals (cfg.reportDir != null && cfg.reportBaseUrl != null) [
    "--report-dir"
    cfg.reportDir
    "--report-base-url"
    cfg.reportBaseUrl
    "--archive-base-url"
    cfg.archiveBaseUrl
  ];
in
{
  config = lib.mkIf cfg.enable {
    # Only fixed unprivileged worker instances may be managed by the coordinator.
    security.polkit.enable = true;
    security.polkit.extraConfig = ''
      polkit.addRule(function(action, subject) {
        if (subject.user === ${builtins.toJSON cfg.user} &&
            action.id === "org.freedesktop.systemd1.manage-units" &&
            /^ralph-(?:formal-)?job@[1-9][0-9]*-[0-9a-f]{32}\.service$/.test(action.lookup("unit")) &&
            ["start", "stop"].indexOf(action.lookup("verb")) !== -1) {
          return polkit.Result.YES;
        }
      });
    '';

    systemd.services.ralph = {
      description = "ralph pull request coordinator";
      wantedBy = [ "multi-user.target" ];
      after = [ "network-online.target" ];
      wants = [ "network-online.target" ];
      environment.RALPH_JOB_EXECUTABLE = "${cfg.package}/bin/ralph-job";
      serviceConfig = {
        ExecStart = "${lib.getExe' cfg.package "ralph-service"} ${lib.escapeShellArgs args}";
        User = cfg.user;
        Group = cfg.group;
        StateDirectory = lib.removePrefix "/var/lib/" cfg.stateDir;
        StateDirectoryMode = "0700";
        WorkingDirectory = cfg.stateDir;
        Restart = "always";
        RestartSec = "10s";
        # Independent job units survive coordinator replacement.
        TimeoutStopSec = "10s";
        KillMode = "control-group";
        NoNewPrivileges = true;
        ProtectSystem = "strict";
        ProtectHome = true;
        ReadWritePaths = [ cfg.stateDir ] ++ lib.optional (cfg.reportDir != null) cfg.reportDir;
        PrivateTmp = true;
        PrivateDevices = true;
        ProtectKernelTunables = true;
        ProtectKernelModules = true;
        ProtectControlGroups = true;
        RestrictSUIDSGID = true;
        RestrictNamespaces = true;
        LockPersonality = true;
        MemoryDenyWriteExecute = true;
        RestrictRealtime = true;
      };
    };

    systemd.services."ralph-job@" = {
      description = "ralph review attempt %i";
      # Existing attempts retain their process, package and sandbox until exit.
      restartIfChanged = false;
      stopIfChanged = false;
      environment = {
        RALPH_WRITE_VERIFIER_CGROUP = experimentCgroup;
        RALPH_WRITE_VERIFIER_CCACHE = "${cfg.stateDir}/ccache";
        RALPH_WRITE_VERIFIER_LOCK = "${cfg.stateDir}/experiment.lock";
      };
      serviceConfig = {
        Type = "exec";
        ExecStart = "${jobLauncher}/bin/ralph-job-launch --attempts-dir ${lib.escapeShellArg "${cfg.stateDir}/attempts"} --bin-name ralph-job --instance %i";
        User = cfg.user;
        Group = cfg.group;
        WorkingDirectory = cfg.stateDir;
        # Template instances otherwise get their own implicit slice.
        Slice = "system.slice";
        Restart = "no";
        KillMode = "control-group";
        TimeoutStopSec = "10s";
        NoNewPrivileges = true;
        ProtectSystem = "strict";
        ProtectHome = true;
        ReadWritePaths = [
          cfg.stateDir
          experimentCgroup
        ]
        ++ lib.optional (cfg.reportDir != null) cfg.reportDir;
        ReadOnlyPaths = [ "/sys" ];
        PrivateTmp = true;
        PrivateDevices = true;
        # Masking /proc children prevents Bubblewrap from mounting a fresh
        # /proc inside its unprivileged user namespace.
        ProtectKernelTunables = false;
        ProtectKernelModules = true;
        # Only the delegated subtree is writable. Keep the review controller
        # outside each experiment's memory, process and CPU limits.
        ProtectControlGroups = false;
        Delegate = [
          "cpu"
          "memory"
          "pids"
        ];
        DelegateSubgroup = "controller";
        OOMPolicy = "continue";
        RestrictSUIDSGID = true;
        # Bubblewrap isolates experiments with an unprivileged user namespace.
        RestrictNamespaces = [
          "user"
          "mnt"
          "pid"
          "net"
          "ipc"
          "uts"
        ];
        LockPersonality = true;
        MemoryDenyWriteExecute = true;
        RestrictRealtime = true;
      };
    };
  };
}
