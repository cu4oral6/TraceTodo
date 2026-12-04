"""Application Composition Root (`AppContainer`) wiring config, storage, vector store, LLM, and services."""

from __future__ import annotations

from dataclasses import dataclass
import os

from trace_memory.config import TraceMemoryConfig
from trace_memory.llm.mock_provider import DeterministicLLMProvider, SemanticHashEmbedder
from trace_memory.llm.openai_compat import OpenAICompatEmbedder, OpenAICompatLLMProvider
from trace_memory.llm.protocol import AskToolModel, EmbeddingProvider, LLMProvider
from trace_memory.services.ask_notes_tool import make_list_notes_by_date_tool
from trace_memory.services.ask_react import AskTool
from trace_memory.services.ask_service import AskService
from trace_memory.services.ask_task_tool import make_list_tasks_tool
from trace_memory.services.auth_service import AdminService, AuthService
from trace_memory.services.calendar_service import CalendarService
from trace_memory.services.change_service import ChangeService
from trace_memory.services.countdown_service import CountdownService
from trace_memory.services.dream_service import DreamService
from trace_memory.services.focus_service import FocusService
from trace_memory.services.guard_service import (
    InputGuardService,
    RateLimitAndQuotaService,
    SystemSettingsStore,
)
from trace_memory.services.ingest_pipeline import IngestPipelineV2
from trace_memory.services.ingest_queue import IngestJobRepository, IngestWorkerPool
from trace_memory.services.ingest_service import IngestService
from trace_memory.services.lunar_calendar import HolidayScheduleManager
from trace_memory.services.markdown_sync import MarkdownSyncService
from trace_memory.services.media_service import MediaAttachmentService
from trace_memory.services.memo_journal_service import MemoAndJournalService
from trace_memory.services.preferences_service import PreferencesService
from trace_memory.services.retrieval_service import RetrievalService
from trace_memory.services.sync_and_scheduler import (
    DailyTaskMaintenanceScheduler,
    SpaceSyncTracker,
)
from trace_memory.services.task_matrix_service import TaskMatrixService
from trace_memory.services.voice_service import VoiceTranscriptionService
from trace_memory.storage.database import Database
from trace_memory.storage.hybrid_search import HybridSearchIndex
from trace_memory.storage.repositories import (
    MemoryRepository,
    NoteRepository,
    RelationRepository,
    TraceRepository,
)
from trace_memory.storage.vector_store import (
    QdrantVectorStore,
    SQLiteVectorStore,
    VectorLifecycleService,
    VectorStore,
)


