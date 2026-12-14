import { Link } from 'react-router-dom';
import { usePageTitle } from '../hooks/usePageTitle';

export default function WikiPage() {
  usePageTitle('Wiki');

  return (
    <section className="space-y-4">
      <span className="inline-block rounded-full bg-stone-200 px-3 py-1 text-xs font-semibold uppercase tracking-wide text-stone-700">
        Wiki
      </span>
      <h1 className="text-3xl font-bold tracking-tight text-stone-900">Steganography Wiki</h1>
      <p className="max-w-2xl text-stone-600">
        Placeholder for steganography techniques, file format internals, and forensic guides.
      </p>
      <div className="pt-2">
        <Link
          to="/wiki/lsb-steganography"
          className="text-sm font-medium text-red-700 underline underline-offset-4 hover:text-red-800"
        >
          Open sample wiki article (/wiki/lsb-steganography)
        </Link>
      </div>
    </section>
  );
}
