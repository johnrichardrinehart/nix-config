# nix-config

Unified JohnOS NixOS and nix-darwin configurations, reusable modules,
overlays, packages, Home Manager modules, and supporting assets.

The flake exposes:

- `nixosConfigurations` for managed NixOS hosts
- `darwinConfigurations` (`mbp-host`, `maryna-mbp`)
- reusable `nixosModules` and `darwinModules`
- `overlays.default`
- per-system `packages` and `legacyPackages`
- `apps.aarch64-darwin`
- shared `lib` functions

Managed NixOS hosts:

- `framework`
- `framework-13-pro` (installed; see below)
- `framework-13-pro-netboot` (netbooted; see below)
- `gce`
- `hp_spectre_x360`
- `mbp-apple-silicon`
- `mbp-apple-silicon-bootstrap`
- `mbp-intel-silicon`
- `nebula-lighthouse`
- `rock5c-nas`
- `thinkpad_w510`
- `virtualbox`

## Mac host (`darwinConfigurations.mbp-host`)

The Apple Silicon MacBook Pro that runs the `mbp-apple-silicon` guest is managed
with nix-darwin and Home Manager from `darwin-configurations/mbp-host`: shell
(zsh, direnv + nix-direnv, zoxide as `j`, the NixOS hosts' oh-my-posh prompt),
Git and SSH identity, Terminal.app's "Clear Dark" profile, the FiraMono Nerd
Font, macOS defaults (Dock placement, input sources, scrolling, appearance),
`keyboard-remap` (below), spicy config, the VM share table, `shotedit`
(Cmd+Shift+4 straight into the screenshot editor), `display-seams` (below),
Mighty Mitts (below), and the GUI apps KeePassXC and Glance (face unlock at the
lock screen; a launchd agent starts Glance again when it quits, because it
unlocks only while it runs).

`keyboard-remap` (`packages/keyboard-remap`, module
`darwinModules.keyboard-remap`) remaps keys per keyboard and per app. It needs
no driver extension, so device management cannot block it. It has two parts:

- Launch agents set the `UserKeyMapping` property of each keyboard that a
  device remap matches. The HID event system applies this mapping before all
  other software, so the remap also works in password fields. A mapping has
  an effect only if a process in the session that uses the keyboard sets it.
  A launch daemon outside all sessions cannot set it. Thus one agent runs in
  the user session, and the module can run one at the login window
  (`loginWindow`). The agents set the mapping again when a keyboard connects
  and when a user logs in.
- The user agent also shows a keyboard item in the menu bar. Its menu pauses and
  resumes all remapping, for example while another person uses the Mac. The
  item is dimmed while remapping is paused. `keyboard-remap pause`,
  `keyboard-remap resume` and `keyboard-remap status` do the same in a shell.
  A restart resumes remapping. The agent also swallows keys while a
  specified app is frontmost. For this it uses a session event tap, which
  needs Accessibility. It logs to `/tmp/keyboard-remap.log`.

`darwin-configurations/mbp-host/keyboard.nix` declares the rules. The
built-in keyboard types Dvorak, and Cmd+H does not hide the QEMU cocoa
window. External keyboards with Dvorak in their firmware are not changed.

No remap can run before login. With FileVault, the first screen after a
boot is the pre-boot unlock screen, and it also logs you in. This screen
uses the input sources of the login window. Thus the login window uses
Dvorak by default, with U.S. as the second input source.
`provision-mac` copies them to the Preboot volume. The built-in keyboard
types Dvorak there. For a keyboard with Dvorak in its firmware, select U.S.
in the input menu of that screen. The login window after a logout is the
same, so the login window agent is off on this Mac.

`display-seams` is a launch agent that removes the walls between displays of
different sizes. macOS only lets the pointer cross where two edges overlap in
System Settings > Displays > Arrange; display-seams spreads each edge over all
of its neighbors instead, in proportion to how much each overlaps it, so the
full height of one display meets the full height of the next. Pushing against
an unjoined stretch for a moment carries the pointer across, and crossings
through the real overlap land on the same proportional point. It rereads the
arrangement on every hotplug or rearrangement and logs only warnings and
errors, to `/tmp/display-seams.log`.
It moves the pointer by posting mouse events, which needs Accessibility, as
does `shotedit`; `provision-mac` asks you to allow each once (signed copies,
below).
Until then it warps the pointer instead, which leaves it frozen for about a
quarter of a second after each jump.

Mighty Mitts (`packages/mighty-mitts`, built from source) is a launch agent.
It shows the battery level of each SliceMK half in the menu bar.
It reads the levels from the two Battery Services of the keyboard.
Select the keyboard from its menu one time.
A local patch saves the selection and selects the keyboard again when it is connected.
At its first start, macOS asks for Bluetooth access.
The copy is signed (below), so the grant stays valid for later builds.

The VM launcher's SPICE viewer is `Spicy.app`, which Home Manager copies into
`~/Applications/Home Manager Apps`; the launcher runs that copy when it matches
its own build. As a bundled app it keeps its Dock and app-switcher entry across
Dock restarts, and "Keep in Dock" pins a path that survives rebuilds.

`secretspec`, `shotedit`, `display-seams`, `keyboard-remap` and `mighty-mitts` run from copies of their Nix
builds that `provision-mac` signs with a self-signed code-signing
certificate: `~/.local/libexec/<name>` for the launch agents,
`~/.local/bin/secretspec` (linked onto PATH) for the command
(`darwin-configurations/mbp-host/signed-copies.nix`). macOS remembers what
you allowed a program by its code signature, and an ad hoc signed Nix build
is a new program every time: the keychain holding secretspec's KeePassXC
master password asked twice per build, and every Accessibility grant left an
entry per build behind. With one certificate at a fixed path, an
Accessibility grant carries over to later builds, and the keychain asks once
("access key") per new secretspec build after "Always Allow". The key stays
out of `/nix/store`: `provision-mac` reads it, as base64 of one PEM holding
the certificate and private key, from `MAC_CODESIGN_IDENTITY_PEM_BASE64` in
the environment it is started from. Without it new builds are copied
unsigned, and a manual step says so. Another manual step lists Accessibility
entries left by store-path builds, which `tccutil` cannot remove, for
removal by hand.

The VM share table (`dev.johnrinehart.mbp-host.vmShares`, in
`darwin-configurations/mbp-host/vm-shares.nix`) lists directories shared with
the guest over NFSv3, each exported by the side its data lives on: `source =
"guest"` (the default) is exported by the guest and mounted here by the
launcher; `source = "host"` is exported by this Mac's nfsd, which
`provision-mac` configures (`/etc/nfs.conf`, mountd pinned to 20048, exports in
`/var/db/dev.johnrinehart.vm-shares.exports` served by its own launchd job
rather than in `/etc/exports`, which some 3rd party system checks may skip),
and mounted by the guest's `vm-host-shares.service`. The guest reaches that
nfsd through a socat relay the launcher runs on `MBP_APPLE_VM_HOST_NFS_PORT`
(2227), because macOS nfsd never closes its end of a connection the client
closes first, and the guest's hard mount would wait on that connection forever.
The table becomes `~/guest-vm-fs-mappings.json`, which the launcher reads at
every start.

secretspec can read one KeePassXC database
(`dev.johnrinehart.mbp-host.secretspec`; on NixOS, `dev.johnrinehart.secretspec`).
Set `database` to the `.kdbx` file and `manifest` to a shared project
manifest, both relative to the home directory.
The module writes `~/.config/secretspec/config.toml` with a default `keepass` provider and one provider for each entry of `aliases`.
`~/secretspec.toml` links to the manifest, so edits change it without a rebuild.
The master password is in the keyring of each machine, one item for all projects (`keyringItem`).
On the Mac, `shareWithGuest` (on by default) makes the directory of the database a `source = "host"` share, so the guest reads the same database while the Mac keeps it.
Turn it off when each machine syncs its own copy with `shared-sync` (`plainDirs`, below).
On NixOS, `manifestLinks` puts a relative `secretspec.toml` link into other directories, for example `~/code`, where secretspec finds a manifest first.

`shared-sync` (`packages/shared-sync`) keeps `~/shared` in step with one encrypted directory in a Proton Drive
(`dev.johnrinehart.mbp-host.sharedSync`; on NixOS, `dev.johnrinehart.sharedSync`).
It also keeps each directory in `plainDirs` in step with the directory of the same name in the root of the Proton Drive.
It does these steps:

1. It reads `PROTON_USERNAME`, `PROTON_PASSWORD`, `PROTON_TOTP_SECRET` and
   `DIR_SHARED_RCLONE_PASSWORD` through the `shared-sync` scope of `~/secretspec.toml`.
2. It defines two rclone remotes from these values: `proton` (Proton Drive) and
   `shared` (an rclone crypt remote over `proton:shared-rclone-crypt`).
3. It runs `rclone bisync ~/shared shared:`, and `rclone bisync ~/<dir> proton:<dir>` for each
   directory in `plainDirs`, 3 s after local changes stop, and 30 s after each run.
   A change reaches Proton Drive in about 10 s, and another machine in about 45 s.

Proton Drive holds only rclone crypt ciphertext of `~/shared` (XSalsa20-Poly1305 for data, AES-256-EME for names).
It holds the files of a plain directory as they are, so put only files with their own encryption there.
The daemon makes each plain directory mode `0700`, and the files that it writes there mode `0600`.
It does not sync a directory that is a mount point, because the machine that has its data syncs it.
`shared-sync ARGS...` runs `rclone ARGS...` with the same remotes, for example `shared-sync lsf shared:`.
On the Mac a launchd agent runs it with `fswatch`; the log is `/tmp/shared-sync.log`.
If no sync completed in the last 10 minutes, `provision-mac` shows a manual step.
On NixOS a systemd user unit runs it with inotify.
The unit starts with the desktop session, because secretspec needs the unlocked gnome-keyring.
`links` makes files in the home directory, for example `AGENTS.md`, links to the same names in `~/shared`.

Conflicts and deletions:

- A sync moves the local files that it deletes or overwrites to
  `~/.local/state/shared-sync/replaced` and keeps them there for 30 days. Remote files
  that it deletes go to the Proton Drive trash.
- When two machines change one file, the later upload usually wins. The other
  version stays in `replaced` on the machine that made it. When one sync sees both
  changes, the older copy stays beside the file as `<name>.conflict1`.
- A sync that stops part way continues at the next start: the daemon removes the
  stale bisync lock, and `--recover` continues from the listings of the last
  complete run.
- The first sync on a machine, or a sync whose listings are lost, is a `--resync`. It
  copies the missing and newer files in both directions and deletes nothing.

Keep the KeePassXC database out of `~/shared`, because the credentials that sync `~/shared` are in it.
Put it in a plain directory, for example `plainDirs = [ "keepass" ]`.
The daemon reads its credentials from the local copy of the database, so a new machine needs that copy before its first sync.
To get it, download the files of the plain directory with the Proton Drive web app or desktop app.
Each sync of a plain directory keeps its own bisync listings and replaced files in `~/.local/state/shared-sync`, in `bisync-<dir>` and `replaced-<dir>`.
When two machines change a database at the same time, merge the replaced copy with KeePassXC (Database > Merge From Database).

Git on the Mac uses the personal key for all of github.com (`github.personalSshKey`).
`dev.johnrinehart.mbp-host.github.ownerIdentities` (Home Manager) adds other GitHub accounts, each with its own key.
For the repositories of the listed owners, Git takes the identity, signing settings and SSH command of that account, selected by remote URL.
Their SSH remotes are rewritten to the alias `github-<name>`, which uses the key of that account.

The prompt shows the active AWS profile and its region at the right, red when the profile name contains `prod`, when an AWS config exists.

The apps are installed from the vendors' own signed release files, pinned by
hash in `darwin-configurations/mbp-host/apps.nix`, rather than from nixpkgs'
repackaged bundles, which lose the vendor's code signature (and with it
Keychain access and permission grants). An app is installed when missing or
older than declared; one that updated itself is not downgraded.

