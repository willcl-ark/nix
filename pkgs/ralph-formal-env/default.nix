{
  lib,
  pkgs,
  writeShellScriptBin,
}:

let
  tla2tools = pkgs.fetchurl {
    url = "https://github.com/tlaplus/tlaplus/releases/download/v1.7.4/tla2tools.jar";
    sha256 = "936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88";
  };

  formalShell = pkgs.mkShell.override { stdenv = pkgs.clangStdenv; } {
    packages = with pkgs; [
      bash
      boost
      capnproto
      ccache
      cmake
      coreutils
      diffutils
      findutils
      gawk
      git
      gnugrep
      jdk21_headless
      just
      libevent
      llvm
      ninja
      pkg-config
      python3
      ripgrep
      sqlite
      util-linux
      which
    ];
    TLA2TOOLS = tla2tools;
    CXX = "clang++";
    CC = "clang";
    NIX_ENFORCE_PURITY = "0";
  };

  # Freeze the devShell's setup-hook exports during package build so
  # ralph-formal-job@ runs with zero runtime Nix daemon or network access.
  environment = formalShell.overrideAttrs (_old: {
    name = "ralph-formal-environment";
    buildPhase = ''
      mkdir -p "$out"
      destination="$out/environment"
      (
        unset HOME TMPDIR TMP TEMP TEMPDIR PWD OLDPWD SHLVL NIX_BUILD_TOP NIX_LOG_FD
        export -p
      ) > "$destination"
    '';
  });
in
(writeShellScriptBin "ralph-formal-shell" ''
  source ${environment}/environment
  eval "$shellHook"
  exec "$@"
'').overrideAttrs
  {
    meta = {
      description = "Pinned TLA+ (tlac) and Bitcoin Core C++ build environment for Ralph formal verification";
      mainProgram = "ralph-formal-shell";
      platforms = lib.platforms.linux;
    };
  }
