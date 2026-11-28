import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import LikedSongs from "@/pages/LikedSongs";

const { api, toast } = vi.hoisted(() => ({
  api: { fetchLikedTimeline: vi.fn(), refreshLikedIndex: vi.fn(), downloadLikedBackup: vi.fn() },
  toast: vi.fn(),
}));
vi.mock("@/lib/api", () => api);
vi.mock("@/components/ui/use-toast", () => ({ toast }));

const track = (id: string, extra = {}) => ({
  track_id: id, name: `Song ${id}`, artist: "Artist", album: "LP", release_date: "2020-01-01",
  added_at: "2024-11-28T10:00:00+00:00", removed_at: null, image_url: null, ...extra,
});

const timeline = (total: number) => ({
  total,
  added_30d: 4,
  removed_30d: 1,
  median_release_year: 2015,
  library_age_years: 11,
  growth: [{ month: "2026-10", added: 3, total: total - 4 }, { month: "2026-11", added: 4, total }],
  decades: [{ decade: "2010s", count: 7 }],
  save_lag: { buckets: [{ label: "Release week", count: 2 }], median_days: 400, within_month_share: 0.25, sample: 7 },
  time_capsules: [{ ...track("cap"), years_ago: 2 }],
  top_artists: [{ name: "Artist", count: 7 }],
  oldest_release: null,
  first_liked: track("first"),
  recently_removed: [track("gone", { removed_at: "2026-11-27T10:00:00+00:00" })],
  ledger: { indexed: total, spotify_total: total, count_matches: true, unavailable: 0, last_refresh: "2026-11-28T15:00:00+00:00", set_verified_at: "2026-11-28T15:00:00+00:00" },
});

describe("Liked Songs page", () => {
  it("explains songs Spotify counts but no longer returns", async () => {
    api.fetchLikedTimeline.mockResolvedValue({
      ...timeline(3314),
      ledger: { indexed: 3314, spotify_total: 3319, count_matches: false, unavailable: 5, last_refresh: "2026-11-28T19:04:00+00:00", set_verified_at: "2026-11-28T19:04:00+00:00" },
    });
    render(<LikedSongs />);
    expect(await screen.findByText(/Spotify also counts 5 songs it no longer returns/)).toBeInTheDocument();
  });

  it("shows unlike history for a scanned library that is now empty", async () => {
    api.fetchLikedTimeline.mockResolvedValue({ ...timeline(0), time_capsules: [], top_artists: [] });
    render(<LikedSongs />);
    expect(await screen.findByText(/No liked songs right now/)).toBeInTheDocument();
    expect(screen.getByText("Song gone")).toBeInTheDocument();
    expect(screen.queryByText(/haven't been indexed yet/)).toBeNull();
  });

  beforeEach(() => {
    api.fetchLikedTimeline.mockReset();
    api.refreshLikedIndex.mockReset();
    toast.mockClear();
  });

  it("shows library stats, capsules, unlikes and a verified backup", async () => {
    api.fetchLikedTimeline.mockResolvedValue(timeline(7));
    render(<LikedSongs />);
    expect(await screen.findByText("2015")).toBeInTheDocument();
    expect(screen.getByText("25%")).toBeInTheDocument();
    expect(screen.getByText("Song cap")).toBeInTheDocument();
    expect(screen.getByText("Song gone")).toBeInTheDocument();
    expect(screen.getByText(/matches Spotify's count/)).toBeInTheDocument();
  });

  it("explains an unscanned index and refreshes on request", async () => {
    const unscanned = { ...timeline(0), ledger: { indexed: 0, spotify_total: null, count_matches: false, unavailable: 0, last_refresh: null, set_verified_at: null } };
    api.fetchLikedTimeline.mockResolvedValueOnce(unscanned).mockResolvedValueOnce(timeline(7));
    api.refreshLikedIndex.mockResolvedValue({ kind: "full", indexed: 7, added: 7, removed: 0 });
    render(<LikedSongs />);
    expect(await screen.findByText(/haven't been indexed yet/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Refresh now/ }));
    await waitFor(() => expect(api.refreshLikedIndex).toHaveBeenCalledOnce());
    expect(await screen.findByText("2015")).toBeInTheDocument();
    expect(toast).toHaveBeenCalledWith(expect.objectContaining({ title: "Full scan complete" }));
  });
});
