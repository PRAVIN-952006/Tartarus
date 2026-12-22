import { useId, useState } from 'react';
import { Eye, EyeOff, KeyRound } from 'lucide-react';

export default function PassphraseInput({ value, onChange, disabled }) {
  const [visible, setVisible] = useState(false);
  const inputId = useId();

  return (
    <div className="min-w-0 space-y-2">
      <label htmlFor={inputId} className="block text-sm font-medium text-ink">
        Passphrase{' '}
        <span className="font-normal text-ink-muted">(optional, for steghide)</span>
      </label>

      <div className="flex h-11 items-center gap-2.5 rounded-lg border border-line bg-paper-raised px-3 focus-within:border-crimson focus-within:ring-2 focus-within:ring-crimson/20">
        <KeyRound className="size-4 shrink-0 text-ink-muted" aria-hidden="true" />
        <input
          id={inputId}
          type={visible ? 'text' : 'password'}
          value={value}
          onChange={(e) => onChange(e.target.value)}
          disabled={disabled}
          placeholder="e.g. sakura_ctf_2026"
          aria-label="Passphrase (optional, for steghide)"
          autoComplete="off"
          className="min-w-0 flex-1 bg-transparent font-mono text-sm text-ink placeholder:font-sans placeholder:text-ink-muted focus:outline-none disabled:cursor-not-allowed disabled:opacity-60"
        />
        <button
          type="button"
          onClick={() => setVisible((prev) => !prev)}
          disabled={disabled}
          aria-label={visible ? 'Hide passphrase' : 'Show passphrase'}
          aria-pressed={visible}
          aria-controls={inputId}
          className="btn btn-ghost btn-sm -mr-1 w-[34px] p-0 text-ink-muted hover:text-ink"
        >
          {visible ? (
            <EyeOff className="size-4" aria-hidden="true" />
          ) : (
            <Eye className="size-4" aria-hidden="true" />
          )}
        </button>
      </div>
    </div>
  );
}
