import { useEffect, useState } from "react";
import { ArrowDown, Search } from "lucide-react";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Skeleton } from "@/components/ui/skeleton";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import {
  fetchPlayTable,
  type PlayTable,
  type PlayTableGroup,
  type PlayTableSort,
} from "@/lib/api";

const GROUPS: { value: PlayTableGroup; label: string }[] = [
  { value: "track", label: "Songs" },
  { value: "artist", label: "Artists" },
  { value: "album", label: "Albums" },
];

const RANGES = [
  { days: 0, label: "All time" },
  { days: 365, label: "1y" },
  { days: 90, label: "90d" },
  { days: 30, label: "30d" },
];

const SORTABLE: { sort: PlayTableSort; label: string; align: "right" | "left" }[] = [
  { sort: "plays", label: "Plays", align: "right" },
  { sort: "minutes", label: "Time", align: "right" },
  { sort: "skip_rate", label: "Skip rate", align: "right" },
  { sort: "first_played", label: "First played", align: "right" },
  { sort: "last_played", label: "Last played", align: "right" },
];

function formatMinutes(minutes: number): string {
  if (minutes < 60) return `${Math.round(minutes)}m`;
  const hours = minutes / 60;
  return hours < 100 ? `${hours.toFixed(1)}h` : `${Math.round(hours).toLocaleString()}h`;
}

function formatDate(iso: string): string {
  return new Date(iso).toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" });
}

function SkipRate({ rate, skips, sample }: { rate: number | null; skips: number | null; sample: number }) {
  if (rate === null) return <span className="text-muted-foreground">—</span>;
  const pct = Math.round(rate * 100);
  return (
    <span className="inline-flex items-center justify-end gap-2" title={`${skips} of ${sample} listens skipped`}>
      <span className="hidden h-1.5 w-12 rounded-full bg-muted sm:inline-block">
        <span className="block h-1.5 rounded-full bg-primary" style={{ width: `${pct}%` }} />
      </span>
      <span className={sample < 5 ? "text-muted-foreground" : undefined}>{pct}%</span>
    </span>
  );
}

