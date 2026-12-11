# Minimal OpenSSH client built `--without-openssl` for constrained hosts (e.g. UZ801).
# Keeps post-quantum hybrid KEX (`mlkem768x25519-sha256`, `sntrup761x25519-sha512@openssh.com`),
# `ssh-ed25519`, `ssh-ed25519-cert-v01@openssh.com` user certificates, `ControlMaster`, and
# `ProxyJump` while omitting `libcrypto`, `sshd`, `sftp-server`, and legacy RSA/ECDSA/DH.
{
  lib,
  pkgs,
}:
let
  base = pkgs.openssh.override {
    withKerberos = false;
    withFIDO = false;
    withPAM = false;
    withLdns = false;
    linkOpenssl = false;
  };
  clientOnly = base.overrideAttrs (old: {
    pname = "openssh-pq-client";
    outputs = [ "out" ];
    configureFlags =
      (lib.filter (
        f: !(lib.hasPrefix "--with-ssl" f || lib.hasPrefix "--with-pam" f || lib.hasPrefix "--with-libedit" f)
      ) (old.configureFlags or [ ]))
      ++ [
        "--without-openssl"
        "--without-pam"
        "--without-libedit"
      ];
    buildFlags = [
      "ssh"
      "ssh-keygen"
    ];
    doCheck = false;
    doInstallCheck = false;
    installPhase = ''
      runHook preInstall
      install -Dm755 ssh "$out/bin/ssh"
      install -Dm755 ssh-keygen "$out/bin/ssh-keygen"
      runHook postInstall
    '';
    postInstall = "";
    postFixup = "";
  });
in
clientOnly
