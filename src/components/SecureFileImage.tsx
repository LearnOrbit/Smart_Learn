/**
 * SecureFileImage — renders an uploaded file (e.g. a submission photo)
 * from the authenticated `/api/files` endpoint.
 *
 * <img src> cannot send a Bearer header, so the component downloads the
 * file as a blob, exposes it as an object URL, and revokes it on unmount
 * or when the target file changes. Renders nothing while loading or after
 * a failed download (the fetch helper already toasted the reason).
 *
 * Deps: React only (useState / useEffect) + @/lib/secureFile.
 */
import { useEffect, useState } from "react";
import { fetchSecureFile, type SecureFileField, type SecureFileKind } from "@/lib/secureFile";

interface SecureFileImageProps {
  kind: SecureFileKind;
  fileId: string;
  field?: SecureFileField;
  alt: string;
  className?: string;
}

export default function SecureFileImage({
  kind,
  fileId,
  field,
  alt,
  className,
}: SecureFileImageProps) {
  const [objectUrl, setObjectUrl] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    let createdUrl: string | null = null;

    void (async () => {
      const blob = await fetchSecureFile(kind, fileId, field);
      if (!active || !blob) return;
      createdUrl = URL.createObjectURL(blob);
      setObjectUrl(createdUrl);
    })();

    return () => {
      active = false;
      if (createdUrl) URL.revokeObjectURL(createdUrl);
      setObjectUrl(null);
    };
  }, [kind, fileId, field]);

  if (!objectUrl) return null;
  return <img src={objectUrl} alt={alt} className={className} />;
}
