'use client';

import { useState } from 'react';

export function InstallCommand({ command }: { command: string }) {
  const [copied, setCopied] = useState(false);

  return (
    <button
      type="button"
      onClick={() => {
        void navigator.clipboard.writeText(command).then(() => {
          setCopied(true);
          setTimeout(() => setCopied(false), 1500);
        });
      }}
      className="group inline-flex items-center gap-3 rounded-lg border bg-fd-card px-4 py-2.5 font-mono text-sm shadow-sm transition-colors hover:border-fd-primary/50"
      aria-label={`Copy "${command}"`}
    >
      <span className="select-none text-fd-muted-foreground">$</span>
      <span>{command}</span>
      <span className="ms-2 w-12 text-start text-xs text-fd-muted-foreground group-hover:text-fd-primary">
        {copied ? 'Copied' : 'Copy'}
      </span>
    </button>
  );
}
