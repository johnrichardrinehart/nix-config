# secretspec 0.22 without its test suite: two Claude Code integration tests
# (tests/claude_integration.rs) fail in the Darwin build sandbox, which makes
# nixpkgs' package unbuildable on this platform.
{
  aws-lc,
  lib,
  pkg-config,
  rustPlatform,
  fetchCrate,
}:
rustPlatform.buildRustPackage (finalAttrs: {
  pname = "secretspec";
  version = "0.22.0";

  src = fetchCrate {
    inherit (finalAttrs) pname version;
    hash = "sha256-SoqZ53c31tHodUPxdZHlXirCElRBe2brrbjH4/aWkaE=";
  };

  cargoHash = "sha256-bUdk7mNGyjODIHNJn3fmxYZlNVU+O+/Xj7WtBQovhPI=";

  nativeBuildInputs = [ pkg-config ];
  buildInputs = [ aws-lc ];

  doCheck = false;

  meta = {
    description = "Declarative secrets, every environment, any provider";
    homepage = "https://secretspec.dev";
    license = lib.licenses.asl20;
    mainProgram = "secretspec";
  };
})
