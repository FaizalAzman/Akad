import { createGetUrl } from 'fumadocs-core/source';

export const appName = 'Akad';
export const docsRoute = '/docs';
export const docsImageRoute = '/og/docs';

/** The release in ../pyproject.toml, injected by next.config.mjs. */
export const akadVersion = process.env.NEXT_PUBLIC_AKAD_VERSION ?? 'unknown';

/** "" on the custom domain, "/Akad" on faizalazman.github.io/Akad. */
export const basePath = process.env.NEXT_PUBLIC_BASE_PATH ?? '';

/** Prefix a site path for plain fetches and <a> tags (next/link adds it itself). */
export const withBasePath = (path: string) => `${basePath}${path}`;

export const gitConfig = {
  user: 'FaizalAzman',
  repo: 'Akad',
  branch: 'main',
};

export const repoUrl = `https://github.com/${gitConfig.user}/${gitConfig.repo}`;
export const pypiUrl = 'https://pypi.org/project/akad-framework/';

const getImageUrl = createGetUrl(docsImageRoute);

export function getPageImageUrl(page: { slugs: string[]; locale?: string }) {
  const segments = [...page.slugs, 'image.png'];

  return { segments, url: getImageUrl(segments, page.locale) };
}
