from __future__ import annotations

import base64
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from trace_memory.api.app import ApiDispatcher
from trace_memory.config import TraceMemoryConfig
from trace_memory.container import AppContainer
from trace_memory.domain.exceptions import TraceMemoryError
from trace_memory.llm.mock_provider import SemanticHashEmbedder
from trace_memory.llm.openai_compat import OpenAICompatEmbedder, OpenAICompatLLMProvider


REPO_ROOT = Path(__file__).resolve().parents[1]

FAKE_JPEG = (
    b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    + (b"\xab" * 192)
    + b"\xff\xd9"
)
FAKE_THUMB = (
    b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    + (b"\xcd" * 64)
    + b"\xff\xd9"
)


class TestAppleNotesAndSubtaskSplit(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg = TraceMemoryConfig(
            default_space="default",
            data_dir=self.root / "data",
            knowledge_dir=self.root / "knowledge",
            auth_required=False,
            rate_limit_per_minute=200,
        )
        self.container = AppContainer.build(self.cfg)
        self.api = ApiDispatcher(self.container)

    def tearDown(self) -> None:
        self.container.close()
        self._tmp.cleanup()

    def test_ui_rename_and_module_markers_in_web_and_apple(self) -> None:
        html = (REPO_ROOT / "src" / "trace_memory" / "api" / "dashboard.html").read_text(encoding="utf-8")
        for expected in (
            "📌 便签",
            "📒 备忘录",
            "🗂️ 认知画像",
            "随时向你的认知画像提问",
            'id="appleNotesStudioSection"',
            'id="notesSubAppleNoteBtn"',
            "memoStudioSection",
            "journalStudioSection",
            "memoLoadMoreBar",
        ):
            self.assertIn(expected, html, f"Missing expected marker in dashboard.html: {expected}")

        self.assertNotIn("if (!confirm(", html)
        self.assertNotIn('accept="image/*"', html)

        mem_swift = (REPO_ROOT / "apple-app" / "Sources" / "TraceTodo" / "MemoriesView.swift").read_text(encoding="utf-8")
        self.assertIn("🗂️ 认知画像", mem_swift)

        notes_swift = (REPO_ROOT / "apple-app" / "Sources" / "TraceTodo" / "MemoAndJournalViews.swift").read_text(encoding="utf-8")
        for expected in ("📌 便签", "📒 备忘录", "struct AppleNotesStudioView: View", "struct MemoAndJournalStudioView: View", "struct JournalDailyStudioView: View"):
            self.assertIn(expected, notes_swift)

    def test_apple_notes_full_lifecycle_folders_lock_trash_and_isolation(self) -> None:
        sp = "apple_sp"

        # 1. Workspace auto-creates default folder & starts empty
        c_ws0, ws0 = self.api.dispatch("GET", "/api/apple-notes/workspace", {"space_id": [sp]})
        self.assertEqual(c_ws0, 200)
        self.assertEqual(len(ws0["folders"]), 1)
        default_fid = ws0["default_folder_id"]
        self.assertEqual(ws0["smart_counts"]["all"], 0)

        # 2. Folder CRUD
        c_f1, r_f1 = self.api.dispatch(
            "POST",
            "/api/apple-notes/folder/save",
            body={"space_id": sp, "name": "科研资料", "icon": "🔬"},
        )
        self.assertEqual(c_f1, 200)
        fid1 = r_f1["folder"]["folder_id"]

        c_f_ren, r_f_ren = self.api.dispatch(
            "POST",
            "/api/apple-notes/folder/save",
            body={"space_id": sp, "folder_id": fid1, "name": "实验与论文", "icon": "📚"},
        )
        self.assertEqual(c_f_ren, 200)
        self.assertEqual(r_f_ren["folder"]["name"], "实验与论文")

        # 3. Upload image for OCR search + Save Apple Note (auto-title from first line + checklist stats)
        img_b64 = "data:image/jpeg;base64," + base64.b64encode(FAKE_JPEG).decode("ascii")
        th_b64 = "data:image/jpeg;base64," + base64.b64encode(FAKE_THUMB).decode("ascii")
        _, r_med = self.api.dispatch(
            "POST",
            "/api/media/upload",
            body={"space_id": sp, "image_base64": img_b64, "thumb_base64": th_b64, "vision_hint": "实验参数 KEY994"},
        )
        media_id = r_med["media"]["media_id"]

        c_n1, r_n1 = self.api.dispatch(
            "POST",
            "/api/apple-notes/save",
            body={
                "space_id": sp,
                "folder_id": fid1,
                "content": "# 分布式缓存选型\n- [x] 压测 Redis 集群\n- [ ] 核对持久化 RDB 配置\n#架构",
                "pinned": True,
                "media_ids": [media_id],
            },
        )
        self.assertEqual(c_n1, 200)
        n1 = r_n1["note"]
        self.assertEqual(n1["note_kind"], "apple_note")
        self.assertEqual(n1["display_title"], "分布式缓存选型")
        self.assertEqual(n1["checklist_stats"], {"total": 2, "done": 1})
        self.assertEqual(n1["time_group"], "📌 置顶")
        self.assertIn("架构", n1["tags"])

        # Strict isolation from 便签 (/api/memos/list)
        _, sticky_res = self.api.dispatch("GET", "/api/memos/list", {"space_id": [sp]})
        self.assertEqual(sticky_res["total"], 0)
        # Create a sticky note and verify it NEVER appears in Apple Notes
        self.api.dispatch(
            "POST",
            "/api/memos/save",
            body={"space_id": sp, "title": "普通便签", "content": "随手记一条便签", "extract_memory": False},
        )
        _, ws_iso = self.api.dispatch("GET", "/api/apple-notes/workspace", {"space_id": [sp]})
        self.assertEqual(ws_iso["smart_counts"]["all"], 1)

        # Search by OCR token inside Apple Notes
        _, ws_ocr = self.api.dispatch("GET", "/api/apple-notes/workspace", {"space_id": [sp], "q": ["KEY994"]})
        self.assertEqual(ws_ocr["total"], 1)

        # Delete custom folder safely moves note back to default folder
        c_fdel, r_fdel = self.api.dispatch(
            "POST",
            "/api/apple-notes/folder/delete",
            body={"space_id": sp, "folder_id": fid1},
        )
        self.assertEqual(c_fdel, 200)
        self.assertEqual(r_fdel["moved_to_folder_id"], default_fid)
        _, ws_after_fdel = self.api.dispatch("GET", "/api/apple-notes/workspace", {"space_id": [sp]})
        self.assertEqual(ws_after_fdel["notes"][0]["folder_id"], default_fid)

        # 4. Password lock & redaction security
        c_pw, r_pw = self.api.dispatch(
            "POST",
            "/api/apple-notes/lock",
            body={"space_id": sp, "action": "set_password", "password": "secret123"},
        )
        self.assertEqual(c_pw, 200)
        tok = r_pw["lock_token"]

        c_lk, r_lk = self.api.dispatch(
            "POST",
            "/api/apple-notes/lock",
            body={"space_id": sp, "action": "toggle_note", "note_id": n1["note_id"], "locked": True, "lock_token": tok},
        )
        self.assertEqual(c_lk, 200)
        self.assertTrue(r_lk["note"]["is_locked"])

        # Without lock_token -> body is redacted & hidden from general /api/notes/list and BM25
        _, ws_redacted = self.api.dispatch("GET", "/api/apple-notes/workspace", {"space_id": [sp]})
        locked_item = ws_redacted["notes"][0]
        self.assertTrue(locked_item["redacted_locked"])
        self.assertEqual(locked_item["content"], "")
        _, notes_list = self.api.dispatch("GET", "/api/notes/list", {"space_id": [sp], "q": ["Redis"]})
        self.assertEqual(notes_list["count"], 0)

        # With valid lock_token -> full content & media visible
        _, ws_unlocked = self.api.dispatch(
            "GET",
            "/api/apple-notes/workspace",
            {"space_id": [sp], "lock_token": [tok]},
        )
        self.assertFalse(ws_unlocked["notes"][0]["redacted_locked"])
        self.assertIn("Redis", ws_unlocked["notes"][0]["content"])

        # 5. Trash -> Restore -> Trash -> Empty Trash
        c_tr, _ = self.api.dispatch(
            "POST",
            "/api/apple-notes/trash",
            body={"space_id": sp, "action": "trash", "note_id": n1["note_id"]},
        )
        self.assertEqual(c_tr, 200)
        _, ws_tr = self.api.dispatch("GET", "/api/apple-notes/workspace", {"space_id": [sp], "folder_id": ["trash"]})
        self.assertEqual(ws_tr["smart_counts"]["all"], 0)
        self.assertEqual(ws_tr["smart_counts"]["trash"], 1)

        self.api.dispatch(
            "POST",
            "/api/apple-notes/trash",
            body={"space_id": sp, "action": "restore", "note_id": n1["note_id"]},
        )
        _, ws_restored = self.api.dispatch("GET", "/api/apple-notes/workspace", {"space_id": [sp]})
        self.assertEqual(ws_restored["smart_counts"]["all"], 1)

        self.api.dispatch(
            "POST",
            "/api/apple-notes/trash",
            body={"space_id": sp, "action": "trash", "note_id": n1["note_id"]},
        )
        c_empty, r_empty = self.api.dispatch(
            "POST",
            "/api/apple-notes/trash",
            body={"space_id": sp, "action": "empty_trash"},
        )
        self.assertEqual(c_empty, 200)
        self.assertEqual(r_empty["deleted_count"], 1)
        _, ws_gone = self.api.dispatch("GET", "/api/apple-notes/workspace", {"space_id": [sp]})
        self.assertEqual(ws_gone["smart_counts"]["trash"], 0)

    def test_quick_capture_only_inserts_apple_notes_when_explicitly_requested(self) -> None:
        sp = "route_sp"
        self.api.dispatch(
            "POST",
            "/api/apple-notes/folder/save",
            body={"space_id": sp, "name": "学习", "icon": "📘"},
        )

        # Ordinary quick captures (including mentioning "备忘录" without directive to store into it) MUST NOT insert into Apple Notes
        for text in (
            "明天下午3点提交实验报告",
            "明天记得查看手机备忘录",
            "我习惯用苹果备忘录记灵感",
        ):
            code, res = self.api.dispatch(
                "POST",
                "/api/notes/record",
                body={"space_id": sp, "content": text, "async_mode": False},
            )
            self.assertEqual(code, 200)
            self.assertEqual(res["note"]["note_kind"], "note")

        _, ws_before = self.api.dispatch("GET", "/api/apple-notes/workspace", {"space_id": [sp]})
        self.assertEqual(ws_before["smart_counts"]["all"], 0)

        # Explicit directives route straight to Apple Notes with 0 noise tasks
        c_a1, r_a1 = self.api.dispatch(
            "POST",
            "/api/notes/record",
            body={"space_id": sp, "content": "放到备忘录：服务器跳板机地址 10.0.1.8 #运维", "async_mode": False},
        )
        self.assertEqual(c_a1, 200)
        self.assertEqual(r_a1["extraction_status"], "routed_apple_note")
        self.assertEqual(r_a1["note"]["note_kind"], "apple_note")
        self.assertIn("运维", r_a1["note"]["tags"])

        c_a2, r_a2 = self.api.dispatch(
            "POST",
            "/api/notes/record",
            body={"space_id": sp, "content": "放到「学习」备忘录：LSM-Tree 读写放大总结", "async_mode": False},
        )
        self.assertEqual(c_a2, 200)
        self.assertEqual(r_a2["extraction_status"], "routed_apple_note")

        c_a3, r_a3 = self.api.dispatch(
            "POST",
            "/api/notes/record",
            body={"space_id": sp, "content": "买菜清单：鸡蛋、牛奶、番茄，存到备忘录", "async_mode": False},
        )
        self.assertEqual(c_a3, 200)
        self.assertEqual(r_a3["extraction_status"], "routed_apple_note")

        _, ws_after = self.api.dispatch("GET", "/api/apple-notes/workspace", {"space_id": [sp]})
        self.assertEqual(ws_after["smart_counts"]["all"], 3)
        learning_folder = next(f for f in ws_after["folders"] if f["name"] == "学习")
        self.assertEqual(learning_folder["note_count"], 1)

        # Confirm routed Apple Notes did NOT create tasks or leak into 便签
        _, mat = self.api.dispatch("GET", "/api/tasks/matrix", {"space_id": [sp]})
        titles = [t["title"] for t in mat["sorted_tasks"]]
        self.assertFalse(any("跳板机" in t or "LSM-Tree" in t or "买菜" in t for t in titles))
        _, sticky = self.api.dispatch("GET", "/api/memos/list", {"space_id": [sp]})
        for m in sticky["memos"]:
            self.assertNotEqual(m["note_kind"], "apple_note")

    def test_quick_capture_conditional_subtask_decomposition(self) -> None:
        sp = "split_sp"

        # 1. Unrequested -> subtasks MUST remain empty []
        self.api.dispatch(
            "POST",
            "/api/notes/record",
            body={"space_id": sp, "content": "周五前准备学术会议论文汇报", "async_mode": False},
        )
        self.api.dispatch(
            "POST",
            "/api/notes/record",
            body={"space_id": sp, "content": "需要完成子任务模块接口代码评审", "async_mode": False},
        )
        _, mat1 = self.api.dispatch("GET", "/api/tasks/matrix", {"space_id": [sp]})
        self.assertEqual(len(mat1["sorted_tasks"]), 2)
        for t in mat1["sorted_tasks"]:
            self.assertEqual(t["payload"]["subtasks"], [])

        # 2. Explicitly requested AI split -> generates 3..6 subtasks and strips directive from title
        sp2 = "split_sp_yes"
        self.api.dispatch(
            "POST",
            "/api/notes/record",
            body={"space_id": sp2, "content": "周五前准备学术会议论文汇报，帮我拆分为多个子任务", "async_mode": False},
        )
        _, mat2 = self.api.dispatch("GET", "/api/tasks/matrix", {"space_id": [sp2]})
        self.assertEqual(len(mat2["sorted_tasks"]), 1)
        t_yes = mat2["sorted_tasks"][0]
        self.assertNotIn("拆分", t_yes["title"])
        subs = t_yes["payload"]["subtasks"]
        self.assertGreaterEqual(len(subs), 3)
        self.assertLessEqual(len(subs), 6)
        self.assertTrue(all(s["done"] is False and s["title"] for s in subs))

        # 3. Explicitly requested with user-enumerated steps
        sp3 = "split_sp_explicit"
        self.api.dispatch(
            "POST",
            "/api/notes/record",
            body={
                "space_id": sp3,
                "content": "明天准备英语六级模考，拆分为子任务：1. 练一套听力 2. 刷两篇阅读 3. 写作文",
                "async_mode": False,
            },
        )
        _, mat3 = self.api.dispatch("GET", "/api/tasks/matrix", {"space_id": [sp3]})
        self.assertEqual(len(mat3["sorted_tasks"]), 1)
        sub_titles = [s["title"] for s in mat3["sorted_tasks"][0]["payload"]["subtasks"]]
        self.assertEqual(sub_titles, ["练一套听力", "刷两篇阅读", "写作文"])

        # 4. Multi-clause sentence where ONLY ONE clause requests split
        sp4 = "split_sp_mixed"
        self.api.dispatch(
            "POST",
            "/api/notes/record",
            body={
                "space_id": sp4,
                "content": "明天下午两点开会；周五前准备答辩PPT并拆分为多个子任务",
                "async_mode": False,
            },
        )
        _, mat4 = self.api.dispatch("GET", "/api/tasks/matrix", {"space_id": [sp4]})
        by_title = {t["title"]: t["payload"]["subtasks"] for t in mat4["sorted_tasks"]}
        meeting_subs = next(v for k, v in by_title.items() if "开会" in k)
        ppt_subs = next(v for k, v in by_title.items() if "PPT" in k)
        self.assertEqual(meeting_subs, [])
        self.assertGreaterEqual(len(ppt_subs), 3)

    def test_openai_provider_hard_gate_strips_unrequested_subtasks(self) -> None:
        provider = OpenAICompatLLMProvider(
            base_url="https://example.invalid/v1",
            api_key="test-key",
            model="test-model",
        )
        mock_response = {
            "candidates": [
                {
                    "memory_type": "task",
                    "title": "整理季度工作总结，拆分为多个子任务",
                    "summary": "整理季度工作总结",
                    "canonical_key": "task:self:r0:summary",
                    "mutation_hint": "upsert",
                    "payload": {
                        "task_status": "todo",
                        "importance": 4,
                        "urgency": 3,
                        "subtasks": [{"title": "收集数据"}, {"title": "撰写初稿"}, {"title": "核对图表"}],
                    },
                    "quote": "明天整理季度工作总结",
                }
            ]
        }
        with patch.object(provider, "_chat_json", return_value=(mock_response, 100)):
            batch_no = provider.extract_candidates("明天整理季度工作总结", "2026-12-04T10:00:00+08:00")
            self.assertEqual(len(batch_no.candidates), 1)
            self.assertNotIn("subtasks", batch_no.candidates[0].payload)

        with patch.object(provider, "_chat_json", return_value=(mock_response, 100)):
            batch_yes = provider.extract_candidates(
                "明天整理季度工作总结，帮我拆分为多个子任务",
                "2026-12-04T10:00:00+08:00",
            )
            self.assertEqual(len(batch_yes.candidates), 1)
            self.assertEqual(batch_yes.candidates[0].title, "整理季度工作总结")
            self.assertEqual(len(batch_yes.candidates[0].payload["subtasks"]), 3)

    def test_seed_demo_populates_apple_notes_and_sticky_notes(self) -> None:
        code, res = self.api.dispatch("POST", "/api/seed-demo", body={"space_id": "demo_sp"})
        self.assertEqual(code, 200)
        self.assertGreaterEqual(res["seeded_notes"], 1)
        _, ws = self.api.dispatch("GET", "/api/apple-notes/workspace", {"space_id": ["demo_sp"]})
        self.assertGreaterEqual(ws["smart_counts"]["all"], 1)
        self.assertTrue(any(f["name"] == "课程与灵感" for f in ws["folders"]))

    def test_llm_temperature_and_embedding_overrides(self) -> None:
        cfg = TraceMemoryConfig.from_env(
            environ={
                "TRACE_MEMORY_DATA_DIR": str(self.root / "env_data"),
                "TRACE_MEMORY_KNOWLEDGE_DIR": str(self.root / "env_knowledge"),
                "TRACE_MEMORY_LLM_PROVIDER": "openai",
                "TRACE_MEMORY_OPENAI_BASE_URL": "https://gpt.cosmoplat.com/v1",
                "TRACE_MEMORY_OPENAI_API_KEY": "sk-chat-key",
                "TRACE_MEMORY_LLM_MODEL": "DeepSeek-V4.1-Flash-1017",
                "TRACE_MEMORY_LLM_TEMPERATURE": "0",
                "TRACE_MEMORY_EMBEDDING_BASE_URL": "https://dashscope.aliyuncs.com/compatible-mode/v1",
                "TRACE_MEMORY_EMBEDDING_API_KEY": "sk-embed-key",
                "TRACE_MEMORY_EMBEDDING_MODEL": "text-embedding-v3",
                "TRACE_MEMORY_EMBEDDING_DIM": "1024",
            },
            dotenv_path=self.root / "missing.env",
        )
        c = AppContainer.build(cfg)
        try:
            self.assertEqual(cfg.llm_temperature, 0.0)
            self.assertIsInstance(c.llm, OpenAICompatLLMProvider)
            self.assertEqual(c.llm.temperature, 0.0)
            captured: dict[str, object] = {}

            def _fake_post(url: str, payload: dict[str, object]) -> dict[str, object]:
                captured["url"] = url
                captured["payload"] = payload
                return {
                    "choices": [{"message": {"role": "assistant", "content": '{"ok": true}'}}],
                    "usage": {"total_tokens": 5},
                }

            with patch.object(c.llm, "_post", side_effect=_fake_post):
                c.llm._chat_turn([{"role": "user", "content": "ping"}])
            self.assertEqual(captured["payload"]["temperature"], 0.0)  # type: ignore[index]

            self.assertIsInstance(c.search_index.embedder, OpenAICompatEmbedder)
            self.assertEqual(
                c.search_index.embedder.base_url,
                "https://dashscope.aliyuncs.com/compatible-mode/v1",
            )
            self.assertEqual(c.search_index.embedder.api_key, "sk-embed-key")
        finally:
            c.close()

        # Explicit hash embedder override
        cfg_hash = TraceMemoryConfig.from_env(
            environ={
                "TRACE_MEMORY_DATA_DIR": str(self.root / "hash_data"),
                "TRACE_MEMORY_KNOWLEDGE_DIR": str(self.root / "hash_knowledge"),
                "TRACE_MEMORY_LLM_PROVIDER": "openai",
                "TRACE_MEMORY_OPENAI_API_KEY": "sk-chat-key",
                "TRACE_MEMORY_EMBEDDING_PROVIDER": "hash",
            },
            dotenv_path=self.root / "missing.env",
        )
        c_hash = AppContainer.build(cfg_hash)
        try:
            self.assertIsInstance(c_hash.search_index.embedder, SemanticHashEmbedder)
        finally:
            c_hash.close()

    def test_openai_embedder_404_falls_back_to_hash(self) -> None:
        embedder = OpenAICompatEmbedder(
            base_url="https://gpt.cosmoplat.com/v1",
            api_key="sk-test",
            model="text-embedding-v3",
            dimension=64,
        )
        with patch(
            "trace_memory.llm.openai_compat._post_json_with_retry",
            side_effect=TraceMemoryError("LLM API HTTP 404: Not Found"),
        ) as mocked:
            v1 = embedder.embed("测试向量兜底")
            self.assertEqual(len(v1), 64)
            self.assertTrue(embedder._endpoint_unsupported)
            # Subsequent calls short-circuit without hitting HTTP again
            v_batch = embedder.embed_many(["第一条", "第二条"])
            self.assertEqual(len(v_batch), 2)
            self.assertEqual(len(v_batch[0]), 64)
            self.assertEqual(mocked.call_count, 1)


if __name__ == "__main__":
    unittest.main()
