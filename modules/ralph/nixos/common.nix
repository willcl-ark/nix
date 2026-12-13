{
  config,
  lib,
  pkgs,
}:
let
  cfg = config.services.ralph;
  repositories = lib.filterAttrs (_: repo: repo.enable) cfg.repositories;
  registry = lib.mapAttrs (id: repo: {
    inherit (repo)
      origin
      provider
      repository
      strategy
      submodules
      ;
    forgejo_api = repo.forgejoApi;
    repository_url =
      if repo.repositoryUrl != null then
        repo.repositoryUrl
      else
        builtins.replaceStrings [ "/api/v1/repos/" ] [ "/" ] repo.forgejoApi;
    comment_marker =
      if repo.commentMarker != null then repo.commentMarker else "<!-- ralph:${repo.repository} -->";
    github_repository = repo.githubRepository;
    github_publication = repo.githubPublication;
    webhook_secret_file = repo.webhookSecretFile;
    forgejo_token_file = repo.forgejoTokenFile;
    github_token_file = repo.githubTokenFile;
    bot_login = repo.botLogin;
    max_workers = repo.workers;
    engine = repo.engine;
    engine_config =
      lib.optionalAttrs (repo.engine == "current") (
        {
          routing_mode = repo.routingMode;
          openai_api_base = cfg.openaiApiBase;
        }
        // lib.optionalAttrs (repo.agentsDir != null && !(repo.engineConfig ? prompts)) {
          agents_dir = toString repo.agentsDir;
        }
        // lib.optionalAttrs (cfg.agyPackage != null) {
          agy_executable = lib.getExe cfg.agyPackage;
        }
      )
      // repo.engineConfig;
    experiment_shell =
      let
        environment =
          if repo.writeVerifierEnvironment != null then
            repo.writeVerifierEnvironment
          else
            cfg.writeVerifierEnvironment;
      in
      if environment == null then null else lib.getExe environment;
  }) repositories;
  registryFile = (pkgs.formats.json { }).generate "ralph-repositories.json" registry;
  jobLauncher = pkgs.writeScriptBin "ralph-job-launch" ''
    #!${pkgs.python3}/bin/python3
    import argparse
    import json
    import os
    from pathlib import Path
    import re

    parser = argparse.ArgumentParser()
    parser.add_argument("--attempts-dir", type=Path, required=True)
    parser.add_argument("--bin-name", choices=("ralph-job", "ralph-formal"), required=True)
    parser.add_argument("--instance", required=True)
    args = parser.parse_args()
    if not re.fullmatch(r"[1-9][0-9]*-[0-9a-f]{32}", args.instance):
        parser.error("invalid job instance")
    manifest = args.attempts_dir / args.instance / "manifest.json"
    executable = json.loads(manifest.read_text())["executable"]
    if not re.fullmatch(rf"/nix/store/[a-z0-9]{{32}}-[^/]+/bin/{re.escape(args.bin_name)}", executable):
        parser.error("job executable must be a pinned Nix store package")
    os.execv(executable, [executable, "run", str(manifest)])
  '';
in
{
  inherit
    cfg
    jobLauncher
    registry
    registryFile
    repositories
    ;
}
