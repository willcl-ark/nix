{
  config,
  lib,
  pkgs,
  ...
}:
let
  inherit (import ./common.nix { inherit config lib pkgs; })
    cfg
    registry
    repositories
    ;
in
{
  imports = [
    ./options.nix
    ./coordinator.nix
    ./timers.nix
    ./telegram.nix
    ./formal.nix
  ];

  config = lib.mkIf cfg.enable {
    assertions =
      lib.concatLists (
        lib.mapAttrsToList (id: repo: [
          {
            assertion = builtins.match "[a-z][a-z0-9_-]*" id != null;
            message = "Ralph repository IDs must be lowercase stable identifiers.";
          }
          {
            assertion = (repo.githubTokenFile != null) == (repo.githubRepository != null);
            message = "Ralph repository ${id} requires githubTokenFile and githubRepository together.";
          }
          {
            assertion =
              repo.githubPublication == "off" || (repo.githubTokenFile != null && cfg.reportDir != null);
            message = "Ralph repository ${id} GitHub publication requires credentials and public reports.";
          }
          {
            assertion = repo.provider != "github" || repo.githubPublication != "off";
            message = "Ralph repository ${id} with provider = \"github\" requires githubPublication != \"off\".";
          }
        ]) repositories
      )
      ++ [
        {
          assertion = repositories != { };
          message = "services.ralph requires at least one enabled repository.";
        }
        {
          assertion =
            builtins.length (builtins.attrValues registry)
            == builtins.length (lib.unique (map (repo: repo.forgejo_api) (builtins.attrValues registry)));
          message = "Ralph repositories must have distinct Forgejo source identities.";
        }
        {
          assertion = lib.hasPrefix "/var/lib/" cfg.stateDir;
          message = "services.ralph.stateDir must be under /var/lib so systemd can manage it with StateDirectory.";
        }
        {
          assertion =
            (cfg.reportDir == null) == (cfg.reportBaseUrl == null)
            && (cfg.reportDir == null) == (cfg.archiveBaseUrl == null);
          message = "services.ralph.reportDir, reportBaseUrl and archiveBaseUrl must be set together.";
        }
        {
          assertion =
            cfg.reportDir == null
            || (
              lib.hasPrefix "/" cfg.reportDir
              && (
                let
                  reportDir = toString (builtins.toPath cfg.reportDir);
                  stateDir = toString (builtins.toPath cfg.stateDir);
                in
                reportDir != "/"
                && reportDir != stateDir
                && !(lib.hasPrefix "${stateDir}/" reportDir)
                && !(lib.hasPrefix "${reportDir}/" stateDir)
              )
            );
          message = "services.ralph.reportDir must be absolute and separate from the private stateDir.";
        }
      ];

    systemd.tmpfiles.rules = lib.optionals (cfg.reportDir != null) [
      "d ${cfg.reportDir} 0755 ${cfg.user} ${cfg.group} -"
      "d ${cfg.stateDir}/stats 0700 ${cfg.user} ${cfg.group} -"
    ];

    users.users.${cfg.user} = {
      isSystemUser = true;
      group = cfg.group;
      home = cfg.stateDir;
    };
    users.groups.${cfg.group} = { };
  };
}
