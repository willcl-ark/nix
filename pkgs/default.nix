{ pkgs, bixShell }:

rec {
  cdash = pkgs.callPackage ./cdash { };
  dnsseedrs = pkgs.callPackage ./dnsseedrs { };
  ralph-write-verifier-env = pkgs.callPackage ./ralph-write-verifier-env { inherit bixShell; };
  ralph-gui-verifier-env = pkgs.callPackage ./ralph-gui-verifier-env { };
  ralph-formal-env = pkgs.callPackage ./ralph-formal-env { };
  ralph = pkgs.callPackage ./ralph { writeVerifierEnvironment = ralph-write-verifier-env; };
  ralph-service = pkgs.callPackage ./ralph-service { inherit ralph; };
}
