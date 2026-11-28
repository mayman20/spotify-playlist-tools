import { useEffect, useState } from "react";
import { ApiError, fetchMe, getSessionToken, RECONNECT_EVENT } from "@/lib/api";

type CurrentUser = {
  spotify_user_id: string;
  display_name: string;
  reauth_by: string | null;
};

/** Signed-in user, plus whether the server is still loading it or Spotify needs a fresh sign-in. */
export function useCurrentUser() {
  const [user, setUser] = useState<CurrentUser | null>(null);
  // Start in the loading state when a session exists, so pages never flash "not connected".
  const [loading, setLoading] = useState(() => Boolean(getSessionToken()));
  const [needsReconnect, setNeedsReconnect] = useState(false);

  useEffect(() => {
    const onReconnect = () => setNeedsReconnect(true);
    window.addEventListener(RECONNECT_EVENT, onReconnect);
    return () => window.removeEventListener(RECONNECT_EVENT, onReconnect);
  }, []);

  useEffect(() => {
    if (!getSessionToken()) {
      setUser(null);
      setLoading(false);
      return;
    }
    let cancelled = false;
    setLoading(true);
    fetchMe()
      .then((data) => {
        if (!cancelled) setUser(data);
      })
      .catch((err: unknown) => {
        if (cancelled) return;
        setUser(null);
        if (err instanceof ApiError && err.status === 401) setNeedsReconnect(true);
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, []);

  return { user, loading, needsReconnect };
}
