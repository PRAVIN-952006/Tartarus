function copySelection(text, doc) {
  const previous = doc.activeElement;
  const field = doc.createElement('textarea');
  field.value = text;
  field.readOnly = true;
  field.style.cssText = 'position:fixed;top:0;left:0;opacity:0';
  try {
    doc.body.append(field);
    field.select();
    return doc.execCommand('copy');
  } catch {
    return false;
  } finally {
    field.remove();
    previous?.focus({ preventScroll: true });
  }
}

export function createCopyFeedback(setMessage, browser = globalThis) {
  let attempt = 0;
  let timer;

  function cancel() {
    attempt += 1;
    browser.clearTimeout(timer);
  }

  async function copy(text) {
    cancel();
    const current = attempt;
    setMessage('');
    let copied = true;
    try {
      await browser.navigator.clipboard.writeText(text);
    } catch {
      // A late rejection must never overwrite a newer copy via the fallback.
      if (current !== attempt) return;
      copied = copySelection(text, browser.document);
    }
    if (current !== attempt) return;
    setMessage(copied ? 'Copied' : 'Copy failed');
    timer = browser.setTimeout(() => setMessage(''), 1800);
  }

  return { copy, cancel };
}
