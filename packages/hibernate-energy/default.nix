# hibernate_energy: out-of-tree kernel module that captures battery energy,
# Intel RAPL psys/pkg platform energy, AC state, and phase durations right
# after swsusp_write() completes and before ACPI S4 power-off, persisting the
# record in EFI NVRAM.
{
  kernel,
  kernelModuleMakeFlags,
  lib,
  stdenv,
  xz,
}:
stdenv.mkDerivation {
  pname = "hibernate-energy";
  version = "1-${kernel.version}";

  src = lib.fileset.toSource {
    root = ./.;
    fileset = lib.fileset.unions [
      ./Kbuild
      ./hibernate_energy.c
    ];
  };

  nativeBuildInputs = kernel.moduleBuildDependencies ++ [ xz ];

  preBuild = ''
    export HIBERNATE_ENERGY_SRC=$PWD
  '';

  makeFlags = kernelModuleMakeFlags ++ [
    "-C"
    "${kernel.dev}/lib/modules/${kernel.modDirVersion}/build"
    "M=$(HIBERNATE_ENERGY_SRC)"
  ];

  buildFlags = [ "modules" ];

  installFlags = [
    "INSTALL_MOD_PATH=${placeholder "out"}"
    "INSTALL_MOD_DIR=extra/hibernate-energy"
    "DEPMOD=true"
  ];
  installTargets = [ "modules_install" ];

  meta = {
    description = "Kernel module that captures pre-poweroff hibernation energy into EFI NVRAM";
    license = lib.licenses.gpl2Only;
    platforms = [ "x86_64-linux" ];
  };
}
