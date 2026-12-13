import { Link } from 'react-router-dom';
import { usePageTitle } from '../hooks/usePageTitle';
import { ROUTES } from '../lib/routes';

export default function NotFoundPage() {
  usePageTitle('404 Not Found');

  return (
    <section className="space-y-4 py-12 text-center">
      <p className="text-sm font-semibold uppercase tracking-widest text-red-700">404</p>
      <h1 className="text-3xl font-bold tracking-tight text-stone-900">Page Not Found</h1>
      <p className="mx-auto max-w-md text-stone-600">
        Nothing was found at this path. Return to the upload page to start a new analysis.
      </p>
      <div className="pt-2">
        <Link
          to={ROUTES.UPLOAD}
          className="inline-flex items-center rounded-md bg-red-700 px-4 py-2 text-sm font-medium text-white hover:bg-red-800"
        >
          Back to Upload
        </Link>
      </div>
    </section>
  );
}
