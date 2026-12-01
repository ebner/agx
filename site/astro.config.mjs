// @ts-check
import { readFileSync, writeFileSync } from 'node:fs';
import { defineConfig } from 'astro/config';
import starlight from '@astrojs/starlight';
import mermaid from 'astro-mermaid';
import starlightLinksValidator from 'starlight-links-validator';

const REPO = 'https://github.com/ebner/agx';

// The changelog page is rendered from the repository's CHANGELOG.md, the
// single source. The generated copy is gitignored; this runs whenever the
// config loads, so `astro dev`, `astro build` and `astro check` all see the
// current file.
function syncChangelog() {
  const source = readFileSync(new URL('../CHANGELOG.md', import.meta.url), 'utf-8');
  const body = source.replace(/^# Changelog\s*\n/, '');
  const page = [
    '---',
    'title: Changelog',
    'description: All notable user-visible changes to agx, release by release.',
    `editUrl: ${REPO}/edit/main/CHANGELOG.md`,
    '---',
    '',
    '<!-- Generated from the repository root CHANGELOG.md by site/astro.config.mjs. Edit that file instead. -->',
    '',
    body,
  ].join('\n');
  writeFileSync(new URL('./src/content/docs/changelog.md', import.meta.url), page);
}
syncChangelog();

export default defineConfig({
  // A custom domain later: change `site`, set `base` to '/', and drop the
  // '/agx' prefix from the content links (they are written with the base,
  // which is what the link validator checks against).
  site: 'https://ebner.github.io',
  base: '/agx',
  trailingSlash: 'always',
  integrations: [
    // Must come before Starlight so its Markdown hook is registered first.
    mermaid({ autoTheme: true, enableLog: false }),
    starlight({
      title: 'agx',
      description:
        'Run long-lived AI agents (Hermes, OpenClaw) on hardware you own: one rootless container per agent, inside a VM.',
      logo: { src: './src/assets/logo.svg', alt: 'agx' },
      favicon: '/favicon.svg',
      social: [{ icon: 'github', label: 'GitHub', href: REPO }],
      editLink: { baseUrl: `${REPO}/edit/main/site/` },
      customCss: ['./src/styles/custom.css'],
      sidebar: [
        { label: 'Get started', items: [{ autogenerate: { directory: 'get-started' } }] },
        { label: 'Recommended setups', items: [{ autogenerate: { directory: 'setups' } }] },
        { label: 'How-to guides', items: [{ autogenerate: { directory: 'how-to' } }] },
        { label: 'Concepts', items: [{ autogenerate: { directory: 'concepts' } }] },
        { label: 'Reference', items: [{ autogenerate: { directory: 'reference' } }] },
        {
          label: 'Project',
          items: [
            { slug: 'changelog' },
            { slug: 'project/security' },
            { slug: 'project/contributing' },
          ],
        },
      ],
      plugins: [starlightLinksValidator()],
    }),
  ],
});
