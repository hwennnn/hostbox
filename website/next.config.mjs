import path from 'node:path';
import { basePath } from './lib/site.mjs';

/** @type {import('next').NextConfig} */
export default {
  output: 'export',
  // A folder with an index.html for each page: every static host serves that, with no rewrite rules.
  trailingSlash: true,
  basePath: basePath(),
  env: { NEXT_PUBLIC_BASE_PATH: basePath() },
  images: { unoptimized: true },
  reactStrictMode: true,
  devIndicators: false,
  turbopack: { root: path.resolve(import.meta.dirname) },
  experimental: { cpus: 2 },
};
