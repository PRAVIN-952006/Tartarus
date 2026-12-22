import { Moon, Sun } from 'lucide-react';
import { useTheme } from '../hooks/useTheme';

export default function ThemeToggle() {
  const { isDark, toggleTheme } = useTheme();
  const label = isDark ? 'Switch to day mode' : 'Switch to night mode';
  const Icon = isDark ? Sun : Moon;

  return (
    <button
      type="button"
      onClick={toggleTheme}
      aria-label={label}
      title={label}
      className="btn btn-ghost btn-sm w-[34px] p-0"
    >
      <Icon className="size-4" aria-hidden="true" />
    </button>
  );
}
