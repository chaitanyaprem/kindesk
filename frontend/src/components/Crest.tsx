/** KinDesk botanical shield-and-heart crest (inline SVG, zero external assets). */
export function Crest({ size = 28 }: { size?: number }) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 32 32"
      fill="none"
      xmlns="http://www.w3.org/2000/svg"
      aria-hidden="true"
    >
      <path
        d="M16 2 27 6v9c0 7-4.7 12.4-11 15C9.7 27.4 5 22 5 15V6z"
        fill="var(--kd-cta)"
      />
      <path
        d="M16 8.5c2.9 0 5.6 2.2 5.6 5.5 0 2.4-1.6 4.6-3.3 6.3-.9.9-1.8 1.6-2.3 2-.5-.4-1.4-1.1-2.3-2-1.7-1.7-3.3-3.9-3.3-6.3 0-3.3 2.7-5.5 5.6-5.5z"
        fill="var(--kd-sage)"
      />
      <path
        d="M16 10.5v9M16 14.5c-1.4-1.6-3.4-1.9-4.6-1.8.2 1.9 1.4 3.6 4.6 4.3M16 13c1.4-1.6 3.4-1.9 4.6-1.8-.2 1.9-1.4 3.6-4.6 4.3"
        stroke="var(--kd-canvas)"
        strokeWidth="1.1"
        strokeLinecap="round"
        opacity="0.65"
      />
    </svg>
  )
}
