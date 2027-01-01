// Raises LibreChat's limit of 10 subagents per agent. Run at image build:
//   node raise_subagent_cap.js CAP [APP_ROOT]
// The limit is a constant in data-provider (the API's check) and inlined in
// the browser bundle (the Agent Builder). The build stops if any of the
// expected code is missing or appears a different number of times. A new use
// of the limit elsewhere is not detected.
const crypto = require('crypto');
const fs = require('fs');
const path = require('path');
const zlib = require('zlib');

const ROOT = process.argv[3] || '/app';
const DIST = path.join(ROOT, 'packages/data-provider/dist');
const CLIENT = path.join(ROOT, 'client/dist');
const ASSETS = path.join(CLIENT, 'assets');
const FIRST = 'com_ui_agent_subagents_subtitle';
const LAST = 'com_ui_agent_subagents_max`,{0:10}';
// The component starts at its currentAgentId prop. A call nearer the subtitle
// also passes currentAgentId, so the search starts this far before it.
const PROP_DISTANCE = 700;

const cap = Number(process.argv[2]);
if (!Number.isInteger(cap) || cap < 10) {
  throw new Error('usage: raise_subagent_cap.js CAP [APP_ROOT]'
    + ' (CAP is an integer, 10 or more)');
}

function replaceExactly(text, pattern, replacement, count, where) {
  const found = (text.match(pattern) || []).length;
  if (found !== count) {
    throw new Error(`${where}: ${pattern} x${found}, expected x${count}`);
  }
  return text.replace(pattern, replacement);
}

function patchServer() {
  const names = fs.readdirSync(DIST)
    .filter((f) => /^data-service-.*\.m?js$/.test(f));
  if (names.length !== 2) {
    throw new Error(`expected 2 data-service files, found ${names}`);
  }
  for (const name of names) {
    const file = path.join(DIST, name);
    const text = fs.readFileSync(file, 'utf8');
    fs.writeFileSync(file, replaceExactly(
      text, /const MAX_SUBAGENTS = 10;/g,
      `const MAX_SUBAGENTS = ${cap};`, 1, name));
  }
  return names;
}

function patchClient() {
  const names = fs.readdirSync(ASSETS).filter((f) => f.endsWith('.js')
    && fs.readFileSync(path.join(ASSETS, f), 'utf8').includes(LAST));
  if (names.length !== 1) {
    throw new Error(`expected 1 client bundle, found ${names}`);
  }
  const file = path.join(ASSETS, names[0]);
  const text = fs.readFileSync(file, 'utf8');
  const end = text.indexOf(LAST) + LAST.length;
  const subtitle = text.lastIndexOf(FIRST, end);
  const start = text.lastIndexOf(
    'currentAgentId:', subtitle - PROP_DISTANCE);
  let part = text.slice(start, end);
  for (const [pattern, replacement, count] of [
    [/\.length<10&&/g, `.length<${cap}&&`, 2],
    [/\.length>=10&&/g, `.length>=${cap}&&`, 1],
    [/max:10\}/g, `max:${cap}}`, 1],
    [/\{0:10\}/g, `{0:${cap}}`, 1],
  ]) {
    part = replaceExactly(part, pattern, replacement, count, names[0]);
  }
  const out = Buffer.from(text.slice(0, start) + part + text.slice(end));
  fs.writeFileSync(file, out);
  // Regenerate the precompressed copies: the server sends the .gz to browsers
  // that accept gzip, and the .br only when Brotli is turned on.
  if (fs.existsSync(`${file}.gz`)) {
    fs.writeFileSync(`${file}.gz`, zlib.gzipSync(out, { level: 9 }));
  }
  if (fs.existsSync(`${file}.br`)) {
    fs.writeFileSync(`${file}.br`, zlib.brotliCompressSync(out));
  }
  refreshServiceWorker(names[0], out);
  return names;
}

// The bundle keeps its name, and the service worker takes a null revision to
// mean that the name identifies the content. Give it a revision, or browsers
// whose service worker already has the old bundle keep using it.
function refreshServiceWorker(name, content) {
  const file = path.join(CLIENT, 'sw.js');
  const hash = crypto.createHash('md5').update(content).digest('hex');
  const entry = `{url:"assets/${name}",revision:`;
  const escaped = entry.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  fs.writeFileSync(file, replaceExactly(
    fs.readFileSync(file, 'utf8'), new RegExp(`${escaped}null\\}`, 'g'),
    () => `${entry}"${hash}"}`, 1, 'sw.js'));
}

const patched = [...patchServer(), ...patchClient()];
console.log(`subagent cap is now ${cap}: ${patched.join(', ')}`);
