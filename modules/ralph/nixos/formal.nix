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
  # Cap formal builds/model-checking well below Nero's 16 cores / 61 GiB RAM
  # and forbid swap thrashing; tlac spills visited states via TLAC_DISK_MEM.
  formalSandboxConfig = {
    Type = "oneshot";
    User = cfg.user;
    Group = cfg.group;
    WorkingDirectory = "${cfg.stateDir}/formal";
    Slice = "system.slice";
    KillMode = "control-group";
    TimeoutStopSec = "15s";
    CPUQuota = "600%";
    CPUWeight = 20;
    Nice = 19;
    IOSchedulingClass = "idle";
    MemoryMax = "24G";
    MemorySwapMax = "0";
    OOMPolicy = "continue";
    # Keep individual Lean 4 invocations below MemoryMax so runaway proofs
    # fail with a Lean memory error instead of triggering cgroup OOM kills.
    # Cap lake's own task manager (LEAN_NUM_THREADS), per-process Lean worker
    # threads (RALPH_LEAN_THREADS), and C/C++ harness compile jobs
    # (LEAN_FUZZ_JOBS) so parallel builds fit inside CPUQuota=600% and
    # MemoryMax=24G without exploding thread count across Nero's 16 cores.
    Environment = [
      "LEAN_NUM_THREADS=4"
      "LEAN_FUZZ_JOBS=4"
      "RALPH_LEAN_MEMORY_MB=16384"
      "RALPH_LEAN_THREADS=2"
    ];
    TasksMax = 4096;
    # Differential link harnesses intentionally abort on C++ assertions;
    # disable core dumps to avoid systemd-coredump disk/CPU churn.
    LimitCORE = 0;
    NoNewPrivileges = true;
    ProtectSystem = "strict";
    ProtectHome = true;
    # Formal-methods scripts use #!/bin/bash and #!/usr/bin/env shebangs; provide
    # a private /bin view with sh, bash, and /usr/bin/env (required when NixOS
    # usr-merge symlinks /bin -> usr/bin so TemporaryFileSystem=/bin masks /usr/bin).
    TemporaryFileSystem = "/bin:ro";
    BindReadOnlyPaths = [
      "${pkgs.bash}/bin/sh:/bin/sh"
      "${pkgs.bash}/bin/bash:/bin/bash"
      "${pkgs.coreutils}/bin/env:/usr/bin/env"
    ];
    PrivateTmp = true;
    PrivateDevices = true;
    ProtectKernelTunables = true;
    ProtectKernelModules = true;
    ProtectControlGroups = true;
    RestrictSUIDSGID = true;
    LockPersonality = true;
    # jdk21_headless used by tlac requires JIT RWX pages; kept isolated to these units.
    MemoryDenyWriteExecute = false;
    RestrictRealtime = true;
  };
