import type { BaseLayoutProps } from 'fumadocs-ui/layouts/shared';
import { Logo } from '@/components/logo';
import { akadVersion, appName, repoUrl } from './shared';

export function baseOptions(): BaseLayoutProps {
  return {
    nav: {
      title: (
        <span className="inline-flex items-center gap-2 font-semibold">
          <Logo className="size-6" />
          {appName}
          <span className="rounded-full border px-1.5 py-px font-mono text-[0.65rem] font-medium text-fd-muted-foreground">
            v{akadVersion}
          </span>
        </span>
      ),
    },
    links: [
      { text: 'Docs', url: '/docs', active: 'nested-url', on: 'nav' },
      { text: 'Rules', url: '/docs/rule-types', on: 'nav' },
      { text: 'Changelog', url: '/docs/changelog', on: 'nav' },
    ],
    githubUrl: repoUrl,
  };
}
