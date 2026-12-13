import { useParams } from 'react-router-dom';
import { usePageTitle } from '../hooks/usePageTitle';

export default function ResultPage() {
  const { id } = useParams();
  usePageTitle(`Result ${id}`);

  return (
    <section className="space-y-4">
      <span className="inline-block rounded-full bg-stone-200 px-3 py-1 text-xs font-semibold uppercase tracking-wide text-stone-700">
        Analysis Result
      </span>
      <h1 className="text-3xl font-bold tracking-tight text-stone-900">
        Result <code className="rounded bg-stone-200 px-2 py-0.5 text-2xl">{id}</code>
      </h1>
      <p className="max-w-2xl text-stone-600">
        Placeholder for steganalysis tool cards, bit-plane grids, hex inspection, and extracted
        downloads for analysis ID <span className="font-mono font-medium text-stone-900">{id}</span>.
      </p>
    </section>
  );
}