in
{
  config = lib.mkIf (cfg.enable && cfg.formal.enable) {
    assertions = [
      {
        assertion =
          cfg.agyPackage != null
          && cfg.formal.environment != null
          && cfg.reportDir != null
          && cfg.repositories ? ${cfg.formal.repository};
        message = "services.ralph.formal requires agyPackage, formal.environment, reportDir, and a configured repository.";
      }
    ];

    systemd.tmpfiles.rules = [
      "d ${cfg.stateDir}/formal 0700 ${cfg.user} ${cfg.group} -"
      "d ${cfg.stateDir}/formal/attempts 0700 ${cfg.user} ${cfg.group} -"
      "d ${cfg.stateDir}/formal/runs 0700 ${cfg.user} ${cfg.group} -"
      "d ${cfg.stateDir}/formal/ccache 0700 ${cfg.user} ${cfg.group} -"
      "d ${cfg.reportDir}/formal 0755 ${cfg.user} ${cfg.group} -"
    ];

    systemd.services.ralph-formal = {
      description = "ralph 1-worker TLA+ formal verification coordinator";
      wantedBy = [ "multi-user.target" ];
      after = [
        "network-online.target"
        "ralph.service"
      ];
      wants = [ "network-online.target" ];
      serviceConfig = {
        ExecStart = "${lib.getExe' cfg.package "ralph-formal"} ${
          lib.escapeShellArgs (
            [
              "daemon"
              "--state-dir"
              cfg.stateDir
              "--report-dir"
              cfg.reportDir
              "--repositories"
              registryFile
              "--openai-key-file"
              cfg.openaiKeyFile
              "--openai-api-base"
              cfg.openaiApiBase
              "--agy-executable"
              (lib.getExe cfg.agyPackage)
              "--formal-shell"
              (lib.getExe cfg.formal.environment)
              "--formal-executable"
              "${cfg.package}/bin/ralph-formal"
              "--formal-repo-url"
              cfg.formal.formalMethodsRepo
              "--repository"
              cfg.formal.repository
              "--pass1-model"
              cfg.formal.pass1Model
              "--pass2-model"
              cfg.formal.pass2Model
              "--review-report-base-url"
              cfg.reportBaseUrl
              "--archive-base-url"
              cfg.archiveBaseUrl
            ]
            ++ lib.optionals (cfg.formal.formalMethodsTokenFile != null) [
              "--formal-repo-token-file"
              cfg.formal.formalMethodsTokenFile
            ]
            ++ lib.optionals (cfg.formal.reportBaseUrl != null) [
              "--report-base-url"
              cfg.formal.reportBaseUrl
            ]
            ++ lib.optionals (!cfg.formal.autoEnqueue) [ "--no-auto-enqueue" ]
          )
        }";
        User = cfg.user;
        Group = cfg.group;
        StateDirectory = lib.removePrefix "/var/lib/" cfg.stateDir;
        StateDirectoryMode = "0700";
        WorkingDirectory = cfg.stateDir;
        Restart = "always";
        RestartSec = "15s";
        NoNewPrivileges = true;
        ProtectSystem = "strict";
        ProtectHome = true;
        ReadWritePaths = [
          "${cfg.stateDir}/formal"
          cfg.stateDir
          # Formal status is shown on review pages.
          cfg.reportDir
        ];
        ReadOnlyPaths = [
          "-${cfg.stateDir}/jobs.sqlite3"
          "-${cfg.stateDir}/usage.sqlite3"
        ];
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

    systemd.services."ralph-formal-job@" = {
      description = "ralph formal verification attempt %i";
      restartIfChanged = false;
      stopIfChanged = false;
      serviceConfig = formalSandboxConfig // {
        ExecStart = "${jobLauncher}/bin/ralph-job-launch --attempts-dir ${lib.escapeShellArg "${cfg.stateDir}/formal/attempts"} --bin-name ralph-formal --instance %i";
        Restart = "no";
        TimeoutStartSec = "55m";
        ReadOnlyPaths = [
          cfg.stateDir
        ];
        ReadWritePaths = [
          "${cfg.stateDir}/formal"
          "${cfg.stateDir}/.gemini"
          "${cfg.reportDir}/formal"
        ];
      };
    };

    systemd.services.ralph-formal-baseline = lib.mkIf cfg.formal.baselineCheck.enable {
      description = "ralph formal-methods baseline drift check against Core master";
      after = [ "network-online.target" ];
      wants = [ "network-online.target" ];
      serviceConfig = formalSandboxConfig // {
        ExecStart = "${lib.getExe' cfg.package "ralph-formal"} ${
          lib.escapeShellArgs (
            [
              "baseline-check"
              "--state-dir"
              cfg.stateDir
              "--repositories"
              registryFile
              "--repository"
              cfg.formal.repository
              "--formal-shell"
              (lib.getExe cfg.formal.environment)
              "--formal-repo-url"
              cfg.formal.formalMethodsRepo
            ]
            ++ lib.optionals (cfg.formal.formalMethodsTokenFile != null) [
              "--formal-repo-token-file"
              cfg.formal.formalMethodsTokenFile
            ]
          )
        }";
        TimeoutStartSec = "90m";
        ReadWritePaths = [
          "${cfg.stateDir}/formal"
          cfg.stateDir
        ];
      };
    };

    systemd.timers.ralph-formal-baseline = lib.mkIf cfg.formal.baselineCheck.enable {
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnCalendar = cfg.formal.baselineCheck.onCalendar;
        Persistent = true;
      };
    };
  };
}
