import { useEffect, useState } from "react";
import { Card, CardContent, CardHeader, CardTitle, CardDescription } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { Separator } from "@/components/ui/separator";
import { toast } from "@/components/ui/use-toast";
import { clearLocalRuns } from "@/lib/run-history";
import { Database, Download, LogOut, Shield, Info, Trash2 } from "lucide-react";
import { Input } from "@/components/ui/input";
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
  AlertDialogTrigger,
} from "@/components/ui/alert-dialog";
import {
  clearSessionToken,
  deleteMyData,
  downloadMyData,
  fetchApiUsage,
  fetchMe,
  getApiBaseUrl,
  getSessionToken,
  getSpotifyLoginUrl,
  logoutSession,
  type ApiUsage,
} from "@/lib/api";

type MeResponse = { spotify_user_id: string; display_name: string };

export default function Settings() {
  const [profile, setProfile] = useState<MeResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [disconnecting, setDisconnecting] = useState(false);
  const [exporting, setExporting] = useState(false);
  const [deleteText, setDeleteText] = useState("");
  const [usage, setUsage] = useState<ApiUsage | null>(null);
  const apiBase = getApiBaseUrl();
  const loginUrl = getSpotifyLoginUrl();

  useEffect(() => {
    const token = getSessionToken();
    if (!token || !apiBase) {
      return;
    }
    setLoading(true);
    fetchMe()
      .then((data) => setProfile(data))
      .catch(() => setProfile(null))
      .finally(() => setLoading(false));
    fetchApiUsage()
      .then(setUsage)
      .catch(() => setUsage(null));
  }, [apiBase]);

  const exportData = async () => {
    setExporting(true);
    try {
      await downloadMyData();
    } catch (error) {
      toast({ title: "Export failed", description: error instanceof Error ? error.message : "Try again.", variant: "destructive" });
    } finally {
      setExporting(false);
    }
  };

  const deleteData = async () => {
    try {
      const result = await deleteMyData();
      clearSessionToken();
      clearLocalRuns();
      setProfile(null);
      toast({
        title: "Your data was deleted",
        description: `Removed ${result.plays_deleted.toLocaleString()} plays and ${result.snapshots_deleted.toLocaleString()} top-list snapshots, and signed you out.`,
      });
    } catch (error) {
      toast({ title: "Delete failed", description: error instanceof Error ? error.message : "Try again.", variant: "destructive" });
    } finally {
      setDeleteText("");
    }
  };

  const disconnect = async () => {
    if (!getSessionToken()) {
      toast({ title: "Not connected", description: "This browser has no Spotify session to disconnect." });
      return;
    }
    setDisconnecting(true);
    try {
      await logoutSession();
      clearSessionToken();
      setProfile(null);
      toast({
        title: "Disconnected",
        description: "Server authorization revoked and this browser session cleared. Hourly play tracking stops until you sign in again.",
      });
    } catch (error) {
      const message = error instanceof Error ? error.message : "The server could not revoke this session.";
      toast({
        title: "Disconnect failed",
        description: `${message} This browser still holds its session until the server confirms logout.`,
        variant: "destructive",
      });
    } finally {
      setDisconnecting(false);
    }
  };

  return (
    <div className="space-y-6 max-w-2xl animate-fade-in">
      <div>
        <h1 className="text-2xl font-bold">Settings</h1>
        <p className="text-muted-foreground">Manage your Spotify connection and preferences.</p>
      </div>

      <Card>
        <CardHeader>
          <CardTitle className="text-base flex items-center gap-2">
            <Shield className="h-4 w-4" /> Spotify Connection
          </CardTitle>
          <CardDescription>
            {profile ? `Connected as ${profile.display_name}` : "Connect your Spotify account to run scripts."}
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          <div className="flex items-center justify-between">
            <div>
              <p className="text-sm font-medium">Connection Status</p>
              <p className="text-xs text-muted-foreground font-mono">
                {apiBase ? apiBase : "Missing VITE_API_BASE_URL"}
              </p>
            </div>
            <Badge variant="outline" className="text-primary border-primary/30">
              {loading ? "Checking..." : profile ? "Connected" : "Not Connected"}
            </Badge>
          </div>

          {profile && (
            <div className="text-sm text-muted-foreground">
              User ID: <span className="font-mono">{profile.spotify_user_id}</span>
            </div>
          )}

          <Separator />

          <div className="flex gap-2">
            {apiBase ? (
              <Button asChild>
                <a href={loginUrl}>Login with Spotify</a>
              </Button>
            ) : (
              <Button disabled>Login with Spotify</Button>
            )}
            <Button variant="destructive" onClick={disconnect} disabled={disconnecting}>
              <LogOut className="h-4 w-4 mr-2" /> {disconnecting ? "Disconnecting..." : "Disconnect"}
            </Button>
          </div>
          {!apiBase && (
            <p className="text-xs text-destructive">
              Set `VITE_API_BASE_URL` in frontend build environment to your Render backend URL.
            </p>
          )}
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle className="text-base flex items-center gap-2">
            <Database className="h-4 w-4" /> Your data
          </CardTitle>
          <CardDescription>
            The site stores your plays (saved hourly and from imports), daily top-list snapshots, an index of your Liked
            Songs and your Spotify sign-in.
          </CardDescription>
        </CardHeader>
        <CardContent className="flex flex-wrap gap-2">
          <Button variant="outline" onClick={exportData} disabled={!profile || exporting}>
            <Download className="mr-2 h-4 w-4" /> {exporting ? "Preparing..." : "Download my data"}
          </Button>
          <AlertDialog onOpenChange={(open) => !open && setDeleteText("")}>
            <AlertDialogTrigger asChild>
              <Button variant="destructive" disabled={!profile}>
                <Trash2 className="mr-2 h-4 w-4" /> Delete my data
              </Button>
            </AlertDialogTrigger>
            <AlertDialogContent>
              <AlertDialogHeader>
                <AlertDialogTitle>Delete everything the site stores about you?</AlertDialogTitle>
                <AlertDialogDescription>
                  This permanently deletes your saved plays, imported history, top-list snapshots and Liked Songs index,
                  and signs you out.
                  Your Spotify account and playlists are not touched. Download your data first if you want a copy. Type
                  DELETE to confirm.
                </AlertDialogDescription>
              </AlertDialogHeader>
              <Input value={deleteText} onChange={(e) => setDeleteText(e.target.value)} placeholder="DELETE" aria-label="Type DELETE to confirm" />
              <AlertDialogFooter>
                <AlertDialogCancel>Cancel</AlertDialogCancel>
                <AlertDialogAction onClick={deleteData} disabled={deleteText !== "DELETE"}>
                  Delete permanently
                </AlertDialogAction>
              </AlertDialogFooter>
            </AlertDialogContent>
          </AlertDialog>
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle className="text-base flex items-center gap-2">
            <Info className="h-4 w-4" /> About
          </CardTitle>
        </CardHeader>
        <CardContent className="space-y-2 text-sm text-muted-foreground">
          <div className="flex justify-between">
            <span>Build</span>
            <span className="font-mono">{__APP_BUILD__}</span>
          </div>
          <div className="flex justify-between gap-4">
            <span>Backend</span>
            <span className="truncate font-mono">{apiBase ? new URL(apiBase).host : "not configured"}</span>
          </div>
          {usage ? (
            <div className="flex justify-between gap-4">
              <span>Spotify API calls today</span>
              <span className="font-mono">
                {usage.calls.toLocaleString()}
                {usage.rate_limited ? ` · ${usage.rate_limited} rate-limited` : ""}
                {usage.blocked_until ? " · paused" : ""}
              </span>
            </div>
          ) : null}
        </CardContent>
      </Card>
    </div>
  );
}
