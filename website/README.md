# Akad website

The source of Akad's site and docs: Next.js + [Fumadocs](https://fumadocs.dev), exported as static HTML and deployed to GitHub Pages by `.github/workflows/docs.yml`.

```bash
npm run sync        # generate the API reference and changelog pages (needs uv)
npm ci
npm run dev         # http://localhost:3000
npm run build       # static site in out/
npm run check-links # after a build: fail on links to missing pages or headings
```

- Docs pages: `content/docs/*.mdx`; sidebar order in `content/docs/meta.json`.
- Generated (git-ignored): `content/docs/api-reference.mdx` from the docstrings, `content/docs/changelog.mdx` from `CHANGELOG.md`.
- The version shown in the site comes from `../pyproject.toml`; the site has no version of its own.
- The redirect pages in `public/<page>/` keep the old MkDocs URLs working.
