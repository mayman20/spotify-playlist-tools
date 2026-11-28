const API_BASE = (import.meta.env.VITE_API_BASE_URL || "").replace(/\/+$/, "");
const SESSION_STORAGE_KEY = "spotify_session_token";
export type TimeRange = "short_term" | "medium_term" | "long_term";

export const RECONNECT_EVENT = "spotify:reconnect-required";

/** Error with the backend's JSON fields (reconnect_required, confirm_required, playlist details). */
export class ApiError extends Error {
  status: number;
  reconnectRequired: boolean;
  confirmRequired: boolean;
  playlistName?: string;
  trackCount?: number;

  constructor(status: number, body: Record<string, unknown>, fallback: string) {
    super(typeof body.detail === "string" && body.detail ? body.detail : fallback);
    this.status = status;
    this.reconnectRequired = body.reconnect_required === true;
    this.confirmRequired = body.confirm_required === true;
    this.playlistName = typeof body.playlist_name === "string" ? body.playlist_name : undefined;
    this.trackCount = typeof body.track_count === "number" ? body.track_count : undefined;
  }
}

/** fetch() that announces expired Spotify sign-ins so the layout can show one Reconnect banner. */
async function apiFetch(input: string, init?: RequestInit): Promise<Response> {
  const resp = await fetch(input, init);
  if (resp.status === 401) {
    try {
      const body = await resp.clone().json();
      if (body?.reconnect_required) window.dispatchEvent(new Event(RECONNECT_EVENT));
    } catch {
      // Non-JSON 401 (e.g. a revoked site session); callers handle it.
    }
  }
  return resp;
}

async function toApiError(resp: Response, fallback: string): Promise<ApiError> {
  let body: Record<string, unknown> = {};
  try {
    body = await resp.json();
  } catch {
    // Body was not JSON; keep the fallback message.
  }
  return new ApiError(resp.status, body, fallback);
}

export function getApiBaseUrl(): string {
  return API_BASE;
}

export function getSessionToken(): string {
  return localStorage.getItem(SESSION_STORAGE_KEY) || "";
}

export function setSessionToken(token: string): void {
  if (token) {
    localStorage.setItem(SESSION_STORAGE_KEY, token);
  }
}

export function clearSessionToken(): void {
  localStorage.removeItem(SESSION_STORAGE_KEY);
}

export async function logoutSession(): Promise<void> {
  const token = getSessionToken();
  if (!token) return;
  if (!API_BASE) throw new Error("Backend URL is not configured; the server session could not be revoked.");

  const resp = await apiFetch(`${API_BASE}/logout`, {
    method: "POST",
    headers: { Authorization: `Bearer ${token}` },
  });
  if (!resp.ok) {
    const detail = await resp.text();
    throw new Error(detail || `Server logout failed: ${resp.status}`);
  }
}

export function getSpotifyLoginUrl(): string {
  if (!API_BASE) return "";
  const returnTo = `${window.location.origin}${window.location.pathname}`;
  return `${API_BASE}/auth/login?return_to=${encodeURIComponent(returnTo)}`;
}

export async function fetchMe(): Promise<{ spotify_user_id: string; display_name: string; reauth_by: string | null }> {
  const token = getSessionToken();
  const resp = await apiFetch(`${API_BASE}/me`, {
    headers: { Authorization: `Bearer ${token}` },
  });
  if (!resp.ok) throw await toApiError(resp, `Failed to fetch profile: ${resp.status}`);
  return resp.json();
}

