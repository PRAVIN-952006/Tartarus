import { Link, NavLink } from 'react-router-dom';
import { NAV_LINKS, ROUTES } from '../lib/routes';

export default function Navbar() {
  return (
    <header className="border-b border-stone-200 bg-white/90 backdrop-blur-sm">
      <div className="mx-auto flex max-w-6xl items-center justify-between px-4 py-3 sm:px-6">
        <Link
          to={ROUTES.UPLOAD}
          className="flex items-center gap-2 text-lg font-bold tracking-tight text-stone-900"
        >
          <span className="inline-block h-2.5 w-2.5 rounded-full bg-red-700" aria-hidden="true" />
          <span>TARTARUS</span>
        </Link>

        <nav aria-label="Primary" className="flex items-center gap-1 sm:gap-2">
          {NAV_LINKS.map((item) => (
            <NavLink
              key={item.to}
              to={item.to}
              end={item.end}
              className={({ isActive }) =>
                `rounded-md px-3 py-1.5 text-sm font-medium transition-colors ${
                  isActive
                    ? 'bg-red-700 text-white'
                    : 'text-stone-600 hover:bg-stone-100 hover:text-stone-900'
                }`
              }
            >
              {item.label}
            </NavLink>
          ))}
        </nav>
      </div>
    </header>
  );
}
