import { api } from "./client";

export interface ConferenceStatus {
  conference_name: string;
  paper_count: number;
  last_synced_at: string | null;
  is_syncing: boolean;
}

export interface SyncStarted {
  conference_name: string;
  status: "started" | "already_running";
}

export const conferenceApi = {
  status: (name: string): Promise<ConferenceStatus> =>
    api.get(`/conference/status/${name}`),
  sync: (name: string): Promise<SyncStarted> =>
    api.post(`/conference/sync/${name}`),
};
