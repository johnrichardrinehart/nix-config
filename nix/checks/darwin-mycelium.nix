{
  inputs,
  lib,
  pkgs,
}:
let
  maryna = inputs.self.darwinConfigurations.maryna-mbp.config;
  canonicalCA = ../../nixos-modules/nebula/mycelium/mycelium-tls-ca.crt;
  blocklist = import ../../nixos-modules/nebula/mycelium/blocklist.nix;

  evaluate =
    extra:
    (inputs.nix-darwin.lib.darwinSystem {
      modules = [
        ../../darwin-modules/mycelium
        {
          nixpkgs.hostPlatform = "aarch64-darwin";
          system.stateVersion = 6;
          nix.enable = false;
        }
        extra
      ];
    }).config;

  credentials = {
    ca = "/run/nebula/ca.crt";
    cert = "/run/nebula/host.crt";
    key = "/run/nebula/host.key";
  };

  defaultPeer = evaluate {
    dev.johnrinehart.mycelium = credentials // {
      enable = true;
    };
  };

  customPeer = evaluate {
    dev.johnrinehart.mycelium = credentials // {
      enable = true;
      tun.device = "utun77";
      firewall.allowPeerHTTPS = true;
      dns.enable = false;
      trustCA.enable = false;
    };
  };

  disabled = evaluate { };

  cases = pkgs.writeText "darwin-mycelium-cases.json" (
    builtins.toJSON {
      maryna = {
        nixEnable = maryna.nix.enable;
        primaryUser = maryna.system.primaryUser;
        promptInit = maryna.programs.zsh.promptInit;
        sopsAgePaths = maryna.sops.age.sshKeyPaths;
        sopsGpgPaths = maryna.sops.gnupg.sshKeyPaths;
        sopsSecrets = lib.mapAttrs (_: s: {
          inherit (s)
            key
            path
            owner
            group
            mode
            ;
        }) maryna.sops.secrets;
        daemons = builtins.attrNames maryna.launchd.daemons;
        nebulaDaemon = {
          inherit (maryna.launchd.daemons.nebula-mycelium.serviceConfig)
            Label
            KeepAlive
            RunAtLoad
            ThrottleInterval
            StandardOutPath
            StandardErrorPath
            ;
        };
        resolverInternal = maryna.environment.etc."resolver/mycelium.internal".text;
        resolverDomain = maryna.environment.etc."resolver/mycelium.nebula.johnrinehart.dev".text;
        sshExtraConfig = maryna.programs.ssh.extraConfig;
        postActivation = builtins.unsafeDiscardStringContext maryna.system.activationScripts.postActivation.text;
        trustsCanonicalCA = builtins.elem canonicalCA maryna.security.pki.certificateFiles;
        config = maryna.dev.johnrinehart.mycelium.generatedConfig;
      };
      defaultPeer = {
        config = defaultPeer.dev.johnrinehart.mycelium.generatedConfig;
        trustsCanonicalCA = builtins.elem canonicalCA defaultPeer.security.pki.certificateFiles;
      };
      customPeer = {
        config = customPeer.dev.johnrinehart.mycelium.generatedConfig;
        hasResolver = customPeer.environment.etc ? "resolver/mycelium.internal";
        trustsCanonicalCA = builtins.elem canonicalCA customPeer.security.pki.certificateFiles;
      };
      disabled = {
        daemons = builtins.attrNames disabled.launchd.daemons;
        hasResolver = disabled.environment.etc ? "resolver/mycelium.internal";
        trustsCanonicalCA = builtins.elem canonicalCA disabled.security.pki.certificateFiles;
      };
      expectedBlocklist = blocklist;
    }
  );
