// src/types.ts
// ─────────────
// TypeScript interfaces mirroring backend Pydantic schemas.

export interface User {
  id: number;
  email: string;
  name: string | null;
  avatar_url: string | null;
  created_at: string;
}

// ── Job Description (persisted) ───────────────────────────────
export interface JobDescription {
  id: number;
  title: string;
  company: string | null;
  jd_text: string;
  required_skills: string[];
  nice_to_have_skills: string[];
  experience_min: number;
  experience_max: number;
  education_required: string | null;
  employment_type: string | null;
  location: string | null;
  responsibilities: string[];
  benefits: string[];
  salary_range: string | null;
  jd_summary: string | null;
  uploaded_by: number | null;
  created_at: string;
  // Configurable scoring weights (sum to 100) — see matching_service.py
  weight_skills: number;
  weight_experience: number;
  weight_nice_to_have: number;
  weight_education: number;
}

export interface JDWeights {
  weight_skills: number;
  weight_experience: number;
  weight_nice_to_have: number;
  weight_education: number;
}

// ── JD near-duplicate detection ─────────────────────────────────
export interface JDDuplicate {
  id: number;
  title: string;
  company: string | null;
  score: number; // 0-1
  created_at: string | null;
}

export interface JDDuplicateDetail {
  message: string;
  duplicates: JDDuplicate[];
}

// ── Pipeline (all ephemeral) ──────────────────────────────────
export interface WorkHistoryItem {
  title: string | null;
  company: string | null;
  duration: string | null;
  responsibilities: string[];
}

export interface ParsedResume {
  name: string;
  email: string | null;
  phone: string | null;
  current_role: string | null;
  experience_years: number;
  skills: string[];
  education: string | null;
  certifications: string[];
  work_history: WorkHistoryItem[];
  summary: string | null;
}

export interface InterviewQuestion {
  question: string;
  category: "Technical" | "Gap" | "Behavioural" | "Situational";
  difficulty: "Easy" | "Medium" | "Hard";
}

export interface CandidateMatchResult {
  file_name: string;
  drive_file_id: string;
  drive_file_url: string;
  parsed_resume: ParsedResume;
  match_score: number;
  matched_skills: string[];
  missing_skills: string[];
  extra_skills: string[];
  experience_match: "Under-qualified" | "Good fit" | "Over-qualified";
  ai_summary: string;
  improvement_suggestions: string[];
  interview_questions: InterviewQuestion[];
  // Transparency: evidence per matched skill + how the score was tallied
  skill_evidence?: Record<string, string[]>;
  score_breakdown?: ScoreBreakdown | null;
  // Multi-profile: this is the candidate's recommended profile; the rest are alternates
  candidate_id?: number | null;
  profile_id?: number | null;
  profile_role?: string | null;
  alternate_profiles?: AlternateProfile[];
  selection_note?: string | null;
}

export interface ScoreBreakdown {
  skills: number;          skills_max: number;
  experience: number;      experience_max: number;
  nice_to_have: number;    nice_to_have_max: number;
  education: number;       education_max: number;
  relevance_bonus: number;
}

export interface AlternateProfile {
  profile_id: number;
  file_name: string;
  drive_file_id: string;
  profile_role: string | null;
  match_score: number;
  matched_count: number;
}

export interface PipelineStats {
  total_files_found: number;
  total_parsed: number;
  total_above_threshold: number;
  processing_time_secs: number;
  total_candidates?: number;
}

export type Stream = "Salesforce" | "Digital" | "QA";
export const ALL_STREAMS: Stream[] = ["Salesforce", "Digital", "QA"];

export interface PipelineRequest {
  jd_id: number;
  drive_folder_id?: string;
  top_n?: number;
  min_score?: number;
  streams?: Stream[]; // filter candidates by stream(s); empty = all
}

export interface PipelineResponse {
  jd: JobDescription;
  top_candidates: CandidateMatchResult[];
  executive_summary: string;
  stats: PipelineStats;
  errors: string[];
}

// ── Indexing (CandidateProfile) ───────────────────────────────
export interface CandidateProfileOut {
  id: number;
  source_file_id: string;
  file_name: string;
  candidate_name: string | null;
  current_role: string | null;
  experience_years: number;
  skills: string[];
  stream: Stream | null;
  indexed_at: string | null;
}

export interface IndexingRequest {
  streams?: Stream[]; // streams to index from Drive; empty = local only
}

export interface IndexingResult {
  total: number;
  indexed: number;
  skipped: number;
  updated: number;
  errors: string[];
  cancelled: boolean;
}

// ── Live indexing progress (GET /indexing/progress) ──────────────
export interface IndexingProgressItem {
  file_name: string;
  candidate_name: string | null;
  role?: string | null;
  stream: string | null;
  status: "indexed" | "updated" | "failed";
  error?: string;
  at: string;
}

export interface IndexingProgress {
  running: boolean;
  kind: "manual" | "reindex" | "auto" | "retry" | null;
  total: number;
  done: number;
  current: string | null;
  items: IndexingProgressItem[];
}

// ── Background auto-indexing (GET /indexing/auto-status) ─────────
export interface AutoIndexStatus {
  enabled: boolean;
  interval_hours: number;
  streams: string[];
  has_drive_access: boolean;
  running: boolean;
  last_run_at: string | null;
  next_run_at: string | null;
  last_result: {
    started_at: string;
    finished_at?: string;
    streams: string[];
    indexed: number;
    updated: number;
    skipped: number;
    errors: string[];
  } | null;
}

export interface IndexingStatusOut {
  total_indexed: number;
  profiles: CandidateProfileOut[];
}

export interface ResumeFileOut {
  filename: string;
  file_size_kb: number;
  uploaded_at: string;
  is_indexed: boolean;
  candidate_name: string | null;
}

export interface ResumesListOut {
  total_files: number;
  indexed_count: number;
  pending_count: number;
  files: ResumeFileOut[];
}

// ── Failed parses (indexing retry queue) ────────────────────────
export interface FailedParseOut {
  source_file_id: string;
  file_name: string;
  stream: Stream | null;
  error: string;
  attempts: number;
  failed_at: string | null;
}

export interface FailedParsesListOut {
  total: number;
  failed: FailedParseOut[];
}

// ── Email Report ──────────────────────────────────────────────
export interface SendReportRequest {
  to_email: string;
  candidate_name: string;
  jd_title: string;
  match_score: number;
  matched_skills: string[];
  missing_skills: string[];
  improvement_suggestions: string[];
  interview_date: string; // "YYYY-MM-DD"
  custom_message?: string;
}

export interface SendReportResponse {
  message: string;
  message_id: string;
}

// ── Interview Scheduling ──────────────────────────────────────
export interface Interviewer {
  name: string;
  email: string;
  available_from: string; // "09:00"
  available_to: string; // "17:00"
}

export interface ScheduleInterviewRequest {
  candidate_name: string;
  candidate_email: string | null;
  interviewer_email: string;
  jd_title: string;
  resume_url: string;
  ai_summary: string;
  start_datetime: string; // ISO 8601
  end_datetime: string; // ISO 8601
  timezone?: string;
}

export interface ScheduleInterviewResponse {
  event_id: string;
  event_link: string;
  message: string;
}
