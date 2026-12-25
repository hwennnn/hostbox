// Lists what a public site should not say, in each page the site is made of, as file:line. A person decides.
// It knows shapes and not names: tests/repo/test_hygiene.py holds the names, as hashes.
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { readLibrary } from '../lib/docs.ts';

const root = path.resolve(import.meta.dirname, '../..');
const out = path.join(import.meta.dirname, '../out');
/** Addresses anyone may write: this computer, any address, and the ranges kept for documents. */
const EXAMPLE = /^(127\.|0\.0\.0\.0|255\.|192\.0\.2\.|198\.51\.100\.|203\.0\.113\.)/;

const SECRETS = {
  'private key': /-----BEGIN [A-Z ]*PRIVATE KEY-----/g,
  token: /\b(gh[opsur]_\w{20,}|github_pat_\w{20,}|sk-[\w-]{20,}|AKIA[0-9A-Z]{16}|xox[abpr]-[\w-]{10,}|eyJ[\w-]{10,}\.[\w-]{10,}|glpat-[\w-]{20,}|AIza[\w-]{35})/g,
  'password in a URL': /\b[a-z][a-z0-9+.-]*:\/\/[^\s/:@"'`<>]+:[^\s/@"'`<>]+@/g,
};
const LOOK = {
  'email address': /\b[\w.+-]+@[\w-]+(\.[\w-]+)*\.[a-z]{2,}\b/gi,
  'home folder': /(\/Users|\/home)\/[\w.-]+/g,
  'IP address': /\b\d{1,3}(\.\d{1,3}){3}\b(?!\.\d)/g,
  'tailnet name': /[\w<>-]+\.ts\.net\b/g,
  'MAC address': /\b[0-9a-f]{2}(:[0-9a-f]{2}){5}\b/gi,
};

let secrets = 0;
let hits = 0;
for (const { file, text } of readLibrary(root).docs) {
  text.split('\n').forEach((line, index) => {
    for (const [kinds, isSecret] of [[SECRETS, true], [LOOK, false]]) {
      for (const [kind, pattern] of Object.entries(kinds)) {
        for (const [found] of line.matchAll(pattern)) {
          if (kind === 'IP address' && EXAMPLE.test(found)) continue;
          console.log(`${file}:${index + 1}: ${kind}: ${isSecret ? `${found.slice(0, 8)}...` : found}`);
          hits += 1;
          secrets += isSecret ? 1 : 0;
        }
      }
    }
  });
}
if (fs.existsSync(out)) {
  for (const name of fs.readdirSync(out, { recursive: true }).map(String)) {
    const file = path.join(out, name);
    if (fs.statSync(file).isFile() && fs.readFileSync(file).includes(os.homedir())) {
      console.log(`out/${name}: names a folder of this computer`);
      secrets += 1;
    }
  }
}
console.log(`${hits} to look at, ${secrets} that must go`);
process.exit(secrets > 0 ? 1 : 0);
