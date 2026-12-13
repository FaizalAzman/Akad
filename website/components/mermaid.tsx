'use client';

import { useTheme } from 'next-themes';
import { useEffect, useId, useState } from 'react';

/** Renders a Mermaid diagram on the client, following the light/dark theme. */
export function Mermaid({ chart }: { chart: string }) {
  const id = useId().replace(/:/g, '');
  const { resolvedTheme } = useTheme();
  const [svg, setSvg] = useState<string>();
  const [error, setError] = useState<string>();

  useEffect(() => {
    let cancelled = false;
    void (async () => {
      try {
        const { default: mermaid } = await import('mermaid');
        mermaid.initialize({
          startOnLoad: false,
          securityLevel: 'strict',
          fontFamily: 'inherit',
          theme: resolvedTheme === 'dark' ? 'dark' : 'neutral',
        });
        const { svg } = await mermaid.render(`mermaid-${id}`, chart);
        if (!cancelled) setSvg(svg);
      } catch (e) {
        if (!cancelled) setError(String(e));
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [chart, id, resolvedTheme]);

  if (error) {
    return (
      <pre className="text-sm text-fd-muted-foreground">
        <code>{chart}</code>
      </pre>
    );
  }
  return (
    <div
      className="my-6 flex justify-center overflow-x-auto rounded-xl border bg-fd-card p-4 [&_svg]:h-auto [&_svg]:max-w-full"
      // Mermaid output, rendered with securityLevel "strict" from a chart in our own docs.
      dangerouslySetInnerHTML={svg ? { __html: svg } : undefined}
    />
  );
}