export async function runScript(
  script: "vaulted" | "liked",
  payload?: { target_playlist_id?: string; target_playlist_name?: string; confirm_overwrite?: boolean },
  dryRun = false,
): Promise<unknown> {
  const token = getSessionToken();
  const path = script === "vaulted" ? "/run/vaulted" : "/run/liked";
  const resp = await apiFetch(`${API_BASE}${path}`, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${token}`,
      "Content-Type": "application/json",
    },
    body: JSON.stringify({ ...(payload || {}), dry_run: dryRun }),
  });
  if (!resp.ok) throw await toApiError(resp, `Run failed: ${resp.status}`);
  return resp.json();
}

export async function fetchAutomationTargets(): Promise<{
  ok: boolean;
  targets: {
    playlists: Array<{ id: string; name: string; description: string }>;
    liked: {
      tag: string;
      name_fallback: string;
      matched_by: "tag" | "name" | "none";
      default_playlist_id: string | null;
      default_playlist_name: string | null;
    };
    vaulted: {
      tag: string;
      name_fallback: string;
      matched_by: "tag" | "name" | "none";
      default_playlist_id: string | null;
      default_playlist_name: string | null;
    };
  };
}> {
  const token = getSessionToken();
  const resp = await apiFetch(`${API_BASE}/automation/targets`, {
    headers: { Authorization: `Bearer ${token}` },
  });
  if (resp.status === 404) {
    // Compatibility fallback for older backend deploys.
    return {
      ok: true,
      targets: {
        playlists: [],
        liked: {
          tag: "[spotipy:liked_mirror]",
          name_fallback: "Liked Songs Mirror",
          matched_by: "none",
          default_playlist_id: null,
          default_playlist_name: null,
        },
        vaulted: {
          tag: "[spotipy:vaulted_add]",
          name_fallback: "_vaulted",
          matched_by: "none",
          default_playlist_id: null,
          default_playlist_name: null,
        },
      },
    };
  }
  if (!resp.ok) {
    const text = await resp.text();
    throw new Error(text || `Targets fetch failed: ${resp.status}`);
  }
  return resp.json();
}

export async function fetchOverviewStats(timeRange: TimeRange): Promise<{
  ok: boolean;
  overview: {
    time_range: TimeRange;
    counts: {
      playlists_total: number;
      playlists_owned: number;
      saved_tracks_total: number;
      added_7d: number;
      added_30d: number;
    };
    top_artists: Array<{
      id: string;
      name: string;
      genres: string[];
      popularity: number;
      image_url: string | null;
    }>;
    top_tracks: Array<{
      id: string;
      name: string;
      artists: string[];
      popularity: number;
      image_url: string | null;
    }>;
  };
}> {
  const token = getSessionToken();
  const resp = await apiFetch(`${API_BASE}/stats/overview?time_range=${encodeURIComponent(timeRange)}`, {
    headers: { Authorization: `Bearer ${token}` },
  });
  if (!resp.ok) {
    const text = await resp.text();
    if (resp.status === 404) {
      throw new Error("Backend endpoint /stats/overview not found. Redeploy Render backend from latest main.");
    }
    throw new Error(text || `Stats fetch failed: ${resp.status}`);
  }
  return resp.json();
}

export async function fetchTopStats(timeRange: TimeRange): Promise<{
  ok: boolean;
  data: {
    time_range: TimeRange;
    top_artists: Array<{
      id: string;
      name: string;
      genres: string[];
      popularity: number;
      image_url: string | null;
    }>;
    top_tracks: Array<{
      id: string;
      name: string;
      artists: string[];
      popularity: number;
      image_url: string | null;
    }>;
  };
}> {
  const token = getSessionToken();
  const resp = await apiFetch(`${API_BASE}/stats/top?time_range=${encodeURIComponent(timeRange)}`, {
    headers: { Authorization: `Bearer ${token}` },
  });
  if (!resp.ok) {
    const text = await resp.text();
    if (resp.status === 404) {
      throw new Error("Backend endpoint /stats/top not found. Redeploy Render backend from latest main.");
    }
    throw new Error(text || `Top stats fetch failed: ${resp.status}`);
  }
  return resp.json();
}

export async function fetchTrackLongevity(): Promise<{
  ok: boolean;
  data: {
    tracks: Array<{
      id: string;
      name: string;
      artists: string[];
      image_url: string | null;
      popularity: number;
      overlap_count: number;
      present_in: Array<"short_term" | "medium_term" | "long_term">;
      ranks: Partial<Record<"short_term" | "medium_term" | "long_term", number>>;
      longevity_score: number;
    }>;
    scoring: {
      base_per_range: number;
      rank_formula: string;
      weights: Record<string, number>;
    };
  };
}> {
  const token = getSessionToken();
  const resp = await apiFetch(`${API_BASE}/stats/track-longevity`, {
    headers: { Authorization: `Bearer ${token}` },
  });
  if (!resp.ok) throw new Error(`Track longevity fetch failed: ${resp.status}`);
  return resp.json();
}

export async function fetchGenrePlaylistRecommendations(timeRange: TimeRange): Promise<{
  ok: boolean;
  data: {
    time_range: TimeRange;
    genres: string[];
    recommendations: Array<{
      genre: string;
      playlists: Array<{
        id: string;
        name: string;
        description: string;
        owner_name: string;
        url: string;
        open_url: string;
        image_url: string | null;
      }>;
    }>;
  };
}> {
  const token = getSessionToken();
  const resp = await apiFetch(`${API_BASE}/recommendations/genre-playlists?time_range=${encodeURIComponent(timeRange)}`, {
    headers: { Authorization: `Bearer ${token}` },
  });
  if (!resp.ok) {
    const text = await resp.text();
    if (resp.status === 404) {
      throw new Error("Backend endpoint /recommendations/genre-playlists not found. Redeploy Render backend from latest main.");
    }
    throw new Error(text || `Genre recommendations fetch failed: ${resp.status}`);
  }
  return resp.json();
}

export async function fetchRecentlyPlayed(): Promise<{
  ok: boolean;
  data: {
    tracks: Array<{
      id: string;
      name: string;
      artists: string[];
      image_url: string | null;
      played_at: string;
    }>;
  };
}> {
  const token = getSessionToken();
  const resp = await apiFetch(`${API_BASE}/stats/recently-played`, {
    headers: { Authorization: `Bearer ${token}` },
  });
  if (!resp.ok) throw new Error(`Recently played fetch failed: ${resp.status}`);
  return resp.json();
}

export async function searchArtists(q: string): Promise<{
  ok: boolean;
  data: {
    artists: Array<{
      id: string;
      name: string;
      genres: string[];
      popularity: number;
      image_url: string | null;
    }>;
  };
}> {
  const token = getSessionToken();
  const resp = await apiFetch(`${API_BASE}/search/artists?q=${encodeURIComponent(q)}`, {
    headers: { Authorization: `Bearer ${token}` },
  });
  if (!resp.ok) throw new Error(`Artist search failed: ${resp.status}`);
  return resp.json();
}

export async function fetchArtistCatalog(artistId: string): Promise<{
  ok: boolean;
  data: {
    artist_id: string;
    artist_name: string;
    total_albums: number;
    saved_albums: number;
    total_tracks: number;
    saved_tracks_est: number;
    pct: number;
    albums: Array<{
      id: string;
      name: string;
      year: string;
      total_tracks: number;
      image_url: string | null;
      saved: boolean;
    }>;
  };
}> {
  const token = getSessionToken();
  const resp = await apiFetch(`${API_BASE}/stats/artist-catalog?artist_id=${encodeURIComponent(artistId)}`, {
    headers: { Authorization: `Bearer ${token}` },
  });
  if (!resp.ok) throw new Error(`Artist catalog fetch failed: ${resp.status}`);
  return resp.json();
}

export async function fetchGenreBreakdown(): Promise<{
  ok: boolean;
  data: {
    genres: Array<{ genre: string; count: number; pct: number }>;
    total_artists: number;
    songs_scanned: number;
  };
}> {
  const token = getSessionToken();
  const resp = await apiFetch(`${API_BASE}/stats/genre-breakdown`, {
    headers: { Authorization: `Bearer ${token}` },
  });
  if (!resp.ok) throw new Error(`Genre breakdown fetch failed: ${resp.status}`);
  return resp.json();
}

export async function fetchPlaylistFreshness(): Promise<{
  ok: boolean;
  data: {
    playlists: Array<{
      id: string;
      name: string;
      description: string;
      track_count: number;
      last_added_at: string | null;
      days_since_activity: number;
      freshness_score: number;
      image_url: string | null;
      spotify_url: string;
      is_vaulted_tagged: boolean;
      is_liked_tagged: boolean;
      is_automation: boolean;
    }>;
    scoring: {
      method: string;
      description: string;
    };
  };
}> {
  const token = getSessionToken();
  const resp = await apiFetch(`${API_BASE}/stats/playlist-freshness`, {
    headers: { Authorization: `Bearer ${token}` },
  });
  if (!resp.ok) throw new Error(`Playlist freshness fetch failed: ${resp.status}`);
  return resp.json();
}

export type ArchiveItem = {
  id: string;
  old_name: string;
  new_name: string;
  freshness_score: number;
  days_since_activity?: number;
};

/** Archive stale playlists. dryRun returns the would-be list without renaming anything. */
export async function runArchiveStale(
  maxFreshnessScore: number,
  prefix = "[Archive]",
  dryRun = false,
): Promise<{
  ok: boolean;
  script: string;
  result: {
    dry_run: boolean;
    threshold: number;
    prefix: string;
    archived_count: number;
    archived: ArchiveItem[];
    would_archive: ArchiveItem[];
    protected: string[];
  };
}> {
  const token = getSessionToken();
  const resp = await apiFetch(`${API_BASE}/run/archive-stale`, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${token}`,
      "Content-Type": "application/json",
    },
    body: JSON.stringify({ max_freshness_score: maxFreshnessScore, prefix, dry_run: dryRun }),
  });
  if (!resp.ok) throw await toApiError(resp, `Archive stale run failed: ${resp.status}`);
  return resp.json();
}

