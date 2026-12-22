// Prints the size of every JavaScript chunk of the production build and fails when the main chunk is over the
// budget (Vite warns at 800 kB, vite.config.ts; the budget of U3m-b is 790 kB so a regression is caught first), then
// runs the built validator chunk once: a bundler can wire the CommonJS helpers the generated validator imports
// differently from the test runner, and only the built file shows it.
import { readdirSync, statSync } from 'node:fs';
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

// The generated validator, as built: string lengths (minLength) and unique lists (uniqueItems) use its two helpers.
const built = files.find(({ name }) => /^nativeValidator-.*\.js$/.test(name));
if (!built) {
  console.error('no nativeValidator-*.js chunk found');
  process.exit(1);
}
const { default: validate } = await import(pathToFileURL(resolve(assets, built.name)).href);
const probe = { spec: { admin: { socket_path: '' }, routes: [{ matches: [{ path: { type: 'Exact', value: '/' }, methods: ['GET', 'GET'] }] }] } };
validate(probe);
const keywords = new Set((validate.errors ?? []).map((error) => error.keyword));
for (const keyword of ['minLength', 'uniqueItems']) {
  if (!keywords.has(keyword)) {
    console.error(`The built validator did not report ${keyword}: its runtime helpers are not wired.`);
    process.exit(1);
  }
}
console.log('The built validator runs.');
