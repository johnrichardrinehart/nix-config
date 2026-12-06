# Glow v3.1.0 adds native inline images (Kitty graphics protocol / Sixel)
# and OSC 66 text-sized headings. Nixpkgs still ships 2.1.2/3.0.0.
# Drop this package once nixpkgs carries glow >= 3.1.0 with monstar and
# piped-stdin /dev/tty graphics probing.
{
  lib,
  buildGo127Module,
  fetchFromGitHub,
  installShellFiles,
  makeWrapper,
  stdenv,
}:

buildGo127Module (finalAttrs: {
  pname = "glow";
  version = "3.1.0";

  src = fetchFromGitHub {
    owner = "charmbracelet";
    repo = "glow";
    rev = "v${finalAttrs.version}";
    hash = "sha256-zLD6bUWxGmKmgOSKKlxReKomWt/avLRVeSR/b9pTLsc=";
  };

  patches = [
    ../patches/glow-monstar-and-stdin-tty.patch
  ];

  vendorHash = "sha256-YgfNleFT9/i18CCdKxg+bUX9pYlAsr6hCa1CJuurT4w=";

  nativeBuildInputs = [
    installShellFiles
    makeWrapper
  ];

  ldflags = [
    "-s"
    "-w"
    "-X=main.Version=${finalAttrs.version}"
  ];

  # Run unit tests for graphics/text-sizing/utils detection while skipping
  # network-dependent tests if any.
  checkFlags = [
    "-run=TestProtocolFromEnvironment|TestParseQueryResponse|TestHasDA1Response|TestFileBaseURL|TestGraphicsQuery|TestApplyTextSizing|TestAddHeadingSizeMarkers"
  ];

  postInstall =
    lib.optionalString (stdenv.buildPlatform.canExecute stdenv.hostPlatform) ''
      installShellCompletion --cmd glow \
        --bash <($out/bin/glow completion bash) \
        --fish <($out/bin/glow completion fish) \
        --zsh <($out/bin/glow completion zsh)
    ''
    + ''
      wrapProgram $out/bin/glow \
        --set-default GLOW_TEXT_SIZING off
    '';

  meta = {
    description = "Render markdown on the CLI, with pizzazz";
    homepage = "https://github.com/charmbracelet/glow";
    changelog = "https://github.com/charmbracelet/glow/releases/tag/v${finalAttrs.version}";
    license = lib.licenses.mit;
    mainProgram = "glow";
  };
})