```bash
nix run .#provision-mac
```

On a fresh Mac, install Nix first with the official multi-user installer
(`sh <(curl -L https://nixos.org/nix/install)`; nix-darwin takes over its
daemon in place), then run it straight from GitHub, with flakes enabled for
this one command:

```bash
nix --extra-experimental-features 'nix-command flakes' \
  run github:johnrichardrinehart/nix-config#provision-mac
```

Run it as the primary user; it asks for sudo. It builds the system, retires
the hand-made setup it replaces (moving existing files aside as
`*.before-nix-darwin` / `*.before-home-manager`), and activates. Run it again
to apply later changes.

Some steps macOS only accepts from the user: Accessibility for `shotedit`,
`display-seams` and `keyboard-remap`, and putting the SSH keys in
place. Modules declare these under `dev.johnrinehart.provisionMac.manualSteps`
with a check for each; after activating, `provision-mac` lists the ones still
pending, launches the app that asks for them, and opens System Settings at
the first. Once everything is done it only prints "no manual steps pending".

Downstream flakes extend the host with
`lib.mkMbpHost { modules = [ ... ]; }` and expose a matching provisioner with
`lib.mkProvisionMac` (the app) and `lib.mkProvisionMacPackage` (the same
provisioner as a package, so `nix build .#provision-mac` builds it without
running it). Per-user additions go under `home-manager.users.john`.

