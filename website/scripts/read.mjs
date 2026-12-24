// Builds the site and serves it on this computer: npm run read [-- --port N] [--host ADDRESS] [--no-build]
import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import http from 'node:http';
import path from 'node:path';
import { parseArgs } from 'node:util';

const { values } = parseArgs({
  options: {
    port: { type: 'string', default: '0' }, // 0 is any free port
    host: { type: 'string', default: '127.0.0.1' },
    'no-build': { type: 'boolean', default: false },
  },
});
const site = path.resolve(import.meta.dirname, '..');
const out = path.join(site, 'out');
// A build that is only served keeps the path it was built for.
const was = () => /"([^"]*)\/_next\//.exec(fs.readFileSync(path.join(out, 'index.html'), 'utf8'))[1];
const env = { ...process.env, DOCS_BASE_PATH: process.env.DOCS_BASE_PATH ?? '', NEXT_TELEMETRY_DISABLED: '1' };
const base = values['no-build'] ? was() : env.DOCS_BASE_PATH;

if (!values['no-build']) {
  const built = spawnSync('npm', ['run', '--silent', 'build'], { cwd: site, env, stdio: 'inherit' });
  if (built.status !== 0) process.exit(built.status ?? 1);
}

const TYPES = {
  '.html': 'text/html; charset=utf-8', '.css': 'text/css', '.js': 'text/javascript', '.json': 'application/json',
  '.txt': 'text/plain; charset=utf-8', '.md': 'text/markdown; charset=utf-8', '.svg': 'image/svg+xml', '.woff2': 'font/woff2',
};
const server = http.createServer((request, response) => {
  const send = (status, file, headers = {}) => {
    response.writeHead(status, { 'content-type': TYPES[path.extname(file)] ?? 'application/octet-stream', 'cache-control': 'no-cache', ...headers });
    fs.createReadStream(file).pipe(response);
  };
  let pathname;
  try {
    pathname = decodeURIComponent(new URL(request.url, 'http://localhost').pathname);
  } catch {
    return void response.writeHead(400).end();
  }
  let file = path.join(out, pathname.startsWith(`${base}/`) ? pathname.slice(base.length) : '/404.html');
  if (file !== out && !file.startsWith(out + path.sep)) return void response.writeHead(400).end();
  if (fs.existsSync(file) && fs.statSync(file).isDirectory()) {
    if (!pathname.endsWith('/')) return void response.writeHead(308, { location: `${pathname.replace(/^\/+/, '/')}/` }).end();
    file = path.join(file, 'index.html');
  }
  if (fs.existsSync(file)) send(200, file);
  else send(404, path.join(out, '404.html'));
});
server.listen(Number(values.port), values.host, () => {
  const { port } = server.address();
  console.log(`\nThe docs are at http://${values.host === '0.0.0.0' ? 'localhost' : values.host}:${port}${base}/\nCtrl-C stops them.`);
});