@dataclass
class AppContainer:
    """Single explicit dependency container shared across CLI, MCP, Web API, and tests."""

    config: TraceMemoryConfig
    db: Database
    note_repo: NoteRepository
    memory_repo: MemoryRepository
    relation_repo: RelationRepository
    trace_repo: TraceRepository
    vector_store: VectorStore
    embedder: EmbeddingProvider
    llm: LLMProvider
    vector_lifecycle: VectorLifecycleService
    search_index: HybridSearchIndex
    change_service: ChangeService
    ingest_service: IngestService
    task_matrix_service: TaskMatrixService
    retrieval_service: RetrievalService
    ask_service: AskService
    dream_service: DreamService
    markdown_sync: MarkdownSyncService
    settings_store: SystemSettingsStore
    input_guard: InputGuardService
    quota_service: RateLimitAndQuotaService
    auth_service: AuthService
    admin_service: AdminService
    job_repo: IngestJobRepository
    ingest_worker: IngestWorkerPool | IngestPipelineV2
    sync_tracker: SpaceSyncTracker
    daily_scheduler: DailyTaskMaintenanceScheduler
    preferences_service: PreferencesService
    focus_service: FocusService
    voice_service: VoiceTranscriptionService
    media_service: MediaAttachmentService
    holiday_manager: HolidayScheduleManager
    calendar_service: CalendarService
    countdown_service: CountdownService
    memo_journal_service: MemoAndJournalService

    @classmethod
    def build(
        cls,
        config: TraceMemoryConfig | None = None,
        llm_override: LLMProvider | None = None,
        embedder_override: EmbeddingProvider | None = None,
        vector_store_override: VectorStore | None = None,
        ask_tools: tuple[AskTool, ...] | None = None,
    ) -> AppContainer:
        cfg = config or TraceMemoryConfig.from_env()
        db = Database(cfg.sqlite_path)

        note_repo = NoteRepository(db)
        memory_repo = MemoryRepository(db)
        relation_repo = RelationRepository(db, memory_repo)
        trace_repo = TraceRepository(db)

        emb_api_key = cfg.embedding_api_key or cfg.openai_api_key
        emb_base_url = cfg.embedding_base_url or cfg.openai_base_url
        if embedder_override is not None:
            embedder = embedder_override
        elif cfg.embedding_provider == "hash":
            embedder = SemanticHashEmbedder(dimension=cfg.embedding_dim)
        elif (cfg.embedding_provider == "openai" or cfg.llm_provider == "openai") and emb_api_key:
            embedder = OpenAICompatEmbedder(
                base_url=emb_base_url,
                api_key=emb_api_key,
                model=cfg.embedding_model,
                dimension=cfg.embedding_dim,
                timeout_seconds=cfg.llm_timeout_seconds,
            )
        else:
            embedder = SemanticHashEmbedder(dimension=cfg.embedding_dim)

        if llm_override is not None:
            llm = llm_override
        elif cfg.llm_provider == "openai" and (cfg.openai_api_key or cfg.openai_api_keys):
            llm = OpenAICompatLLMProvider(
                base_url=cfg.openai_base_url,
                api_key=cfg.openai_api_key or cfg.openai_api_keys[0],
                model=cfg.llm_model,
                timeout_seconds=cfg.llm_timeout_seconds,
                api_keys=cfg.openai_api_keys,
                key_cooldown_seconds=cfg.llm_key_cooldown_seconds,
                temperature=cfg.llm_temperature,
            )
        else:
            llm = DeterministicLLMProvider()

        if vector_store_override is not None:
            vector_store = vector_store_override
        elif cfg.vector_backend == "qdrant":
            vector_store = QdrantVectorStore(
                embedding_dim=cfg.embedding_dim,
                path=cfg.qdrant_path,
                url=cfg.qdrant_url,
                api_key=cfg.qdrant_api_key,
            )
        else:
            vector_store = SQLiteVectorStore(db)

        vector_lifecycle = VectorLifecycleService(vector_store=vector_store, embedder=embedder)
        effective_min_score = (
            0.0
            if (
                embedder_override is None
                and isinstance(embedder, SemanticHashEmbedder)
                and "TRACE_MEMORY_VECTOR_ONLY_MIN_SCORE" not in os.environ
            )
            else cfg.vector_only_min_score
        )
        search_index = HybridSearchIndex(
            note_repo=note_repo,
            memory_repo=memory_repo,
            vector_store=vector_store,
            embedder=embedder,
            vector_only_min_score=effective_min_score,
        )
        settings_store = SystemSettingsStore(db=db, config=cfg)
        input_guard = InputGuardService(settings=settings_store)
        quota_service = RateLimitAndQuotaService(db=db, settings=settings_store)
        auth_service = AuthService(
            db=db,
            config=cfg,
            settings=settings_store,
            guard=quota_service,
        )
        admin_service = AdminService(
            db=db,
            config=cfg,
            settings=settings_store,
            auth=auth_service,
            guard=quota_service,
        )
        sync_tracker = SpaceSyncTracker(db=db)
        preferences_service = PreferencesService(db=db, sync_tracker=sync_tracker)
        media_service = MediaAttachmentService(db=db, config=cfg, sync_tracker=sync_tracker)
        change_service = ChangeService(
            note_repo=note_repo,
            memory_repo=memory_repo,
            relation_repo=relation_repo,
            trace_repo=trace_repo,
            vector_lifecycle=vector_lifecycle,
            sync_tracker=sync_tracker,
            media_service=media_service,
        )
        job_repo = IngestJobRepository(db=db)
        ingest_service = IngestService(
            note_repo=note_repo,
            memory_repo=memory_repo,
            relation_repo=relation_repo,
            trace_repo=trace_repo,
            vector_lifecycle=vector_lifecycle,
            change_service=change_service,
            llm=llm,
            input_guard=input_guard,
            quota_service=quota_service,
            job_repo=job_repo,
            sync_tracker=sync_tracker,
            media_service=media_service,
        )
        ingest_service.context_notes = cfg.context_notes
        ingest_service.context_chars = cfg.context_chars
        ingest_service.context_note_chars = cfg.context_note_chars
        ingest_service.context_hours = cfg.context_hours

        def _on_job_settled(sp: str, st_name: str) -> None:
            sync_tracker.bump(sp, reason=f"ingest_{st_name}")

        ingest_worker: IngestWorkerPool | IngestPipelineV2
        if cfg.ingest_pipeline == "v1":
            ingest_worker = IngestWorkerPool(
                job_repo=job_repo,
                processor=ingest_service.process_persisted_note,
                worker_count=cfg.ingest_worker_count,
                max_parallel_per_space=cfg.ingest_space_concurrency,
                llm_max_concurrency=cfg.llm_max_concurrency,
                max_retries=cfg.ingest_max_retries,
                on_job_settled=_on_job_settled,
            )
        else:
            ingest_worker = IngestPipelineV2(
                job_repo=job_repo,
                ingest_service=ingest_service,
                worker_count=cfg.ingest_worker_count,
                max_parallel_per_space=cfg.ingest_space_concurrency,
                llm_max_concurrency=cfg.llm_max_concurrency,
                max_retries=cfg.ingest_max_retries,
                commit_deadline_seconds=cfg.commit_deadline_seconds,
                vector_worker_count=cfg.vector_worker_count,
                on_job_settled=_on_job_settled,
            )
        ingest_service.worker_running = lambda: ingest_worker.is_running
        ingest_service.worker_notify = ingest_worker.notify
        retrieval_service = RetrievalService(
            note_repo=note_repo,
            memory_repo=memory_repo,
            relation_repo=relation_repo,
            trace_repo=trace_repo,
            search_index=search_index,
            default_max_hops=cfg.graph_max_hops,
            default_max_nodes=cfg.graph_max_nodes,
            default_max_chars=cfg.graph_max_chars,
        )
        task_matrix_service = TaskMatrixService(
            memory_repo=memory_repo,
            change_service=change_service,
            note_repo=note_repo,
            vector_lifecycle=vector_lifecycle,
            llm=llm,
            retrieval_service=retrieval_service,
            trace_repo=trace_repo,
        )
        holiday_manager = HolidayScheduleManager(data_dir=cfg.data_dir)
        daily_scheduler = DailyTaskMaintenanceScheduler(
            db=db,
            task_matrix_service=task_matrix_service,
            sync_tracker=sync_tracker,
            holiday_manager=holiday_manager,
        )
        focus_service = FocusService(
            db=db,
            memory_repo=memory_repo,
            task_matrix_service=task_matrix_service,
            sync_tracker=sync_tracker,
        )
        countdown_service = CountdownService(db=db, sync_tracker=sync_tracker)
        calendar_service = CalendarService(
            db=db,
            memory_repo=memory_repo,
            task_matrix_service=task_matrix_service,
            countdown_provider=countdown_service.project_range,
            holiday_manager=holiday_manager,
        )
        voice_service = VoiceTranscriptionService(config=cfg)
        if ask_tools is None:
            ask_tools = (
                (make_list_tasks_tool(task_matrix_service), make_list_notes_by_date_tool(note_repo))
                if isinstance(llm, AskToolModel)
                else ()
            )
        ask_service = AskService(
            note_repo=note_repo,
            memory_repo=memory_repo,
            trace_repo=trace_repo,
            search_index=search_index,
            retrieval_service=retrieval_service,
            llm=llm,
            input_guard=input_guard,
            quota_service=quota_service,
            job_repo=job_repo,
            media_service=media_service,
            tools=ask_tools,
        )
        dream_service = DreamService(
            memory_repo=memory_repo,
            trace_repo=trace_repo,
            change_service=change_service,
            llm=llm,
            default_max_calls=cfg.dream_max_llm_calls,
            default_max_tokens=cfg.dream_max_tokens,
            quota_service=quota_service,
        )
        markdown_sync = MarkdownSyncService(
            knowledge_root=cfg.knowledge_dir,
            note_repo=note_repo,
            memory_repo=memory_repo,
            relation_repo=relation_repo,
            trace_repo=trace_repo,
            vector_lifecycle=vector_lifecycle,
            change_service=change_service,
        )
        memo_journal_service = MemoAndJournalService(
            db=db,
            config=cfg,
            note_repo=note_repo,
            ingest_service=ingest_service,
            job_repo=job_repo,
            ingest_worker=ingest_worker,
            media_service=media_service,
            task_matrix_service=task_matrix_service,
            dream_service=dream_service,
            quota_service=quota_service,
            sync_tracker=sync_tracker,
        )
        ingest_service.apple_folder_resolver = lambda sp, hint: memo_journal_service.resolve_apple_folder_id(
            sp, folder_hint=hint
        )

        return cls(
            config=cfg,
            db=db,
            note_repo=note_repo,
            memory_repo=memory_repo,
            relation_repo=relation_repo,
            trace_repo=trace_repo,
            vector_store=vector_store,
            embedder=embedder,
            llm=llm,
            vector_lifecycle=vector_lifecycle,
            search_index=search_index,
            change_service=change_service,
            ingest_service=ingest_service,
            task_matrix_service=task_matrix_service,
            retrieval_service=retrieval_service,
            ask_service=ask_service,
            dream_service=dream_service,
            markdown_sync=markdown_sync,
            settings_store=settings_store,
            input_guard=input_guard,
            quota_service=quota_service,
            auth_service=auth_service,
            admin_service=admin_service,
            job_repo=job_repo,
            ingest_worker=ingest_worker,
            sync_tracker=sync_tracker,
            daily_scheduler=daily_scheduler,
            preferences_service=preferences_service,
            focus_service=focus_service,
            voice_service=voice_service,
            media_service=media_service,
            holiday_manager=holiday_manager,
            calendar_service=calendar_service,
            countdown_service=countdown_service,
            memo_journal_service=memo_journal_service,
        )

    def close(self) -> None:
        self.daily_scheduler.stop()
        self.ingest_worker.stop()
        if hasattr(self.vector_store, "close"):
            try:
                self.vector_store.close()
            except Exception:
                pass
        self.db.close()
