"""Wave 10 regression tests for Verify Bundle fast default and neutral error handling (v0.1.7)."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import unittest

APP = Path(__file__).resolve().parents[1]


class Wave10TorrentUiFixesTests(unittest.TestCase):
    def test_verify_bundle_defaults_fast_and_errors_are_not_corrupt(self):
        manifest = json.loads((APP / "rocko-app.json").read_text("utf-8"))
        self.assertEqual(manifest["version"], "0.1.7")

        js = (APP / "ui" / "app.js").read_text("utf-8")
        self.assertIn("verifyTorrentBundle(id, { verifySha256: false })", js)
        self.assertIn("verifyTorrentBundle(id, { verifySha256: true })", js)
        self.assertIn("text: 'Deep SHA-256'", js)
        self.assertIn("{ status: 'error', message }", js)
        self.assertNotIn("{ status: 'corrupt', error:", js)

        node = shutil.which("node")
        if node:
            script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

let raw = fs.readFileSync('ui/app.js', 'utf8');
raw = raw.replace(/^import[\s\S]*?from '\.\/bridge\.js';/m, '');
raw = raw.replace(/wireEvents\(\);[\s\S]*$/m, '');

const calls = [];
let shouldFail = false;
const fakeHost = {
  async invoke(tool, args) {
    calls.push({ tool, args });
    if (shouldFail) throw new Error('Bridge request timed out after 30000ms');
    return { ok: true, status: 'valid', ready: true, portable_storage_ok: true, disk_space_ok: true, free_bytes: 1024 };
  }
};
function makeEl() {
  return {
    children: [], dataset: {}, className: '', textContent: '', value: '', checked: false, hidden: false,
    appendChild(c) { this.children.push(c); return c; },
    replaceChildren(...items) { this.children = items; },
    setAttribute() {}, addEventListener() {}, remove() {},
  };
}
const byId = new Map();
const document = {
  getElementById(id) { if (!byId.has(id)) byId.set(id, makeEl()); return byId.get(id); },
  createElement: () => makeEl(),
  createTextNode: String,
  querySelectorAll: () => [],
};
const ctx = vm.createContext({
  document, fakeHost, setTimeout: () => 0, clearInterval() {}, setInterval: () => 0,
  connect: () => fakeHost, unwrapResponse: x => x, MAX_BRIDGE_BYTES: 32768,
  BridgeError: class BridgeError extends Error {},
});
vm.runInContext(raw + '\nhost = fakeHost;\n', ctx);

(async () => {
  // Default fast bundle verify sends verify_sha256: false
  await ctx.verifyTorrentBundle('t-fast', { verifySha256: false });
  assert.equal(JSON.stringify(calls[0]), JSON.stringify({ tool: 'bundle_verify', args: { torrent_id: 't-fast', verify_sha256: false } }));
  assert.equal(vm.runInContext("state.bundleVerifyResults['t-fast'].status", ctx), 'valid');

  // Timeout/RPC error records status: 'error' with message and neutral pill tone (NOT 'corrupt' / pill-danger)
  shouldFail = true;
  await ctx.verifyTorrentBundle('t-slow', { verifySha256: true });
  assert.equal(JSON.stringify(calls[1]), JSON.stringify({ tool: 'bundle_verify', args: { torrent_id: 't-slow', verify_sha256: true } }));
  const errState = vm.runInContext("state.bundleVerifyResults['t-slow']", ctx);
  assert.equal(errState.status, 'error');
  assert.match(errState.message, /timed out/i);
  assert.equal(ctx.bundleStatusTone('error'), '');
  assert.equal(ctx.bundleStatusTone('corrupt'), 'pill-danger');
})().catch(e => { console.error(e); process.exit(1); });
"""
            proc = subprocess.run([node, "-e", script], cwd=str(APP), capture_output=True, text=True, timeout=20)
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)


if __name__ == "__main__":
    unittest.main()
