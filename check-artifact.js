// Run by southof-joplin-server.py, inside a chroot of the extracted
// image, to check that the staged files load before they are packed.

const fs = require('fs');
const { createRequire } = require('module');

const app = '/stage/joplin/packages/server/dist/app.js';
const source = fs.readFileSync(app, 'utf8');
const matches = source.matchAll(/require\(["'](@joplin\/[^"']+)["']\)/g);
const mods = [...new Set([...matches].map(m => m[1]))];

if (!mods.length) throw new Error('No @joplin imports found in app.js');

const req = createRequire(app);
for (const mod of mods) {
	req(mod);
	console.log(`ok ${mod}`);
}
process.exit(0);
