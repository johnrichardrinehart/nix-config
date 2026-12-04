{ tuigreet }:

# The patch adds `--biometric-cmd` and `--biometric-key` (default `Alt+F`).
# The greeter runs that command with the username appended when the user
# presses the bound key during login. The Linux console sends Super as Alt, so
# Super+Alt+F matches Alt+F instead of typing "f".
tuigreet.overrideAttrs (old: {
  patches = (old.patches or [ ]) ++ [ ../patches/tuigreet-biometric-command.patch ];
})