export function captureSessionTokenFromUrl(): boolean {
  const url = new URL(window.location.href);
  let token = url.searchParams.get("session_token");
  if (!token && url.hash.includes("?")) {
    const hashQuery = url.hash.slice(url.hash.indexOf("?") + 1);
    token = new URLSearchParams(hashQuery).get("session_token");
  }
  if (!token) return false;
  setSessionToken(token);
  url.searchParams.delete("session_token");
  url.searchParams.delete("spotify_user_id");
  url.searchParams.delete("login_error");
  // Replace the token-bearing history entry directly; assigning location.hash
  // would leave the sensitive callback URL in the back stack.
  url.hash = "#/dashboard";
  window.history.replaceState({}, "", url.toString());
  window.dispatchEvent(new PopStateEvent("popstate", { state: window.history.state }));
  return true;
}

export type ListeningStats = {
  timezone: string;
  days: number;
  granularity: "day" | "week" | "month";
  totals: {
    today_minutes: number;
    week_minutes: number;
    prev_week_minutes: number;
    week_change: number | null;
    month_minutes: number;
    week_plays: number;
    month_plays: number;
    tracked_days: number;
    window_minutes: number;
    window_plays: number;
    daily_average_minutes: number;
  };
  streak_days: number;
  daily: { date: string; label: string; minutes: number; plays: number }[];
  heatmap: { day_labels: string[]; grid: number[][]; max_cell: number };
  peak: { day: string; hour: number } | null;
  dayparts: { name: string; minutes: number; share: number }[];
  top_tracks: { name: string; artist: string; track_id: string | null; minutes: number; plays: number }[];
  top_artists: { name: string; minutes: number }[];
  tracking_since: string | null;
  sources: string[];
  minutes_are_estimates: boolean;
  stored_plays: Record<string, number>;
};

