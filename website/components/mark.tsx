/** Match app/icon.svg so the navigation and browser tab show the same terminal. */
export function Mark() {
  return (
    <svg width="26" height="26" viewBox="0 0 32 32" aria-hidden="true">
      <rect width="32" height="32" rx="7" fill="#ff702e" />
      <rect x="4" y="4" width="24" height="18" rx="4" fill="#23231e" />
      <path d="m9 9 5 4-5 4m8 0h6" fill="none" stroke="#fff8e1" strokeWidth="3" strokeLinejoin="round" />
      <path d="M5 25h10v3H5z" fill="#23231e" />
      <circle cx="25" cy="26.5" r="2" fill="#fff8e1" />
    </svg>
  );
}
