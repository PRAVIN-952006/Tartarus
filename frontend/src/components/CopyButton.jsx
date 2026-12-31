import { useLayoutEffect, useState } from 'react';
import { Check, CircleAlert, Copy } from 'lucide-react';

import { createCopyFeedback } from './clipboard.js';

export default function CopyButton({ text, label, className, children }) {
  const [message, setMessage] = useState('');
  const [feedback] = useState(() => createCopyFeedback(setMessage));
  useLayoutEffect(() => feedback.cancel, [feedback]);

  const Icon = message === 'Copied' ? Check : message ? CircleAlert : Copy;

  function handleCopy(event) {
    event.stopPropagation();
    feedback.copy(typeof text === 'function' ? text() : text);
  }

  return (
    <button
      type="button"
      className={className}
      aria-label={message && children ? label + ' — ' + message : label}
      title={message || label}
      onClick={handleCopy}
    >
      <Icon size={15} aria-hidden="true" />
      {children && (message || children)}
      <span className="sr-only" aria-live="polite" aria-atomic="true">
        {message && `${label}. ${message}.`}
      </span>
    </button>
  );
}
