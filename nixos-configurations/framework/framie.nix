{ pkgs, ... }:
{
  # iwd configures Wi-Fi. dhcpcd configures wired interfaces.
  networking.hostName = "framie";
  networking.useDHCP = true;
  networking.interfaces.wlp170s0.useDHCP = false;
  networking.dhcpcd.allowInterfaces = [
    "en*"
    "eth*"
  ];
  # Do not hold boot for a lease when no cable is plugged in.
  networking.dhcpcd.wait = "background";
  # dhcpcd defaults to metric 1000 + ifindex, which loses to the iwd route
  # (metric 302). Prefer a wired link when one is plugged in.
  networking.dhcpcd.extraConfig = "metric 200";
  dev.johnrinehart.network = {
    enable = true;
    manager = "iwd";
  };
  # Keep AX210 Wi-Fi power save off to avoid ~180 ms interactive SSH stalls.
  services.tlp.settings = {
    WIFI_PWR_ON_AC = "off";
    WIFI_PWR_ON_BAT = "off";
  };
  boot.extraModprobeConfig = ''
    options iwlmvm power_scheme=1
  '';
  services.udev.extraRules = ''
    ACTION=="add", SUBSYSTEM=="net", KERNEL=="wlp170s0", RUN+="${pkgs.iw}/bin/iw dev $name set power_save off"
  '';
  # With DriverQuirks.DefaultInterface, iwd must find the kernel-created
  # interface when it sets up the wiphy. If iwd starts while iwlmvm is still
  # registering the card, iwd can miss the interface and expose no device.
  # The device unit appears only after udev renames the interface.
  systemd.services.iwd = {
    wants = [ "sys-subsystem-net-devices-wlp170s0.device" ];
    after = [ "sys-subsystem-net-devices-wlp170s0.device" ];
  };

  # framie's worn 4S pack (1,208 cycles) can drop energy-full from ~44 Wh to
  # ~26.9 Wh and cut out near 8 Wh or under voltage sag. Absolute Wh and voltage
  # floors keep preemptive hibernation independent of a collapsed fuel-gauge
  # ceiling. A 1.8 Wh gap above the emergency floor sustains a 3-minute grace
  # countdown up to 36 W. Emergency floors still bypass remaining countdown time
  # near hardware cutoff.
  dev.johnrinehart.auto-suspend = {
    hibernateEnergyWh = 10.0;
    hibernateVoltage = 12.4;
    emergencyEnergyWh = 8.2;
    emergencyVoltage = 12.0;
  };
}
