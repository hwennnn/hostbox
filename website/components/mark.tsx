/** The mark: an h that is also a box with a door. app/icon.svg is the same drawing, and scripts/icons.sh makes the rest. */
export function Mark() {
  return (
    <svg width="22" height="22" viewBox="0 0 32 32" aria-hidden="true">
      <rect width="32" height="32" rx="7" fill="#0b7a71" />
      <path d="M8 6h6v6h10v14h-6v-8h-4v8H8z" fill="#fff" />
    </svg>
  );
}
