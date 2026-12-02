/**
 * secureFile.ts — authenticated downloads for uploaded files.
 *
 * The static `/uploads/*` mount was removed from the backend: every file
 * must be fetched from `GET /api/files/{kind}/{file_id}` with the Bearer
 * token. `window.open(...)` and `<img src=...>` cannot attach that header,
 * so these helpers download the file as a blob and expose it through a
 * short-lived object URL (revoked after use).
 *
 * Errors are surfaced with toasts (401 / 403 / 404 and network failures);
 * the function itself never throws.
 */
import { apiClient } from "@/integrations/api/client";
import { toast } from "@/hooks/use-toast";

/** Backend upload kinds (singular — the API also accepts the plural form). */
export type SecureFileKind = "submission" | "solution" | "material";

/** Which stored path to serve when a row has both a PDF and an image. */
export type SecureFileField = "pdf" | "image";

const API_BASE = import.meta.env.VITE_API_URL || "http://localhost:8000/api";

/**
 * Object URLs stay alive long enough for the opened tab / <img> to load
 * the bytes, then are revoked so the blob can be garbage-collected.
 */
const OBJECT_URL_TTL_MS = 60_000;

/** Build the authenticated URL for a stored file (no request is made). */
export function secureFileUrl(
  kind: SecureFileKind,
  fileId: string,
  field?: SecureFileField
): string {
  const query = field ? `?field=${encodeURIComponent(field)}` : "";
  return `${API_BASE}/files/${kind}/${encodeURIComponent(fileId)}${query}`;
}

function notifyFileError(status: number): void {
  if (status === 401) {
    toast({
      title: "Sign-in required",
      description: "Your session has expired. Please sign in again to open this file.",
    });
  } else if (status === 403) {
    toast({
      title: "Not allowed",
      description: "You don't have permission to open this file.",
    });
  } else if (status === 404) {
    toast({
      title: "File unavailable",
      description: "This file could not be found on the server.",
    });
  } else {
    toast({
      title: "Download failed",
      description: `The file could not be opened (HTTP ${status}). Please try again.`,
    });
  }
}

/**
 * Fetch a file as a blob through the authenticated endpoint.
 * Returns `null` (after toasting the reason) on any failure.
 */
export async function fetchSecureFile(
  kind: SecureFileKind,
  fileId: string,
  field?: SecureFileField
): Promise<Blob | null> {
  const headers: Record<string, string> = {};
  const token = apiClient.getToken();
  if (token) {
    headers.Authorization = `Bearer ${token}`;
  }

  let response: Response;
  try {
    response = await fetch(secureFileUrl(kind, fileId, field), { headers });
  } catch {
    toast({
      title: "Download failed",
      description: "Cannot reach the server. Check your connection and try again.",
    });
    return null;
  }

  if (!response.ok) {
    notifyFileError(response.status);
    return null;
  }

  try {
    return await response.blob();
  } catch {
    toast({
      title: "Download failed",
      description: "The file could not be read. Please try again.",
    });
    return null;
  }
}

/**
 * Open a stored file in a new tab using an authenticated blob download.
 *
 * A blank tab is opened synchronously inside the click handler first (so
 * popup blockers accept it), then pointed at the object URL once the
 * download completes; the URL is revoked afterwards.
 */
export async function openSecureFile(
  kind: SecureFileKind,
  fileId: string,
  field?: SecureFileField
): Promise<void> {
  const blob = await fetchSecureFile(kind, fileId, field);
  if (!blob) return;

  const url = URL.createObjectURL(blob);
  const tab = window.open("", "_blank");
  if (tab) {
    tab.opener = null;
    tab.location.href = url;
  } else {
    // Popup blocked — fall back to a programmatic anchor click.
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.target = "_blank";
    anchor.rel = "noopener";
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
  }
  window.setTimeout(() => URL.revokeObjectURL(url), OBJECT_URL_TTL_MS);
}
