"""Anti-Bloat Memo & Daily Journal service built directly on `RawNote` (`note_kind='memo'|'journal'`).

Reuses `RawNote` + `MediaAttachmentService` + `IngestService` + `DreamService` without creating
isolated note/diary tables, supporting:
- Pinned Masonry/List Memos with `#tag` filtering, Markdown + Image OCR, and optional silent memory extraction
- One-page-per-Beijing-day Mood Journal with 1-click "AI 今日小结" (summarizing completed tasks & focus time)
"""

from __future__ import annotations

from collections import Counter
from datetime import date, timedelta
import hashlib
import hmac
import json
import re
import secrets
from typing import Any

from trace_memory.config import TraceMemoryConfig
from trace_memory.domain.notes import (
    BEIJING_TZ,
    RawNote,
    beijing_now,
    beijing_now_iso,
    beijing_today_date,
    new_id,
    to_beijing,
)
from trace_memory.domain.memories import parse_iso_datetime
from trace_memory.domain.proposals import NotFoundError, ValidationError
from trace_memory.storage.vector_store import NOTES_COLLECTION
from trace_memory.llm.openai_compat import _post_json_with_retry
from trace_memory.services.dream_service import DreamService
from trace_memory.services.guard_service import RateLimitAndQuotaService
from trace_memory.services.ingest_queue import IngestJobRepository, IngestWorkerPool
from trace_memory.services.ingest_service import IngestService
from trace_memory.services.lunar_calendar import solar_to_lunar
from trace_memory.services.media_service import MediaAttachmentService
from trace_memory.services.sync_and_scheduler import SpaceSyncTracker
from trace_memory.services.task_matrix_service import TaskMatrixService
from trace_memory.storage.database import Database
from trace_memory.storage.repositories import NoteRepository, _row_to_note


MOOD_CATALOG: tuple[dict[str, str], ...] = (
    {"id": "joy", "icon": "😊", "label": "愉悦", "color": "#f59e0b", "group": "positive"},
    {"id": "focused", "icon": "🔥", "label": "充实", "color": "#ef4444", "group": "positive"},
    {"id": "celebrate", "icon": "🎉", "label": "惊喜", "color": "#ec4899", "group": "positive"},
    {"id": "grateful", "icon": "💖", "label": "感恩", "color": "#f43f5e", "group": "positive"},
    {"id": "calm", "icon": "🌿", "label": "平静", "color": "#10b981", "group": "neutral"},
    {"id": "thinking", "icon": "🤔", "label": "思考", "color": "#6366f1", "group": "neutral"},
    {"id": "meh", "icon": "😶", "label": "麻木", "color": "#94a3b8", "group": "neutral"},
    {"id": "tired", "icon": "😴", "label": "疲惫", "color": "#64748b", "group": "neutral"},
    {"id": "sad", "icon": "😔", "label": "难过", "color": "#3b82f6", "group": "negative"},
    {"id": "anxious", "icon": "😰", "label": "焦虑", "color": "#8b5cf6", "group": "negative"},
    {"id": "angry", "icon": "😠", "label": "烦躁", "color": "#dc2626", "group": "negative"},
    {"id": "low", "icon": "🌧️", "label": "低落", "color": "#475569", "group": "negative"},
)
MOOD_BY_ID: dict[str, dict[str, str]] = {m["id"]: m for m in MOOD_CATALOG}
WEEKDAY_CN = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")

_HASHTAG_RE = re.compile(r"(?:^|\s)#([\w\u4e00-\u9fff-]{1,24})")


def extract_combined_tags(content: str, explicit_tags: list[str] | tuple[str, ...] | str | None = None) -> tuple[str, ...]:
    items: list[str] = []
    if isinstance(explicit_tags, str):
        for piece in re.split(r"[,，\s]+", explicit_tags):
            clean = piece.strip().lstrip("#")[:24]
            if clean:
                items.append(clean)
    elif isinstance(explicit_tags, (list, tuple)):
        for piece in explicit_tags:
            clean = str(piece).strip().lstrip("#")[:24]
            if clean:
                items.append(clean)

    for match in _HASHTAG_RE.finditer(content or ""):
        tag_txt = match.group(1).strip()[:24]
        if tag_txt:
            items.append(tag_txt)

    return tuple(dict.fromkeys(items))


def _parse_beijing_ymd(raw: str) -> date:
    clean = (raw or "").strip()[:10]
    if clean:
        try:
            return date.fromisoformat(clean)
        except ValueError as exc:
            raise ValidationError(f"日期格式错误（需为 YYYY-MM-DD）：{raw!r}") from exc
    return date.fromisoformat(beijing_today_date())


