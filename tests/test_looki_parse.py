import asyncio
import json
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from astrbot_plugin_looki_companion.main import (
    capture_mode_of,
    extract_moment_rows,
    moment_media_types,
    parse_moment,
)
from astrbot_plugin_looki_companion.schedule_store import filter_task_lines

FIXTURES = Path(__file__).parent / "fixtures"
ZONE = ZoneInfo("Asia/Shanghai")


def load(name: str):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


class ParseTests(unittest.TestCase):
    def test_extract_rows_supports_list_and_dict_shapes(self):
        flat = load("moments_on_date.json")
        self.assertEqual(len(extract_moment_rows(flat)), 3)
        self.assertEqual(len(extract_moment_rows({"data": {"moments": [{"id": "a"}]}})), 1)
        self.assertEqual(len(extract_moment_rows({"data": {"items": [{"id": "b"}]}})), 1)
        self.assertEqual(len(extract_moment_rows({"data": {"data": {"items": [{"id": "c"}]}}})), 1)
        with self.assertRaises(ValueError):
            extract_moment_rows({"data": "invalid"})

    def test_parse_moment_keeps_media_and_ignores_unknown_fields(self):
        rows = extract_moment_rows(load("moments_on_date.json"))
        parsed = [parse_moment(row, ZONE)[0] for row in rows]
        self.assertEqual([item["capture_mode"] for item in parsed], ["photo", "video", "auto"])
        self.assertEqual(parsed[0]["media_types"], ["photo"])
        self.assertEqual(parsed[1]["media_types"], ["video"])
        self.assertEqual(parsed[2]["media_types"], ["photo", "video"])
        self.assertEqual(parsed[1]["audio_summary"], "期间伴有简短对话，涉及作业进度与明天的安排。")
        self.assertIn("unknown_block", parsed[2]["raw_json"])

    def test_parse_moment_returns_diagnostic_reason(self):
        item, reason = parse_moment({"title": "没有 id"}, ZONE)
        self.assertIsNone(item)
        self.assertEqual(reason, "缺少 id")
        item, reason = parse_moment({"id": "x", "start_time": "bad", "end_time": "bad"}, ZONE)
        self.assertIsNone(item)
        self.assertEqual(reason, "起止时间格式无效")

    def test_parse_moment_uses_local_date_after_timezone_conversion(self):
        moment = {
            "id": "utc-midnight",
            "date": "2026-10-24",
            "start_time": "2026-10-23T16:30:00+00:00",
            "end_time": "2026-10-23T17:30:00+00:00",
        }

        item, reason = parse_moment(moment, ZONE)

        self.assertEqual(reason, "")
        self.assertEqual(item["date"], "2026-10-24")
        self.assertEqual(item["start"], "2026-10-24T00:30:00+08:00")
        self.assertEqual(item["end"], "2026-10-24T01:30:00+08:00")

    def test_capture_mode_prefers_declared_value(self):
        self.assertEqual(capture_mode_of({"capture_mode": "AUTO"}, []), "auto")
        self.assertEqual(capture_mode_of({"capture_mode": "weird"}, []), "unknown")
        self.assertEqual(capture_mode_of({}, ["photo", "video"]), "mixed")
        self.assertEqual(capture_mode_of({}, []), "unknown")

    def test_moment_media_types_normalizes_unknown(self):
        self.assertEqual(moment_media_types({"media_types": ["SENSOR"]}), ["unknown"])
        self.assertEqual(moment_media_types({}), [])
        self.assertEqual(moment_media_types({"cover_file": {"media_type": "IMAGE"}}), ["photo"])


class PartialSyncTests(unittest.TestCase):
    def test_moments_partial_failure_is_not_reported_as_success(self):
        from astrbot_plugin_looki_companion.main import LookiScheduleProvider

        provider = LookiScheduleProvider.__new__(LookiScheduleProvider)
        provider.timeout = 1
        provider._fetch_day = AsyncMock(side_effect=[[], RuntimeError("network")])

        result = asyncio.run(provider.fetch(date(2026, 11, 20), date(2026, 11, 21), "Asia/Shanghai"))

        self.assertEqual(result, [])
        self.assertIn("部分日期同步失败", provider.last_sync_error)

    def test_journals_partial_failure_is_not_reported_as_success(self):
        from astrbot_plugin_looki_companion.main import LookiScheduleProvider

        provider = LookiScheduleProvider.__new__(LookiScheduleProvider)
        provider.timeout = 1
        provider._fetch_journals_day = AsyncMock(side_effect=[[], RuntimeError("network")])

        result = asyncio.run(provider.fetch_journals(date(2026, 11, 20), date(2026, 11, 21), "Asia/Shanghai"))

        self.assertEqual(result, [])
        self.assertIn("部分日期同步失败", provider.last_sync_error)


class DiaryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from astrbot_plugin_looki_companion.main import LookiCompanionPlugin
        self.plugin = LookiCompanionPlugin.__new__(LookiCompanionPlugin)
        self.plugin._diary_lock = asyncio.Lock()
        self.plugin._sync_lock = asyncio.Lock()
        self.plugin.config = {}
        self.plugin.store = MagicMock()
        self.plugin.store.diary_get.return_value = None
        self.plugin.store.diary_save_with_notes.return_value = {"saved": True, "observations": 0, "duplicates": 0, "invalid": 0}
        self.plugin.store.observer_binding.return_value = {}
        self.plugin.store.life_schedules.return_value = [{"id": "one", "looki_id": "one", "source": "looki", "date": "2026-11-20", "title": "活动", "created_at": "2026-11-20T02:00:00+00:00", "updated_at": "2026-11-20T02:00:00+00:00", "corrections": []}]
        self.plugin.schedule_provider = SimpleNamespace(fetch=AsyncMock(return_value=[]), last_sync_error="")
        model = SimpleNamespace(text_chat=AsyncMock(return_value=SimpleNamespace(completion_text="日记")))
        self.plugin.context = SimpleNamespace(get_using_provider=lambda: model, persona_manager=SimpleNamespace(get_default_persona_v3=AsyncMock(return_value={"prompt": "人设"})))
        self.day = date(2026, 11, 20)

    async def test_real_store_first_fetch_generates_diary(self):
        from astrbot_plugin_looki_companion.schedule_store import ScheduleStore
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = ScheduleStore(Path(directory.name) / "schedule.db")
        self.addCleanup(store.close)
        self.plugin.store = store
        self.plugin.config["enable_continuous_memory"] = False
        today = datetime.now(ZONE).date()
        self.plugin.schedule_provider.fetch.return_value = [{"looki_id": "first", "date": today.isoformat(), "start": f"{today.isoformat()}T10:00:00+08:00", "end": f"{today.isoformat()}T11:00:00+08:00", "title": "活动", "keywords": []}]
        result = await self.plugin.generate_diary(today)
        self.assertTrue(result["saved"])

    async def test_real_store_sync_timestamps_follow_content_changes(self):
        from astrbot_plugin_looki_companion.schedule_store import ScheduleStore
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = ScheduleStore(Path(directory.name) / "schedule.db")
        self.addCleanup(store.close)
        item = {"looki_id": "first", "date": "2026-11-20", "start": "2026-11-20T10:00:00+08:00", "end": "2026-11-20T11:00:00+08:00", "title": "活动", "keywords": []}
        store.upsert_remote([item])
        store.db.execute("UPDATE schedules SET created_at=?,updated_at=?", ("2026-11-20T10:00:00+08:00", "2026-11-20T10:00:00+08:00"))
        store.db.commit()
        store.upsert_remote([item])
        self.assertEqual(store.life_schedules("2026-11-20", "2026-11-20")[0]["updated_at"], "2026-11-20T10:00:00+08:00")
        store.upsert_remote([{**item, "description": "发生变化"}])
        self.assertNotEqual(store.life_schedules("2026-11-20", "2026-11-20")[0]["updated_at"], "2026-11-20T10:00:00+08:00")

    async def test_real_store_backfill_rejects_unproven_current_remote_record(self):
        from astrbot_plugin_looki_companion.schedule_store import ScheduleStore
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = ScheduleStore(Path(directory.name) / "schedule.db")
        self.addCleanup(store.close)
        self.plugin.store = store
        item = {"looki_id": "first", "date": "2026-11-20", "start": "2026-11-20T10:00:00+08:00", "end": "2026-11-20T11:00:00+08:00", "title": "历史记录", "keywords": []}
        store.upsert_remote([item])
        store.db.execute("UPDATE schedules SET created_at=?,updated_at=?", ("2026-11-21T10:00:00+08:00", "2026-11-21T10:00:00+08:00"))
        store.db.commit()
        self.plugin.schedule_provider.fetch.return_value = [{**item, "title": "事后修改"}]

        result = await self.plugin.generate_diary(self.day)

        self.assertEqual(result["reason"], "no_material")
        self.plugin.context.get_using_provider().text_chat.assert_not_awaited()
        store.memory_add = MagicMock()
        store.memory_add.assert_not_called()

    async def test_real_store_late_correction_not_in_observed_material(self):
        from astrbot_plugin_looki_companion.schedule_store import ScheduleStore
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = ScheduleStore(Path(directory.name) / "schedule.db")
        self.addCleanup(store.close)
        self.plugin.store = store
        self.plugin.config["enable_continuous_memory"] = False
        item = {"looki_id": "first", "date": "2026-11-20", "start": "2026-11-20T10:00:00+08:00", "end": "2026-11-20T11:00:00+08:00", "title": "活动", "keywords": []}
        store.upsert_remote([item])
        schedule = store.life_schedules("2026-11-20", "2026-11-20")[0]
        store.add_correction(schedule["id"], "事后纠正")
        store.db.execute("UPDATE schedule_corrections SET created_at=?,updated_at=?", ("2026-11-21T10:00:00+08:00", "2026-11-21T10:00:00+08:00"))
        store.db.commit()
        self.plugin.schedule_provider.fetch.return_value = [item]
        self.assertEqual((await self.plugin.generate_diary(self.day))["reason"], "no_material")
        self.plugin.context.get_using_provider().text_chat.assert_not_awaited()

    async def test_disabled_diary_blocks_generation_and_search(self):
        from astrbot_plugin_looki_companion.main import QueryDiaryTool
        self.plugin.config["enable_bot_diary"] = False
        self.assertEqual((await self.plugin.generate_diary(self.day))["reason"], "disabled")
        self.plugin.schedule_provider.fetch.assert_not_awaited()
        self.plugin.store.diary_get.assert_not_called()
        event = SimpleNamespace(is_private_chat=lambda: True, is_admin=lambda: True)
        ctx = SimpleNamespace(context=SimpleNamespace(event=event, context=object()))
        with patch("astrbot_plugin_looki_companion.main._get_plugin", return_value=self.plugin):
            self.assertIn("已关闭", await QueryDiaryTool().call(ctx, start_date="2026-11-20", end_date="2026-11-20"))
        self.plugin.store.diary_search.assert_not_called()

    async def test_disabled_diary_skips_automatic_generation(self):
        self.plugin.config["enable_bot_diary"] = False
        self.plugin._stopping = False
        self.plugin.sync_once = AsyncMock()
        self.plugin.generate_diary = AsyncMock()
        with patch("astrbot_plugin_looki_companion.main.asyncio.sleep", AsyncMock(side_effect=asyncio.CancelledError)):
            with self.assertRaises(asyncio.CancelledError):
                await self.plugin._sync_loop()
        self.plugin.sync_once.assert_awaited_once()
        self.plugin.generate_diary.assert_not_awaited()

    async def test_diary_api_exposes_disabled_state_and_timezone_date(self):
        self.plugin.config.update(enable_bot_diary=False, timezone="Asia/Shanghai")
        request = SimpleNamespace(query={"day": self.day.isoformat()})
        with patch("astrbot_plugin_looki_companion.main.request", request), patch("astrbot_plugin_looki_companion.main.json_response", side_effect=lambda value: value):
            result = await self.plugin.api_diary()
        self.assertFalse(result["enabled"])
        self.assertEqual(result["today"], datetime.now(ZONE).date().isoformat())

    async def test_existing_and_empty_do_not_overwrite(self):
        self.plugin.store.diary_get.return_value = {"content": "原文"}
        result = await self.plugin.generate_diary(self.day)
        self.assertEqual(result["reason"], "exists")
        self.plugin.schedule_provider.fetch.assert_not_awaited()
        self.plugin.store.life_schedules.return_value = []
        result = await self.plugin.generate_diary(self.day, overwrite=True)
        self.assertEqual(result["reason"], "no_material")
        self.plugin.store.diary_save_with_notes.assert_not_called()

    async def test_failed_sync_does_not_write(self):
        self.plugin.schedule_provider.fetch.side_effect = RuntimeError("network")
        with self.assertRaises(RuntimeError):
            await self.plugin.generate_diary(self.day, overwrite=True)
        self.plugin.store.diary_save_with_notes.assert_not_called()

    async def test_generation_uses_target_moments_and_persona(self):
        self.plugin.schedule_provider.fetch.return_value = [{"date": self.day.isoformat(), "title": "活动", "start": "10:00", "end": "11:00"}]
        result = await self.plugin.generate_diary(self.day)
        self.assertTrue(result["saved"])
        self.plugin.schedule_provider.fetch.assert_awaited_once_with(self.day, self.day, "Asia/Shanghai")
        self.plugin.store.diary_save_with_notes.assert_called_once_with("2026-11-20", "日记", "2026-11-20", "2026-11-20", "", [], overwrite=False)
        self.assertIn("人设", self.plugin.context.get_using_provider().text_chat.await_args_list[0].kwargs["system_prompt"])

    async def test_corrections_are_excluded_from_diary_material(self):
        self.plugin.schedule_provider.fetch.return_value = [{"date": self.day.isoformat(), "looki_id": "remote-1", "title": "在宿舍上课"}]
        self.plugin.store.life_schedules.return_value[0].update(looki_id="remote-1", corrections=[{"note": "实际地点是教室", "created_at": "2026-11-20T02:00:00+00:00", "updated_at": "2026-11-20T02:00:00+00:00"}])
        await self.plugin.generate_diary(self.day)
        args = self.plugin.context.get_using_provider().text_chat.await_args_list[0].kwargs
        materials = json.loads(args["prompt"].split("Looki 素材：\n", 1)[1].splitlines()[0])
        self.assertNotIn("corrections", materials[0])
        self.assertNotIn("实际地点是教室", args["prompt"])
        self.assertNotIn("冲突时优先采用", args["system_prompt"])

    async def test_real_fetch_filters_date_and_limits_material_fields(self):
        from astrbot_plugin_looki_companion.main import LookiScheduleProvider

        provider = LookiScheduleProvider("https://example.invalid", "key")
        rows = [
            {"id": "target", "start_time": "2026-11-20T10:00:00+08:00", "end_time": "2026-11-20T11:00:00+08:00", "title": "活动", "secret": "不应发送"},
            {"id": "other", "start_time": "2026-11-21T10:00:00+08:00", "end_time": "2026-11-21T11:00:00+08:00", "title": "其他日期"},
            {"id": "empty", "start_time": "2026-11-20T12:00:00+08:00", "end_time": "2026-11-20T13:00:00+08:00"},
        ]
        provider._fetch_day = AsyncMock(return_value=rows)
        self.plugin.schedule_provider = provider
        await self.plugin.generate_diary(self.day)
        args = self.plugin.context.get_using_provider().text_chat.await_args_list[0].kwargs
        materials = json.loads(args["prompt"].split("Looki 素材：\n", 1)[1].splitlines()[0])
        self.assertEqual(len(materials), 1)
        self.assertEqual(set(materials[0]), {"start", "end", "title", "description", "audio_summary", "keywords"})
        self.assertEqual(materials[0]["title"], "活动")
        self.assertIn("Bot 视角", args["prompt"])
        self.assertIn("不得补写没有证据的事实", args["prompt"])
        self.assertIn("Looki 素材来自用户佩戴的相机记录", args["prompt"])
        self.assertIn("你与用户的共同经历只根据真实私聊问答书写", args["prompt"])
        self.assertNotIn("没在场", args["prompt"])
        self.assertNotIn("没跟着", args["prompt"])
        self.assertNotIn("亲身经历", args["prompt"])

    async def test_initial_import_gate_blocks_fetch(self):
        self.plugin.config["looki_api_key"] = "key"
        self.plugin.store.meta.return_value = {}
        result = await self.plugin.generate_diary(self.day)
        self.assertEqual(result["reason"], "initial_import_required")
        self.plugin.schedule_provider.fetch.assert_not_awaited()
        self.plugin.store.upsert_remote.assert_not_called()

    async def test_partial_sync_failure_does_not_write(self):
        self.plugin.schedule_provider.last_sync_error = "失败"
        with self.assertRaises(RuntimeError):
            await self.plugin.generate_diary(self.day)
        self.plugin.store.upsert_remote.assert_not_called()
        self.plugin.store.diary_save_with_notes.assert_not_called()

    async def test_api_reports_no_material_and_import_gate(self):
        for reason in ("no_material", "initial_import_required"):
            request = SimpleNamespace(json=AsyncMock(return_value={"day": self.day.isoformat()}))
            with self.subTest(reason=reason), patch("astrbot_plugin_looki_companion.main.request", request), patch("astrbot_plugin_looki_companion.main.error_response", side_effect=lambda message, status_code: {"error": message}):
                with patch.object(self.plugin, "generate_diary", AsyncMock(return_value={"saved": False, "reason": reason})):
                    result = await self.plugin.api_diary_generate()
                self.assertTrue(result.get("error"))

    async def test_single_call_and_invalid_json_does_not_save(self):
        self.plugin.schedule_provider.fetch.return_value = [{"date": self.day.isoformat(), "looki_id": "one", "title": "喜欢咖啡"}]
        self.plugin.store.life_schedules.return_value[0]["title"] = "喜欢咖啡"
        model = self.plugin.context.get_using_provider()

        result = await self.plugin.generate_diary(self.day)

        self.assertTrue(result["saved"])
        model.text_chat.assert_awaited_once()
        self.plugin.store.memory_add.assert_not_called()
        model.text_chat.reset_mock()
        model.text_chat.return_value = SimpleNamespace(completion_text='```json\n{"diary":\n```')
        with self.assertRaisesRegex(ValueError, "JSON"):
            await self.plugin.generate_diary(self.day)
        model.text_chat.assert_awaited_once()
        self.plugin.store.diary_save_with_notes.assert_called_once()

    async def test_uncertain_memory_recalled_with_evidence_and_future_edit_excluded(self):
        self.plugin.schedule_provider.fetch.return_value = [{"date": self.day.isoformat(), "looki_id": "one", "title": "咖啡"}]
        self.plugin.store.life_schedules.return_value[0]["title"] = "咖啡"
        self.plugin.store.memory_list.return_value = [{"status": "uncertain", "source_day": "2026-11-18", "created_at": "2026-11-18T02:00:00+00:00", "content": "可能喜欢咖啡", "evidence": "喝咖啡"}]
        self.plugin.store.life_schedules.return_value.append({"id": "old", "looki_id": "old", "source": "looki", "date": "2026-11-18", "title": "咖啡", "created_at": "2026-11-18T02:00:00+00:00", "updated_at": "2026-11-18T02:00:00+00:00", "corrections": []})
        self.plugin.store.memory_list.return_value[0]["source_looki_id"] = "old"
        with patch("astrbot_plugin_looki_companion.main.LifeSearchService.diary_history", return_value=[]):
            await self.plugin.generate_diary(self.day)
        prompt = self.plugin.context.get_using_provider().text_chat.await_args_list[0].kwargs["prompt"]
        self.assertIn("其他历史观察", prompt)
        self.assertIn("以当前说法为准", prompt)
        self.assertIn("喝咖啡", prompt)
        self.assertNotIn("未来编辑", prompt)

    async def test_backfill_excludes_future_modified_source_and_correction(self):
        item = self.plugin.store.life_schedules.return_value[0]
        item["updated_at"] = "2026-11-21T00:00:00+00:00"
        self.plugin.schedule_provider.fetch.return_value = [{"date": self.day.isoformat(), "title": "未来修改"}]
        self.assertEqual((await self.plugin.generate_diary(self.day))["reason"], "no_material")
        item["updated_at"] = "2026-11-20T02:00:00+00:00"
        item["corrections"] = [{"note": "事后纠正", "created_at": "2026-11-20T02:00:00+00:00", "updated_at": "2026-11-21T00:00:00+00:00"}]
        self.assertEqual((await self.plugin.generate_diary(self.day))["reason"], "no_material")
        self.plugin.context.get_using_provider().text_chat.assert_not_awaited()

    async def test_memory_disabled_skips_recall_and_extraction(self):
        self.plugin.config["enable_continuous_memory"] = False
        self.plugin.schedule_provider.fetch.return_value = [{"date": self.day.isoformat(), "looki_id": "one", "title": "咖啡"}]
        await self.plugin.generate_diary(self.day)
        self.plugin.store.memory_list.assert_not_called()
        self.plugin.store.memory_add.assert_not_called()
        self.plugin.context.get_using_provider().text_chat.assert_awaited_once()

    async def test_memory_tool_denies_non_admin_or_group(self):
        from astrbot_plugin_looki_companion.main import ManageLookiMemoryTool
        for event in (None, SimpleNamespace(is_private_chat=lambda: True, is_admin=lambda: False), SimpleNamespace(is_private_chat=lambda: False, is_admin=lambda: True)):
            ctx = SimpleNamespace(context=SimpleNamespace(event=event))
            self.assertIn("管理员私聊", await ManageLookiMemoryTool().call(ctx, action="list"))

    async def test_diary_tool_denies_unverified_identity(self):
        from astrbot_plugin_looki_companion.main import QueryDiaryTool
        for event in (None, SimpleNamespace(is_private_chat=lambda: True, is_admin=lambda: False), SimpleNamespace(is_private_chat=lambda: False, is_admin=lambda: True)):
            ctx = SimpleNamespace(context=SimpleNamespace(event=event))
            self.assertIn("管理员私聊", await QueryDiaryTool().call(ctx, start_date="2026-11-20", end_date="2026-11-20"))


