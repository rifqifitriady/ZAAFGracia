// Prints the size of every JavaScript chunk of the production build and fails when the main chunk is over the
// budget (Vite warns at 800 kB, vite.config.ts; the budget of U3m-b is 790 kB so a regression is caught first), then
// runs the built validator chunk once: a bundler can wire the CommonJS helpers the generated validator imports
// differently from the test runner, and only the built file shows it.
import { spawnSync } from 'node:child_process';
import { readdirSync, readFileSync, statSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const assets = resolve(dirname(fileURLToPath(import.meta.url)), '../dist/assets');
const BUDGET = 790_000;
const files = readdirSync(assets)
  .filter((name) => name.endsWith('.js'))
  .map((name) => ({ name, bytes: statSync(resolve(assets, name)).size }))
  .sort((a, b) => b.bytes - a.bytes);
for (const { name, bytes } of files.slice(0, 8)) console.log(`${(bytes / 1000).toFixed(2).padStart(9)} kB  ${name}`);
const main = files.find(({ name }) => /^index-.*\.js$/.test(name));
if (!main) {
  console.error('no index-*.js chunk found');
  process.exit(1);
}
if (main.bytes > BUDGET) {
  console.error(`The main chunk is ${(main.bytes / 1000).toFixed(2)} kB, over the ${BUDGET / 1000} kB budget. Split code by route; do not raise the limit.`);
  process.exit(1);
}
console.log(`Main chunk ${(main.bytes / 1000).toFixed(2)} kB, within the ${BUDGET / 1000} kB budget.`);

// No chunk may generate code from a string: the managed console's Content-Security-Policy has no 'unsafe-eval'.
// Nothing is allow-listed: today no chunk, application or library, contains such a call.
const CODE_GENERATION = /\bnew\s+Function\s*\(|(?:^|[^\w$.])(?:Function|eval)\s*\(/;
const offenders = files.filter(({ name }) => CODE_GENERATION.test(readFileSync(resolve(assets, name), 'utf8')));
if (offenders.length > 0) {
  console.error(`These chunks call new Function, Function or eval, which the managed console's Content-Security-Policy forbids: ${offenders.map(({ name }) => name).join(', ')}`);
  process.exit(1);
}

// The generated validator, as built, run in a Node that refuses code generation from strings (the same refusal the
// browser applies under that policy). Its two runtime helpers are used by string lengths (minLength) and unique
// lists (uniqueItems); a bundler can wire those CommonJS helpers differently from the test runner, and only the
// built file shows it.
const built = files.find(({ name }) => /^nativeValidator-.*\.js$/.test(name));
if (!built) {
  console.error('no nativeValidator-*.js chunk found');
  process.exit(1);
}
const probe = `
let generated = true;
try { new Function('return 1'); } catch { generated = false; }
if (generated) throw new Error('this Node still allows code generation from strings');
const { default: validate } = await import(${JSON.stringify(pathToFileURL(resolve(assets, built.name)).href)});
validate({ spec: { admin: { socket_path: '' }, routes: [{ matches: [{ path: { type: 'Exact', value: '/' }, methods: ['GET', 'GET'] }] }] } });
const keywords = new Set((validate.errors ?? []).map((error) => error.keyword));
for (const keyword of ['minLength', 'uniqueItems']) {
  if (!keywords.has(keyword)) throw new Error('The built validator did not report ' + keyword + ': its runtime helpers are not wired.');
}
`;
const run = spawnSync(process.execPath, ['--disallow-code-generation-from-strings', '--input-type=module', '-e', probe], { encoding: 'utf8' });
if (run.status !== 0) {
  console.error(`The built validator does not run without code generation:\n${run.stderr.split('\n').filter((line) => /Error/.test(line)).map((line) => line.slice(0, 200)).slice(0, 3).join('\n')}`);
  process.exit(1);
}
console.log('The built validator runs with code generation from strings disabled.');
