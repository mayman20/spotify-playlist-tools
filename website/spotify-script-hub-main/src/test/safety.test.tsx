import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import Library from "@/pages/Library";
import { StatusBanners } from "@/components/StatusBanners";

const { api, toast } = vi.hoisted(() => ({
  api: {
    fetchPlaylistFreshness: vi.fn(),
    runArchiveStale: vi.fn(),
    getSpotifyLoginUrl: vi.fn(() => "https://backend.example/auth/login"),
  },
  toast: vi.fn(),
}));

vi.mock("@/lib/api", () => api);
vi.mock("@/components/ui/use-toast", () => ({ toast }));

const playlist = (id: string, name: string, score: number, isAutomation = false) => ({
  id,
  name,
  description: "",
  track_count: 10,
  last_added_at: null,
  days_since_activity: 400,
  freshness_score: score,
  image_url: null,
  spotify_url: `https://open.spotify.com/playlist/${id}`,
  is_vaulted_tagged: false,
  is_liked_tagged: false,
  is_automation: isAutomation,
});

describe("Archive stale playlists", () => {
  beforeEach(() => {
    api.fetchPlaylistFreshness.mockResolvedValue({
      ok: true,
      data: { playlists: [playlist("v", "_vaulted", 0, true), playlist("o", "Old Road Trip", 5)], scoring: {} },
    });
    api.runArchiveStale.mockReset();
    toast.mockClear();
  });

  it("previews the exact list, protects automation playlists, and renames only after confirming", async () => {
    api.runArchiveStale.mockResolvedValueOnce({
      ok: true,
      script: "archive_stale_playlists",
      result: {
        dry_run: true, threshold: 30, prefix: "[Archive]", archived_count: 0, archived: [],
        would_archive: [{ id: "o", old_name: "Old Road Trip", new_name: "[Archive] Old Road Trip", freshness_score: 5 }],
        protected: ["_vaulted"],
      },
    });
    render(<Library />);

    // The automation playlist is excluded from the count shown on the button.
    fireEvent.click(await screen.findByRole("button", { name: "Review 1 playlist to archive" }));
    await waitFor(() => expect(api.runArchiveStale).toHaveBeenCalledWith(30, "[Archive]", true));
    expect(await screen.findByText("Rename 1 playlist?")).toBeInTheDocument();
    expect(screen.getByText(/Protected automation playlists/)).toHaveTextContent("_vaulted");

    api.runArchiveStale.mockResolvedValueOnce({
      ok: true, script: "archive_stale_playlists",
      result: { dry_run: false, threshold: 30, prefix: "[Archive]", archived_count: 1, archived: [], would_archive: [], protected: [] },
    });
    fireEvent.click(screen.getByRole("button", { name: "Rename playlists" }));
    await waitFor(() => expect(api.runArchiveStale).toHaveBeenLastCalledWith(30, "[Archive]"));
    expect(api.runArchiveStale).toHaveBeenCalledTimes(2);
  });

  it("cancelling the preview renames nothing", async () => {
    api.runArchiveStale.mockResolvedValueOnce({
      ok: true, script: "archive_stale_playlists",
      result: {
        dry_run: true, threshold: 30, prefix: "[Archive]", archived_count: 0, archived: [],
        would_archive: [{ id: "o", old_name: "Old Road Trip", new_name: "[Archive] Old Road Trip", freshness_score: 5 }],
        protected: [],
      },
    });
    render(<Library />);
    fireEvent.click(await screen.findByRole("button", { name: "Review 1 playlist to archive" }));
    fireEvent.click(await screen.findByRole("button", { name: "Cancel" }));
    expect(api.runArchiveStale).toHaveBeenCalledTimes(1);
  });
});

describe("Status banners", () => {
  it("asks to reconnect when Spotify sign-in expired", () => {
    render(<StatusBanners loading={false} needsReconnect reauthBy={null} />);
    expect(screen.getByRole("link", { name: /Reconnect Spotify/ })).toHaveAttribute(
      "href",
      "https://backend.example/auth/login",
    );
  });

  it("explains the cold start only after a few seconds of loading", () => {
    vi.useFakeTimers();
    render(<StatusBanners loading needsReconnect={false} reauthBy={null} />);
    expect(screen.queryByText(/Waking up the server/)).toBeNull();
    act(() => {
      vi.advanceTimersByTime(3100);
    });
    expect(screen.getByText(/Waking up the server/)).toBeInTheDocument();
    vi.useRealTimers();
  });

  it("warns two weeks before Spotify's six-month sign-in limit", () => {
    const soon = new Date(Date.now() + 5 * 86_400_000).toISOString();
    render(<StatusBanners loading={false} needsReconnect={false} reauthBy={soon} />);
    expect(screen.getByText(/fresh sign-in every 6 months/)).toBeInTheDocument();
    const later = new Date(Date.now() + 90 * 86_400_000).toISOString();
    const { container } = render(<StatusBanners loading={false} needsReconnect={false} reauthBy={later} />);
    expect(container).toBeEmptyDOMElement();
  });
});
