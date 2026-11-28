import { useCallback, useEffect, useState } from "react";
import { Bar, BarChart, CartesianGrid, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { CalendarClock, CheckCircle2, Download, Heart, HeartOff, History, RefreshCw, Sparkles } from "lucide-react";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { toast } from "@/components/ui/use-toast";
import {
  downloadLikedBackup,
  fetchLikedTimeline,
  refreshLikedIndex,
  type LikedTimeline,
  type LikedTrack,
} from "@/lib/api";

const tooltipStyle = {
  contentStyle: {
    background: "hsl(var(--popover))",
    border: "1px solid hsl(var(--border))",
    borderRadius: 8,
    fontSize: 12,
  },
  labelStyle: { color: "hsl(var(--foreground))" },
};
const axisTick = { fontSize: 11, fill: "hsl(var(--muted-foreground))" };

function formatDay(iso: string | null): string {
  if (!iso) return "never";
  return new Date(iso).toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" });
}

function Tile({ icon: Icon, label, value, sub }: { icon: React.ComponentType<{ className?: string }>; label: string; value: string; sub?: string }) {
  return (
    <div className="rounded-lg border bg-secondary/40 p-3">
      <div className="flex items-center gap-1.5 text-xs text-muted-foreground">
        <Icon className="h-3.5 w-3.5" />
        {label}
      </div>
      <div className="mt-1 text-2xl font-semibold tabular-nums">{value}</div>
      {sub ? <div className="mt-0.5 text-xs text-muted-foreground">{sub}</div> : null}
    </div>
  );
}

function TrackLine({ t, right }: { t: LikedTrack; right?: React.ReactNode }) {
  return (
    <li className="flex items-center gap-3">
      {t.image_url ? <img src={t.image_url} alt="" className="h-8 w-8 shrink-0 rounded object-cover" loading="lazy" /> : <div className="h-8 w-8 shrink-0 rounded bg-muted" />}
      <div className="min-w-0 flex-1">
        <a href={`https://open.spotify.com/track/${t.track_id}`} target="_blank" rel="noreferrer" className="block truncate text-sm hover:underline">
          {t.name}
        </a>
        <div className="truncate text-xs text-muted-foreground">{t.artist}</div>
      </div>
      {right ? <div className="shrink-0 text-xs text-muted-foreground">{right}</div> : null}
    </li>
  );
}

export default function LikedSongs() {
  const [data, setData] = useState<LikedTimeline | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [refreshing, setRefreshing] = useState(false);
  const [downloading, setDownloading] = useState(false);

  const load = useCallback(() => {
    setLoading(true);
    setError(null);
    fetchLikedTimeline()
      .then(setData)
      .catch((err) => setError(err instanceof Error ? err.message : "Liked Songs stats unavailable."))
      .finally(() => setLoading(false));
  }, []);

  useEffect(load, [load]);

  const refresh = async () => {
    setRefreshing(true);
    try {
      const result = await refreshLikedIndex();
      toast({
        title: result.kind === "full" ? "Full scan complete" : "Checked for new likes",
        description: `${result.indexed.toLocaleString()} songs indexed; ${result.added} new, ${result.removed} unliked.`,
      });
      load();
    } catch (err) {
      toast({ title: "Refresh failed", description: err instanceof Error ? err.message : "Try again later.", variant: "destructive" });
    } finally {
      setRefreshing(false);
    }
  };

  const download = async () => {
    setDownloading(true);
    try {
      await downloadLikedBackup();
    } catch (err) {
      toast({ title: "Backup failed", description: err instanceof Error ? err.message : "Try again.", variant: "destructive" });
    } finally {
      setDownloading(false);
    }
  };

  const ledger = data?.ledger;
  // "Not indexed" means no scan has ever run; an indexed library can legitimately be empty.
  const notIndexed = data !== null && data.ledger.last_refresh === null;
  const maxDecade = Math.max(...(data?.decades.map((d) => d.count) || [0]), 1);

  return (
    <div className="space-y-5 animate-fade-in">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h1 className="text-xl font-bold sm:text-2xl">Liked Songs</h1>
          <p className="text-sm text-muted-foreground">Your library over time, with a verified backup Spotify doesn't offer.</p>
        </div>
        <Button variant="outline" size="sm" onClick={refresh} disabled={refreshing}>
          <RefreshCw className={`mr-1.5 h-4 w-4 ${refreshing ? "animate-spin" : ""}`} />
          {refreshing ? "Scanning..." : "Refresh now"}
        </Button>
      </div>

      {error ? <p className="text-sm text-muted-foreground">{error}</p> : null}

      {loading && !data ? (
        <div className="grid grid-cols-2 gap-3 md:grid-cols-4">
          {Array.from({ length: 4 }, (_, i) => <Skeleton key={i} className="h-20" />)}
        </div>
      ) : notIndexed ? (
        <Card>
          <CardContent className="p-6 text-sm text-muted-foreground">
            Your Liked Songs haven't been indexed yet. The hourly job does it automatically, or press Refresh now (about a
            minute for a few thousand songs).
          </CardContent>
        </Card>
      ) : data ? (
        <>
          {data.total === 0 ? (
            <p className="rounded-lg bg-secondary/40 p-3 text-sm text-muted-foreground">
              No liked songs right now. Unlikes and backups from earlier scans are still shown below.
            </p>
          ) : null}
          <div className="grid grid-cols-2 gap-3 md:grid-cols-4">
            <Tile icon={Heart} label="Liked songs" value={data.total.toLocaleString()} sub={`+${data.added_30d} in the last 30 days`} />
            <Tile icon={HeartOff} label="Unliked (30 days)" value={data.removed_30d.toLocaleString()} sub="Tracked from the first scan on" />
            <Tile
              icon={CalendarClock}
              label="Typical release year"
              value={data.median_release_year ? String(data.median_release_year) : "—"}
              sub={data.library_age_years !== null ? `Half your library is older than ${data.library_age_years} years` : undefined}
            />
            <Tile
              icon={Sparkles}
              label="Saved within a month of release"
              value={data.save_lag.within_month_share !== null ? `${Math.round(data.save_lag.within_month_share * 100)}%` : "—"}
              sub={data.save_lag.median_days !== null ? `Typical gap: ${data.save_lag.median_days.toLocaleString()} days` : undefined}
            />
          </div>

          <Card>
            <CardHeader>
              <CardTitle className="text-base">Songs liked per month</CardTitle>
            </CardHeader>
            <CardContent>
              <ResponsiveContainer width="100%" height={220}>
                <BarChart data={data.growth} margin={{ top: 4, right: 4, bottom: 0, left: -12 }}>
                  <CartesianGrid vertical={false} stroke="hsl(var(--border))" />
                  <XAxis dataKey="month" tick={axisTick} tickLine={false} axisLine={false} minTickGap={24} />
                  <YAxis tick={axisTick} tickLine={false} axisLine={false} width={44} allowDecimals={false} />
                  <Tooltip
                    {...tooltipStyle}
                    cursor={{ fill: "hsl(var(--muted) / 0.6)" }}
                    formatter={(value: number, _n, item) => [`${value} liked · ${item.payload.total.toLocaleString()} total`, item.payload.month]}
                    labelFormatter={() => ""}
                  />
                  <Bar dataKey="added" fill="hsl(var(--primary))" radius={[4, 4, 0, 0]} maxBarSize={18} />
                </BarChart>
              </ResponsiveContainer>
            </CardContent>
          </Card>

          <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
            <Card>
              <CardHeader>
                <CardTitle className="text-base">Decade mix</CardTitle>
                <p className="text-xs text-muted-foreground">By the release year of the version you saved (remasters count as new).</p>
              </CardHeader>
              <CardContent className="space-y-2">
                {data.decades.map((d) => (
                  <div key={d.decade}>
                    <div className="flex justify-between text-xs">
                      <span>{d.decade}</span>
                      <span className="tabular-nums text-muted-foreground">{d.count.toLocaleString()}</span>
                    </div>
                    <div className="mt-1 h-2 rounded-full bg-muted">
                      <div className="h-2 rounded-full bg-primary" style={{ width: `${(d.count / maxDecade) * 100}%` }} />
                    </div>
                  </div>
                ))}
              </CardContent>
            </Card>

            <Card>
              <CardHeader>
                <CardTitle className="text-base">How soon you save music</CardTitle>
                <p className="text-xs text-muted-foreground">Time between a release and the day you liked it ({data.save_lag.sample.toLocaleString()} songs).</p>
              </CardHeader>
              <CardContent>
                <ResponsiveContainer width="100%" height={200}>
                  <BarChart data={data.save_lag.buckets} layout="vertical" margin={{ top: 0, right: 8, bottom: 0, left: 8 }}>
                    <XAxis type="number" hide />
                    <YAxis type="category" dataKey="label" tick={axisTick} tickLine={false} axisLine={false} width={128} />
                    <Tooltip {...tooltipStyle} cursor={{ fill: "hsl(var(--muted) / 0.6)" }} formatter={(v: number) => [`${v.toLocaleString()} songs`, ""]} />
                    <Bar dataKey="count" fill="hsl(var(--primary))" radius={[0, 4, 4, 0]} maxBarSize={18} />
                  </BarChart>
                </ResponsiveContainer>
              </CardContent>
            </Card>
          </div>

          <div className="grid grid-cols-1 gap-4 lg:grid-cols-3">
            <Card>
              <CardHeader>
                <CardTitle className="text-base">On this day</CardTitle>
                <p className="text-xs text-muted-foreground">Songs you liked on this date in past years.</p>
              </CardHeader>
              <CardContent>
                {data.time_capsules.length ? (
                  <ul className="space-y-2">
                    {data.time_capsules.map((t) => (
                      <TrackLine key={t.track_id} t={t} right={`${t.years_ago} yr${t.years_ago === 1 ? "" : "s"} ago`} />
                    ))}
                  </ul>
                ) : (
                  <p className="text-sm text-muted-foreground">Nothing liked on this date in past years.</p>
                )}
              </CardContent>
            </Card>

            <Card>
              <CardHeader>
                <CardTitle className="text-base">Most-liked artists</CardTitle>
              </CardHeader>
              <CardContent>
                <ol className="space-y-1.5 text-sm">
                  {data.top_artists.map((a, i) => (
                    <li key={a.name} className="flex items-baseline gap-2">
                      <span className="w-5 text-right text-xs tabular-nums text-muted-foreground">{i + 1}</span>
                      <span className="min-w-0 flex-1 truncate">{a.name}</span>
                      <span className="text-xs tabular-nums text-muted-foreground">{a.count} songs</span>
                    </li>
                  ))}
                </ol>
                {data.first_liked ? (
                  <p className="mt-4 text-xs text-muted-foreground">
                    Oldest like still in your library: {data.first_liked.name} ({formatDay(data.first_liked.added_at)}).
                  </p>
                ) : null}
              </CardContent>
            </Card>

            <Card>
              <CardHeader>
                <CardTitle className="flex items-center gap-2 text-base">
                  <History className="h-4 w-4" /> Unlike history
                </CardTitle>
                <p className="text-xs text-muted-foreground">Songs removed from Liked Songs since tracking began.</p>
              </CardHeader>
              <CardContent>
                {data.recently_removed.length ? (
                  <ul className="space-y-2">
                    {data.recently_removed.map((t) => (
                      <TrackLine key={t.track_id} t={t} right={formatDay(t.removed_at)} />
                    ))}
                  </ul>
                ) : (
                  <p className="text-sm text-muted-foreground">No unlikes recorded yet.</p>
                )}
              </CardContent>
            </Card>
          </div>

          <Card>
            <CardHeader>
              <CardTitle className="text-base">Backup</CardTitle>
            </CardHeader>
            <CardContent className="flex flex-wrap items-center justify-between gap-3">
              <div className="text-sm">
                <div className="flex items-center gap-1.5">
                  {ledger?.set_verified_at ? <CheckCircle2 className="h-4 w-4 text-primary" /> : null}
                  {ledger?.indexed.toLocaleString()} songs backed up
                  {ledger?.spotify_total !== null && ledger?.spotify_total !== undefined
                    ? ledger.count_matches
                      ? " · matches Spotify's count"
                      : ledger.unavailable > 0 && ledger.spotify_total - ledger.indexed === ledger.unavailable
                        ? ` · Spotify also counts ${ledger.unavailable} song${ledger.unavailable === 1 ? "" : "s"} it no longer returns (pulled from the catalog)`
                        : ` · Spotify reports ${ledger.spotify_total.toLocaleString()}; the next check reconciles it`
                    : ""}
                </div>
                <div className="text-xs text-muted-foreground">
                  Every song checked against Spotify: {formatDay(ledger?.set_verified_at ?? null)} · last refresh{" "}
                  {formatDay(ledger?.last_refresh ?? null)}
                </div>
              </div>
              <Button variant="outline" onClick={download} disabled={downloading}>
                <Download className="mr-2 h-4 w-4" /> {downloading ? "Preparing..." : "Download CSV"}
              </Button>
            </CardContent>
          </Card>
        </>
      ) : null}
    </div>
  );
}
