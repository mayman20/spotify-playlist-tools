import { useCallback, useEffect, useRef, useState } from "react";
import { Bar, BarChart, CartesianGrid, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { ArrowDownRight, ArrowUpRight, Clock, Flame, Headphones, Upload } from "lucide-react";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import { fetchListeningStats, importStreamingHistory, type ListeningStats } from "@/lib/api";

const RANGES = [
  { days: 7, label: "7d" },
  { days: 30, label: "30d" },
  { days: 90, label: "90d" },
  { days: 365, label: "1y" },
  { days: 0, label: "All" },
] as const;

function formatMinutes(minutes: number): string {
  if (minutes < 60) return `${Math.round(minutes)} min`;
  const hours = Math.floor(minutes / 60);
  const rest = Math.round(minutes % 60);
  return rest ? `${hours}h ${rest}m` : `${hours}h`;
}

function hourLabel(hour: number): string {
  const suffix = hour < 12 ? "AM" : "PM";
  const h = hour % 12 === 0 ? 12 : hour % 12;
  return `${h} ${suffix}`;
}

function StatTile({
  label,
  value,
  sub,
  icon: Icon,
}: {
  label: string;
  value: string;
  sub?: React.ReactNode;
  icon: React.ComponentType<{ className?: string }>;
}) {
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

function WeekChange({ change }: { change: number | null }) {
  if (change === null) return <span>No data for last week yet</span>;
  const up = change >= 0;
  const Arrow = up ? ArrowUpRight : ArrowDownRight;
  return (
    <span className="inline-flex items-center gap-0.5">
      <Arrow className={`h-3.5 w-3.5 ${up ? "text-primary" : "text-muted-foreground"}`} />
      {Math.abs(Math.round(change * 100))}% vs last week
    </span>
  );
}

function Heatmap({ stats }: { stats: ListeningStats }) {
  const [hover, setHover] = useState<{ day: string; hour: number; minutes: number } | null>(null);
  const max = Math.max(stats.heatmap.max_cell, 0.1);
  return (
    <div>
      <div className="mb-2 flex items-baseline justify-between gap-2">
        <h4 className="text-sm font-medium">When you listen</h4>
        <span className="text-xs text-muted-foreground tabular-nums" aria-live="polite">
          {hover
            ? `${hover.day} ${hourLabel(hover.hour)} · ${formatMinutes(hover.minutes)}`
            : stats.peak
              ? `Peak: ${stats.peak.day} around ${hourLabel(stats.peak.hour)}`
              : "Minutes by weekday and hour"}
        </span>
      </div>
      <div className="overflow-x-auto">
        <div className="min-w-[520px]">
          {stats.heatmap.day_labels.map((day, d) => (
            <div key={day} className="flex items-center gap-[2px] mb-[2px]">
              <span className="w-9 shrink-0 text-[11px] text-muted-foreground">{day}</span>
              {stats.heatmap.grid[d].map((minutes, h) => (
                <div
                  key={h}
                  role="img"
                  aria-label={`${day} ${hourLabel(h)}: ${formatMinutes(minutes)}`}
                  onMouseEnter={() => setHover({ day, hour: h, minutes })}
                  onMouseLeave={() => setHover(null)}
                  className="h-5 flex-1 rounded-[3px] bg-muted transition-[outline] hover:outline hover:outline-2 hover:outline-foreground/60"
                  style={
                    minutes > 0
                      ? { backgroundColor: `hsl(var(--primary) / ${0.18 + 0.82 * Math.sqrt(minutes / max)})` }
                      : undefined
                  }
                />
              ))}
            </div>
          ))}
          <div className="flex gap-[2px] pl-9 text-[10px] text-muted-foreground">
            {Array.from({ length: 24 }, (_, h) => (
              <span key={h} className="flex-1 text-center">
                {h % 6 === 0 ? hourLabel(h).replace(" ", "") : ""}
              </span>
            ))}
          </div>
        </div>
      </div>
    </div>
  );
}

function HistoryImport({ onDone }: { onDone: () => void }) {
  const inputRef = useRef<HTMLInputElement>(null);
  const [status, setStatus] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function handleFiles(fileList: FileList | null) {
    const files = Array.from(fileList || []).filter((f) => f.name.endsWith(".json"));
    if (!files.length) return;
    setBusy(true);
    setStatus("Reading files...");
    try {
      const result = await importStreamingHistory(files, (done, total) =>
        setStatus(`Importing ${done.toLocaleString()} of ${total.toLocaleString()} entries...`),
      );
      setStatus(
        `Imported ${result.inserted.toLocaleString()} entries (${result.musicPlays.toLocaleString()} songs played 30 s or more)` +
          (result.replaced ? `; replaced ${result.replaced.toLocaleString()} estimated plays with exact times.` : "."),
      );
      onDone();
    } catch (err) {
      setStatus(err instanceof Error ? err.message : "Import failed.");
    } finally {
      setBusy(false);
      if (inputRef.current) inputRef.current.value = "";
    }
  }

  return (
    <div className="rounded-lg border border-dashed p-3 text-xs text-muted-foreground">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span>
          Add your lifetime history: upload the <code>Streaming_History_Audio_*.json</code> files from Spotify's
          "Extended streaming history" download.
        </span>
        <input
          ref={inputRef}
          type="file"
          accept=".json,application/json"
          multiple
          className="hidden"
          onChange={(e) => handleFiles(e.target.files)}
        />
        <Button size="sm" variant="secondary" disabled={busy} onClick={() => inputRef.current?.click()}>
          <Upload className="mr-1.5 h-3.5 w-3.5" />
          {busy ? "Importing..." : "Import history"}
        </Button>
      </div>
      {status ? <p className="mt-2 text-foreground/80">{status}</p> : null}
    </div>
  );
}

export function ListeningExplorer() {
  const [days, setDays] = useState<number>(30);
  const [stats, setStats] = useState<ListeningStats | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);

  const load = useCallback(() => {
    setLoading(true);
    setError(null);
    fetchListeningStats(days)
      .then(setStats)
      .catch((err) => setError(err instanceof Error ? err.message : "Listening stats unavailable."))
      .finally(() => setLoading(false));
  }, [days]);

  useEffect(load, [load]);

  const totals = stats?.totals;
  const rangeLabel = RANGES.find((r) => r.days === days)?.label ?? `${days}d`;
  const hasPlays = Boolean(stats && stats.totals.window_plays > 0);
  const maxDaypart = Math.max(...(stats?.dayparts.map((d) => d.minutes) || [0]), 1);

  return (
    <Card>
      <CardHeader className="flex flex-row flex-wrap items-start justify-between gap-3 space-y-0">
        <div>
          <CardTitle className="text-base">Listening Explorer</CardTitle>
          <p className="mt-1 text-xs text-muted-foreground">
            {stats?.tracking_since
              ? `Tracking since ${new Date(stats.tracking_since).toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" })} · ${stats.timezone}`
              : "Your plays are saved hourly from now on"}
          </p>
        </div>
        <ToggleGroup
          type="single"
          size="sm"
          value={String(days)}
          onValueChange={(v) => v && setDays(Number(v))}
          aria-label="Time range"
        >
          {RANGES.map((r) => (
            <ToggleGroupItem key={r.days} value={String(r.days)} className="px-3 text-xs">
              {r.label}
            </ToggleGroupItem>
          ))}
        </ToggleGroup>
      </CardHeader>

      <CardContent className="space-y-6">
        {error ? (
          <p className="text-sm text-muted-foreground">
            {error}{" "}
            <button className="underline" onClick={load}>
              Retry
            </button>
          </p>
        ) : null}

        {loading && !stats ? (
          <div className="space-y-3">
            <div className="grid grid-cols-2 gap-3 md:grid-cols-5">
              {Array.from({ length: 5 }, (_, i) => (
                <Skeleton key={i} className="h-20" />
              ))}
            </div>
            <Skeleton className="h-48" />
          </div>
        ) : null}

        {stats && totals ? (
          <>
            <div className="grid grid-cols-2 gap-3 md:grid-cols-5">
              <StatTile icon={Headphones} label="Today" value={formatMinutes(totals.today_minutes)} />
              <StatTile
                icon={Clock}
                label="This week"
                value={formatMinutes(totals.week_minutes)}
                sub={<WeekChange change={totals.week_change} />}
              />
              <StatTile
                icon={Clock}
                label="Last 30 days"
                value={formatMinutes(totals.month_minutes)}
                sub={`${totals.month_plays.toLocaleString()} plays`}
              />
              <StatTile
                icon={Clock}
                label="Daily average"
                value={formatMinutes(totals.daily_average_minutes)}
                sub={`Over ${totals.tracked_days.toLocaleString()} tracked day${totals.tracked_days === 1 ? "" : "s"}`}
              />
              <StatTile
                icon={Flame}
                label="Streak"
                value={`${stats.streak_days} ${stats.streak_days === 1 ? "day" : "days"}`}
                sub="Days in a row with music"
              />
            </div>

            {!hasPlays ? (
              <p className="rounded-lg bg-secondary/40 p-4 text-sm text-muted-foreground">
                Nothing in this range yet. Spotify only shares your last 50 plays, so this builds up from the day
                tracking started. Check back after some listening, or import your lifetime history below.
              </p>
            ) : (
              <>
                <div>
                  <h4 className="mb-2 text-sm font-medium">Minutes per {stats.granularity}</h4>
                  <ResponsiveContainer width="100%" height={200}>
                    <BarChart data={stats.daily} margin={{ top: 4, right: 4, bottom: 0, left: -12 }}>
                      <CartesianGrid vertical={false} stroke="hsl(var(--border))" />
                      <XAxis
                        dataKey="label"
                        tick={{ fontSize: 11, fill: "hsl(var(--muted-foreground))" }}
                        tickLine={false}
                        axisLine={false}
                        interval="preserveStartEnd"
                        minTickGap={16}
                      />
                      <YAxis
                        tick={{ fontSize: 11, fill: "hsl(var(--muted-foreground))" }}
                        tickLine={false}
                        axisLine={false}
                        width={44}
                      />
                      <Tooltip
                        cursor={{ fill: "hsl(var(--muted) / 0.6)" }}
                        contentStyle={{
                          background: "hsl(var(--popover))",
                          border: "1px solid hsl(var(--border))",
                          borderRadius: 8,
                          fontSize: 12,
                        }}
                        labelStyle={{ color: "hsl(var(--foreground))" }}
                        formatter={(value: number, _name, item) => [
                          `${formatMinutes(value)} · ${item.payload.plays} plays`,
                          "Listened",
                        ]}
                      />
                      <Bar dataKey="minutes" fill="hsl(var(--primary))" radius={[4, 4, 0, 0]} maxBarSize={28} />
                    </BarChart>
                  </ResponsiveContainer>
                </div>

                <div className="grid grid-cols-1 gap-6 lg:grid-cols-3">
                  <div className="lg:col-span-2">
                    <Heatmap stats={stats} />
                  </div>
                  <div>
                    <h4 className="mb-2 text-sm font-medium">Time of day</h4>
                    <div className="space-y-2.5">
                      {stats.dayparts.map((part) => (
                        <div key={part.name}>
                          <div className="flex justify-between text-xs">
                            <span>{part.name}</span>
                            <span className="tabular-nums text-muted-foreground">
                              {Math.round(part.share * 100)}% · {formatMinutes(part.minutes)}
                            </span>
                          </div>
                          <div className="mt-1 h-2 rounded-full bg-muted">
                            <div
                              className="h-2 rounded-full bg-primary"
                              style={{ width: `${(part.minutes / maxDaypart) * 100}%` }}
                            />
                          </div>
                        </div>
                      ))}
                    </div>
                  </div>
                </div>

                <div className="grid grid-cols-1 gap-6 md:grid-cols-2">
                  <div>
                    <h4 className="mb-2 text-sm font-medium">Most played songs ({rangeLabel})</h4>
                    <ol className="space-y-1.5 text-sm">
                      {stats.top_tracks.map((t, i) => (
                        <li key={t.track_id || `${t.name}-${t.artist}-${i}`} className="flex items-baseline gap-2">
                          <span className="w-5 text-right text-xs text-muted-foreground tabular-nums">{i + 1}</span>
                          <span className="min-w-0 flex-1 truncate">
                            {t.track_id ? (
                              <a
                                className="hover:underline"
                                href={`https://open.spotify.com/track/${t.track_id}`}
                                target="_blank"
                                rel="noreferrer"
                              >
                                {t.name}
                              </a>
                            ) : (
                              t.name
                            )}
                            <span className="text-muted-foreground"> · {t.artist}</span>
                          </span>
                          <span className="text-xs text-muted-foreground tabular-nums">
                            {formatMinutes(t.minutes)} · {t.plays}×
                          </span>
                        </li>
                      ))}
                    </ol>
                  </div>
                  <div>
                    <h4 className="mb-2 text-sm font-medium">Most played artists ({rangeLabel})</h4>
                    <ol className="space-y-1.5 text-sm">
                      {stats.top_artists.map((a, i) => (
                        <li key={a.name} className="flex items-baseline gap-2">
                          <span className="w-5 text-right text-xs text-muted-foreground tabular-nums">{i + 1}</span>
                          <span className="min-w-0 flex-1 truncate">{a.name}</span>
                          <span className="text-xs text-muted-foreground tabular-nums">{formatMinutes(a.minutes)}</span>
                        </li>
                      ))}
                    </ol>
                  </div>
                </div>
              </>
            )}

            {stats.minutes_are_estimates ? (
              <p className="text-xs text-muted-foreground">
                Minutes for tracked plays are estimated from song length; Spotify doesn't report skips. Imported history
                uses exact listening time.
              </p>
            ) : null}
            <HistoryImport onDone={load} />
          </>
        ) : null}
      </CardContent>
    </Card>
  );
}
