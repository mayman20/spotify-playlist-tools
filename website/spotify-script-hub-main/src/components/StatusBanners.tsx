import { useEffect, useState } from "react";
import { AlertTriangle, Loader2, LogIn } from "lucide-react";
import { Button } from "@/components/ui/button";
import { getSpotifyLoginUrl } from "@/lib/api";

type Props = {
  loading: boolean;
  needsReconnect: boolean;
  reauthBy: string | null | undefined;
};

const WAKE_DELAY_MS = 3000;
const REAUTH_WARNING_DAYS = 14;

function Banner({ tone, children }: { tone: "info" | "warn"; children: React.ReactNode }) {
  return (
    <div
      role="status"
      className={`flex flex-wrap items-center gap-2 border-b px-4 py-2 text-sm ${
        tone === "warn" ? "bg-destructive/10 text-foreground" : "bg-secondary/60 text-muted-foreground"
      }`}
    >
      {children}
    </div>
  );
}

/** Server wake-up, expired Spotify sign-in, and Spotify's 6-month re-sign-in deadline. */
export function StatusBanners({ loading, needsReconnect, reauthBy }: Props) {
  const [slow, setSlow] = useState(false);
  const loginUrl = getSpotifyLoginUrl();

  useEffect(() => {
    if (!loading) {
      setSlow(false);
      return;
    }
    const timer = window.setTimeout(() => setSlow(true), WAKE_DELAY_MS);
    return () => window.clearTimeout(timer);
  }, [loading]);

  const reconnectButton = loginUrl ? (
    <Button size="sm" variant="secondary" asChild className="h-7">
      <a href={loginUrl}>
        <LogIn className="mr-1.5 h-3.5 w-3.5" />
        Reconnect Spotify
      </a>
    </Button>
  ) : null;

  if (needsReconnect) {
    return (
      <Banner tone="warn">
        <AlertTriangle className="h-4 w-4 text-destructive" />
        <span>Your Spotify sign-in expired, so stats and play tracking are paused.</span>
        {reconnectButton}
      </Banner>
    );
  }

  if (loading && slow) {
    return (
      <Banner tone="info">
        <Loader2 className="h-4 w-4 animate-spin" />
        <span>Waking up the server. The free host sleeps when idle, so the first load can take up to a minute.</span>
      </Banner>
    );
  }

  if (reauthBy) {
    const deadline = new Date(reauthBy);
    const daysLeft = Math.ceil((deadline.getTime() - Date.now()) / 86_400_000);
    if (daysLeft <= REAUTH_WARNING_DAYS) {
      return (
        <Banner tone="warn">
          <AlertTriangle className="h-4 w-4 text-destructive" />
          <span>
            Spotify requires a fresh sign-in every 6 months.{" "}
            {daysLeft > 0
              ? `Sign in again by ${deadline.toLocaleDateString(undefined, { month: "short", day: "numeric" })} to keep play tracking running.`
              : "Sign in again to resume play tracking."}
          </span>
          {reconnectButton}
        </Banner>
      );
    }
  }

  return null;
}