in
# Ensure both darwin provisioner derivations evaluate cleanly.
assert lib.assertMsg (
  inputs.self.packages.aarch64-darwin.provision-maryna-mbp.drvPath != ""
  && inputs.self.packages.aarch64-darwin.provision-mac.drvPath != ""
) "provision-maryna-mbp and provision-mac must evaluate cleanly";
pkgs.runCommand "darwin-mycelium-check"
  {
    nativeBuildInputs = [ pkgs.python3 ];
  }
  ''
    python3 - ${cases} <<'PY'
    import ipaddress
    import itertools
    import json
    import sys

    cases = json.load(open(sys.argv[1]))
    m = cases['maryna']

    assert m['nixEnable'] is False, 'maryna-mbp must leave nix.enable = false for Determinate Nix'
    assert m['primaryUser'] == 'marybrave'
    assert m['promptInit'] == ""
    assert m['sopsAgePaths'] == ['/etc/ssh/ssh_host_ed25519_key']
    assert m['sopsGpgPaths'] == []
    assert set(m['sopsSecrets']) == {'nebula-ca', 'nebula-cert', 'nebula-key'}
    for name, sec in m['sopsSecrets'].items():
        assert sec['key'] == name
        assert sec['path'] == f'/run/secrets/{name}'
        assert sec['owner'] == 'root'
        assert sec['group'] == 'wheel'
        assert sec['mode'] == '0400'

    assert 'nebula-mycelium' in m['daemons']
    assert 'sops-install-secrets' in m['daemons']
    d = m['nebulaDaemon']
    assert d['Label'] == 'org.nixos.nebula-mycelium'
    assert d['KeepAlive'] is True
    assert d['RunAtLoad'] is True
    assert d['ThrottleInterval'] == 5
    assert d['StandardOutPath'] == '/var/log/nebula-mycelium.log'
    assert d['StandardErrorPath'] == '/var/log/nebula-mycelium.log'

    expected_resolver = (
        'nameserver 10.77.0.1\n'
        'nameserver 10.77.0.10\n'
        'nameserver 10.77.0.12\n'
        'nameserver 10.77.0.14\n'
    )
    assert m['resolverInternal'] == expected_resolver
    assert m['resolverDomain'] == expected_resolver
    assert 'Host *.mycelium.internal' in m['sshExtraConfig']
    assert 'ObscureKeystrokeTiming no' in m['sshExtraConfig']
    assert m['trustsCanonicalCA'] is True

    pa = m['postActivation']
    wait_pos = pa.find('system/org.nixos.sops-install-secrets')
    install_pos = pa.find('Setting up secrets...')
    kickstart_pos = pa.find('launchctl kickstart -k system/org.nixos.nebula-mycelium')
    assert 0 <= wait_pos < install_pos < kickstart_pos, (
        f'postActivation ordering broken: wait={wait_pos}, install={install_pos}, kickstart={kickstart_pos}'
    )

    cfg = m['config']
    assert cfg['pki']['ca'] == '/run/secrets/nebula-ca'
    assert cfg['pki']['cert'] == '/run/secrets/nebula-cert'
    assert cfg['pki']['key'] == '/run/secrets/nebula-key'
    assert cfg['pki']['blocklist'] == cases['expectedBlocklist']
    assert cfg['lighthouse']['am_lighthouse'] is False
    assert cfg['lighthouse']['hosts'] == ['10.77.0.1', '10.77.0.10', '10.77.0.12', '10.77.0.14']
    assert cfg['relay']['am_relay'] is False
    assert cfg['relay']['use_relays'] is True
    assert cfg['relay']['relays'] == ['10.77.0.1', '10.77.0.10', '10.77.0.12', '10.77.0.14']
    assert cfg['listen']['port'] == 0
    assert 'dev' not in cfg['tun'], 'Darwin utun must default to dynamic allocation'
    assert cfg['tun']['mtu'] == 1300

    assert cases['customPeer']['config']['tun']['dev'] == 'utun77'
    assert cases['customPeer']['hasResolver'] is False
    assert cases['customPeer']['trustsCanonicalCA'] is False
    assert cases['defaultPeer']['trustsCanonicalCA'] is True
    assert 'nebula-mycelium' not in cases['disabled']['daemons']
    assert cases['disabled']['hasResolver'] is False
    assert cases['disabled']['trustsCanonicalCA'] is False

    def allowed(rules, identity, proto, port):
        address, groups = identity
        for rule in rules:
            if rule['proto'] not in ('any', proto):
                continue
            value = str(rule['port'])
            if value != 'any':
                bounds = value.split('-')
                if not (int(bounds[0]) <= port <= int(bounds[-1])):
                    continue
            selectors = []
            if rule.get('host'):
                selectors.append(rule['host'] == 'any')
            if rule.get('group'):
                selectors.append(rule['group'] in groups)
            if rule.get('groups'):
                selectors.append(set(rule['groups']).issubset(groups))
            if rule.get('cidr'):
                selectors.append(ipaddress.ip_address(address) in ipaddress.ip_network(rule['cidr']))
            if any(selectors):
                return True
        return False

    identities = {
        'peer': ('10.77.0.2', {'peer'}),
        'lighthouse': ('10.77.0.1', set()),
        'extra-lighthouse': ('10.77.0.10', set()),
        'stranger': ('10.77.0.99', set()),
    }
    ports = [22, 53, 80, 443, 2222, 8022, 8080]

    for label, policy, peer_https in [
        ('maryna', m['config']['firewall'], True),
        ('defaultPeer', cases['defaultPeer']['config']['firewall'], False),
    ]:
        for direction, identity, proto, port in itertools.product(
            ('inbound', 'outbound'), identities, ('icmp', 'tcp', 'udp'), ports
        ):
            actual = allowed(policy[direction], identities[identity], proto, port)
            if direction == 'inbound':
                want = identity == 'peer' and (proto == 'icmp' or (proto == 'tcp' and port == 22))
            elif identity in ('lighthouse', 'extra-lighthouse'):
                want = proto == 'icmp' or (proto, port) in [('tcp', 22), ('udp', 53), ('tcp', 53), ('tcp', 443)]
            else:
                out_ports = [22, 2222, 8022] + ([443] if peer_https else [])
                want = identity == 'peer' and (proto == 'icmp' or (proto == 'tcp' and port in out_ports))
            assert actual == want, f'{label}: {direction} {identity} {proto}/{port}: {actual} != {want}'
    PY

    # Syntax-check the postActivation script fragment without realizing aarch64-darwin store paths.
    sh -n ${pkgs.writeText "maryna-post-activation.sh" (builtins.unsafeDiscardStringContext maryna.system.activationScripts.postActivation.text)}
    touch "$out"
  ''
