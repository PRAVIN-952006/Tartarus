import { usePageTitle } from '../hooks/usePageTitle';

export default function HistoryPage() {
  usePageTitle('History');

  return (
    <section className="space-y-4">
      <span className="inline-block rounded-full bg-stone-200 px-3 py-1 text-xs font-semibold uppercase tracking-wide text-stone-700">
        History
      </span>
      <h1 className="text-3xl font-bold tracking-tight text-stone-900">Analysis History</h1>
      <p className="max-w-2xl text-stone-600">
        Placeholder for previously run image analyses and quick links back to saved results.
      </p>
    </section>
  );
}
