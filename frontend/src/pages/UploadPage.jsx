import { Link } from 'react-router-dom';
import { usePageTitle } from '../hooks/usePageTitle';

export default function UploadPage() {
  usePageTitle('Upload');

  return (
    <section className="space-y-4">
      <span className="inline-block rounded-full bg-red-50 px-3 py-1 text-xs font-semibold uppercase tracking-wide text-red-700">
        Upload
      </span>
      <h1 className="text-3xl font-bold tracking-tight text-stone-900">
        Analyze an Image for Hidden Data
      </h1>
      <p className="max-w-2xl text-stone-600">
        Placeholder for the Tartarus file upload and inspection entry point. Drop an image here once
        the upload workflow is wired up.
      </p>
      <div className="pt-2">
        <Link
          to="/result/demo"
          className="inline-flex items-center rounded-md bg-stone-900 px-4 py-2 text-sm font-medium text-white hover:bg-stone-800"
        >
          Preview Sample Result Route
        </Link>
      </div>
    </section>
  );
}