export async function fetchListeningStats(days = 30): Promise<ListeningStats> {
  const token = getSessionToken();
  const tz = Intl.DateTimeFormat().resolvedOptions().timeZone || "America/New_York";
  const params = new URLSearchParams({ days: String(days), tz });
  const resp = await apiFetch(`${API_BASE}/stats/listening?${params}`, {
    headers: { Authorization: `Bearer ${token}` },
  });
  if (!resp.ok) throw await toApiError(resp, `Failed to fetch listening stats: ${resp.status}`);
  return (await resp.json()).data;
}

const IMPORT_CHUNK_SIZE = 5000;

/** Upload Spotify Extended Streaming History JSON files in chunks. Calls onProgress after each chunk. */
export async function importStreamingHistory(
  files: File[],
  onProgress: (done: number, total: number) => void,
): Promise<{ received: number; musicPlays: number; inserted: number; replaced: number }> {
  const token = getSessionToken();
  const entries: unknown[] = [];
  for (const file of files) {
    const parsed = JSON.parse(await file.text());
    if (!Array.isArray(parsed)) throw new Error(`${file.name} is not a Spotify streaming history file.`);
    entries.push(...parsed);
  }
  const totals = { received: 0, musicPlays: 0, inserted: 0, replaced: 0 };
  for (let start = 0; start < entries.length; start += IMPORT_CHUNK_SIZE) {
    const resp = await apiFetch(`${API_BASE}/import/streaming-history`, {
      method: "POST",
      headers: { Authorization: `Bearer ${token}`, "Content-Type": "application/json" },
      body: JSON.stringify({ entries: entries.slice(start, start + IMPORT_CHUNK_SIZE) }),
    });
    if (!resp.ok) throw await toApiError(resp, `Import failed: ${resp.status}`);
    const data = await resp.json();
    totals.received += data.received;
    totals.musicPlays += data.music_plays;
    totals.inserted += data.inserted;
    totals.replaced += data.replaced_estimates || 0;
    onProgress(Math.min(start + IMPORT_CHUNK_SIZE, entries.length), entries.length);
  }
  return totals;
}