## Framework share mount

Framework mounts the `john` account's Nextcloud files at `~/share` through
WebDAV. The server stores these files in an encrypted B2 bucket.
The mount starts after the network becomes ready and reconnects after failures.
Writes use a local cache with a 4 GiB target and an 8 GiB free-space reserve.
The dedicated Nextcloud app password resides in `secrets/share-webdav.yaml`.
sops-nix decrypts the password into a systemd credential at service start.
Use `systemctl status rclone-share.service` to inspect mount health.

## Framework Bluetooth

Framework disables the Bluetooth idle timer so keyboards can reconnect after sleep.
BlueZ automatically enables the adapter through `[Policy] AutoEnable=true`.
Framework does not power-cycle the adapter during resume.

## Passkeys from QR codes

Hosts with `dev.johnrinehart.packages.gui.enable` get KeePassXC with the
[keepassxc-hybrid](https://github.com/johnrichardrinehart/keepassxc-hybrid)
patch, and the `keepassxc-hybrid` command. On `greetd+niri` hosts, Mod+Ctrl+P
captures the screen, finds a browser's "use your phone or tablet" passkey QR
code, and answers it with KeePassXC: KeePassXC asks which entry gets the
passkey, or which passkey to sign in with. A notification shows failures.
KeePassXC needs Settings > Browser Integration > Enable browser integration.
The browser must hear this machine's Bluetooth, so it has to run on another
device or use a second Bluetooth adapter.

## Login greeter

Each `greetd+niri` host (`framework`, `framework-13-pro` and
`mbp-apple-silicon`) starts tuigreet on VT1. tuigreet runs Niri after a
password login. PAM then gets the password and unlocks GNOME Keyring. Hosts
with `greetd_niri.face` also start a face scan with Alt+F.

## Root shell

`framework`, `framework-13-pro` and `mbp-apple-silicon` enable
`dev.johnrinehart.tmux.rootShell`.
Graphical login of root or a wheel member starts
`tmux-root-shell@<user>.service`. This is a root-owned tmux server on
`/run/tmux-root-shell/<user>/socket` that only that user can use. A polkit
rule allows the start without a password. Each `root-shell` call opens its
own session with its own root shell. When that shell exits, the server stays
up for the next call. Every process the user runs in the graphical session
can get root through it.

## Framework maintenance boot entry

`dev.johnrinehart.maintenanceInitrd` (`nixos-modules/maintenance-initrd.nix`)
adds a `maintenance` boot entry to each generation. It stops stage 1 at a
root shell after systemd opens any LUKS containers and before `/` is mounted.
Use it to repartition, resize or repair the system drive. The shell has
`cryptsetup`, `sgdisk`, `parted`, `resize2fs`, `e2fsck`, `fatresize` and
other file system repair tools. For networking it has Wi-Fi (iwd, `impala`),
USB and expansion-card Ethernet (DHCP) and DNS. It also has `nix`, `sudo` and
`run0`. `nix shell` fetches other tools into RAM. The console shows kernel
messages only at warning level or higher; run `dmesg` for the others. If a
program leaves the terminal without echo, type `reset` and press Enter.

- `framework` (framie): the shell asks for no password. It cannot open the
  LUKS containers without the passphrase. The boot menu editor is on, so
  anyone at the keyboard can reach a stage 1 shell anyway.
- `framework-13-pro`: the entry exists only when
  `dev.johnrinehart.endpointSecurity.initrdRootHashedPassword` is set (it
  defaults to `rootHashedPassword`). The shell asks for that password.

## LUKS unlock with a YubiKey and a face

On `framework-13-pro`, `dev.johnrinehart.luksFidoFace`
(`nixos-modules/luks-fido-face`) opens the LUKS root without the passphrase
when three factors hold:

1. Press Super+Alt+F at the passphrase prompt. Nothing on screen changes.
2. Look at the webcam. The TPM decrypts the bundle on the ESP only in this
   Secure Boot state (PCR 7). The face must match the model in the bundle.
3. Touch the YubiKey when it blinks.

The keyslot passphrase is SHA-256 of the YubiKey's hmac-secret output and a
secret that only the TPM releases. Neither factor alone opens the volume.
The signed stage 1 code checks the face. A photo can pass that check; the
YubiKey and the TPM protect the disk. The typed passphrase keeps working.

The bundle, `/boot/luks-fido-face/cryptroot.cred`, holds the TPM-held secret,
the YubiKey credential and a copy of the pam-biometrics face model. It is
encrypted by `systemd-creds` with the TPM, so no face data enters the Nix
store and a new enrollment needs no rebuild. Enroll as root with the
YubiKey plugged in, after `pam-biometrics face enroll`:

```console
luks-fido-face-enroll         # two touches, then an existing passphrase
luks-fido-face-unlock --test  # face, then a touch; checks the derived key
```

Enroll again after a new face enrollment or a Secure Boot change (new keys,
Setup Mode, firmware updates that change PCR 7). Each enrollment replaces
the keyslot of the previous one. `journalctl -b -u luks-fido-face` shows
why a stage 1 attempt failed. Alt+F also reaches the console prompt, so
after a failed attempt the typed passphrase can be rejected once; type it
again.

## SliceMK firmware

On Linux or macOS, update the SliceMK ErgoDox 202207 Green left half:

```console
nix run .#slicemk-update
```

The app prints preparation instructions and waits for Enter in an interactive terminal.
Connect only the left half by USB.
With the keys facing up and USB-C facing you, press the right reset button twice within 500 ms.
The green LEDs indicate bootloader mode.
The app uses `sudo` when it must mount the drive or obtain write access.
On macOS, the app finds the drive with `diskutil` and `ioreg` and needs no `sudo`.
macOS can report that the disk was not ejected properly when the bootloader restarts.
Ignore that message.
It checks the board ID before copying the firmware built from the current configuration.
Both halves report the same board ID, so the app cannot distinguish the left half from the right half.
Do not connect the right half in bootloader mode.
The bootloader can disconnect during the final filesystem sync.
For a disconnect error after copying, the app waits up to ten seconds for the same USB serial to return as a ZMK keyboard.
The app reports success only when that device returns.
Earlier write errors and unconfirmed disconnects remain failures.
After the transfer, test typing and hold Tab to check that Caps Lock stays unchanged.
This update does not clear saved Bluetooth pairings.
Do not hold Fn or clear Bluetooth profiles during the update.

`packages/slicemk-update/keyboard.json` contains the dongleless configuration.
`packages/slicemk-update/dongle.json` contains the separate dongle configuration.
Both configurations use native Dvorak, plain Tab, and six Bluetooth host profiles.
The mouse layer moves the pointer at up to 3200 counts per second.
It reaches that speed on a quadratic ramp over 350 ms, so short presses stay precise.
Hold the mouse layer key (the lower tall key in the left inner column) and tap ↑ or ↓ for volume up or down; also hold Shift and tap ↓ to toggle mute.
On the mouse layer, hold Shift and tap the pointer-left or pointer-right key of the right hand (Dvorak H or N) to skip to the previous or next track.
To scroll, hold Cmd (the key above Tab) and the mouse layer key in either order, then hold ↑ or ↓.
The scroll starts at 10 wheel steps per second and accelerates to 40 wheel steps per second over 1 s.
The keyboard reads Cmd when ↑ or ↓ goes down: push Cmd before ↑ or ↓, or the key changes the volume.
The host sees Cmd held during the scroll; Terminal.app scrolls as usual, but niri on Framie switches workspaces.
Each scroll first taps F24, so Android does not open All Apps when Cmd (Meta) goes up after a scroll; F24 has no binding on the Mac, Framie or the phone.
On the mouse layer, Fn sends F18, which the Mac changes to the macOS fn key (`darwin-configurations/mbp-host/keyboard.nix`).
To select text in Terminal.app while an app uses mouse reporting, activate the mouse layer, hold Fn, and click or drag.
Activate the mouse layer before you push Fn; otherwise Fn selects the Fn layer.
Right click is on the right half of the mouse layer only.
The upper tall keys in the inner columns send Page Up (left) and Page Down (right); hold either to repeat.
Hold Fn and tap them for Home and End.
The inner column of small keys in the right thumb cluster selects the profiles.
The top key selects profile 0 for the work machine.
The middle key selects profile 1 for Framie.
The bottom key selects profile 2 for the phone.
Hold Shift and tap one of these keys to select the profile three higher: profile 3, 4, or 5.
Hold Fn and tap the middle key to toggle the QWERTY overlay.
The separate Caps Lock key remains available.
On the right half, the key immediately right of L sends `/`.
Hold Shift for `?`.
The key immediately right of S sends `-`.
On the left half, the key immediately right of 5 sends Delete.
The QWERTY overlay retains Delete on its top letter row and apostrophe on its home row.
The left half controls Bluetooth profiles and USB/Bluetooth output in dongleless mode.
No dongle is required.
The app installs only the custom left-half firmware.
It does not flash the right half or dongle.
Changing between dongle and dongleless roles requires the documented firmware and bond-reset procedure.

Hold Fn and tap USB Output to toggle host Bluetooth.
USB Output is the inner key of the upper pair of small keys in the left thumb cluster.
Host Bluetooth Off stops host advertising and disconnects phones and computers.
It preserves the wireless split link and all saved pairings.
USB typing remains available.
Select a host profile before enabling host Bluetooth to choose the reconnection target.
Profile selection and Bluetooth Output do not enable host Bluetooth while it is off.
The keyboard enables host Bluetooth after reboot.

The central reports its own battery level through the standard Battery Service and each split peripheral's level through an additional Battery Service.
Most host battery indicators show only the first service; reading the others needs a GATT client such as `bluetoothctl`'s `gatt` menu.

Both configurations set `CONFIG_BT_GATT_CACHING=n`.
With caching on, the keyboard reported an all-zero Database Hash and sent Service Changed to hosts after reboots.
Android 17 then deleted its saved HID record for the keyboard and stopped reconnecting; each Service Changed also added about 6 s of GATT rediscovery.
Without caching, hosts keep their own GATT cache.
Turning caching off removes two GATT characteristics and shifts the handles of every later attribute, so it is itself such a change.
If a firmware change alters the GATT layout, clear the profile on the keyboard, forget the keyboard on each host, and pair again.

The firmware uses the public SliceMK ZMK source and the local host-only Bluetooth patch.
`packages/slicemk-update/firmware.nix` pins the firmware sources, Zephyr modules, and build tools.
`render-keymap.py` generates the devicetree keymap directly from each JSON configuration.
After editing a JSON configuration, rebuild the firmware:

```console
nix build .#slicemk-firmware
# result/zmk.uf2 is the left-half firmware.
nix build .#slicemk-dongle-firmware
# result/zmk.uf2 is the dongle firmware.
```

Both firmwares enable the `zmk-usb-logging` snippet.
When the device is connected by USB, it shows a serial port with the ZMK log.
The log shows profile selection, advertising, and Bluetooth connections and disconnections.
On macOS, read the log:

```console
screen /dev/tty.usbmodem* 115200
```

Press `Ctrl-A` and then `K` to stop `screen`.

The vendor configurator cannot build the custom host Bluetooth commands.
Use [SliceMK's firmware guide](https://docs.slicemk.com/firmware/zmk/wireless/guide/) for hardware and role changes.

## Framework voice dictation

`framework` uses converted ONNX Moonshine models with OpenVINO. The
`nix-config` packages `libmoonshine` and `moonshine-models-onnx` handle the
conversion and the session setup. Before switching the system, load the model
and transcribe an audio clip. The package's unit tests do not exercise model
inference.

The Pulse capture backend requests 100 ms recording latency and a 20 ms
processing interval. These settings are part of the pinned dictation package;
no runtime service override is needed. After switching, use the normal
RightCtrl leader and “start dictation” command to check first-text latency.
Leader-key monitoring also survives USB and Bluetooth keyboard reconnects;
there is no need to restart the service after changing keyboards.
The model only hears audio while RightCtrl is held (plus its grace period and
a 1 s pre-roll) or while dictating, so speech from a TV or call does not run
inference in the background.

The moonshine tray icon is green while dictating and red while it waits for
the start phrase. Click the green icon to stop dictation at once. Typing stops
even while the model is busy, and text from the open line is discarded. A click
on the red icon does nothing.

### Tuning dictation CPU threads

`dev.johnrinehart.voice-dictation.cpuThreads` sets the intra-op thread count
of each ONNX Runtime CPU session. The streaming model has five sessions, so a
value of N starts about 5×(N−1) worker threads. Pools sleep instead of
busy-spinning. ONNX Runtime's default (one pool per session sized to every
core, spinning) used 116 threads and about 12 cores to transcribe one speaker.
The best value depends on core count, memory bandwidth, and what shares the
machine, so measure it on each host:

1. Build `libmoonshine` once per candidate value (`cpuThreads = N` in an
   override) and load each build through the `moonshine_voice` bindings.
2. Replay a speech WAV (Moonshine's `test-assets/two_cities.wav`, 44 s,
   resampled to 16 kHz) as the daemon does: add 100 ms chunks at real-time
   pace and call `update_transcription()` after each one. Use the daemon's
   `Transcriber` options.
3. Record the time each `update_transcription()` call takes (its 95th
   percentile and maximum), whether the replay falls behind real time, and the
   process CPU time divided by the audio length (cores used).
4. Repeat with the GPU busy. On `framework-13-pro` the load was `llama-bench`
   (llama.cpp Vulkan, Qwen2.5-Coder-7B Q4_K_M, `-ngl 99 -p 2048 -n 256`).
5. Confirm the transcript is the same for every value, then pick the smallest
   value whose latency under load is close to the best. Also check that
   dictation running beside `llama-bench -p 512 -n 128` does not cut the LLM's
   tokens per second much.

Results on `framework-13-pro` (Ryzen AI 9 HX 370, 12 cores / 24 threads),
October 2026:

| Threads per session | p95 pass, GPU idle | p95 pass, LLM | Max pass, LLM | Cores used, idle / LLM |
|---|---|---|---|---|
| ORT default (spinning) | 289 ms | 476 ms | 914 ms | 12.3 / 19.3 |
| 1 | 323 ms | 622 ms | 1460 ms, fell 2.7 s behind | 0.5 / 1.0 |
| 2 | 204 ms | 373 ms | 840 ms | 0.6 / 1.1 |
| 4 | 136 ms | 259 ms | 599 ms | 0.8 / 1.5 |
| 8 | 148 ms | 234 ms | 548 ms | 1.4 / 2.1 |

Four threads was the choice: under load, 8 threads were only about 10% faster
and used about 40% more CPU. With dictation running, llama.cpp generated
14.9 tokens/s at four threads and 12.7 tokens/s with ORT's defaults,
against 16.9 tokens/s with no dictation.

## Framework 13 Pro (netboot)

`framework-13-pro` is a Framework Laptop 13 Pro with the Ryzen AI 9 HX 370
mainboard (2x48 GB DDR5, MediaTek MT7925, WisdPi 10G Ethernet card). It boots
over PXE and runs entirely from RAM: nothing is installed to its disk, and
every boot starts from the built system.

Desktop and userspace come from `dev.johnrinehart.profiles.framework`
(`nixos-modules/profiles/framework.nix`), which `framework` uses too: the Dell
monitor layout, daylight display, sound and
RNNoise, voice dictation, auto-suspend, v4l2loopback, chrony. Hardware is
nixos-hardware's `framework-amd-ai-300-series` plus
`nixos-configurations/framework-13-pro/hardware.nix`:

- Linux 7.3 or later (`linuxPackages_latest`). 7.3 carries the amdgpu
  vblank/flip rework behind freezes on the 13 Pro AMD and later Replay fixes
  for its panel; the RTL8159 in the WisdPi card needs 7.2 or later.
- udev rules that enable wakeup on the lid and power button
  ([nixos-hardware#1782](https://github.com/NixOS/nixos-hardware/issues/1782#issuecomment-6254883883)).
- The US wireless regulatory domain for the MT7925.
- GTT raised from half of RAM to 80 GiB (`ttm.pages_limit`), so the 890M
  can hold large local models.
- Voice dictation on ONNX Runtime's CPU provider: OpenVINO's GPU device is
  Intel graphics only.
- Netbooted: suspend, not suspend-then-hibernate
  (`dev.johnrinehart.system.suspendVerb`), as there is no swap to hibernate
  to. Installed: suspend-then-hibernate to a 96 GiB swap file inside the LUKS
  root (`/var/lib/swapfile`), with the image LZ4-compressed
  (`hibernate.compressor=lz4`) and swapped pages LZ4-compressed in RAM first
  (zswap). systemd records the file's location in the `HibernateLocation`
  EFI variable, so no `resume_offset=` is set.

Left out on purpose: `amdgpu.dcdebugmask` beyond nixos-hardware's PSR bit
(this panel uses Replay; set `hardware.amdgpu.dcDebugMask.disableReplay` if
it shows corruption), nixos-hardware's classic-chassis speaker tuning (the
Pro's speakers differ), and the RTL8159 PHY firmware, which linux-firmware
does not ship; without it the card links at up to 5 Gbit/s, near what the
AMD board's 10 Gbit/s USB ports carry anyway.

The work layer (Git identities, AWS, the secretspec database, repod fetching,
the Mac's SSH key) is added downstream, as for the `mbp-apple-silicon` guest.

`dev.johnrinehart.wifiAccessPoint` (`nixos-modules/wifi-access-point.nix`)
makes the laptop a hub: an iwd access point whose clients reach all networks
that the laptop reaches (the wired uplink, the tailnet and its subnet routes,
Nebula, and interfaces that come later).
The access point is off until you start it, as root:

```bash
iwctl device <interface> set-property Mode ap
iwctl ap <interface> start-profile <ssid>
iwctl ap <interface> stop                         # and back:
iwctl device <interface> set-property Mode station
```

- iwd 3.12 sends to access point clients at legacy 802.11g rates and its DHCP
  server advertises no router. `patches/iwd/` (all iwd hosts) corrects both, adds
  802.11ac at 80 MHz and adds `[General].Hidden`. iwd thus builds locally. Its
  unit tests run against the build kernel, so patch 0007 skips the EAP-SIM/AKA
  HMAC cases when AF_ALG has no HMAC, as the other tests do. The series goes
  upstream; remove it when a released iwd has it.
- impala opens in the current mode of the device, so it does not stop a running
  access point. Ctrl+q shares the running access point as a Wi-Fi QR code, and
  Tab shows the passphrase (`patches/impala/`).
- iwd's DHCP server gives the access point `address` (default
  `192.168.200.1/24`) and leases the rest of the /24 with the laptop as router
  and DNS server. systemd-resolved answers on that address, so clients get the
  split DNS of the laptop.
- The laptop masquerades clients on every egress interface except the access
  point, and forwards nothing back onto it. An ip rule at priority 5200 keeps
  the subnet in the main table ahead of Tailscale's table 52.
- The passphrase is `wifi-ap-passphrase` in `sopsFile`. sops-nix writes the
  profile to `/var/lib/iwd/ap/<ssid>.ap`, root-only.

### Installing to disk

`framework-13-pro` is the same system installed on the laptop's NVMe drive
(`nixos-configurations/framework-13-pro/{default,disko}.nix`); the netbooted
system, `framework-13-pro-netboot`, carries its closure and an
`install-to-disk` command (`dev.johnrinehart.netboot.installer.target`):

```bash
sudo install-to-disk          # shows the disk, asks before erasing it
```

It runs the target's disko script, which erases `/dev/nvme0n1` and lays out
a 10 GiB ESP at `/boot` and LUKS2 over the rest, with ext4 at `/`. It asks
twice for the LUKS passphrase. Then it runs `nixos-install`
from the local store; no network is needed. ext4 is mounted `noatime` and
formatted with `fast_commit`, for the many small reads, writes and fsyncs of
`nix eval`, `git fetch` and the Nix store as well as large model files; TRIM
reaches the drive through LUKS (`allowDiscards`) in fstrim's weekly batches,
and `bypassWorkqueues` skips dm-crypt's queues, which only add latency on
NVMe. The installed system unlocks LUKS in stage 1 and boots with
lanzaboote's signed systemd-boot (see "Endpoint security").

### Endpoint security

The installed system, and not the netbooted one, imports
`nixos-configurations/framework-13-pro/endpoint-security.nix`. That module
sets this baseline:

- Secure Boot with lanzaboote and keys that the machine makes for itself.
  The boot menu editor is off. If
  `dev.johnrinehart.endpointSecurity.initrdRootHashedPassword` is set (it
  defaults to `rootHashedPassword`), each generation also gets a
  password-protected `maintenance` boot entry (see "Framework maintenance
  boot entry").
- The kernel arguments `iommu.passthrough=0` and `iommu.strict=1`, so that
  device DMA always goes through the IOMMU.
- USBGuard. It blocks each USB device, also the devices that are present at
  boot, unless a rule allows it. The module allows devices on ports that ACPI
  marks hardwired or not used, the SliceMK keyboard (by serial), its dongle
  (by name) and the YubiKey 5 (by name). Stage 1 has no Bluetooth, so type the LUKS passphrase on
  the built-in keyboard or on the SliceMK through its USB cable or dongle.
  USBGuard does not run in stage 1. Its rules keep the SliceMK working at
  tuigreet and in the session.
- An assertion that the root file system is on LUKS. disko formats it as
  LUKS2.
- An assertion that the firewall is on. The NixOS firewall drops all inbound
  traffic that no rule opens.
- A desktop lock after 5 minutes of idle time
  (`dev.johnrinehart.endpointSecurity.screenLockSeconds`).
- An assertion that Tailscale is on.

A downstream (work) flake supplies the values that identify the
organisation. These values include its monitoring agents, the Tailscale
settings, the USBGuard rules for other devices and the location of the
recovery keys.

Do these steps by hand after `install-to-disk`:

1. In the BIOS, erase the Secure Boot keys. This puts the firmware in Setup
   Mode.
2. Boot the disk with Secure Boot off. The first boot creates the keys in
   `/var/lib/sbctl`. If the firmware is in Setup Mode, it also signs the ESP,
   stages the keys there and reboots; systemd-boot then enrolls the keys,
   with Microsoft's keys. If the firmware is not in Setup Mode, it does not
   reboot: `journalctl -u prepare-sb-auto-enroll` says so. Do step 1 and
   boot again.
3. Turn on Secure Boot in the BIOS. Make sure that `sbctl status` shows
   "Secure Boot: Enabled".
4. Copy the keys in `/var/lib/sbctl` to the key store of the organisation.
   `nix run .#framework-13-pro-secure-boot-keys -- john@<laptop>`, from a
   checkout whose `secretspec.toml` declares the `FRAMEWORK_13_PRO_SECURE_BOOT_*`
   keys, copies them into KeePassXC and compares the stored values.
5. Add a recovery key to LUKS with
   `sudo systemd-cryptenroll --recovery-key /dev/nvme0n1p2`. Keep the key
   where the organisation tells you to keep it.
6. Set a supervisor password in the BIOS. Without it, a person at the
   keyboard can turn off Secure Boot.
7. Make sure that
   `cat /sys/bus/thunderbolt/devices/domain*/iommu_dma_protection` shows
   `1`. This value shows that the firmware supplies DMA protection.
8. Change the account password. The first password is `john`.

After a reinstall, do step 1 again or restore the earlier keys to
`/var/lib/sbctl` before the first boot.

### Firmware settings

BIOS 4.02 or later (the Pro chassis's touchpad, touch panel and battery need
it). In the BIOS: Boot > Network Stack enabled, Secure Boot disabled (iPXE is
not signed; the installed system turns it back on, see "Endpoint security").
The firmware PXE boots through its Realtek USB UNDI driver:
the WisdPi card ("network media not present") and ASIX dongles do not work;
an RTL8153/RTL8156 dongle or Framework's 2.5G card does. The iPXE script
runs `ifclose` before `boot`: with the firmware's network driver still open,
the kernel's EFI stub hangs right after "Measured initrd data into PCR 9". Without an EFI system partition fwupd cannot stage
capsule updates; update the BIOS from Framework's EFI shell package on a USB
stick.

### Serving

```bash
nix run .#netboot -- framework-13-pro-netboot
```

`netboot NAME` builds `nixosConfigurations.NAME.config.system.build.netboot`
(any configuration that imports `nixosModules.netboot`: `bzImage`, `initrd`,
`netboot.ipxe` and `ipxe.efi`) and serves it. dnsmasq answers DHCP and
TFTP, darkhttpd serves the kernel and initrd over HTTP on port 8080, and
the app asks sudo for the ports. The firmware fetches iPXE (`snponly.efi`,
which drives the card through the firmware's own network stack) over TFTP,
and iPXE fetches the kernel and initrd over HTTP.

Without options it picks the one wired interface that has a link and no
default route, and a mode from that interface's address. With a routable
IPv4 address it uses proxy DHCP: the network's own DHCP server keeps
handing out addresses and dnsmasq only adds the boot information, so this
is safe on a shared LAN. With none (a cable straight to the laptop) it
becomes the DHCP server for `10.42.0.100`-`10.42.0.150` and adds
`10.42.0.1` to the interface while it serves. `--interface`, `--mode
proxy|dhcp`, `--address`, `--dhcp-range` and `--http-port` override that;
`--append` adds kernel arguments, `--print-config` shows the dnsmasq
configuration without building, and `--flake` looks NAME up in another
flake. Arguments after `--` go to `nix build` (for example `--builders`
on a host that cannot build x86_64-linux). It runs on Linux and macOS; the
host's firewall must let in UDP 67, 69 and 4011 and TCP 8080 on that
interface.

Downstream flakes get the same app looking NAME up in themselves with
`lib.mkNetbootApps self` (and `lib.mkNetbootPackages self`).

### The initrd

nixpkgs' netboot module packs the system closure into one squashfs inside
the initrd, a newc cpio archive whose file size field cannot reach 4 GiB.
This closure compresses to more than that, so `nixosModules.netboot`
(`nixos-modules/netboot`) packs it into `dev.johnrinehart.netboot.storeParts`
squashfs images (default 8) of at most 3.75 GiB of files each, mounts each
under `/nix/.ro-store/part-N` in stage 1 and joins them as the lower layers
of the `/nix/store` overlay. A build whose closure does not fit fails and
names the part count it needs. The initrd is the stage 1 initrd followed by
an uncompressed cpio archive of the parts.

The current initrd is 6.5 GB. Booting holds it about three times at once
(iPXE's download, the kernel's copy, the unpacked parts), so it needs about
20 GB of RAM; an emulated client with 18 GB failed in the kernel's EFI stub
with EFI_OUT_OF_RESOURCES.

Everything lives in RAM: the store parts unpacked from the initrd, and every
write since boot (`/` and the store's upper layer are tmpfs). The account
password is `john` from each boot (`users.users.john.initialPassword`; the
shadow file is rebuilt every boot), so SSH accepts keys only.

## Nebula lighthouse installation

`nixosConfigurations.nebula-lighthouse` defines the x86_64 DigitalOcean
custom-image guest. Disko defines the disk layout in
`nixos-configurations/nebula-lighthouse/disko.nix`. The GPT disk has a 1 MiB
GRUB BIOS boot partition, a 2 GiB vfat `/boot`, and an ext4 root.
DigitalOcean custom images do not support UEFI or IPv6.

Build `.#nixosConfigurations.nebula-lighthouse.config.system.build.diskoImagesScript`
on an x86_64 Linux builder, then execute the script from a scratch directory.
It creates `main.raw` **in that directory**, not in the Nix store. The image
is an 8 GiB sparse BIOS-bootable NixOS disk. Compress it with
`gzip -c main.raw > main.img.gz` before upload. The intended
`s-1vcpu-2gb` Droplet has a 50 GiB disk. On first boot, NixOS grows the root
partition and ext4 filesystem to fill that disk. Do not run the destructive
Disko installer against an existing Droplet.

The guest uses IPv4 DHCP, the pinned DigitalOcean guest profile, and
cloud-init with ConfigDrive before DigitalOcean metadata. NixOS handles
network configuration and first-boot SSH host-key generation. Cloud-init
imports the Droplet's SSH public keys. It skips ConfigDrive's per-instance
scripts because DigitalOcean supplies an empty script and an Ubuntu-specific
machine-ID script. The `john@nixos` key remains authorized for root without
metadata, including local QEMU boots. The image contains no SSH host private
key or Nebula credentials. Test a disposable copy of `main.raw` with BIOS
firmware, not OVMF. Booting the upload image itself persists guest identity
in the template.

### The `mycelium` overlay

The Nebula network is named `mycelium` (tun device `nebula.mycelium`, unit
`nebula@mycelium`). Its CA only signs addresses in `10.77.0.0/24`. Hosts use
the `nix-config` `dev.johnrinehart.mycelium` module. The lighthouse sets
`role = "lighthouse"` to run the registry and relay.

Certificates carry the identity: the name becomes the host's DNS label and
the networks its overlay address. Every host except the lighthouse carries
the `peer` group. Hosts accept inbound traffic only from `peer`, so the
lighthouse can never open a connection to a host; contact always starts from
a host. The lighthouse's own outbound rules are empty as a second layer.
Discovery, hole punching and relaying are Nebula control traffic and are not
affected.

`framework` (`framie`, `10.77.0.2/24`) contacts the lighthouse at `10.77.0.1`
through `nebula-lighthouse.johnrinehart.dev:4242` from an ephemeral UDP port.
It accepts ICMP and TCP 22 from peers. It sends ICMP, HTTPS, and SSH on TCP
22, 2222, and 8022 to peers.
It sends DNS and HTTPS to the lighthouse. It answers punch notifications and
uses the lighthouse, also a Nebula relay, when a direct tunnel fails.

`thinkpad_w510` (`thinkie`, `10.77.0.8/24`) uses the module defaults. It
accepts ICMP and TCP 22 from peers and sends ICMP and SSH on TCP 22 to peers.

`uz801-0` (`10.77.0.11/24` peer + `10.77.0.10/24` headless lighthouse/relay at
`uz801-0.nebula.johnrinehart.dev:4242`) is a Yiming UZ801 v3 MixOS stick
declared under `mixosConfigurations.uz801-0` using `mixosModules.sops`,
`mixosModules.mycelium` (`role = "peer"`, `lighthouseService.enable = true`,
`lighthouseService.relay.enable = true`), and `mixosModules.cloudflare-ddns`
via `nixos-uz801` (fetched lazily at evaluation time with `builtins.getFlake`). Its peer Nebula config lives at
`/etc/nebula/config.yml`, its headless strict lighthouse config
(`tun.disabled = true`, no `peer` group, empty firewall rules) lives at
`/etc/nebula/lighthouse.yml`, and its credentials (`nebula-ca`, `nebula-cert`,
`nebula-key`, `nebula-lighthouse-cert`, `nebula-lighthouse-key`,
`cloudflare-api-token`) live encrypted in `secrets/uz801-0.yaml` and decrypt
into `/run/secrets/` at boot using `/state/sops/age-key.txt`. `uz801-cf-ddns`
updates the DNS `A` record at startup, on IPv4 network changes, and every 5
minutes.

`darwinConfigurations.maryna-mbp` (`10.77.0.16/24`, peer group `peer`) runs
Mycelium on Maryna's Apple Silicon MacBook Pro with `darwinModules.mycelium`
and `sops-nix`. The module runs Nebula as the `org.nixos.nebula-mycelium`
launchd daemon, routes `mycelium.internal` and `mycelium.nebula.johnrinehart.dev`
through `/etc/resolver/`, and installs the Mycelium TLS CA. Determinate Nix
remains unmanaged (`nix.enable = false`). Its credentials reside encrypted in
`secrets/nebula-maryna-mbp.yaml` and decrypt with `/etc/ssh/ssh_host_ed25519_key`.
Deploy from scratch or update in place on that Mac with:

```bash
nix run github:johnrichardrinehart/nix-config#provision-maryna-mbp
```

The module routes `mycelium.nebula.johnrinehart.dev` and `mycelium.internal`
to the lighthouse. Each peer is available as `<peer>.mycelium.internal`.
Enabled Mycelium hosts trust the module's public TLS CA by default.
Set `dev.johnrinehart.mycelium.trustCA.enable = false` to disable that trust.
Set `trustCA.bundle` to replace the public CA bundle.
Framework uses the default bundle. The lighthouse explicitly disables CA trust.
The module stores the public CA and revocations under `nixos-modules/nebula/mycelium/`.

### Peer registry, DNS and dashboard

The lighthouse polls its Nebula debug console (localhost only, keys
generated on the lighthouse under `/var/lib/nebula-console` and
`/var/lib/nebula-registry`) every 10 seconds and keeps every certificate it
has ever seen in `/var/lib/nebula-registry/registry.json`. A peer is online
while it has a tunnel to the lighthouse and goes offline after 30 seconds
without one; events (first seen, online, offline, address and certificate
changes, archive and restore) are kept for 365 days, peers forever.

DNS for `mycelium.nebula.johnrinehart.dev` comes from that history:
`<certificate name>.mycelium.nebula.johnrinehart.dev`, for example
`framework.mycelium.nebula.johnrinehart.dev` and
`lighthouse.mycelium.nebula.johnrinehart.dev`. It is served on `10.77.0.1:53`,
reachable only through Nebula. Hosts route both private Mycelium zones to
the lighthouse with systemd-resolved. Other names resolve as before.
Clients without split DNS send every lookup to `10.77.0.1`.
The registry forwards queries outside the overlay to `1.1.1.1` and then `9.9.9.9`.
The lighthouse and those resolvers see those queries.

`https://lighthouse.mycelium.internal/` and
`https://lighthouse.mycelium.nebula.johnrinehart.dev/` show peers inside the caller's certificate networks.
`/api/peers` returns the same view as JSON.
The registry identifies the caller from its source overlay address.

Each row shows the certificate fingerprint prefix and flags identity collisions:

- **superseded by `<fingerprint>`**: a certificate with the same name was
  first seen later. Rotation leaves the old row.
- **duplicate**: another certificate with the same name is online at the same
  time. Either one identity runs on several machines or an old certificate
  is still deployed.
- **`<address>` also held by `<name>`**: an unarchived certificate with
  another name carries the same overlay address.

Archiving hides a certificate from the **Active** view, the counts, the
address-collision flags, and DNS. The row and its history remain under
**Archived** and in `/api/peers` (`archived_at`, `archived_by`). Only offline
certificates can be archived. An archived certificate that connects again is
restored automatically, with a `restored`/`reconnected` event. Archive and
restore are available to callers whose **connected** certificate carries a
group in `dev.johnrinehart.mycelium.registry.adminGroups` (default
`registry-admin`); everyone else gets a read-only view. Requests must be
same-origin JSON `POST`s to `/api/archive` or `/api/restore` with
`{"fingerprint": "…"}`. To grant access, re-sign the administrator's host
certificate with `-groups peer,registry-admin`.

The private hostname uses `dev.johnrinehart.mycelium.serverTLS`.
Install its Mycelium-CA certificate at `/var/lib/mycelium-tls/server.crt`.
Install its separate server key at `/var/lib/mycelium-tls/server.key`, owned by root with group `nebula-registry` and mode `0440`.
Give that group access to the parent directory.
Use the reusable `mycelium-tls` signer from `packages/mycelium-tls`.
Keep the CA signing key on the deployment machine.
Restart `nebula-registry.service` after certificate renewal.

SNI selects the private certificate without replacing the public ACME identity.
The public certificate uses ACME DNS-01 through Cloudflare.
Install `CF_DNS_API_TOKEN=…` in `/var/lib/lighthouse-acme/cloudflare.env` with owner root and mode `0400`.
Then run `systemctl start acme-order-renew-lighthouse.mycelium.nebula.johnrinehart.dev`.

To add a host: sign a certificate with `-groups peer` and an address in
`10.77.0.0/24`. Deploy its credentials through `dev.johnrinehart.mycelium` and switch the host.
The host appears in the registry, DNS, and dashboard as soon as it connects.

### Credentials

`secrets/nebula-ca.yaml` contains the encrypted CA signing key.
`secrets/nebula-framework.yaml` contains the public CA certificate and
`framie`'s signed certificate and private key. Both files use the Framework
SSH host key as their only age recipient. The former administrator age
identity cannot decrypt either file.
`secrets/nebula-thinkie.yaml` holds the same keys for `thinkie`. Its age
recipients are the Framework and Thinkie SSH host keys, so Framework can
re-encrypt it and Thinkie can decrypt it at activation.
sops-nix installs each host's node files under `/run/secrets` for Nebula: `dev.johnrinehart.mycelium.sopsFile`
names a sops file with the keys `nebula-ca`, `nebula-cert` and `nebula-key`, and
the module installs them as `0440 root:nebula-mycelium` and uses them. Never copy
the CA signing key to the lighthouse or mount it in the Nebula service. The
lighthouse's own certificate and key live in `/var/lib/nebula/` on the
lighthouse only.

Old Git revisions remain encrypted to their original recipient. Rekeying
the current file does not revoke access to those revisions.

Keep a secure recovery copy of the Framework SSH host key. Without it,
neither current encrypted file can be decrypted. Before rotating that key,
re-encrypt both files to the new age recipient while the old key is
available. Verify decryption with the new key before retiring the old key.

To issue a new host certificate, decrypt the CA key as root on Framework
into a root-only tmpfs directory. Set `SOPS_AGE_KEY_CMD` to the absolute
`ssh-to-age` path followed by
`-private-key -i /etc/ssh/ssh_host_ed25519_key`. SOPS captures the native
age identity that the command writes to standard output. Do not copy the
SSH private key into the repository or a user directory. Use
`nebula-cert sign` with
`-ca-crt`, `-ca-key`, `-name`, `-networks <host-address>/24` and, for every
host except the lighthouse, `-groups peer`.
Verify the result with `nebula-cert verify`. Encrypt the new certificate
and host key before updating the configuration. Remove the plaintext files
from tmpfs. The CA signing key stays outside the runtime Nebula service.

On `framie`, build `.#nixosConfigurations.framework.config.system.build.toplevel`.
Switch with `sudo nixos-rebuild switch --flake .#framework` when root access
is available. Verify `nebula@mycelium.service`, `nebula.mycelium`, and a
connection to `10.77.0.1` before removing the imported DigitalOcean image.

The lighthouse holds only the public CA certificate and its own signed
certificate and private key under `/var/lib/nebula/`. Their modes are
`0640 root:nebula-mycelium`. Never put a host's private key or the CA key
in an unencrypted repository file. Before the CA expires, create a new CA
and sign new certificates for both hosts. Update the two encrypted files,
replace the lighthouse files through pinned SSH, and switch `framework`.
Verify peer connectivity before retiring the old CA.
