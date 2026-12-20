/*
   RepoAtlas docs: MCP setup builder (mcp.html).
   Builds a client configuration from two paths, entirely in the browser. Progressive
   enhancement: without JavaScript the static snippets stay visible and the builder stays hidden.
   Output is written with textContent only, so typed text can never become markup.
*/
(function () {
  "use strict";

  var CLIENTS = {
    "claude-code": { where: "Run this in a terminal. Add --scope project to share it with your team through .mcp.json.", kind: "claude" },
    "claude-desktop": { where: "Merge into claude_desktop_config.json (Settings → Developer → Edit Config), then restart Claude Desktop.", kind: "json" },
    cursor: { where: "Save as .cursor/mcp.json in your repository (or ~/.cursor/mcp.json for every project).", kind: "json" },
    vscode: { where: "Save as .vscode/mcp.json in your repository, then start the server from the MCP view.", kind: "vscode" },
    windsurf: { where: "Merge into ~/.codeium/windsurf/mcp_config.json, then refresh MCP servers.", kind: "json" },
    codex: { where: "Append to ~/.codex/config.toml.", kind: "toml" },
    generic: { where: "Most MCP clients accept this mcpServers block. Use the stdio transport.", kind: "json" }
  };

  function shQuote(s) {
    return /^[\w@%+=:,./~-]+$/.test(s) ? s : "'" + s.replace(/'/g, "'\\''") + "'";
  }
  function tomlStr(s) {
    return '"' + s.replace(/\\/g, "\\\\").replace(/"/g, '\\"').replace(/[\u0000-\u001f]/g, "") + '"';
  }
  function trimPath(s) {
    s = (s || "").trim();
    return s.length > 1 ? s.replace(/[\\/]+$/, "") : s;
  }
  function isAbsolute(s) {
    return /^\//.test(s) || /^[A-Za-z]:[\\/]/.test(s) || /^\\\\/.test(s);
  }
  function joinBackend(atlas) {
    var sep = /^[A-Za-z]:\\|^\\\\/.test(atlas) ? "\\" : "/";
    return atlas + sep + "backend";
  }

  function args(backend, repo, allowMap) {
    var a = ["run", "--directory", backend, "--extra", "mcp", "python", "-m", "app.mcp_server", "--root", repo];
    if (allowMap) a.push("--allow-map-write");
    return a;
  }

  function render(client, atlas, repo, allowMap) {
    var backend = joinBackend(atlas);
    var a = args(backend, repo, allowMap);
    var kind = CLIENTS[client].kind;
    if (kind === "claude") {
      return "claude mcp add repoatlas -- uv " + a.map(shQuote).join(" ");
    }
    if (kind === "toml") {
      return "[mcp_servers.repoatlas]\ncommand = \"uv\"\nargs = [" + a.map(tomlStr).join(", ") + "]";
    }
    var server = { command: "uv", args: a };
    if (kind === "vscode") {
      return JSON.stringify({ servers: { repoatlas: { type: "stdio", command: "uv", args: a } } }, null, 2);
    }
    return JSON.stringify({ mcpServers: { repoatlas: server } }, null, 2);
  }

  function copyText(text, btn) {
    var done = function () {
      btn.textContent = "Copied";
      btn.classList.add("copied");
      setTimeout(function () { btn.textContent = "Copy"; btn.classList.remove("copied"); }, 1600);
    };
    var fallback = function () {
      var ta = document.createElement("textarea");
      ta.value = text; ta.setAttribute("readonly", ""); ta.style.position = "fixed"; ta.style.opacity = "0";
      document.body.appendChild(ta); ta.select();
      var ok = false;
      try { ok = document.execCommand("copy"); } catch (e) { ok = false; }
      document.body.removeChild(ta);
      if (ok) done(); else { btn.textContent = "Select and copy"; }
    };
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(text).then(done, fallback);
    } else {
      fallback();
    }
  }

  function init() {
    var root = document.querySelector("[data-mcp-builder]");
    if (!root || !window.JSON) return;
    var clientEl = root.querySelector("[data-mcp-client]");
    var atlasEl = root.querySelector("[data-mcp-atlas]");
    var repoEl = root.querySelector("[data-mcp-repo]");
    var mapEl = root.querySelector("[data-mcp-map]");
    var whereEl = root.querySelector("[data-mcp-where]");
    var warnEl = root.querySelector("[data-mcp-warn]");
    var out = root.querySelector("[data-mcp-output] code");
    var copyBtn = root.querySelector("[data-mcp-copy]");
    var key = "repoatlas-docs-mcp";

    try {
      var saved = JSON.parse(localStorage.getItem(key) || "null");
      if (saved && typeof saved === "object") {
        if (CLIENTS.hasOwnProperty(saved.client)) clientEl.value = saved.client;
        if (typeof saved.atlas === "string") atlasEl.value = saved.atlas.slice(0, 500);
        if (typeof saved.repo === "string") repoEl.value = saved.repo.slice(0, 500);
        mapEl.checked = saved.map === true;
      }
    } catch (e) { /* storage blocked or corrupt: keep defaults */ }

    function update() {
      var client = CLIENTS.hasOwnProperty(clientEl.value) ? clientEl.value : "claude-code";
      var atlas = trimPath(atlasEl.value).slice(0, 500);
      var repo = trimPath(repoEl.value).slice(0, 500);
      var warnings = [];
      [["RepoAtlas folder", atlas], ["Repository", repo]].forEach(function (pair) {
        if (!pair[1]) warnings.push(pair[0] + " is empty.");
        else if (pair[1].charAt(0) === "~") {
          if (CLIENTS[client].kind !== "claude") warnings.push(pair[0] + ": JSON and TOML configs do not expand ~. Use the full path.");
        } else if (!isAbsolute(pair[1])) warnings.push(pair[0] + " should be an absolute path.");
      });
      out.textContent = render(client, atlas || "/abs/path/Repoatlas", repo || "/abs/path/to/your-repo", mapEl.checked);
      whereEl.textContent = CLIENTS[client].where;
      warnEl.textContent = warnings.join(" ");
      warnEl.hidden = !warnings.length;
      try {
        localStorage.setItem(key, JSON.stringify({ client: client, atlas: atlas, repo: repo, map: mapEl.checked }));
      } catch (e) { /* ignore */ }
    }

    [clientEl, atlasEl, repoEl, mapEl].forEach(function (el) {
      el.addEventListener("input", update);
      el.addEventListener("change", update);
    });
    copyBtn.addEventListener("click", function () { copyText(out.textContent, copyBtn); });

    update();
    root.hidden = false;
    var staticBlock = document.querySelector("[data-mcp-static]");
    if (staticBlock) {
      var note = staticBlock.querySelector("p");
      if (note) note.textContent = "Prefer to copy by hand? These are the same configurations with placeholder paths.";
    }
  }

  if (document.readyState !== "loading") init(); else document.addEventListener("DOMContentLoaded", init);
})();
