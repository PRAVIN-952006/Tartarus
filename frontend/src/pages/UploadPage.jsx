import { useCallback, useEffect, useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { usePageTitle } from '../hooks/usePageTitle';
import BitPlaneShowcase from '../components/BitPlaneShowcase';
import RateLimitedPage from './RateLimitedPage';
import BlossomBackdrop from '../components/BlossomBackdrop';
import DeepAnalysisToggle from '../components/DeepAnalysisToggle';
import DropZone from '../components/DropZone';
import PassphraseInput from '../components/PassphraseInput';
import {
  ANALYZER_TOOLS,
  startUpload,
  validateImageFile,
} from '../components/uploadHelpers';
import { retentionUrl } from '../components/retentionUrl';

function formatRetention(seconds) {
  const [size, unit] =
    seconds % 3600 === 0 ? [3600, 'hour'] : seconds % 60 === 0 ? [60, 'minute'] : [1, 'second'];
  const count = seconds / size;
  return `${count} ${unit}${count === 1 ? '' : 's'}`;
}

export default function UploadPage() {
  usePageTitle('Upload');
  const navigate = useNavigate();

  const [file, setFile] = useState(null);
  const [fileFormat, setFileFormat] = useState(null);
  const [previewUrl, setPreviewUrl] = useState(null);
  const [passphrase, setPassphrase] = useState('');
  const [deepAnalysis, setDeepAnalysis] = useState(false);

  // status: 'idle' | 'validating' | 'ready' | 'uploading' | 'success' | 'error'
  const [status, setStatus] = useState('idle');
  const [progress, setProgress] = useState({ loaded: 0, total: 0, percent: 0 });
  const [error, setError] = useState(null);

  const [retentionSeconds, setRetentionSeconds] = useState(null);

  const activeUploadRef = useRef(null);
  const redirectTimerRef = useRef(null);
  const previewUrlRef = useRef(null);
  const validationSeqRef = useRef(0);

  const replacePreviewUrl = useCallback((nextFile) => {
    if (previewUrlRef.current) {
      URL.revokeObjectURL(previewUrlRef.current);
      previewUrlRef.current = null;
    }
    const nextUrl = nextFile ? URL.createObjectURL(nextFile) : null;
    previewUrlRef.current = nextUrl;
    setPreviewUrl(nextUrl);
  }, []);

  const handleFileSelect = useCallback(async (incomingFile) => {
    const requestSeq = ++validationSeqRef.current;
    setStatus('validating');
    setError(null);
    const result = await validateImageFile(incomingFile);

    // Ignore stale async validation if another file was dropped, pasted, or cleared meanwhile.
    if (requestSeq !== validationSeqRef.current) {
      return;
    }

    if (!result.ok) {
      replacePreviewUrl(null);
      setFile(null);
      setFileFormat(null);
      setStatus('error');
      setError({ title: result.title, detail: result.detail });
      return;
    }

    replacePreviewUrl(incomingFile);
    setFile(incomingFile);
    setFileFormat(result.format);
    setProgress({ loaded: 0, total: incomingFile.size, percent: 0 });
    setStatus('ready');
  }, [replacePreviewUrl]);

  // Ask the backend how long uploads are kept, so the notice matches its setting
  useEffect(() => {
    const controller = new AbortController();
    const url = retentionUrl(import.meta.env.VITE_UPLOAD_API_URL);
    fetch(url, { signal: controller.signal })
      .then((res) => (res.ok ? res.json() : null))
      .then((data) => setRetentionSeconds(data?.ttl_seconds ?? null))
      .catch(() => {});
    return () => controller.abort();
  }, []);

  // Support pasting an image directly anywhere on the upload screen
  useEffect(() => {
    if (error?.rateLimit) return;
    const onPaste = (event) => {
      if (status === 'uploading' || status === 'success') return;
      const items = event.clipboardData?.items;
      if (!items) return;

      for (const item of items) {
        if (item.kind === 'file') {
          const pastedFile = item.getAsFile();
          if (pastedFile) {
            event.preventDefault();
            handleFileSelect(pastedFile);
            return;
          }
        }
      }
    };

    window.addEventListener('paste', onPaste);
    return () => window.removeEventListener('paste', onPaste);
  }, [handleFileSelect, status, error?.rateLimit]);

  // Clean up pending mock timers, XHR requests, or object URLs on unmount
  useEffect(() => {
    return () => {
      activeUploadRef.current?.abort();
      if (redirectTimerRef.current !== null) {
        window.clearTimeout(redirectTimerRef.current);
      }
      if (previewUrlRef.current) {
        URL.revokeObjectURL(previewUrlRef.current);
        previewUrlRef.current = null;
      }
    };
  }, []);

  const handleClear = () => {
    validationSeqRef.current += 1;
    replacePreviewUrl(null);
    setFile(null);
    setFileFormat(null);
    setStatus('idle');
    setError(null);
    setProgress({ loaded: 0, total: 0, percent: 0 });
  };

  const handleCancelUpload = () => {
    activeUploadRef.current?.abort();
    activeUploadRef.current = null;
    if (file) {
      setStatus('ready');
      setProgress({ loaded: 0, total: file.size, percent: 0 });
    } else {
      handleClear();
    }
  };

  const handleSubmit = async (e) => {
    e.preventDefault();
    if (!file || status === 'uploading' || status === 'success' || status === 'validating') {
      return;
    }

    setError(null);
    setStatus('uploading');
    setProgress({ loaded: 0, total: file.size, percent: 0 });

    const req = startUpload({
      file,
      format: fileFormat,
      passphrase,
      deepAnalysis,
      onProgress: (nextProgress) => setProgress(nextProgress),
    });
    activeUploadRef.current = req;

    try {
      const response = await req.promise;
      activeUploadRef.current = null;
      setStatus('success');

      redirectTimerRef.current = window.setTimeout(() => {
        navigate(`/result/${response.submission_id}`, {
          state: { uploadResult: response, uploadName: file.name },
        });
      }, 450);
    } catch (err) {
      activeUploadRef.current = null;
      if (err?.name === 'AbortError') return;
      if (err?.rateLimit) {
        setStatus('ready');
        setError(err);
        return;
      }

      setStatus('error');
      setError({
        title: 'Upload failed',
        detail: err?.message || 'Unable to upload image right now. Please try again.',
      });
    }
  };

  if (error?.rateLimit) {
    return <RateLimitedPage limit={error.rateLimit} onRetry={() => setError(null)} />;
  }

  const isLocked = status === 'uploading' || status === 'success' || status === 'validating';
  const canSubmit = Boolean(file) && !isLocked;

  return (
    <section className="upload-scene-shell relative">
      <BlossomBackdrop />

      <div className="relative z-10 grid items-center gap-6 pt-2 lg:grid-cols-[minmax(0,1.18fr)_minmax(0,1fr)] lg:gap-10 lg:pt-4">
        <div className="min-w-0">
          <h1 className="upload-halo font-sans text-[clamp(44px,5.4vw,76px)] font-bold leading-[0.98] tracking-[-0.04em] text-ink">
            Drop an image.
            <br />
            Get the flag.
          </h1>
          <p className="upload-halo mt-4 max-w-[30em] text-[16.5px] leading-[1.5] text-ink-muted sm:mt-5 sm:text-[18.5px]">
            Tartarus runs{' '}
            <strong className="font-semibold text-ink">eight steganalysis tools</strong> on your CTF
            image at once and shows each finding the moment its tool finishes.
          </p>

          <form onSubmit={handleSubmit} noValidate className="mt-7 max-w-[520px] space-y-4 sm:mt-8">
            <DropZone
              file={file}
              fileFormat={fileFormat}
              previewUrl={previewUrl}
              status={status}
              progress={progress}
              error={error}
              onFileSelect={handleFileSelect}
              onClear={handleClear}
              onCancelUpload={handleCancelUpload}
            />

            <div className="grid grid-cols-1 items-end gap-3 sm:grid-cols-[minmax(0,1fr)_auto]">
              <PassphraseInput
                value={passphrase}
                onChange={setPassphrase}
                disabled={isLocked}
              />

              <button
                type="submit"
                disabled={!canSubmit}
                className="btn btn-primary h-11 w-full justify-center px-5 sm:w-auto"
              >
                <span>{status === 'uploading' ? 'Uploading...' : 'Analyze'}</span>
                <kbd
                  aria-hidden="true"
                  className="inline-flex items-center gap-1 rounded border border-current/40 px-1.5 py-0.5 font-mono text-[11px]"
                >
                  Enter
                </kbd>
              </button>
            </div>

            <DeepAnalysisToggle
              checked={deepAnalysis}
              onChange={setDeepAnalysis}
              disabled={isLocked}
            />

            <p className="text-[13.5px] leading-snug text-ink-muted">
              Your image and its results are automatically deleted{' '}
              {retentionSeconds
                ? `after ${formatRetention(retentionSeconds)}.`
                : 'after a limited time.'}
            </p>

            <div className="space-y-1.5 pt-1 text-[13.5px] text-ink-muted">
              <div className="flex items-center gap-2.5">
                <span className="size-2 shrink-0 rounded-full bg-green" aria-hidden="true" />
                <strong className="font-semibold text-ink">8 analyzers ready</strong>
              </div>
              <p className="leading-snug text-ink-muted">{ANALYZER_TOOLS.join(', ')}</p>
            </div>
          </form>
        </div>

        <BitPlaneShowcase status={status} />
      </div>
    </section>
  );
}