export default function PlayCounts() {
  const [group, setGroup] = useState<PlayTableGroup>("track");
  const [sort, setSort] = useState<PlayTableSort>("plays");
  const [days, setDays] = useState(0);
  const [query, setQuery] = useState("");
  const [debouncedQuery, setDebouncedQuery] = useState("");
  const [table, setTable] = useState<PlayTable | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    const timer = window.setTimeout(() => setDebouncedQuery(query.trim()), 300);
    return () => window.clearTimeout(timer);
  }, [query]);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setError(null);
    fetchPlayTable({ group, sort, days, q: debouncedQuery || undefined })
      .then((data) => !cancelled && setTable(data))
      .catch((err) => {
        if (cancelled) return;
        setTable(null); // never show the previous selection's rows under the new controls
        setError(err instanceof Error ? err.message : "Play counts unavailable.");
      })
      .finally(() => !cancelled && setLoading(false));
    return () => {
      cancelled = true;
    };
  }, [group, sort, days, debouncedQuery]);

  const nameHeader = group === "track" ? "Song" : group === "artist" ? "Artist" : "Album";

  return (
    <div className="space-y-5 animate-fade-in">
      <div>
        <h1 className="text-xl font-bold sm:text-2xl">Play counts</h1>
        <p className="text-sm text-muted-foreground">
          Every song, artist and album you have played, from saved plays and imported history. A play is 30 seconds or
          more.
        </p>
      </div>

      <Card>
        <CardHeader className="space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <ToggleGroup type="single" size="sm" value={group} onValueChange={(v) => v && setGroup(v as PlayTableGroup)}>
              {GROUPS.map((g) => (
                <ToggleGroupItem key={g.value} value={g.value} className="px-3 text-xs">
                  {g.label}
                </ToggleGroupItem>
              ))}
            </ToggleGroup>
            <ToggleGroup type="single" size="sm" value={String(days)} onValueChange={(v) => v && setDays(Number(v))}>
              {RANGES.map((r) => (
                <ToggleGroupItem key={r.days} value={String(r.days)} className="px-3 text-xs">
                  {r.label}
                </ToggleGroupItem>
              ))}
            </ToggleGroup>
          </div>
          <div className="relative max-w-sm">
            <Search className="absolute left-2.5 top-2.5 h-4 w-4 text-muted-foreground" />
            <Input
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder={`Search ${GROUPS.find((g) => g.value === group)?.label.toLowerCase()}`}
              className="pl-8"
              aria-label="Search"
            />
          </div>
          <CardTitle className="sr-only">Play counts table</CardTitle>
        </CardHeader>
        <CardContent>
          {error ? <p className="text-sm text-muted-foreground">{error}</p> : null}
          {table && !table.has_skip_data && table.rows.length > 0 ? (
            <p className="mb-3 rounded-md bg-secondary/40 p-3 text-xs text-muted-foreground">
              Skip rates appear after you import Spotify's extended streaming history (Dashboard → Listening Explorer →
              Import history). Saved plays from Spotify don't say whether you skipped.
            </p>
          ) : null}
          {loading && !table ? (
            <div className="space-y-2">
              {Array.from({ length: 8 }, (_, i) => (
                <Skeleton key={i} className="h-8" />
              ))}
            </div>
          ) : table && table.rows.length === 0 ? (
            <p className="py-6 text-center text-sm text-muted-foreground">
              {debouncedQuery ? "No matches." : "No plays in this range yet."}
            </p>
          ) : table ? (
            <div className={`overflow-x-auto ${loading ? "opacity-60" : ""}`}>
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead className="w-10 text-right">#</TableHead>
                    <TableHead>{nameHeader}</TableHead>
                    {SORTABLE.map((col) => (
                      <TableHead key={col.sort} className="whitespace-nowrap text-right">
                        <button
                          className={`inline-flex items-center gap-1 hover:text-foreground ${sort === col.sort ? "text-foreground" : ""}`}
                          onClick={() => setSort(col.sort)}
                          aria-pressed={sort === col.sort}
                        >
                          {col.label}
                          {sort === col.sort ? <ArrowDown className="h-3 w-3" /> : null}
                        </button>
                      </TableHead>
                    ))}
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {table.rows.map((r, i) => (
                    <TableRow key={`${r.track_id || r.name}-${r.artist}-${i}`}>
                      <TableCell className="text-right text-xs tabular-nums text-muted-foreground">{i + 1}</TableCell>
                      <TableCell className="max-w-[18rem]">
                        <div className="truncate font-medium">
                          {r.track_id ? (
                            <a href={`https://open.spotify.com/track/${r.track_id}`} target="_blank" rel="noreferrer" className="hover:underline">
                              {r.name}
                            </a>
                          ) : (
                            r.name
                          )}
                        </div>
                        {r.artist ? <div className="truncate text-xs text-muted-foreground">{r.artist}</div> : null}
                      </TableCell>
                      <TableCell className="text-right tabular-nums">{r.plays.toLocaleString()}</TableCell>
                      <TableCell className="text-right tabular-nums">{formatMinutes(r.minutes)}</TableCell>
                      <TableCell className="text-right tabular-nums">
                        <SkipRate rate={r.skip_rate} skips={r.skips} sample={r.skip_sample} />
                      </TableCell>
                      <TableCell className="whitespace-nowrap text-right text-xs text-muted-foreground">{formatDate(r.first_played)}</TableCell>
                      <TableCell className="whitespace-nowrap text-right text-xs text-muted-foreground">{formatDate(r.last_played)}</TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
              {table.total_items > table.rows.length ? (
                <p className="mt-3 text-center text-xs text-muted-foreground">
                  Showing {table.rows.length.toLocaleString()} of {table.total_items.toLocaleString()}. Search to find the rest.
                </p>
              ) : null}
            </div>
          ) : null}
        </CardContent>
      </Card>
    </div>
  );
}
