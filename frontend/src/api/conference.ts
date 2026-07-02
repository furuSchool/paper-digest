import { api } from "./client";

export interface ConferenceStatus {
  conference_name: string;
  paper_count: number;
  last_synced_at: string | null;
}

export interface SyncResult {
  conference_name: string;
  synced_count: number;
}

export const conferenceApi = {
  status: (name: string): Promise<ConferenceStatus> =>
    api.get(`/conference/status/${name}`),
  sync: (name: string): Promise<SyncResult> =>
    api.post(`/conference/sync/${name}`),
};
