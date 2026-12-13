import { readFileSync } from 'node:fs';
import { createMDX } from 'fumadocs-mdx/next';

const withMDX = createMDX();

// The site always shows the version in ../pyproject.toml, the same one the
// Release workflow tags and publishes, so the docs never drift from PyPI.
const pyproject = readFileSync(new URL('../pyproject.toml', import.meta.url), 'utf8');
const akadVersion = /^version\s*=\s*"([^"]+)"/m.exec(pyproject)?.[1] ?? 'unknown';

// "/Akad" on faizalazman.github.io/Akad, "" on a custom domain. Set by the
// docs workflow from actions/configure-pages, so moving to the custom domain
// needs no code change.
const basePath = process.env.NEXT_PUBLIC_BASE_PATH ?? '';

/** @type {import('next').NextConfig} */
const config = {
  output: 'export',
  reactStrictMode: true,
  trailingSlash: true,
  basePath,
  images: { unoptimized: true },
  env: {
    NEXT_PUBLIC_AKAD_VERSION: akadVersion,
    NEXT_PUBLIC_BASE_PATH: basePath,
  },
};

export default withMDX(config);
