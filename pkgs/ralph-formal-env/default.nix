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

  lean4Release =
    {
      x86_64-linux = {
        url = "https://github.com/leanprover/lean4/releases/download/v4.36.0/lean-4.36.0-linux.tar.zst";
        hash = "sha256-K3qx7YuS0uar+vQTRII7UQBk28nAJgysc+tJarLepus=";
      };
      aarch64-linux = {
        url = "https://github.com/leanprover/lean4/releases/download/v4.36.0/lean-4.36.0-linux_aarch64.tar.zst";
        hash = "sha256-NUcZmBUhke+AlBjOW/Yfj8XyCeXjvgW0i9xJSf2z5yY=";
      };
    }
    .${pkgs.stdenv.hostPlatform.system};

  # Pin the exact Lean 4 release required by bitcoin-core-formal-methods
  # (models/*/lean/lean-toolchain = leanprover/lean4:v4.36.0). Keep the full
  # toolchain under libexec/lean4 and expose only Lean entrypoints in bin/ so
  # Lean's bundled clang/ld.lld never shadow Nix's clangStdenv during Core builds.
  lean4 = pkgs.stdenv.mkDerivation {
    pname = "lean4-bin";
    version = "4.36.0";
    src = pkgs.fetchurl {
      inherit (lean4Release) url hash;
    };
    nativeBuildInputs = [
      pkgs.zstd
      pkgs.patchelf
    ];
    dontConfigure = true;
    dontBuild = true;
    dontStrip = true;
    installPhase = ''
            mkdir -p "$out/libexec/lean4" "$out/bin"
            cp -a . "$out/libexec/lean4/"
            interp="$(cat "$NIX_CC/nix-support/dynamic-linker")"
            rpath="${
              lib.makeLibraryPath [
                pkgs.stdenv.cc.cc.lib
                pkgs.zlib
                pkgs.gmp
              ]
            }:$out/libexec/lean4/lib:$out/libexec/lean4/lib/lean"
            for bin in "$out/libexec/lean4/bin/"*; do
              if [ -f "$bin" ] && [ -x "$bin" ] && patchelf --print-interpreter "$bin" >/dev/null 2>&1; then
                patchelf --set-interpreter "$interp" --add-rpath "$rpath" "$bin"
              fi
            done
            # Ensure executables linked by Lean's bundled ld.lld use NixOS's dynamic
            # linker and can locate glibc/libgcc_s/Lean shared libraries at runtime.
            mv "$out/libexec/lean4/bin/ld.lld" "$out/libexec/lean4/bin/.ld.lld-unwrapped"
            cat > "$out/libexec/lean4/bin/ld.lld" <<EOF
      #!${pkgs.bash}/bin/bash
      extra=()
      is_shared=0
      for arg in "\$@"; do
        case "\$arg" in
          -shared|-r|--relocatable) is_shared=1 ;;
        esac
      done
      if [ "\$is_shared" -eq 0 ]; then
        extra+=(--dynamic-linker "$interp")
      fi
      extra+=(-rpath "${pkgs.glibc}/lib:${pkgs.stdenv.cc.cc.lib}/lib:$out/libexec/lean4/lib:$out/libexec/lean4/lib/lean")
      exec -a ld.lld "$out/libexec/lean4/bin/.ld.lld-unwrapped" "\$@" "\''${extra[@]}"
      EOF
            chmod +x "$out/libexec/lean4/bin/ld.lld"
            # Allow systemd units to cap per-process Lean heap memory via
            # RALPH_LEAN_MEMORY_MB (so large proofs abort cleanly instead of
            # hitting the cgroup OOM killer) and per-process threads via
            # RALPH_LEAN_THREADS (so parallel lake builds don't multiply threads
            # across every core).
            mv "$out/libexec/lean4/bin/lean" "$out/libexec/lean4/bin/.lean-unwrapped"
            cat > "$out/libexec/lean4/bin/lean" <<EOF
      #!${pkgs.bash}/bin/bash
      extra=()
      if [ -n "\''${RALPH_LEAN_MEMORY_MB:-}" ]; then
        has_mem=0
        for arg in "\$@"; do
          case "\$arg" in
            -M|-M*|--memory|--memory=*) has_mem=1; break ;;
          esac
        done
        if [ "\$has_mem" -eq 0 ]; then
          extra+=(--memory="\$RALPH_LEAN_MEMORY_MB")
        fi
      fi
      if [ -n "\''${RALPH_LEAN_THREADS:-}" ]; then
        has_threads=0
        for arg in "\$@"; do
          case "\$arg" in
            -j|-j*|--threads|--threads=*) has_threads=1; break ;;
          esac
        done
        if [ "\$has_threads" -eq 0 ]; then
          extra+=(--threads="\$RALPH_LEAN_THREADS")
        fi
      fi
      exec -a lean "$out/libexec/lean4/bin/.lean-unwrapped" "\''${extra[@]}" "\$@"
      EOF
            chmod +x "$out/libexec/lean4/bin/lean"
            for tool in lean lake leanc leanmake leanchecker leanir leantar leanexport; do
              if [ -e "$out/libexec/lean4/bin/$tool" ]; then
                ln -s "../libexec/lean4/bin/$tool" "$out/bin/$tool"
              fi
            done
    '';
    doInstallCheck = true;
    installCheckPhase = ''
            "$out/bin/lean" --version | grep -q "4.36.0"
            RALPH_LEAN_MEMORY_MB=4096 RALPH_LEAN_THREADS=2 "$out/bin/lean" --version | grep -q "4.36.0"
            "$out/bin/lake" --version | grep -q "4.36.0"
            test "$("$out/bin/lean" --print-prefix)" = "$out/libexec/lean4"
            tmp="$(mktemp -d)"
            cat > "$tmp/lakefile.toml" <<'EOF'
      name = "hello"
      defaultTargets = ["hello"]
      [[lean_exe]]
      name = "hello"
      root = "Main"
      EOF
            printf 'def main : IO Unit := IO.println "LEAN4_WORKS"\n' > "$tmp/Main.lean"
            (cd "$tmp" && RALPH_LEAN_MEMORY_MB=4096 RALPH_LEAN_THREADS=2 "$out/bin/lake" build hello && "$tmp/.lake/build/bin/hello" | grep -qx "LEAN4_WORKS")
            rm -rf "$tmp"
    '';
  };

  formalShell = pkgs.mkShell.override { stdenv = pkgs.clangStdenv; } {
    packages = with pkgs; [
      bash
      boost
      cacert
      capnproto
      ccache
      cmake
      coreutils
      curl
      diffutils
      findutils
      gawk
      git
      gnugrep
      gnutar
      gzip
      jdk21_headless
      just
      lean4
      libevent
      llvm
      ninja
      pkg-config
      python3
      ripgrep
      sqlite
      util-linux
      which
      zstd
    ];
    TLA2TOOLS = tla2tools;
    CXX = "clang++";
    CC = "clang";
    NIX_ENFORCE_PURITY = "0";
    SSL_CERT_FILE = "${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt";
    NIX_SSL_CERT_FILE = "${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt";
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
