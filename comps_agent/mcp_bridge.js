const fs = require("fs");
const path = require("path");

function respond(payload) {
  process.stdout.write(JSON.stringify(payload));
}

function fail(error) {
  respond({ok: false, error: String((error && error.message) || error)});
}

try {
  const request = JSON.parse(fs.readFileSync(0, "utf8"));
  const skillDir = process.env.IFIND_MCP_SKILL_DIR || "";
  if (!skillDir) {
    throw new Error("IFIND_MCP_SKILL_DIR is not configured");
  }

  const candidates = [
    path.join(skillDir, "scripts", "call-node.js"),
    path.join(skillDir, "call-node.js"),
  ];
  const bridgePath = candidates.find((candidate) => fs.existsSync(candidate));
  if (!bridgePath) {
    throw new Error(
      `iFinD Skill bridge not found; expected ${candidates.join(" or ")}`
    );
  }
  const bridge = require(bridgePath);
  const run = async () => {
    if (request.mode === "list_tools") {
      return await bridge.listTools(request.server_type);
    }
    if (request.mode === "call") {
      return await bridge.call(
        request.server_type,
        request.tool_name,
        request.params || {}
      );
    }
    throw new Error("unknown bridge mode");
  };

  run().then(respond).catch(fail);
} catch (error) {
  fail(error);
}
