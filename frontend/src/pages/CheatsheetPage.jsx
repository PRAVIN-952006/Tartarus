import { usePageTitle } from '../hooks/usePageTitle';

export default function CheatsheetPage() {
  usePageTitle('Cheatsheet');

  return (
    <section className="space-y-4">
      <span className="inline-block rounded-full bg-stone-200 px-3 py-1 text-xs font-semibold uppercase tracking-wide text-stone-700">
        Cheatsheet
      </span>
      <h1 className="text-3xl font-bold tracking-tight text-stone-900">CTF Steganalysis Cheatsheet</h1>
      <p className="max-w-2xl text-stone-600">
        Placeholder for quick-reference commands, magic bytes, and common steganography checklists.
      </p>
    </section>
  );
}
