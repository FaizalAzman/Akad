/** Akad's mark: a contract page whose last line is a check. */
export function Logo({ className }: { className?: string }) {
  return (
    <svg viewBox="0 0 32 32" fill="none" aria-hidden="true" className={className}>
      <rect x="5" y="3" width="22" height="26" rx="5" className="fill-fd-primary" />
      <path d="M10 10h12M10 15h8" stroke="white" strokeWidth="2.4" strokeLinecap="round" />
      <path d="m10.5 21.5 3 3 7-7" stroke="white" strokeWidth="2.6" strokeLinecap="round" strokeLinejoin="round" />
    </svg>
  );
}
