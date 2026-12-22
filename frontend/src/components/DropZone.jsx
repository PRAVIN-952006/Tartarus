import { useId, useRef, useState } from 'react';
import { AlertTriangle, CheckCircle2, FileImage, Loader2, Upload, X } from 'lucide-react';
import { ACCEPT_IMAGE_TYPES, formatBytes } from './uploadHelpers';

export default function DropZone({
  file,
  fileFormat,
  previewUrl,
  status,
  progress,
  error,
  onFileSelect,
  onClear,
  onCancelUpload,
}) {
  const inputRef = useRef(null);
  const dragDepthRef = useRef(0);
  const [isDragging, setIsDragging] = useState(false);
  const helpId = useId();

  const isBusy = status === 'uploading' || status === 'success' || status === 'validating';

  const openPicker = () => {
    if (isBusy) return;
    if (inputRef.current) {
      inputRef.current.value = '';
      inputRef.current.click();
    }
  };

  const handleDragEnter = (e) => {
    e.preventDefault();
    e.stopPropagation();
    if (isBusy) return;
    dragDepthRef.current += 1;
    setIsDragging(true);
  };

  const handleDragOver = (e) => {
    e.preventDefault();
    e.stopPropagation();
    if (!isBusy && e.dataTransfer) {
      e.dataTransfer.dropEffect = 'copy';
    }
  };

  const handleDragLeave = (e) => {
    e.preventDefault();
    e.stopPropagation();
    dragDepthRef.current = Math.max(0, dragDepthRef.current - 1);
    if (dragDepthRef.current === 0) {
      setIsDragging(false);
    }
  };

  const handleDrop = (e) => {
    e.preventDefault();
    e.stopPropagation();
    dragDepthRef.current = 0;
    setIsDragging(false);
    if (isBusy) return;

    const droppedFile = e.dataTransfer?.files?.[0];
    if (droppedFile) {
      onFileSelect(droppedFile);
    }
  };

  const handleInputChange = (e) => {
    const pickedFile = e.target.files?.[0];
    if (pickedFile) {
      onFileSelect(pickedFile);
    }
  };

  const isError = Boolean(error) && status === 'error';

  const borderClasses = isDragging
    ? 'border-crimson bg-blossom text-ink'
    : isError
      ? 'border-crimson bg-paper-raised text-ink'
      : status === 'success'
        ? 'border-green bg-paper-raised text-ink'
        : 'border-crimson/55 bg-paper-raised text-ink hover:border-crimson';

  return (
    <div className="space-y-2.5">
      <input
        ref={inputRef}
        type="file"
        accept={ACCEPT_IMAGE_TYPES}
        onChange={handleInputChange}
        className="sr-only"
        aria-label="Choose image file to analyze"
        tabIndex={-1}
      />

      <div
        onDragEnter={handleDragEnter}
        onDragOver={handleDragOver}
        onDragLeave={handleDragLeave}
        onDrop={handleDrop}
        className={`relative rounded-2xl border-[1.5px] border-dashed transition-colors ${borderClasses}`}
      >
        {/* Idle or error state: entire dropzone acts as one accessible button */}
        {!file && status !== 'uploading' && status !== 'success' && (
          <button
            type="button"
            onClick={openPicker}
            aria-describedby={helpId}
            className="flex w-full cursor-pointer flex-col gap-3.5 p-4 text-left sm:flex-row sm:items-center sm:gap-4 sm:p-5"
          >
            <span
              className={`flex size-12 shrink-0 items-center justify-center rounded-xl ${
                isError ? 'bg-crimson text-paper' : 'bg-blossom text-crimson'
              }`}
              aria-hidden="true"
            >
              {isError ? <AlertTriangle className="size-5" /> : <Upload className="size-5" />}
            </span>

            <span className="min-w-0 flex-1 space-y-0.5">
              <span className="block text-[16px] font-semibold text-ink">
                {isDragging
                  ? 'Let go to queue image'
                  : isError
                    ? error.title
                    : 'Drop an image or paste it'}
              </span>
              <span id={helpId} className="block text-[13.5px] leading-snug text-ink-muted">
                {isDragging ? (
                  'Release to inspect header bytes and prepare analysis'
                ) : isError ? (
                  error.detail
                ) : (
                  <>
                    PNG, JPEG, BMP, GIF, WEBP or TIFF,{' '}
                    <span className="whitespace-nowrap">up to 20 MB</span>
                  </>
                )}
              </span>
            </span>

            <span className="btn btn-outline w-full shrink-0 justify-center sm:w-auto">
              Choose file
            </span>
          </button>
        )}

        {/* Uploading progress state */}
        {status === 'uploading' && file && (
          <div className="space-y-3 p-4 sm:p-5" aria-live="polite">
            <div className="flex items-start gap-3.5 sm:items-center">
              <span
                className="flex size-11 shrink-0 items-center justify-center rounded-xl bg-blossom text-crimson"
                aria-hidden="true"
              >
                <Loader2 className="size-5 animate-spin" />
              </span>

              <div className="min-w-0 flex-1">
                <p className="truncate text-sm font-semibold text-ink sm:text-base">
                  Uploading {file.name}
                </p>
                <p className="font-mono text-xs text-ink-muted">
                  {formatBytes(progress.loaded)} of {formatBytes(progress.total)} ({progress.percent}%)
                </p>
              </div>

              <button
                type="button"
                onClick={onCancelUpload}
                className="btn btn-ghost btn-sm shrink-0"
              >
                Cancel
              </button>
            </div>

            <div
              role="progressbar"
              aria-label="Upload progress"
              aria-valuemin={0}
              aria-valuemax={100}
              aria-valuenow={progress.percent}
              className="h-2 w-full overflow-hidden rounded-full bg-line"
            >
              <div
                className="h-full rounded-full bg-crimson transition-[width] duration-150"
                style={{ width: `${progress.percent}%` }}
              />
            </div>
          </div>
        )}

        {/* Success state briefly shown before redirecting to /result/:id */}
        {status === 'success' && file && (
          <div className="flex items-center gap-3.5 p-4 sm:p-5" aria-live="polite">
            <span
              className="flex size-11 shrink-0 items-center justify-center rounded-xl bg-paper text-green border border-green"
              aria-hidden="true"
            >
              <CheckCircle2 className="size-5" />
            </span>
            <div className="min-w-0 flex-1">
              <p className="truncate text-sm font-semibold text-ink sm:text-base">
                Uploaded {file.name}
              </p>
              <p className="text-xs text-green sm:text-sm">
                Upload complete — opening analysis results...
              </p>
            </div>
          </div>
        )}

        {/* Ready state: valid image selected */}
        {file && status !== 'uploading' && status !== 'success' && (
          <div className="flex flex-col gap-3 p-4 sm:flex-row sm:items-center sm:gap-4 sm:p-5">
            <div className="flex min-w-0 flex-1 items-center gap-3.5">
              {previewUrl ? (
                <img
                  src={previewUrl}
                  alt={`Preview of ${file.name}`}
                  className="size-12 shrink-0 rounded-lg border border-line object-cover"
                />
              ) : (
                <span
                  className="flex size-12 shrink-0 items-center justify-center rounded-lg bg-blossom text-crimson"
                  aria-hidden="true"
                >
                  <FileImage className="size-5" />
                </span>
              )}

              <div className="min-w-0 flex-1 space-y-1">
                <p className="truncate text-sm font-semibold text-ink sm:text-base">
                  {file.name}
                </p>
                <div className="flex flex-wrap items-center gap-2 text-xs text-ink-muted">
                  <span className="rounded bg-blossom px-2 py-0.5 font-mono font-semibold text-ink">
                    {fileFormat}
                  </span>
                  <span className="font-mono">{formatBytes(file.size)}</span>
                  <span className="text-green font-medium">Magic bytes verified</span>
                </div>
              </div>
            </div>

            <div className="flex items-center gap-2 self-end sm:self-center">
              <button
                type="button"
                onClick={openPicker}
                className="btn btn-outline btn-sm"
              >
                Change
              </button>
              <button
                type="button"
                onClick={onClear}
                aria-label="Remove selected file"
                className="btn btn-ghost btn-sm w-[34px] p-0"
              >
                <X className="size-4" aria-hidden="true" />
              </button>
            </div>
          </div>
        )}
      </div>

      {/* Inline error notice when user had a previous file or failed upload request */}
      {isError && file && (
        <div
          role="alert"
          className="flex items-start gap-2.5 rounded-lg border border-crimson bg-paper-raised px-3.5 py-2.5 text-xs sm:text-sm"
        >
          <AlertTriangle className="mt-0.5 size-4 shrink-0 text-crimson" aria-hidden="true" />
          <div className="space-y-0.5">
            <p className="font-semibold text-crimson">{error.title}</p>
            <p className="text-ink-muted">{error.detail}</p>
          </div>
        </div>
      )}
    </div>
  );
}
