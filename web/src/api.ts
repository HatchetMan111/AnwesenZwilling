// Dünner Fetch-Wrapper: 401 → Login, deutsche Fehlermeldungen als Toast-Text.
export async function api(path: string, opts: RequestInit = {}): Promise<any> {
  let resp: Response;
  try {
    resp = await fetch(`/api${path}`, {
      credentials: 'include',
      headers: opts.body instanceof FormData ? undefined : { 'Content-Type': 'application/json' },
      ...opts,
    });
  } catch {
    throw new Error('Server nicht erreichbar — läuft der Dienst und stimmt die Adresse?');
  }
  if (resp.status === 401) {
    if (!location.pathname.startsWith('/login')) location.href = '/login';
    throw new Error('Nicht angemeldet');
  }
  const daten = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    const detail = typeof daten.detail === 'string' ? daten.detail : '';
    throw new Error(detail || `Fehler ${resp.status} — bitte erneut versuchen oder im Dienst-Log nachsehen`);
  }
  return daten;
}

export function toastSetzen(msg: string, ok = true): void {
  window.dispatchEvent(new CustomEvent('lv-toast', { detail: { msg, ok } }));
}