function authHeaders(): Record<string, string> {
  return { Authorization: `Bearer ${getSessionToken()}` };
}

export type PlayTableGroup = "track" | "artist" | "album";
export type PlayTableSort = "plays" | "minutes" | "skip_rate" | "first_played" | "last_played";

export type PlayTableRow = {
  name: string;
  artist: string | null;
  album: string | null;
  track_id: string | null;
  plays: number;
  minutes: number;
  skips: number | null;
  skip_rate: number | null;
  skip_sample: number;
  first_played: string;
  last_played: string;
};

export type PlayTable = {
  group: PlayTableGroup;
  sort: PlayTableSort;
  total_items: number;
  has_skip_data: boolean;
  rows: PlayTableRow[];
};

/** Personal play counts and skip rates from stored plays (days=0 means all time). */
export async function fetchPlayTable(opts: {
  group: PlayTableGroup;
  sort: PlayTableSort;
  days: number;
  q?: string;
  limit?: number;
}): Promise<PlayTable> {
  const params = new URLSearchParams({
    group: opts.group,
    sort: opts.sort,
    days: String(opts.days),
    limit: String(opts.limit ?? 200),
  });
  if (opts.q) params.set("q", opts.q);
  const resp = await apiFetch(`${API_BASE}/stats/plays?${params}`, { headers: authHeaders() });
  if (!resp.ok) throw await toApiError(resp, `Play counts unavailable: ${resp.status}`);
  return (await resp.json()).data;
}

export type TopHistory = {
  entity: "artists" | "tracks";
  time_range: TimeRange;
  dates: string[];
  compared_to: string | null;
  series: { id: string; name: string; subtitle: string | null; image_url: string | null; ranks: (number | null)[] }[];
  movement: {
    id: string;
    name: string;
    subtitle: string | null;
    image_url: string | null;
    rank: number;
    previous_rank: number | null;
    change: number | null;
    is_new: boolean;
  }[];
};

/** Daily-saved rank history of Spotify's top lists. */
export async function fetchTopHistory(entity: "artists" | "tracks", timeRange: TimeRange, days = 90): Promise<TopHistory> {
  const params = new URLSearchParams({ entity, time_range: timeRange, days: String(days), limit: "10" });
  const resp = await apiFetch(`${API_BASE}/stats/top-history?${params}`, { headers: authHeaders() });
  if (!resp.ok) throw await toApiError(resp, `Top list history unavailable: ${resp.status}`);
  return (await resp.json()).data;
}

