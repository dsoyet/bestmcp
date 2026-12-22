{ lib, python313Packages }:

let
  py = python313Packages;
in
py.buildPythonApplication {
  pname = "bestmcp";
  version = "0.1.0";
  pyproject = true;
  src = lib.fileset.toSource {
    root = ./.;
    fileset = lib.fileset.unions [
      ./pyproject.toml ./LICENSE ./config.example.toml
      (lib.fileset.fileFilter (file: file.hasExt "py") ./tests)
      (lib.fileset.fileFilter (file: file.hasExt "py") ./src)
    ];
  };
  build-system = [ py.hatchling ];
  dependencies = with py; [
    mcp_1 httpx pydantic uvicorn vnpy tqsdk imapclient qrcode
  ];
  nativeCheckInputs = [ py.pytestCheckHook ];
  pythonImportsCheck = [ "bestmcp.server" "vnpy.rpc" "tqsdk" ];
  meta = {
    description = "Personal Streamable HTTP MCP server for financial research and notifications";
    mainProgram = "bestmcp";
    platforms = [ "x86_64-linux" ];
  };
}
