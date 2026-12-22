import { Link } from 'react-router-dom';
import { ROUTES } from '../lib/routes';
import BrandMark from './BrandMark';

export default function Footer() {
  return (
    <footer className="border-t border-line bg-paper-raised">
      <div className="mx-auto flex max-w-6xl flex-col items-center justify-between gap-3 px-4 py-5 text-xs text-ink-muted sm:flex-row sm:px-6">
        <div className="flex items-center gap-3">
          <Link
            to={ROUTES.UPLOAD}
            className="flex items-center gap-2.5 font-sans text-[17px] font-[650] tracking-[-0.02em] text-ink"
          >
            <BrandMark className="text-crimson" />
            <span>Tartarus</span>
          </Link>
          <span className="hidden text-ink-muted sm:inline">— Open-Source Steganalysis Toolkit</span>
        </div>
        <p>Nothing stays hidden in the abyss.</p>
      </div>
    </footer>
  );
}
