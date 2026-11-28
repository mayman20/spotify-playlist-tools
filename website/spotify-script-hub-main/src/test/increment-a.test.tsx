import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import PlayCounts from "@/pages/PlayCounts";
import { TopMovement } from "@/components/TopMovement";

const { api } = vi.hoisted(() => ({
  api: { fetchPlayTable: vi.fn(), fetchTopHistory: vi.fn() },
}));
vi.mock("@/lib/api", () => api);

const tableRow = (name: string, plays: number, skipRate: number | null) => ({
  name,
  artist: "Artist",
  album: "LP",
  track_id: null,
  plays,
  minutes: plays * 3,
  skips: skipRate === null ? null : Math.round(skipRate * 10),
  skip_rate: skipRate,
  skip_sample: skipRate === null ? 0 : 10,
  first_played: "2025-01-02T10:00:00+00:00",
  last_played: "2026-11-27T10:00:00+00:00",
});

describe("Play counts page", () => {
  beforeEach(() => api.fetchPlayTable.mockReset());

  it("shows counts, explains missing skip data, and re-sorts by column", async () => {
    api.fetchPlayTable.mockResolvedValue({
      group: "track", sort: "plays", total_items: 2, has_skip_data: false,
      rows: [tableRow("Song A", 12, null), tableRow("Song B", 3, null)],
    });
    render(<PlayCounts />);
    expect(await screen.findByText("Song A")).toBeInTheDocument();
    expect(screen.getByText(/Skip rates appear after you import/)).toBeInTheDocument();
    expect(api.fetchPlayTable).toHaveBeenCalledWith({ group: "track", sort: "plays", days: 0, q: undefined });

    fireEvent.click(screen.getByRole("button", { name: /Skip rate/ }));
    await waitFor(() => expect(api.fetchPlayTable).toHaveBeenLastCalledWith(expect.objectContaining({ sort: "skip_rate" })));
  });

  it("renders skip rates when imported history exists", async () => {
    api.fetchPlayTable.mockResolvedValue({
      group: "track", sort: "plays", total_items: 1, has_skip_data: true, rows: [tableRow("Song A", 12, 0.25)],
    });
    render(<PlayCounts />);
    expect(await screen.findByText("25%")).toBeInTheDocument();
    expect(screen.queryByText(/Skip rates appear after you import/)).toBeNull();
  });
});

const item = (id: string, rank: number, change: number | null, isNew = false) => ({
  id, name: `Name ${id}`, subtitle: null, image_url: null, rank, previous_rank: change === null ? null : rank + change, change, is_new: isNew,
});

describe("Top list movement", () => {
  beforeEach(() => api.fetchTopHistory.mockReset());

  it("explains that tracking has just started", async () => {
    api.fetchTopHistory.mockResolvedValue({ entity: "artists", time_range: "short_term", dates: [], compared_to: null, series: [], movement: [] });
    render(<TopMovement />);
    expect(await screen.findByText(/first snapshot is saved by the next hourly run/)).toBeInTheDocument();
  });

  it("shows rank changes and new entries", async () => {
    api.fetchTopHistory.mockResolvedValue({
      entity: "artists", time_range: "short_term", dates: ["2026-11-21", "2026-11-28"], compared_to: "2026-11-21",
      series: [], movement: [item("a", 1, 2), item("b", 2, -1), item("c", 3, null, true)],
    });
    render(<TopMovement />);
    expect(await screen.findByText("Name a")).toBeInTheDocument();
    expect(screen.getByText("NEW")).toBeInTheDocument();
    expect(screen.getByText(/Change since/)).toBeInTheDocument();
  });
});
