export interface ReviewEpoch {
  index: number;
  onset_s: number;
  duration_s: number;
  part_session_id: string;
  stage: string;
  confidence: number | null;
  uncertain: boolean;
  gap_seconds: number;
  review_needed: boolean;
}
export interface EpochReview {
  night_id: string;
  epoch_index: number;
  epoch_count: number;
  channel: string;
  status: string;
  epoch: ReviewEpoch;
  flagged_indices: number[];
  scorer: {id: string | null; version: string | null; eeg_derivation: string | null; eog_derivation: string | null; reference: string | null};
  waveform: {status: string; reason?: string; samples?: number[]; times?: number[]; units?: string; onset?: number; duration?: number; part_session_id?: string; spans_capture_gap?: boolean};
}
export interface ReviewNote {
  revision: number;
  epoch_index: number;
  text: string;
  author: string;
  updated_at: string;
}
export interface ReviewNotes { revision: number; entries: ReviewNote[] }