export type ApiUsage = {
  day: string;
  calls: number;
  by_endpoint: Record<string, number>;
  rate_limited: number;
  background_cap: number;
  blocked_until: string | null;
};

export async function fetchApiUsage(): Promise<ApiUsage> {
  const resp = await apiFetch(`${API_BASE}/stats/api-usage`, { headers: authHeaders() });
  if (!resp.ok) throw await toApiError(resp, `API usage unavailable: ${resp.status}`);
  return (await resp.json()).data;
}

/** Download everything the site stores about you as a JSON Lines file. */
export async function downloadMyData(): Promise<void> {
  const resp = await apiFetch(`${API_BASE}/me/export`, { headers: authHeaders() });
  if (!resp.ok) throw await toApiError(resp, `Export failed: ${resp.status}`);
  const blob = await resp.blob();
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = `spotify-site-data-${new Date().toISOString().slice(0, 10)}.jsonl`;
  document.body.appendChild(link);
  link.click();
  link.remove();
  URL.revokeObjectURL(url);
}

/** Delete every stored play, top-list snapshot and token for you (signs you out). */
export async function deleteMyData(): Promise<{ plays_deleted: number; snapshots_deleted: number }> {
  const resp = await apiFetch(`${API_BASE}/me/data`, { method: "DELETE", headers: authHeaders() });
  if (!resp.ok) throw await toApiError(resp, `Delete failed: ${resp.status}`);
  return resp.json();
}

export type LikedTrack = {
  track_id: string;
  name: string;
  artist: string | null;
  album: string | null;
  release_date: string | null;
  added_at: string;
  removed_at: string | null;
  image_url: string | null;
};

export type LikedTimeline = {
  total: number;
  added_30d: number;
  removed_30d: number;
  median_release_year: number | null;
  library_age_years: number | null;
  growth: { month: string; added: number; total: number }[];
  decades: { decade: string; count: number }[];
  save_lag: { buckets: { label: string; count: number }[]; median_days: number | null; within_month_share: number | null; sample: number };
  time_capsules: (LikedTrack & { years_ago: number })[];
  top_artists: { name: string; count: number }[];
  oldest_release: LikedTrack | null;
  first_liked: LikedTrack | null;
  recently_removed: LikedTrack[];
  ledger: {
    indexed: number;
    spotify_total: number | null;
    count_matches: boolean;
    unavailable: number;
    last_refresh: string | null;
    set_verified_at: string | null;
  };
};

export async function fetchLikedTimeline(): Promise<LikedTimeline> {
  const tz = Intl.DateTimeFormat().resolvedOptions().timeZone || "America/New_York";
  const resp = await apiFetch(`${API_BASE}/library/liked/timeline?${new URLSearchParams({ tz })}`, { headers: authHeaders() });
  if (!resp.ok) throw await toApiError(resp, `Liked Songs stats unavailable: ${resp.status}`);
  return (await resp.json()).data;
}

/** Re-scan Liked Songs now (rate-limited on the server). */
export async function refreshLikedIndex(): Promise<{ kind: string; indexed: number; added: number; removed: number }> {
  const resp = await apiFetch(`${API_BASE}/library/liked/refresh`, { method: "POST", headers: authHeaders() });
  if (!resp.ok) throw await toApiError(resp, `Refresh failed: ${resp.status}`);
  return (await resp.json()).data;
}

/** Download the Liked Songs backup as CSV. */
export async function downloadLikedBackup(): Promise<void> {
  const resp = await apiFetch(`${API_BASE}/library/liked/export.csv`, { headers: authHeaders() });
  if (!resp.ok) throw await toApiError(resp, `Backup failed: ${resp.status}`);
  const url = URL.createObjectURL(await resp.blob());
  const link = document.createElement("a");
  link.href = url;
  link.download = `liked-songs-${new Date().toISOString().slice(0, 10)}.csv`;
  document.body.appendChild(link);
  link.click();
  link.remove();
  URL.revokeObjectURL(url);
}
