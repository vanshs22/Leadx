/** Acelune mark: a bold A with a crescent moon cut out. Keep app/icon.svg the same drawing. */
export function Logo({ size = 28 }: { size?: number }) {
  return (
    <svg width={size} height={size} viewBox="0 0 32 32" aria-hidden="true" style={{ flexShrink: 0 }}>
      <rect width="32" height="32" rx="8" fill="#6A46E8" />
      <path d="M13.8 6.6h4.4L26 25.4h-4l-1.3-3.2h-9.4L10 25.4H6Z" fill="#fff" stroke="#fff" strokeWidth="1.4" strokeLinejoin="round" />
      <path d="M20.36 17.85A4.5 4.5 0 1 1 15.85 12.15A3.6 3.6 0 1 0 20.36 17.85Z" fill="#6A46E8" />
    </svg>
  );
}
