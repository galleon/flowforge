import { useEffect, useRef, useState } from "react";
import { artifactLink, uploadFile, type ArtifactRef, type JSONSchema } from "../api";
import { contentType, findArtifacts, findValues, type ValueRef } from "../lib/schema";
import { Icon } from "./ui";

export function formatSize(n: number | undefined): string {
  if (n === undefined || n === null) return "";
  if (n < 1024) return `${n} B`;
  if (n < 1024 ** 2) return `${(n / 1024).toFixed(1)} KB`;
  if (n < 1024 ** 3) return `${(n / 1024 ** 2).toFixed(1)} MB`;
  return `${(n / 1024 ** 3).toFixed(2)} GB`;
}

const PREVIEWABLE = /^image\/(png|jpeg|gif|webp|avif)$/;

/** A stored file: name, size, type, download, and a preview for images. */
export function ArtifactChip({ value, onClear, preview = false }: { value: ArtifactRef; onClear?: () => void; preview?: boolean }) {
  const [img, setImg] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const name = value.filename ?? value.$artifact.split("/").pop();
  const showable = preview && PREVIEWABLE.test(value.content_type ?? "");

  useEffect(() => {
    if (!showable) return;
    artifactLink(value).then(setImg).catch(() => setImg(null));
  }, [showable, value.$artifact]);

  const open = async () => {
    setError(null);
    try {
      window.open(await artifactLink(value), "_blank", "noopener");
    } catch (e) {
      setError((e as Error).message);
    }
  };

  return (
    <div className="file-chip">
      {img && <img src={img} alt={name} className="file-preview" />}
      <div className="file-row">
        <Icon name="file" />
        <div className="file-meta">
          <span className="file-name" title={value.$artifact}>{name}</span>
          <span className="faint small-text">{[value.content_type, formatSize(value.size)].filter(Boolean).join(" · ")}</span>
        </div>
        <button className="ghost small" onClick={open} title="Open or download"><Icon name="download" size={14} /> Open</button>
        {onClear && <button className="ghost icon" onClick={onClear} aria-label="Remove file"><Icon name="x" size={14} /></button>}
      </div>
      {error && <span className="error-text small-text">{error}</span>}
    </div>
  );
}

/** Form input for a file field: drop or pick a file, uploaded right away. */
export function FileInput({ schema, value, onChange, disabled }: { schema: JSONSchema; value: any; onChange: (v: any) => void; disabled?: boolean }) {
  const [progress, setProgress] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [over, setOver] = useState(false);
  const input = useRef<HTMLInputElement>(null);
  const abort = useRef<AbortController | null>(null);
  const accept = contentType(schema) ?? undefined;

  const send = async (file: File | undefined) => {
    if (!file) return;
    setError(null);
    setProgress(0);
    abort.current = new AbortController();
    try {
      onChange(await uploadFile(file, setProgress, abort.current.signal));
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setProgress(null);
    }
  };

  if (value && typeof value === "object" && value.$artifact) {
    return <ArtifactChip value={value} onClear={disabled ? undefined : () => onChange(undefined)} preview />;
  }
  return (
    <div>
      <div
        className={`dropzone ${over ? "over" : ""} ${disabled ? "disabled" : ""}`}
        onClick={() => !disabled && progress === null && input.current?.click()}
        onDragOver={(e) => { e.preventDefault(); if (!disabled) setOver(true); }}
        onDragLeave={() => setOver(false)}
        onDrop={(e) => { e.preventDefault(); setOver(false); if (!disabled) send(e.dataTransfer.files[0]); }}
        role="button"
        tabIndex={disabled ? -1 : 0}
        onKeyDown={(e) => (e.key === "Enter" || e.key === " ") && input.current?.click()}
      >
        {progress !== null ? (
          <div className="stack tight" style={{ width: "100%" }}>
            <div className="row small-text"><span>Uploading… {Math.round(progress * 100)}%</span><span className="spacer" />
              <button className="ghost small" onClick={(e) => { e.stopPropagation(); abort.current?.abort(); }}>Cancel</button></div>
            <div className="progress"><div style={{ width: `${Math.round(progress * 100)}%` }} /></div>
          </div>
        ) : (
          <span className="row small-text muted"><Icon name="upload" /> Drop a file or click to choose{accept ? ` (${accept})` : ""}</span>
        )}
      </div>
      <input ref={input} type="file" hidden accept={accept} onChange={(e) => { send(e.target.files?.[0]); e.target.value = ""; }} />
      {error && <span className="error-text small-text">{error}</span>}
    </div>
  );
}

/** A large value kept in the file store: its size, the start of it, and a link to all of it (JSON). */
export function ValueChip({ value }: { value: ValueRef }) {
  const [error, setError] = useState<string | null>(null);
  const open = async () => {
    setError(null);
    try {
      window.open(await artifactLink(value), "_blank", "noopener");
    } catch (e) {
      setError((e as Error).message);
    }
  };
  return (
    <div className="file-chip">
      <div className="file-row">
        <Icon name="file" />
        <div className="file-meta">
          <span className="file-name" title={value.preview}>{value.preview || value.type}</span>
          <span className="faint small-text">{[value.type, formatSize(value.size)].filter(Boolean).join(" · ")}</span>
        </div>
        <button className="ghost small" onClick={open} title="Open the whole value (JSON)"><Icon name="download" size={14} /> Open</button>
      </div>
      {error && <span className="error-text small-text">{error}</span>}
    </div>
  );
}

/** Every file inside a service's outputs, with previews; and the large values kept apart. */
export function OutputFiles({ outputs }: { outputs: unknown }) {
  const files = findArtifacts(outputs);
  const large = findValues(outputs);
  if (!files.length && !large.length) return null;
  return (
    <div className="stack tight">
      {files.length > 0 && <strong className="small-text">Files</strong>}
      {files.map(({ path, ref }) => (
        <div key={path} className="stack tight" style={{ gap: 3 }}>
          <code className="faint small-text">{path}</code>
          <ArtifactChip value={ref} preview />
        </div>
      ))}
      {large.length > 0 && <strong className="small-text" title="Too large to keep in the run's engine: kept in the file store">Large values</strong>}
      {large.map(({ path, ref }) => (
        <div key={path} className="stack tight" style={{ gap: 3 }}>
          <code className="faint small-text">{path}</code>
          <ValueChip value={ref} />
        </div>
      ))}
    </div>
  );
}