class MemoAndJournalService:
    """Unified Memo (`note_kind='memo'`) & Daily Journal (`note_kind='journal'`) service."""

    def __init__(
        self,
        *,
        db: Database,
        config: TraceMemoryConfig,
        note_repo: NoteRepository,
        ingest_service: IngestService,
        job_repo: IngestJobRepository,
        ingest_worker: IngestWorkerPool,
        media_service: MediaAttachmentService,
        task_matrix_service: TaskMatrixService,
        dream_service: DreamService | None = None,
        quota_service: RateLimitAndQuotaService | None = None,
        sync_tracker: SpaceSyncTracker | None = None,
    ) -> None:
        self.db = db
        self.config = config
        self.note_repo = note_repo
        self.ingest_service = ingest_service
        self.job_repo = job_repo
        self.ingest_worker = ingest_worker
        self.media_service = media_service
        self.task_matrix_service = task_matrix_service
        self.dream_service = dream_service
        self.quota_service = quota_service
        self.sync_tracker = sync_tracker

    def _enrich_notes(self, space_id: str, notes: list[RawNote]) -> list[dict[str, Any]]:
        if not notes:
            return []
        media_map = self.media_service.list_for_notes(space_id, [n.note_id for n in notes])
        out: list[dict[str, Any]] = []
        for n in notes:
            d = n.to_dict()
            d["media"] = media_map.get(n.note_id, [])
            d["mood_meta"] = MOOD_BY_ID.get(n.mood) if n.mood else None
            if n.journal_date:
                try:
                    jd = date.fromisoformat(n.journal_date[:10])
                    d["lunar_label"] = solar_to_lunar(jd).short_label
                    d["weekday_label"] = WEEKDAY_CN[jd.weekday()]
                except ValueError:
                    d["lunar_label"] = ""
                    d["weekday_label"] = ""
            out.append(d)
        return out

    def _dispatch_note_processing(self, space_id: str, note: RawNote, actor_id: str) -> str:
        """Run async worker queue if running, else process synchronously so tests & CLI stay deterministic."""
        if self.ingest_worker.is_running:
            job = self.job_repo.enqueue(space_id=space_id, note_id=note.note_id, actor_id=actor_id)
            self.ingest_worker.notify()
            return str(job["job_id"])
        self.ingest_service.process_persisted_note(
            space_id=space_id,
            note_id=note.note_id,
            count_note_in_quota=note.extract_memory,
        )
        return ""

    # ------------------------------------------------------------------
    # Memos (`note_kind = 'memo'` + user quick notes)
    # ------------------------------------------------------------------

    def list_memos(
        self,
        *,
        space_id: str,
        q: str = "",
        tag: str = "",
        pinned_only: bool = False,
        limit: int = 80,
        offset: int = 0,
    ) -> dict[str, Any]:
        sp = (space_id or "default").strip() or "default"
        clean_q = (q or "").strip()
        clean_tag = (tag or "").strip().lstrip("#")
        lim = max(1, min(200, int(limit or 80)))
        off = max(0, int(offset or 0))

        # Gather all non-journal, non-apple-note, non-synthetic active notes for tag facets, search & accurate pagination
        all_rows = self.db.query_all(
            """
            SELECT * FROM raw_notes
             WHERE space_id = ? AND is_forgotten = 0
               AND trashed_at = ''
               AND note_kind IN ('memo', 'note')
               AND content NOT LIKE '[Task %'
             ORDER BY pinned DESC, updated_at DESC
            """,
            (sp,),
        )
        all_memo_notes = [_row_to_note(r) for r in all_rows]

        tag_counter: Counter[str] = Counter()
        for n in all_memo_notes:
            for t in n.tags:
                tag_counter[t] += 1

        if clean_q:
            bm25_hits = self.note_repo.search_bm25(sp, clean_q, limit=max(lim * 2, 100))
            hit_ids = {n.note_id for n, _ in bm25_hits}
            q_lower = clean_q.lower()
            candidates = [
                n
                for n in all_memo_notes
                if n.note_id in hit_ids
                or q_lower in n.title.lower()
                or q_lower in n.visible_content().lower()
                or any(q_lower in t.lower() for t in n.tags)
            ]
        else:
            candidates = all_memo_notes

        if clean_tag:
            candidates = [n for n in candidates if clean_tag in n.tags]
        if pinned_only:
            candidates = [n for n in candidates if n.pinned]

        # Ensure pinned first, then newest updated_at descending
        pinned_part = sorted([n for n in candidates if n.pinned], key=lambda x: x.updated_at, reverse=True)
        unpinned_part = sorted([n for n in candidates if not n.pinned], key=lambda x: x.updated_at, reverse=True)
        full_ordered = pinned_part + unpinned_part
        total_cnt = len(full_ordered)
        ordered = full_ordered[off : off + lim]

        return {
            "space_id": sp,
            "memos": self._enrich_notes(sp, ordered),
            "total": total_cnt,
            "limit": lim,
            "offset": off,
            "has_more": (off + len(ordered)) < total_cnt,
            "pinned_count": len(pinned_part),
            # Unfiltered facet counts so filter pills (全部 / 置顶) don't shrink to the filtered subset
            "all_count": len(all_memo_notes),
            "all_pinned_count": sum(1 for n in all_memo_notes if n.pinned),
            "tags_catalog": [{"tag": k, "count": v} for k, v in tag_counter.most_common(30)],
        }

    def save_memo(
        self,
        *,
        space_id: str,
        payload: dict[str, Any],
        actor_id: str = "user",
    ) -> dict[str, Any]:
        sp = (space_id or "default").strip() or "default"
        note_id = str(payload.get("note_id") or "").strip()
        existing = self.note_repo.get(sp, note_id) if note_id else None
        if note_id and existing is None:
            raise NotFoundError(f"便签 {note_id!r} 不存在或已删除")

        title = str(payload.get("title") if "title" in payload else (existing.title if existing else "")).strip()[:200]
        raw_content = str(
            payload.get("content") if "content" in payload else (existing.content if existing else "")
        ).strip()
        media_ids = tuple(str(m).strip() for m in (payload.get("media_ids") or ()) if str(m).strip())

        if not raw_content and not title and not media_ids and existing is None:
            raise ValidationError("便签内容或附图不能为空")
        if not raw_content:
            raw_content = title or "[图片便签]"

        pinned = bool(payload["pinned"]) if "pinned" in payload else (existing.pinned if existing else False)
        extract_mem = (
            bool(payload["extract_memory"])
            if "extract_memory" in payload
            else (existing.extract_memory if existing else False)
        )
        explicit_tags = payload.get("tags") if "tags" in payload else (list(existing.tags) if existing else [])
        merged_tags = extract_combined_tags(raw_content, explicit_tags)
        now_iso = beijing_now_iso()

        if existing is not None:
            content_changed = (raw_content != existing.content) or (title != existing.title)
            updated_note = RawNote(
                note_id=existing.note_id,
                space_id=sp,
                content=raw_content,
                source_type="web",
                actor_id=actor_id,
                revision=existing.revision + (1 if content_changed else 0),
                is_forgotten=False,
                forgotten_spans=existing.forgotten_spans,
                event_time=existing.event_time,
                created_at=existing.created_at,
                updated_at=now_iso,
                note_kind="memo",
                title=title,
                pinned=pinned,
                tags=merged_tags,
                mood=existing.mood,
                journal_date="",
                extract_memory=extract_mem,
            )
            self.note_repo.save(updated_note)
            if media_ids:
                self.media_service.bind_to_note(sp, updated_note.note_id, media_ids)
            job_id = self._dispatch_note_processing(sp, updated_note, actor_id)
            target_note = updated_note
        else:
            new_note = RawNote(
                note_id=new_id("note"),
                space_id=sp,
                content=raw_content,
                source_type="web",
                actor_id=actor_id,
                revision=1,
                event_time=now_iso,
                created_at=now_iso,
                updated_at=now_iso,
                note_kind="memo",
                title=title,
                pinned=pinned,
                tags=merged_tags,
                extract_memory=extract_mem,
            )
            self.note_repo.save(new_note)
            if media_ids:
                self.media_service.bind_to_note(sp, new_note.note_id, media_ids)
            job_id = self._dispatch_note_processing(sp, new_note, actor_id)
            target_note = new_note

        if self.sync_tracker is not None:
            self.sync_tracker.bump(sp, reason="memo_saved")

        enriched = self._enrich_notes(sp, [target_note])[0]
        return {"memo": enriched, "job_id": job_id}

    def toggle_pin(self, *, space_id: str, note_id: str, pinned: bool) -> dict[str, Any]:
        sp = (space_id or "default").strip() or "default"
        existing = self.note_repo.get(sp, note_id)
        if existing is None:
            raise NotFoundError(f"便签 {note_id!r} 不存在")
        updated = RawNote(
            note_id=existing.note_id,
            space_id=sp,
            content=existing.content,
            source_type=existing.source_type,
            actor_id=existing.actor_id,
            revision=existing.revision,
            is_forgotten=existing.is_forgotten,
            forgotten_spans=existing.forgotten_spans,
            event_time=existing.event_time,
            created_at=existing.created_at,
            updated_at=beijing_now_iso(),
            note_kind="memo" if existing.note_kind == "note" else existing.note_kind,
            title=existing.title,
            pinned=bool(pinned),
            tags=existing.tags,
            mood=existing.mood,
            journal_date=existing.journal_date,
            extract_memory=existing.extract_memory,
        )
        self.note_repo.save(updated)
        if self.sync_tracker is not None:
            self.sync_tracker.bump(sp, reason="memo_pin_toggled")
        return self._enrich_notes(sp, [updated])[0]

    # ------------------------------------------------------------------
    # Daily Journal (`note_kind = 'journal'`, One-Page-Per-Day in Beijing Time)
    # ------------------------------------------------------------------

    def _collect_day_footprint(self, space_id: str, target_ymd: str) -> dict[str, Any]:
        all_tasks = self.task_matrix_service.list_sorted_tasks(
            space_id=space_id, task_status="all", sort_by="priority"
        )
        done_today: list[dict[str, Any]] = []
        open_due_today: list[dict[str, Any]] = []
        for t in all_tasks:
            p = t.get("payload") or {}
            due_ymd = str(p.get("due_at") or "")[:10]
            upd_ymd = str(t.get("updated_at") or "")[:10]
            if p.get("task_status") == "done":
                if upd_ymd == target_ymd or due_ymd == target_ymd:
                    done_today.append(
                        {
                            "memory_id": t["memory_id"],
                            "title": t["title"],
                            "quadrant": p.get("quadrant", ""),
                        }
                    )
            elif due_ymd == target_ymd:
                open_due_today.append(
                    {
                        "memory_id": t["memory_id"],
                        "title": t["title"],
                        "quadrant": p.get("quadrant", ""),
                    }
                )

        focus_rows = self.db.query_all(
            """
            SELECT session_id, task_title, mode, duration_seconds
              FROM focus_sessions
             WHERE space_id = ? AND status = 'completed' AND focus_date = ?
             ORDER BY ended_at ASC
            """,
            (space_id, target_ymd),
        )
        focus_total_sec = sum(int(r["duration_seconds"] or 0) for r in focus_rows)
        focus_minutes = round(focus_total_sec / 60) if focus_total_sec > 0 else 0
        pomo_count = sum(1 for r in focus_rows if str(r["mode"]) == "pomodoro")
        focus_topics = list(
            dict.fromkeys(str(r["task_title"] or "自由专注") for r in focus_rows if str(r["task_title"] or "").strip())
        )

        memo_rows = self.db.query_all(
            """
            SELECT note_id, title, content
              FROM raw_notes
             WHERE space_id = ? AND is_forgotten = 0 AND trashed_at = ''
               AND note_kind IN ('memo', 'note')
               AND content NOT LIKE '[Task %'
               AND substr(event_time, 1, 10) = ?
             ORDER BY created_at ASC
             LIMIT 15
            """,
            (space_id, target_ymd),
        )
        memo_snippets = [
            (str(r["title"] or "").strip() or str(r["content"] or "").strip()[:50])
            for r in memo_rows
        ]

        return {
            "date": target_ymd,
            "completed_tasks": done_today,
            "completed_count": len(done_today),
            "open_due_tasks": open_due_today,
            "open_due_count": len(open_due_today),
            "focus_sessions_count": len(focus_rows),
            "focus_pomodoros": pomo_count,
            "focus_minutes": focus_minutes,
            "focus_topics": focus_topics[:6],
            "memo_count": len(memo_snippets),
            "memo_snippets": memo_snippets[:6],
        }

    def get_journal_overview(
        self,
        *,
        space_id: str,
        date_str: str = "",
        limit: int = 30,
        offset: int = 0,
    ) -> dict[str, Any]:
        sp = (space_id or "default").strip() or "default"
        lim = max(1, min(120, int(limit or 30)))
        off = max(0, int(offset or 0))
        target_d = _parse_beijing_ymd(date_str)
        target_ymd = target_d.isoformat()
        lunar_d = solar_to_lunar(target_d)

        cur_row = self.db.query_one(
            """
            SELECT * FROM raw_notes
             WHERE space_id = ? AND is_forgotten = 0 AND note_kind = 'journal'
               AND journal_date = ?
             ORDER BY updated_at DESC
             LIMIT 1
            """,
            (sp, target_ymd),
        )
        cur_entry = self._enrich_notes(sp, [_row_to_note(cur_row)])[0] if cur_row else None

        cnt_row = self.db.query_one(
            """
            SELECT COUNT(*) AS cnt FROM raw_notes
             WHERE space_id = ? AND is_forgotten = 0 AND note_kind = 'journal'
            """,
            (sp,),
        )
        total_cnt = int(cnt_row["cnt"] or 0) if cnt_row else 0

        recent_rows = self.db.query_all(
            """
            SELECT * FROM raw_notes
             WHERE space_id = ? AND is_forgotten = 0 AND note_kind = 'journal'
             ORDER BY journal_date DESC, updated_at DESC
             LIMIT ? OFFSET ?
            """,
            (sp, lim, off),
        )
        timeline = self._enrich_notes(sp, [_row_to_note(r) for r in recent_rows])

        return {
            "space_id": sp,
            "date": target_ymd,
            "weekday_label": WEEKDAY_CN[target_d.weekday()],
            "lunar_label": lunar_d.full_label,
            "current_entry": cur_entry,
            "day_footprint": self._collect_day_footprint(sp, target_ymd),
            "timeline": timeline,
            "timeline_total": total_cnt,
            "timeline_limit": lim,
            "timeline_offset": off,
            "timeline_has_more": (off + len(timeline)) < total_cnt,
            "mood_catalog": list(MOOD_CATALOG),
        }

    def save_journal(
        self,
        *,
        space_id: str,
        payload: dict[str, Any],
        actor_id: str = "user",
    ) -> dict[str, Any]:
        sp = (space_id or "default").strip() or "default"
        target_d = _parse_beijing_ymd(str(payload.get("journal_date") or payload.get("date") or ""))
        target_ymd = target_d.isoformat()

        note_id = str(payload.get("note_id") or "").strip()
        existing: RawNote | None = None
        if note_id:
            existing = self.note_repo.get(sp, note_id)
        if existing is None:
            row = self.db.query_one(
                """
                SELECT * FROM raw_notes
                 WHERE space_id = ? AND is_forgotten = 0 AND note_kind = 'journal' AND journal_date = ?
                 ORDER BY updated_at DESC LIMIT 1
                """,
                (sp, target_ymd),
            )
            if row is not None:
                existing = _row_to_note(row)

        raw_content = str(
            payload.get("content") if "content" in payload else (existing.content if existing else "")
        ).strip()
        media_ids = tuple(str(m).strip() for m in (payload.get("media_ids") or ()) if str(m).strip())
        if not raw_content and not media_ids and existing is None:
            raise ValidationError("日记正文或附图不能为空")
        if not raw_content:
            raw_content = "[今日图片日记]"

        mood = str(payload.get("mood") if "mood" in payload else (existing.mood if existing else "calm")).strip()
        if mood and mood not in MOOD_BY_ID:
            mood = "calm"
        title = str(
            payload.get("title") if "title" in payload else (existing.title if existing else f"{target_ymd} 日记")
        ).strip()[:200]
        extract_mem = (
            bool(payload["extract_memory"])
            if "extract_memory" in payload
            else (existing.extract_memory if existing else True)
        )
        explicit_tags = payload.get("tags") if "tags" in payload else (list(existing.tags) if existing else [])
        merged_tags = extract_combined_tags(raw_content, explicit_tags)
        now_iso = beijing_now_iso()
        # Anchor event_time to target_ymd in Beijing Time so temporal memory traces match the diary date!
        now_bj = beijing_now()
        event_iso = f"{target_ymd}T{now_bj.strftime('%H:%M:%S')}+08:00"

        if existing is not None:
            content_changed = raw_content != existing.content
            saved_note = RawNote(
                note_id=existing.note_id,
                space_id=sp,
                content=raw_content,
                source_type="web",
                actor_id=actor_id,
                revision=existing.revision + (1 if content_changed else 0),
                is_forgotten=False,
                forgotten_spans=existing.forgotten_spans,
                event_time=event_iso,
                created_at=existing.created_at,
                updated_at=now_iso,
                note_kind="journal",
                title=title,
                pinned=bool(payload.get("pinned", existing.pinned)),
                tags=merged_tags,
                mood=mood,
                journal_date=target_ymd,
                extract_memory=extract_mem,
            )
        else:
            saved_note = RawNote(
                note_id=new_id("note"),
                space_id=sp,
                content=raw_content,
                source_type="web",
                actor_id=actor_id,
                revision=1,
                event_time=event_iso,
                created_at=now_iso,
                updated_at=now_iso,
                note_kind="journal",
                title=title,
                pinned=bool(payload.get("pinned", False)),
                tags=merged_tags,
                mood=mood,
                journal_date=target_ymd,
                extract_memory=extract_mem,
            )

        self.note_repo.save(saved_note)
        if media_ids:
            self.media_service.bind_to_note(sp, saved_note.note_id, media_ids)
        job_id = self._dispatch_note_processing(sp, saved_note, actor_id)

        if self.sync_tracker is not None:
            self.sync_tracker.bump(sp, reason="journal_saved")

        return {
            "journal": self._enrich_notes(sp, [saved_note])[0],
            "job_id": job_id,
        }

    def generate_ai_daily_summary(
        self,
        *,
        space_id: str,
        date_str: str = "",
        draft_content: str = "",
        mood: str = "",
        trigger_dream: bool = False,
    ) -> dict[str, Any]:
        """Synthesize 'AI 今日小结' from real completed tasks, focus sessions, and memos."""
        sp = (space_id or "default").strip() or "default"
        target_d = _parse_beijing_ymd(date_str)
        target_ymd = target_d.isoformat()
        fp = self._collect_day_footprint(sp, target_ymd)

        eff_mood = (mood or "").strip()
        if not eff_mood:
            cur_row = self.db.query_one(
                """
                SELECT mood FROM raw_notes
                 WHERE space_id = ? AND is_forgotten = 0 AND note_kind = 'journal'
                   AND journal_date = ?
                 ORDER BY updated_at DESC LIMIT 1
                """,
                (sp, target_ymd),
            )
            if cur_row is not None:
                eff_mood = str(cur_row["mood"] or "").strip()
        mood_meta = MOOD_BY_ID.get(eff_mood)
        is_negative_mood = bool(mood_meta and mood_meta.get("group") == "negative")

        done_titles = [t["title"] for t in fp["completed_tasks"]]
        open_titles = [t["title"] for t in fp["open_due_tasks"]]
        focus_min = int(fp["focus_minutes"])
        pomo_cnt = int(fp["focus_pomodoros"])
        focus_topics = fp["focus_topics"]
        memos = fp["memo_snippets"]

        summary_md = ""
        llm_calls = 0
        tokens_used = 0
        used_provider = "deterministic"

        if self.config.llm_provider == "openai" and self.config.openai_api_key:
            prompt_facts: dict[str, Any] = {
                "date": target_ymd,
                "completed_tasks": done_titles,
                "open_due_tasks": open_titles,
                "focus_minutes": focus_min,
                "pomodoro_sessions": pomo_cnt,
                "focus_topics": focus_topics,
                "memos": memos,
                "user_draft": (draft_content or "").strip()[:500],
            }
            if mood_meta:
                prompt_facts["mood"] = f"{mood_meta['icon']} {mood_meta['label']}"
                prompt_facts["mood_group"] = mood_meta.get("group", "neutral")
            sys_content = (
                "你是「有迹」的温和复盘助手。请严格依据提供的当日真实完成待办、番茄专注时长与随记片段，"
                "用第一人称生成一段简洁清爽的 Markdown「✨ AI 今日小结」（120~240字，禁止编造未发生的事实）。"
            )
            if is_negative_mood:
                sys_content += (
                    "注意：用户今日选择了偏低落/消极的心情，请用更温柔、共情且接纳的语气陪伴复盘，"
                    "避免说教或苛责未完成事项，给予柔和的肯定与喘息空间。"
                )
            url = f"{self.config.openai_base_url.rstrip('/')}/chat/completions"
            req_body = {
                "model": self.config.llm_model,
                "temperature": 0.4,
                "max_tokens": 420,
                "messages": [
                    {"role": "system", "content": sys_content},
                    {
                        "role": "user",
                        "content": f"今日真实轨迹数据：\n{json.dumps(prompt_facts, ensure_ascii=False)}",
                    },
                ],
            }
            # DashScope Qwen3 hybrid-thinking models think by default; without this the summary took 45-55s
            # (first attempt hit the socket timeout, then the retry finished) instead of a few seconds.
            if "dashscope.aliyuncs.com" in self.config.openai_base_url:
                req_body["enable_thinking"] = False
            try:
                raw_resp = _post_json_with_retry(
                    url=url,
                    api_key=self.config.openai_api_key,
                    payload=req_body,
                    timeout_seconds=self.config.llm_timeout_seconds,
                )
                choices = raw_resp.get("choices") or []
                if choices:
                    content_str = str((choices[0].get("message") or {}).get("content") or "").strip()
                    if content_str:
                        summary_md = content_str
                        used_provider = "openai_compat"
                        llm_calls = 1
                        usage = raw_resp.get("usage") or {}
                        tokens_used = int(usage.get("total_tokens") or 0)
            except Exception:
                summary_md = ""

        if not summary_md:
            lines = [f"### ✨ {target_ymd} 今日小结"]
            if done_titles:
                joined_done = "、".join(f"《{t}》" for t in done_titles[:5])
                lines.append(f"- **待办推进**：今日顺利完成 {len(done_titles)} 项事项（{joined_done}）。")
            else:
                lines.append("- **待办推进**：今日暂无打卡完成的待办事项，给自己留白沉淀。")

            if focus_min > 0:
                topic_hint = f"，聚焦于{'、'.join(focus_topics[:3])}" if focus_topics else ""
                lines.append(
                    f"- **深度专注**：累计投入 **{focus_min} 分钟**（共 {fp['focus_sessions_count']} 段记录 / {pomo_cnt} 个番茄）{topic_hint}。"
                )
            else:
                lines.append("- **深度专注**：今日尚未记录番茄钟专注时段。")

            if memos:
                lines.append(f"- **灵感随记**：记录了 {len(memos)} 条备忘片段（{'；'.join(memos[:3])}）。")

            if open_titles:
                lines.append(f"- **明日衔接**：仍有 {len(open_titles)} 项今日排期事项待推进（如《{open_titles[0]}》）。")
            if is_negative_mood and mood_meta is not None:
                lines.append(
                    f"- **情绪关照**：今天选择了「{mood_meta['icon']} {mood_meta['label']}」，允许自己先慢下来、照顾好休息与感受；不必苛求事事圆满，哪怕只照顾好眼前的这一刻也很值得肯定。"
                )
            summary_md = "\n".join(lines)

        if llm_calls > 0 and self.quota_service is not None:
            self.quota_service.record_usage(f"space:{sp}", llm_calls=llm_calls, tokens_used=tokens_used)

        dream_report: dict[str, Any] | None = None
        if trigger_dream and self.dream_service is not None:
            dream_report = self.dream_service.run_dream(space_id=sp)

        return {
            "date": target_ymd,
            "summary_markdown": summary_md,
            "provider": used_provider,
            "day_footprint": fp,
            "dream_report": dream_report,
        }

    # ------------------------------------------------------------------
    # Apple Notes Module (`note_kind = 'apple_note'`, Folders + Lock + Trash + Checklists)
    # ------------------------------------------------------------------

    @staticmethod
    def _default_folder_id(sp: str) -> str:
        return f"fld_default_{hashlib.md5(sp.encode('utf-8')).hexdigest()[:10]}"

    def ensure_default_apple_folder(self, space_id: str) -> dict[str, Any]:
        sp = (space_id or "default").strip() or "default"
        default_fid = self._default_folder_id(sp)
        row = self.db.query_one(
            "SELECT * FROM apple_note_folders WHERE space_id = ? AND folder_id = ?",
            (sp, default_fid),
        )
        if row is not None:
            return dict(row)
        existing_any = self.db.query_one(
            "SELECT * FROM apple_note_folders WHERE space_id = ? ORDER BY sort_order ASC, created_at ASC LIMIT 1",
            (sp,),
        )
        if existing_any is not None:
            return dict(existing_any)
        now = beijing_now_iso()
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO apple_note_folders (
                    folder_id, space_id, name, icon, sort_order, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (default_fid, sp, "默认备忘录", "📒", 0, now, now),
            )
        created = self.db.query_one(
            "SELECT * FROM apple_note_folders WHERE space_id = ? AND folder_id = ?",
            (sp, default_fid),
        )
        return dict(created) if created is not None else {
            "folder_id": default_fid,
            "space_id": sp,
            "name": "默认备忘录",
            "icon": "📒",
            "sort_order": 0,
            "created_at": now,
            "updated_at": now,
        }

    def resolve_apple_folder_id(self, space_id: str, folder_id: str = "", folder_hint: str = "") -> str:
        sp = (space_id or "default").strip() or "default"
        default_folder = self.ensure_default_apple_folder(sp)
        default_fid = str(default_folder["folder_id"])
        rows = self.db.query_all(
            "SELECT folder_id, name FROM apple_note_folders WHERE space_id = ? ORDER BY sort_order ASC, created_at ASC",
            (sp,),
        )
        fid_clean = (folder_id or "").strip()
        if fid_clean and any(str(r["folder_id"]) == fid_clean for r in rows):
            return fid_clean
        hint_clean = (folder_hint or "").strip().lower()
        if hint_clean:
            for r in rows:
                if str(r["name"] or "").strip().lower() == hint_clean:
                    return str(r["folder_id"])
            for r in rows:
                rname = str(r["name"] or "").strip().lower()
                if hint_clean in rname or rname in hint_clean:
                    return str(r["folder_id"])
        return default_fid

    def _get_lock_record(self, space_id: str) -> dict[str, str] | None:
        row = self.db.query_one(
            "SELECT value_json FROM system_settings WHERE key = ?",
            (f"apple_notes_lock:{space_id}",),
        )
        if row is None:
            return None
        try:
            data = json.loads(row["value_json"] or "{}")
            if isinstance(data, dict) and data.get("hash") and data.get("salt"):
                return {"salt": str(data["salt"]), "hash": str(data["hash"])}
        except (TypeError, json.JSONDecodeError):
            pass
        return None

    @staticmethod
    def _hash_lock_password(password: str, salt: str) -> str:
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 100_000)
        return dk.hex()

    @staticmethod
    def _make_lock_token(space_id: str, lock_hash: str) -> str:
        msg = f"apple_lock:{space_id}".encode("utf-8")
        return hmac.new(lock_hash.encode("utf-8"), msg, hashlib.sha256).hexdigest()

    def is_apple_lock_unlocked(self, space_id: str, lock_token: str) -> bool:
        sp = (space_id or "default").strip() or "default"
        tok = (lock_token or "").strip()
        if not tok:
            return False
        rec = self._get_lock_record(sp)
        if rec is None:
            return False
        expected = self._make_lock_token(sp, rec["hash"])
        return hmac.compare_digest(tok, expected)

    def manage_apple_lock(self, space_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        sp = (space_id or "default").strip() or "default"
        action = str(payload.get("action") or "").strip().lower()
        rec = self._get_lock_record(sp)

        if action == "set_password":
            new_pw = str(payload.get("password") or "")
            old_pw = str(payload.get("old_password") or "")
            if len(new_pw) < 4 or len(new_pw) > 64:
                raise ValidationError("备忘录锁定密码长度须为 4~64 位")
            if rec is not None:
                old_hash = self._hash_lock_password(old_pw, rec["salt"])
                if not hmac.compare_digest(old_hash, rec["hash"]):
                    raise ValidationError("原锁定密码不正确")
            salt = secrets.token_hex(16)
            pw_hash = self._hash_lock_password(new_pw, salt)
            now = beijing_now_iso()
            with self.db.transaction() as conn:
                conn.execute(
                    """
                    INSERT INTO system_settings (key, value_json, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        value_json = excluded.value_json,
                        updated_at = excluded.updated_at
                    """,
                    (
                        f"apple_notes_lock:{sp}",
                        json.dumps({"salt": salt, "hash": pw_hash}, ensure_ascii=False),
                        now,
                    ),
                )
            token = self._make_lock_token(sp, pw_hash)
            return {"has_lock_password": True, "unlocked": True, "lock_token": token}

        if action == "verify":
            pw = str(payload.get("password") or "")
            if rec is None:
                raise ValidationError("尚未设置备忘录锁定密码")
            cand_hash = self._hash_lock_password(pw, rec["salt"])
            if not hmac.compare_digest(cand_hash, rec["hash"]):
                raise ValidationError("备忘录锁定密码不正确")
            token = self._make_lock_token(sp, rec["hash"])
            return {"verified": True, "has_lock_password": True, "unlocked": True, "lock_token": token}

        if action == "toggle_note":
            note_id = str(payload.get("note_id") or "").strip()
            if not note_id:
                raise ValidationError("缺少 note_id")
            existing = self.note_repo.get(sp, note_id)
            if existing is None or existing.note_kind != "apple_note":
                raise NotFoundError(f"备忘录 {note_id!r} 不存在")
            if rec is None:
                raise ValidationError("请先设置备忘录锁定密码")
            lock_token = str(payload.get("lock_token") or "").strip()
            pw = str(payload.get("password") or "")
            authorized = self.is_apple_lock_unlocked(sp, lock_token)
            if not authorized and pw:
                cand_hash = self._hash_lock_password(pw, rec["salt"])
                if hmac.compare_digest(cand_hash, rec["hash"]):
                    authorized = True
                    lock_token = self._make_lock_token(sp, rec["hash"])
            if not authorized:
                raise ValidationError("请先输入锁定密码验证后再操作已锁定备忘录")

            target_locked = bool(payload.get("locked", not existing.is_locked))
            updated = RawNote(
                note_id=existing.note_id,
                space_id=sp,
                content=existing.content,
                source_type=existing.source_type,
                actor_id=existing.actor_id,
                revision=existing.revision + 1,
                is_forgotten=False,
                forgotten_spans=existing.forgotten_spans,
                event_time=existing.event_time,
                created_at=existing.created_at,
                updated_at=beijing_now_iso(),
                note_kind="apple_note",
                title=existing.title,
                pinned=existing.pinned,
                tags=existing.tags,
                mood="",
                journal_date="",
                extract_memory=False if target_locked else existing.extract_memory,
                folder_id=existing.folder_id,
                is_locked=target_locked,
                trashed_at=existing.trashed_at,
            )
            self.note_repo.save(updated)
            if target_locked:
                try:
                    self.ingest_service.vector_lifecycle.vector_store.delete(NOTES_COLLECTION, updated.note_id)
                except Exception:
                    pass
            else:
                self._dispatch_note_processing(sp, updated, existing.actor_id)
            if self.sync_tracker is not None:
                self.sync_tracker.bump(sp, reason="apple_note_lock_toggled")
            folders_map = {
                str(r["folder_id"]): str(r["name"])
                for r in self.db.query_all("SELECT folder_id, name FROM apple_note_folders WHERE space_id = ?", (sp,))
            }
            enriched = self._enrich_apple_note(sp, updated, unlocked=True, folders_map=folders_map)
            return {
                "note": enriched,
                "has_lock_password": True,
                "unlocked": True,
                "lock_token": lock_token or self._make_lock_token(sp, rec["hash"]),
            }

        raise ValidationError(f"不支持的锁定操作: {action!r}")

    def save_apple_folder(self, space_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        sp = (space_id or "default").strip() or "default"
        self.ensure_default_apple_folder(sp)
        folder_id = str(payload.get("folder_id") or "").strip()
        name = str(payload.get("name") or "").strip()[:40]
        icon = str(payload.get("icon") or "📁").strip()[:8] or "📁"
        if not name:
            raise ValidationError("文件夹名称不能为空")
        now = beijing_now_iso()
        if folder_id:
            existing = self.db.query_one(
                "SELECT * FROM apple_note_folders WHERE space_id = ? AND folder_id = ?",
                (sp, folder_id),
            )
            if existing is None:
                raise NotFoundError(f"文件夹 {folder_id!r} 不存在")
            with self.db.transaction() as conn:
                conn.execute(
                    "UPDATE apple_note_folders SET name = ?, icon = ?, updated_at = ? WHERE space_id = ? AND folder_id = ?",
                    (name, icon, now, sp, folder_id),
                )
            fid = folder_id
        else:
            fid = new_id("fld")
            max_row = self.db.query_one(
                "SELECT COALESCE(MAX(sort_order), 0) AS mx FROM apple_note_folders WHERE space_id = ?",
                (sp,),
            )
            next_order = int(max_row["mx"] or 0) + 1 if max_row is not None else 1
            with self.db.transaction() as conn:
                conn.execute(
                    """
                    INSERT INTO apple_note_folders (folder_id, space_id, name, icon, sort_order, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (fid, sp, name, icon, next_order, now, now),
                )
        if self.sync_tracker is not None:
            self.sync_tracker.bump(sp, reason="apple_folder_saved")
        row = self.db.query_one(
            "SELECT * FROM apple_note_folders WHERE space_id = ? AND folder_id = ?",
            (sp, fid),
        )
        return {"folder": dict(row) if row is not None else {"folder_id": fid, "space_id": sp, "name": name, "icon": icon}}

    def delete_apple_folder(self, space_id: str, folder_id: str) -> dict[str, Any]:
        sp = (space_id or "default").strip() or "default"
        fid = (folder_id or "").strip()
        if not fid:
            raise ValidationError("缺少 folder_id")
        all_folders = self.db.query_all(
            "SELECT * FROM apple_note_folders WHERE space_id = ? ORDER BY sort_order ASC, created_at ASC",
            (sp,),
        )
        target = next((dict(r) for r in all_folders if str(r["folder_id"]) == fid), None)
        if target is None:
            raise NotFoundError(f"文件夹 {fid!r} 不存在")
        if len(all_folders) <= 1 or fid == self._default_folder_id(sp):
            if fid == self._default_folder_id(sp):
                raise ValidationError("默认备忘录文件夹不可删除")
            raise ValidationError("至少保留一个备忘录文件夹")

        fallback_fid = self._default_folder_id(sp)
        if not any(str(r["folder_id"]) == fallback_fid for r in all_folders if str(r["folder_id"]) != fid):
            other = next(r for r in all_folders if str(r["folder_id"]) != fid)
            fallback_fid = str(other["folder_id"])

        now = beijing_now_iso()
        with self.db.transaction() as conn:
            conn.execute(
                """
                UPDATE raw_notes
                   SET folder_id = ?, updated_at = ?
                 WHERE space_id = ? AND note_kind = 'apple_note' AND folder_id = ?
                """,
                (fallback_fid, now, sp, fid),
            )
            conn.execute(
                "DELETE FROM apple_note_folders WHERE space_id = ? AND folder_id = ?",
                (sp, fid),
            )
        if self.sync_tracker is not None:
            self.sync_tracker.bump(sp, reason="apple_folder_deleted")
        return {"deleted": True, "folder_id": fid, "moved_to_folder_id": fallback_fid}

    @staticmethod
    def _derive_apple_display_title_and_snippet(n: RawNote, *, redacted: bool) -> tuple[str, str]:
        if redacted:
            dt = n.title.strip() or "已锁定备忘录"
            return dt, "🔒 已锁定 · 输入密码查看"
        raw = n.visible_content()
        lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
        clean_lines = [
            re.sub(r"^(?:#{1,6}\s*|[-*]\s*(?:\[[ xX]\]\s*)?|\d+[.)、]\s*)", "", ln).strip()
            for ln in lines
        ]
        display_title = n.title.strip() or (clean_lines[0] if clean_lines else "") or "新建备忘录"
        snippet_parts = []
        for idx, cl in enumerate(clean_lines):
            if idx == 0 and (cl == display_title or not n.title.strip()):
                continue
            if cl:
                snippet_parts.append(cl)
            if len(" ".join(snippet_parts)) >= 90:
                break
        snippet = " ".join(snippet_parts)[:90]
        if not snippet and lines and not n.title.strip():
            snippet = ""
        elif not snippet and raw.strip() and raw.strip() != display_title:
            snippet = raw.strip().replace("\n", " ")[:90]
        return display_title, snippet

    @staticmethod
    def _apple_checklist_stats(content: str) -> dict[str, int]:
        total = 0
        done = 0
        for ln in (content or "").splitlines():
            m = re.match(r"^\s*[-*]\s*\[([ xX])\]\s+", ln)
            if m:
                total += 1
                if m.group(1).lower() == "x":
                    done += 1
        return {"total": total, "done": done}

    @staticmethod
    def _apple_time_group(n: RawNote, *, in_trash: bool) -> str:
        if in_trash:
            return "最近删除"
        if n.pinned:
            return "📌 置顶"
        ref_str = n.updated_at or n.created_at
        dt = parse_iso_datetime(ref_str)
        if dt is None:
            return "更早"
        note_date = to_beijing(dt).date()
        today = date.fromisoformat(beijing_today_date())
        delta = (today - note_date).days
        if delta <= 0:
            return "今天"
        if delta == 1:
            return "昨天"
        if delta <= 7:
            return "过去 7 天"
        if delta <= 30:
            return "过去 30 天"
        return f"{note_date.year}年{note_date.month:02d}月"

    def _enrich_apple_note(
        self,
        space_id: str,
        n: RawNote,
        *,
        unlocked: bool,
        folders_map: dict[str, str],
        media_list: list[dict[str, Any]] | None = None,
        in_trash: bool = False,
    ) -> dict[str, Any]:
        redacted = bool(n.is_locked and not unlocked)
        d = n.to_dict()
        display_title, snippet = self._derive_apple_display_title_and_snippet(n, redacted=redacted)
        if redacted:
            d["content"] = ""
            d["media"] = []
            d["checklist_stats"] = {"total": 0, "done": 0}
        else:
            if media_list is None:
                media_list = self.media_service.list_for_notes(space_id, [n.note_id]).get(n.note_id, [])
            d["media"] = media_list
            d["checklist_stats"] = self._apple_checklist_stats(d["content"])
        d["redacted_locked"] = redacted
        d["display_title"] = display_title
        d["snippet"] = snippet
        d["folder_name"] = folders_map.get(n.folder_id, "默认备忘录")
        d["time_group"] = self._apple_time_group(n, in_trash=in_trash)
        return d

    def list_apple_notes_workspace(
        self,
        *,
        space_id: str,
        folder_id: str = "all",
        q: str = "",
        tag: str = "",
        lock_token: str = "",
        limit: int = 120,
        offset: int = 0,
    ) -> dict[str, Any]:
        sp = (space_id or "default").strip() or "default"
        default_folder = self.ensure_default_apple_folder(sp)
        default_fid = str(default_folder["folder_id"])
        folder_rows = self.db.query_all(
            "SELECT * FROM apple_note_folders WHERE space_id = ? ORDER BY sort_order ASC, created_at ASC",
            (sp,),
        )
        folders_map = {str(r["folder_id"]): str(r["name"]) for r in folder_rows}

        all_rows = self.db.query_all(
            """
            SELECT * FROM raw_notes
             WHERE space_id = ? AND is_forgotten = 0 AND note_kind = 'apple_note'
             ORDER BY pinned DESC, updated_at DESC
            """,
            (sp,),
        )
        all_notes = [_row_to_note(r) for r in all_rows]
        has_lock_password = self._get_lock_record(sp) is not None
        unlocked = self.is_apple_lock_unlocked(sp, lock_token)

        active_notes = [n for n in all_notes if not n.trashed_at]
        trashed_notes = [n for n in all_notes if bool(n.trashed_at)]

        folder_counts: Counter[str] = Counter()
        tag_counter: Counter[str] = Counter()
        for n in active_notes:
            eff_fid = n.folder_id if n.folder_id in folders_map else default_fid
            folder_counts[eff_fid] += 1
            if not (n.is_locked and not unlocked):
                for t in n.tags:
                    tag_counter[t] += 1

        folders_out = [
            {
                "folder_id": str(r["folder_id"]),
                "space_id": sp,
                "name": str(r["name"]),
                "icon": str(r["icon"] or "📁"),
                "sort_order": int(r["sort_order"] or 0),
                "is_default": str(r["folder_id"]) == default_fid,
                "note_count": int(folder_counts.get(str(r["folder_id"]), 0)),
            }
            for r in folder_rows
        ]
        smart_counts = {
            "all": len(active_notes),
            "pinned": sum(1 for n in active_notes if n.pinned),
            "locked": sum(1 for n in active_notes if n.is_locked),
            "trash": len(trashed_notes),
        }

        sel = (folder_id or "all").strip() or "all"
        in_trash = sel == "trash"
        if in_trash:
            filtered = list(trashed_notes)
        elif sel == "all":
            filtered = list(active_notes)
        elif sel == "pinned":
            filtered = [n for n in active_notes if n.pinned]
        elif sel == "locked":
            filtered = [n for n in active_notes if n.is_locked]
        else:
            filtered = [
                n for n in active_notes if (n.folder_id if n.folder_id in folders_map else default_fid) == sel
            ]

        clean_tag = (tag or "").strip().lstrip("#")
        if clean_tag and not in_trash:
            filtered = [n for n in filtered if clean_tag in n.tags and not (n.is_locked and not unlocked)]

        media_map = self.media_service.list_for_notes(sp, [n.note_id for n in filtered])
        clean_q = (q or "").strip().lower()
        if clean_q:
            matched: list[RawNote] = []
            for n in filtered:
                if clean_q in n.title.lower():
                    matched.append(n)
                    continue
                if n.is_locked and not unlocked:
                    continue
                if clean_q in n.visible_content().lower() or any(clean_q in t.lower() for t in n.tags):
                    matched.append(n)
                    continue
                m_list = media_map.get(n.note_id, [])
                if any(
                    clean_q in str(m.get("ocr_text") or "").lower()
                    or clean_q in str(m.get("caption") or "").lower()
                    for m in m_list
                ):
                    matched.append(n)
            filtered = matched

        if in_trash:
            filtered.sort(key=lambda x: x.trashed_at or x.updated_at, reverse=True)
        else:
            pinned_part = sorted([n for n in filtered if n.pinned], key=lambda x: x.updated_at, reverse=True)
            unpinned_part = sorted([n for n in filtered if not n.pinned], key=lambda x: x.updated_at, reverse=True)
            filtered = pinned_part + unpinned_part

        lim = max(1, min(300, int(limit or 120)))
        off = max(0, int(offset or 0))
        total_cnt = len(filtered)
        paged = filtered[off : off + lim]

        notes_out = [
            self._enrich_apple_note(
                sp,
                n,
                unlocked=unlocked,
                folders_map=folders_map,
                media_list=media_map.get(n.note_id, []),
                in_trash=in_trash,
            )
            for n in paged
        ]

        return {
            "space_id": sp,
            "folder_id": sel,
            "default_folder_id": default_fid,
            "folders": folders_out,
            "smart_counts": smart_counts,
            "tags_catalog": [{"tag": k, "count": v} for k, v in tag_counter.most_common(30)],
            "has_lock_password": has_lock_password,
            "unlocked": unlocked,
            "notes": notes_out,
            "total": total_cnt,
            "limit": lim,
            "offset": off,
            "has_more": (off + len(notes_out)) < total_cnt,
        }

    def save_apple_note(
        self,
        *,
        space_id: str,
        payload: dict[str, Any],
        actor_id: str = "user",
    ) -> dict[str, Any]:
        sp = (space_id or "default").strip() or "default"
        note_id = str(payload.get("note_id") or "").strip()
        existing = self.note_repo.get(sp, note_id) if note_id else None
        if note_id and (existing is None or existing.note_kind != "apple_note"):
            raise NotFoundError(f"备忘录 {note_id!r} 不存在或已删除")

        lock_token = str(payload.get("lock_token") or "").strip()
        if existing is not None and existing.is_locked and not self.is_apple_lock_unlocked(sp, lock_token):
            raise ValidationError("此备忘录已锁定，请先输入锁定密码解锁后再编辑")

        raw_content = str(
            payload.get("content") if "content" in payload else (existing.content if existing else "")
        ).strip()
        explicit_title = str(
            payload.get("title") if "title" in payload else (existing.title if existing else "")
        ).strip()[:200]
        media_ids = tuple(str(m).strip() for m in (payload.get("media_ids") or ()) if str(m).strip())

        if not raw_content and not explicit_title and not media_ids and existing is None:
            raise ValidationError("备忘录内容或附图不能为空")
        if not raw_content:
            raw_content = explicit_title or "[图片备忘录]"

        # Apple Notes convention: auto-derive title from first non-empty line if title is omitted
        if not explicit_title:
            first_ln = next((ln.strip() for ln in raw_content.splitlines() if ln.strip()), "")
            explicit_title = re.sub(r"^(?:#{1,6}\s*|[-*]\s*(?:\[[ xX]\]\s*)?|\d+[.)、]\s*)", "", first_ln).strip()[:80]

        pinned = bool(payload["pinned"]) if "pinned" in payload else (existing.pinned if existing else False)
        is_locked = bool(payload["is_locked"]) if "is_locked" in payload else (existing.is_locked if existing else False)
        if is_locked and self._get_lock_record(sp) is None:
            raise ValidationError("请先设置备忘录锁定密码")
        extract_mem = (
            False
            if is_locked
            else (
                bool(payload["extract_memory"])
                if "extract_memory" in payload
                else (existing.extract_memory if existing else False)
            )
        )
        folder_id = self.resolve_apple_folder_id(
            sp,
            folder_id=str(payload.get("folder_id") if "folder_id" in payload else (existing.folder_id if existing else "")),
            folder_hint=str(payload.get("folder_hint") or ""),
        )
        explicit_tags = payload.get("tags") if "tags" in payload else (list(existing.tags) if existing else [])
        merged_tags = extract_combined_tags(raw_content, explicit_tags)
        now_iso = beijing_now_iso()

        if existing is not None:
            content_changed = (
                (raw_content != existing.content)
                or (explicit_title != existing.title)
                or (folder_id != existing.folder_id)
                or (is_locked != existing.is_locked)
            )
            target_note = RawNote(
                note_id=existing.note_id,
                space_id=sp,
                content=raw_content,
                source_type="web",
                actor_id=actor_id,
                revision=existing.revision + (1 if content_changed else 0),
                is_forgotten=False,
                forgotten_spans=existing.forgotten_spans,
                event_time=existing.event_time,
                created_at=existing.created_at,
                updated_at=now_iso,
                note_kind="apple_note",
                title=explicit_title,
                pinned=pinned,
                tags=merged_tags,
                mood="",
                journal_date="",
                extract_memory=extract_mem,
                folder_id=folder_id,
                is_locked=is_locked,
                trashed_at=existing.trashed_at,
            )
        else:
            target_note = RawNote(
                note_id=new_id("note"),
                space_id=sp,
                content=raw_content,
                source_type="web",
                actor_id=actor_id,
                revision=1,
                event_time=now_iso,
                created_at=now_iso,
                updated_at=now_iso,
                note_kind="apple_note",
                title=explicit_title,
                pinned=pinned,
                tags=merged_tags,
                extract_memory=extract_mem,
                folder_id=folder_id,
                is_locked=is_locked,
                trashed_at="",
            )

        self.note_repo.save(target_note)
        if media_ids:
            self.media_service.bind_to_note(sp, target_note.note_id, media_ids)
        job_id = ""
        if not target_note.is_locked and not target_note.trashed_at:
            job_id = self._dispatch_note_processing(sp, target_note, actor_id)
        if self.sync_tracker is not None:
            self.sync_tracker.bump(sp, reason="apple_note_saved")

        folders_map = {
            str(r["folder_id"]): str(r["name"])
            for r in self.db.query_all("SELECT folder_id, name FROM apple_note_folders WHERE space_id = ?", (sp,))
        }
        unlocked = self.is_apple_lock_unlocked(sp, lock_token)
        return {
            "note": self._enrich_apple_note(sp, target_note, unlocked=unlocked, folders_map=folders_map),
            "job_id": job_id,
        }

    def toggle_apple_note_pin(self, *, space_id: str, note_id: str, pinned: bool, lock_token: str = "") -> dict[str, Any]:
        sp = (space_id or "default").strip() or "default"
        existing = self.note_repo.get(sp, note_id)
        if existing is None or existing.note_kind != "apple_note":
            raise NotFoundError(f"备忘录 {note_id!r} 不存在")
        updated = RawNote(
            note_id=existing.note_id,
            space_id=sp,
            content=existing.content,
            source_type=existing.source_type,
            actor_id=existing.actor_id,
            revision=existing.revision,
            is_forgotten=existing.is_forgotten,
            forgotten_spans=existing.forgotten_spans,
            event_time=existing.event_time,
            created_at=existing.created_at,
            updated_at=beijing_now_iso(),
            note_kind="apple_note",
            title=existing.title,
            pinned=bool(pinned),
            tags=existing.tags,
            mood="",
            journal_date="",
            extract_memory=existing.extract_memory,
            folder_id=existing.folder_id,
            is_locked=existing.is_locked,
            trashed_at=existing.trashed_at,
        )
        self.note_repo.save(updated)
        if self.sync_tracker is not None:
            self.sync_tracker.bump(sp, reason="apple_note_pin_toggled")
        folders_map = {
            str(r["folder_id"]): str(r["name"])
            for r in self.db.query_all("SELECT folder_id, name FROM apple_note_folders WHERE space_id = ?", (sp,))
        }
        return {"note": self._enrich_apple_note(sp, updated, unlocked=self.is_apple_lock_unlocked(sp, lock_token), folders_map=folders_map)}

    def move_apple_note(self, *, space_id: str, note_id: str, folder_id: str, lock_token: str = "") -> dict[str, Any]:
        sp = (space_id or "default").strip() or "default"
        existing = self.note_repo.get(sp, note_id)
        if existing is None or existing.note_kind != "apple_note":
            raise NotFoundError(f"备忘录 {note_id!r} 不存在")
        target_fid = self.resolve_apple_folder_id(sp, folder_id=folder_id)
        updated = RawNote(
            note_id=existing.note_id,
            space_id=sp,
            content=existing.content,
            source_type=existing.source_type,
            actor_id=existing.actor_id,
            revision=existing.revision,
            is_forgotten=existing.is_forgotten,
            forgotten_spans=existing.forgotten_spans,
            event_time=existing.event_time,
            created_at=existing.created_at,
            updated_at=beijing_now_iso(),
            note_kind="apple_note",
            title=existing.title,
            pinned=existing.pinned,
            tags=existing.tags,
            mood="",
            journal_date="",
            extract_memory=existing.extract_memory,
            folder_id=target_fid,
            is_locked=existing.is_locked,
            trashed_at="",
        )
        self.note_repo.save(updated)
        if self.sync_tracker is not None:
            self.sync_tracker.bump(sp, reason="apple_note_moved")
        folders_map = {
            str(r["folder_id"]): str(r["name"])
            for r in self.db.query_all("SELECT folder_id, name FROM apple_note_folders WHERE space_id = ?", (sp,))
        }
        return {"note": self._enrich_apple_note(sp, updated, unlocked=self.is_apple_lock_unlocked(sp, lock_token), folders_map=folders_map)}

    def trash_action_apple_note(
        self,
        *,
        space_id: str,
        action: str,
        note_id: str = "",
        actor_id: str = "user",
    ) -> dict[str, Any]:
        sp = (space_id or "default").strip() or "default"
        act = (action or "").strip().lower()
        if act == "empty_trash":
            rows = self.db.query_all(
                """
                SELECT note_id FROM raw_notes
                 WHERE space_id = ? AND is_forgotten = 0 AND note_kind = 'apple_note' AND trashed_at != ''
                """,
                (sp,),
            )
            deleted_count = 0
            for r in rows:
                try:
                    self.ingest_service.forget_note(space_id=sp, note_id=str(r["note_id"]), actor_id=actor_id)
                    deleted_count += 1
                except NotFoundError:
                    pass
            if self.sync_tracker is not None:
                self.sync_tracker.bump(sp, reason="apple_trash_emptied")
            return {"action": "empty_trash", "deleted_count": deleted_count}

        nid = (note_id or "").strip()
        if not nid:
            raise ValidationError("缺少 note_id")
        existing = self.note_repo.get(sp, nid)
        if existing is None or existing.note_kind != "apple_note":
            raise NotFoundError(f"备忘录 {nid!r} 不存在")

        if act == "trash":
            updated = RawNote(
                note_id=existing.note_id,
                space_id=sp,
                content=existing.content,
                source_type=existing.source_type,
                actor_id=existing.actor_id,
                revision=existing.revision,
                is_forgotten=False,
                forgotten_spans=existing.forgotten_spans,
                event_time=existing.event_time,
                created_at=existing.created_at,
                updated_at=beijing_now_iso(),
                note_kind="apple_note",
                title=existing.title,
                pinned=False,
                tags=existing.tags,
                mood="",
                journal_date="",
                extract_memory=existing.extract_memory,
                folder_id=existing.folder_id,
                is_locked=existing.is_locked,
                trashed_at=beijing_now_iso(),
            )
            self.note_repo.save(updated)
            try:
                self.ingest_service.vector_lifecycle.vector_store.delete(NOTES_COLLECTION, updated.note_id)
            except Exception:
                pass
            if self.sync_tracker is not None:
                self.sync_tracker.bump(sp, reason="apple_note_trashed")
            return {"action": "trash", "note_id": nid, "trashed": True}

        if act == "restore":
            target_fid = self.resolve_apple_folder_id(sp, folder_id=existing.folder_id)
            updated = RawNote(
                note_id=existing.note_id,
                space_id=sp,
                content=existing.content,
                source_type=existing.source_type,
                actor_id=existing.actor_id,
                revision=existing.revision,
                is_forgotten=False,
                forgotten_spans=existing.forgotten_spans,
                event_time=existing.event_time,
                created_at=existing.created_at,
                updated_at=beijing_now_iso(),
                note_kind="apple_note",
                title=existing.title,
                pinned=existing.pinned,
                tags=existing.tags,
                mood="",
                journal_date="",
                extract_memory=existing.extract_memory,
                folder_id=target_fid,
                is_locked=existing.is_locked,
                trashed_at="",
            )
            self.note_repo.save(updated)
            if not updated.is_locked:
                self._dispatch_note_processing(sp, updated, actor_id)
            if self.sync_tracker is not None:
                self.sync_tracker.bump(sp, reason="apple_note_restored")
            return {"action": "restore", "note_id": nid, "folder_id": target_fid}

        if act == "delete_permanent":
            out = self.ingest_service.forget_note(space_id=sp, note_id=nid, actor_id=actor_id)
            if self.sync_tracker is not None:
                self.sync_tracker.bump(sp, reason="apple_note_deleted_permanent")
            return {"action": "delete_permanent", "note_id": nid, "forget": out}

        raise ValidationError(f"不支持的废纸篓操作: {act!r}")
