import { useEffect, useState } from "react";
import { Line, LineChart, ResponsiveContainer, YAxis } from "recharts";
import { ArrowDownRight, ArrowUpRight, Minus } from "lucide-react";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import { fetchTopHistory, type TimeRange, type TopHistory } from "@/lib/api";

const WINDOWS: { value: TimeRange; label: string }[] = [
  { value: "short_term", label: "4W" },
  { value: "medium_term", label: "6M" },
  { value: "long_term", label: "1Y" },
];

function Change({ change, isNew }: { change: number | null; isNew: boolean }) {
  if (isNew) return <span className="rounded border border-primary/60 px-1.5 text-[10px] font-medium text-primary">NEW</span>;
  if (change === null || change === 0) return <Minus className="h-3.5 w-3.5 text-muted-foreground" aria-label="No change" />;
  const up = change > 0;
  const Icon = up ? ArrowUpRight : ArrowDownRight;
  return (
    <span className={`inline-flex items-center text-xs tabular-nums ${up ? "text-primary" : "text-muted-foreground"}`}>
      <Icon className="h-3.5 w-3.5" />
      {Math.abs(change)}
    </span>
  );
}

/** One item's rank over time; higher on the chart = better rank. */
function RankSparkline({ ranks }: { ranks: (number | null)[] }) {
  const data = ranks.map((rank, i) => ({ i, rank }));
  return (
    <div className="h-6 w-20" aria-hidden="true">
      <ResponsiveContainer width="100%" height="100%">
        <LineChart data={data} margin={{ top: 2, right: 2, bottom: 2, left: 2 }}>
          {/* Each item on its own scale so a move of a few places is visible. */}
          <YAxis hide reversed domain={["dataMin - 1", "dataMax + 1"]} />
          <Line type="monotone" dataKey="rank" stroke="hsl(var(--primary))" strokeWidth={2} dot={false} isAnimationActive={false} />
        </LineChart>
      </ResponsiveContainer>
    </div>
  );
}

export function TopMovement() {
  const [entity, setEntity] = useState<"artists" | "tracks">("artists");
  const [range, setRange] = useState<TimeRange>("short_term");
  const [history, setHistory] = useState<TopHistory | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setError(null);
    fetchTopHistory(entity, range)
      .then((data) => !cancelled && setHistory(data))
      .catch((err) => {
        if (cancelled) return;
        setHistory(null);
        setError(err instanceof Error ? err.message : "Top list history unavailable.");
      })
      .finally(() => !cancelled && setLoading(false));
    return () => {
      cancelled = true;
    };
  }, [entity, range]);

  const days = history?.dates.length ?? 0;
  const ranksById = new Map(history?.series.map((s) => [s.id, s.ranks]) ?? []);

  return (
    <Card>
      <CardHeader className="flex flex-row flex-wrap items-start justify-between gap-3 space-y-0">
        <div>
          <CardTitle className="text-base">Top list movement</CardTitle>
          <p className="mt-1 text-xs text-muted-foreground">
            {days >= 2 && history?.compared_to
              ? `Spotify's top lists, saved daily. Change since ${new Date(history.compared_to + "T12:00:00").toLocaleDateString(undefined, { month: "short", day: "numeric" })}.`
              : "Spotify keeps no history of your top lists, so the site saves them every day."}
          </p>
        </div>
        <div className="flex flex-wrap gap-2">
          <ToggleGroup type="single" size="sm" value={entity} onValueChange={(v) => v && setEntity(v as "artists" | "tracks")}>
            <ToggleGroupItem value="artists" className="px-3 text-xs">Artists</ToggleGroupItem>
            <ToggleGroupItem value="tracks" className="px-3 text-xs">Songs</ToggleGroupItem>
          </ToggleGroup>
          <ToggleGroup type="single" size="sm" value={range} onValueChange={(v) => v && setRange(v as TimeRange)}>
            {WINDOWS.map((w) => (
              <ToggleGroupItem key={w.value} value={w.value} className="px-3 text-xs">
                {w.label}
              </ToggleGroupItem>
            ))}
          </ToggleGroup>
        </div>
      </CardHeader>
      <CardContent>
        {error ? <p className="text-sm text-muted-foreground">{error}</p> : null}
        {loading && !history ? (
          <div className="space-y-2">
            {Array.from({ length: 5 }, (_, i) => (
              <Skeleton key={i} className="h-9" />
            ))}
          </div>
        ) : history && days === 0 ? (
          <p className="text-sm text-muted-foreground">The first snapshot is saved by the next hourly run. Check back tomorrow for movement.</p>
        ) : history ? (
          <>
            {days === 1 ? (
              <p className="mb-3 text-xs text-muted-foreground">First snapshot saved. Movement shows up after a second day.</p>
            ) : null}
            <ol className="space-y-1.5">
              {history.movement.slice(0, 10).map((item) => (
                <li key={item.id} className="flex items-center gap-3">
                  <span className="w-5 text-right text-xs tabular-nums text-muted-foreground">{item.rank}</span>
                  {item.image_url ? (
                    <img src={item.image_url} alt="" className="h-8 w-8 shrink-0 rounded object-cover" loading="lazy" />
                  ) : (
                    <div className="h-8 w-8 shrink-0 rounded bg-muted" />
                  )}
                  <div className="min-w-0 flex-1">
                    <div className="truncate text-sm">{item.name}</div>
                    {item.subtitle ? <div className="truncate text-xs text-muted-foreground">{item.subtitle}</div> : null}
                  </div>
                  {days >= 3 && ranksById.get(item.id) ? <RankSparkline ranks={ranksById.get(item.id)!} /> : null}
                  <div className="w-10 text-right">
                    <Change change={item.change} isNew={item.is_new} />
                  </div>
                </li>
              ))}
            </ol>
          </>
        ) : null}
      </CardContent>
    </Card>
  );
}
