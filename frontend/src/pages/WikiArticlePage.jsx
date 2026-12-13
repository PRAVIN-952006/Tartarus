import { Link, useParams } from 'react-router-dom';
import { usePageTitle } from '../hooks/usePageTitle';
import { ROUTES } from '../lib/routes';

export default function WikiArticlePage() {
  const { slug } = useParams();
  usePageTitle(`Wiki: ${slug}`);

  return (
    <section className="space-y-4">
      <Link
        to={ROUTES.WIKI}
        className="text-sm font-medium text-stone-500 hover:text-stone-900"
      >
        &larr; Back to Wiki
      </Link>
      <h1 className="text-3xl font-bold tracking-tight text-stone-900">
        Wiki Article: <code className="rounded bg-stone-200 px-2 py-0.5 text-2xl">{slug}</code>
      </h1>
      <p className="max-w-2xl text-stone-600">
        Placeholder for rendered markdown content of the wiki entry{' '}
        <span className="font-mono font-medium text-stone-900">{slug}</span>.
      </p>
    </section>
  );
}