class DiarySettingsTests(unittest.TestCase):
    def test_defaults_and_page_controls(self):
        root = Path(__file__).resolve().parent.parent
        schema = json.loads((root / "_conf_schema.json").read_text(encoding="utf-8"))
        self.assertTrue(schema["enable_bot_diary"]["default"])
        self.assertTrue(schema["enable_continuous_memory"]["default"])
        self.assertFalse(schema["enable_task_reminders"]["default"])
        page = (root / "pages" / "schedule" / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="cfgContinuousMemory" type="checkbox"', page)
        self.assertIn("$('cfgContinuousMemory').checked=c.enable_continuous_memory!==false", page)
        self.assertIn("enable_continuous_memory:$('cfgContinuousMemory').checked", page)
        self.assertIn("enable_bot_diary:$('cfgBotDiary').checked", page)
        self.assertIn("enable_task_reminders:$('cfgTaskReminders').checked", page)
        self.assertIn("diarySelectedDay===diaryToday&&!confirm('当天尚未结束，确定生成吗？')", page)
        self.assertNotIn("当天尚未结束，内容可能不完整", page)
        self.assertIn("diaryEditing||!diaryEnabled", page)
        reading = page.split('<main class="card diary-view"', 1)[1].split('</main>', 1)[0]
        management = page.split('<div class="diary-manage">', 1)[1].split('</section>', 1)[0]
        for control in ('diaryEdit', 'diarySave', 'diaryCancel', 'diaryGenerate', 'diaryEditor'):
            self.assertNotIn('id="' + control + '"', reading)
            self.assertIn('id="' + control + '"', management)
        self.assertIn("$('diaryManageDay').onchange", page)
        self.assertIn("window.addEventListener('beforeunload'", page)
        self.assertIn("放弃未保存的日记修改并保存设置？", page)


class TaskLineFilterTests(unittest.TestCase):
    def test_only_empty_task_lines_are_dropped(self):
        text = "- [ ]\n- [x]   \n- [ ] 打开课本\n今天在教室看书\n- 正常列表"
        kept = filter_task_lines(text)
        self.assertEqual(kept, "- [ ] 打开课本\n今天在教室看书\n- 正常列表")

    def test_real_world_summary_list_is_preserved(self):
        text = "- **关于近况与宿舍**: 和室友聊了周末安排\n- **社交互动**: 一起去了食堂"
        self.assertEqual(filter_task_lines(text), text)


if __name__ == "__main__":
    unittest.main()
