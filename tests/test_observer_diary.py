import asyncio
import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from astrbot_plugin_looki_companion.main import INITIAL_IMPORT_META_KEY, LookiCompanionPlugin, QueryDiaryTool
from astrbot_plugin_looki_companion.observer_service import (
    history_context,
    parse_diary_response,
    prepare_observations,
)
from astrbot_plugin_looki_companion.schedule_store import ScheduleStore


UMO = "test:FriendMessage:owner"
OTHER_UMO = "test:FriendMessage:other"


def turn(source_key="message-1", umo=UMO, cid="conversation-1", day="2026-11-20",
         user_text="我今天只喝了一杯咖啡", bot_text="我记住了，是一杯。"):
    return {
        "source_key": source_key,
        "umo": umo,
        "conversation_id": cid,
        "day": day,
        "user_text": user_text,
        "bot_text": bot_text,
        "happened_at": f"{day}T12:00:00+08:00",
    }


def binding(cid="conversation-1", model_override="session-model"):
    return {
        "platform_name": "test",
        "provider_id": "session-provider",
        "provider_override": "",
        "model_override": model_override,
    }

class ObserverResponseTests(unittest.TestCase):
    def test_fenced_json_is_parsed(self):
        payload = parse_diary_response('```json\n{"diary":"今天的日记","observations":[],"superseded_observation_ids":[]}\n```')

        self.assertEqual(payload["diary"], "今天的日记")
        self.assertTrue(payload["structured"])
        self.assertEqual(payload["observations"], [])

    def test_bot_quote_is_not_a_user_statement(self):
        source = {"id": "t", **turn()}
        note = {"source_turn_id": "t", "kind": "user_stated", "content": "用户自述", "evidence": "我记住了"}
        result = prepare_observations({"observations": [note]}, [source])
        self.assertEqual(result["notes"], [])

    def test_plain_diary_remains_supported(self):
        payload = parse_diary_response("没有 JSON 的旧式日记")

        self.assertEqual(payload["diary"], "没有 JSON 的旧式日记")
        self.assertFalse(payload["structured"])

    def test_broken_json_is_diagnosable(self):
        with self.assertRaisesRegex(ValueError, "JSON"):
            parse_diary_response('```json\n{"diary":\n```')

    def test_observation_requires_real_turn_and_verbatim_evidence(self):
        source = {"id": "turn-1", **turn()}
        payload = {
            "observations": [
                {"source_turn_id": "turn-1", "kind": "user_stated", "content": "用户说喝了一杯咖啡", "evidence": "一杯咖啡"},
                {"source_turn_id": "turn-1", "kind": "bot_observation", "content": "没有证据的推测", "evidence": "用户去了月球"},
                {"source_turn_id": "missing", "kind": "user_stated", "content": "无来源", "evidence": "一杯咖啡"},
            ],
            "superseded_observation_ids": ["old-1", "other-user"],
        }

        result = prepare_observations(payload, [source])

        self.assertEqual(len(result["notes"]), 1)
        self.assertEqual(result["notes"][0]["kind"], "user_stated")
        self.assertNotIn("superseded_ids", result)
        self.assertEqual(result["rejected"], 2)

    def test_native_history_excludes_system_tool_and_multimodal_noise(self):
        history = [
            {"role": "system", "content": "秘密系统提示"},
            {"role": "user", "content": [{"type": "text", "text": "真实问题"}, {"type": "image_url", "image_url": {"url": "secret"}}]},
            {"role": "tool", "content": "工具结果"},
            {"role": "assistant", "content": "真实回答"},
        ]

        self.assertEqual(history_context(history), [
            {"role": "user", "content": "真实问题"},
            {"role": "assistant", "content": "真实回答"},
        ])


class ObserverStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = ScheduleStore(Path(self.temp.name) / "test.sqlite3")

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def test_first_private_session_is_bound_and_other_user_is_not_captured(self):
        turn_id = self.store.observer_capture(turn(), binding())

        self.assertIsNotNone(turn_id)
        self.assertEqual(self.store.observer_binding()["umo"], UMO)
        self.assertIsNone(self.store.observer_capture(turn("other-message", OTHER_UMO), binding()))
        self.assertEqual(self.store.observer_turns(OTHER_UMO, "2026-11-20"), [])
        self.assertEqual(len(self.store.observer_turns(UMO, "2026-11-20")), 1)

    def test_capture_is_idempotent(self):
        first = self.store.observer_capture(turn(), binding())
        second = self.store.observer_capture(turn(), binding())

        self.assertEqual(first, second)
        self.assertEqual(len(self.store.observer_turns(UMO, "2026-11-20")), 1)

    def test_new_statement_does_not_supersede_old_observation_and_deduplicates(self):
        first_turn = self.store.observer_capture(turn(), binding())
        second_turn = self.store.observer_capture(turn("message-2", user_text="我喝的不是咖啡，而是茶"), binding())
        first = self.store.observer_save_notes(UMO, [{
            "source_turn_id": first_turn, "day": "2026-11-20", "kind": "user_stated",
            "content": "用户说喝的是咖啡", "evidence": "咖啡",
        }])

        duplicate = self.store.observer_save_notes(UMO, [{
            "source_turn_id": first_turn, "day": "2026-11-20", "kind": "user_stated",
            "content": "用户说喝的是咖啡", "evidence": "咖啡",
        }])
        corrected = self.store.observer_save_notes(UMO, [{
            "source_turn_id": second_turn, "day": "2026-11-20", "kind": "user_stated",
            "content": "用户纠正说喝的是茶", "evidence": "我喝的不是咖啡，而是茶",
        }])

        active = self.store.observer_notes(UMO)
        all_notes = self.store.observer_notes(UMO, include_superseded=True)
        self.assertEqual(first["saved"], 1)
        self.assertEqual(duplicate["duplicates"], 1)
        self.assertEqual(corrected["saved"], 1)
        self.assertEqual([row["content"] for row in active], ["用户纠正说喝的是茶", "用户说喝的是咖啡"])
        self.assertEqual({row["status"] for row in all_notes}, {"active"})

    def test_new_statement_and_bot_only_statement_validation(self):
        old_turn = self.store.observer_capture(turn(), binding())
        old = {"source_turn_id": old_turn, "kind": "user_stated", "content": "用户喝咖啡", "evidence": "咖啡"}
        self.store.observer_save_notes(UMO, [old])
        new_turn = self.store.observer_capture(turn("2", user_text="不是周三，而是周四"), binding())
        new = dict(old, source_turn_id=new_turn, content="用户说周四", evidence="不是周三，而是周四")
        forged = dict(new, content="用户说记住了", evidence="我记住了")
        result = self.store.observer_save_notes(UMO, [new, forged])
        self.assertEqual(result, {"saved": 1, "duplicates": 0, "invalid": 1})
        self.assertEqual(len(self.store.observer_notes(UMO)), 2)

    def test_deleting_source_invalidates_derived_observation(self):
        turn_id = self.store.observer_capture(turn(), binding())
        self.store.observer_save_notes(UMO, [{
            "source_turn_id": turn_id, "day": "2026-11-20", "kind": "bot_observation",
            "content": "Bot 观察到用户提到咖啡", "evidence": "咖啡",
        }])

        invalidated = self.store.observer_delete_turn(turn_id)

        self.assertEqual(invalidated, 1)
        self.assertEqual(self.store.observer_notes(UMO), [])
        self.assertEqual(self.store.observer_turns(UMO, "2026-11-20"), [])

    def test_legacy_eighteen_diaries_remain_readable(self):
        for number in range(18):
            day = f"2026-11-{number + 1:02d}"
            self.store.diary_save(day, f"历史日记 {number}", day, day)

        self.store.observer_capture(turn(), binding())

        self.assertEqual(self.store.diary_density(2026, 11), {f"2026-11-{number + 1:02d}": 1 for number in range(18)})
        self.assertEqual(self.store.diary_get("2026-11-01")["content"], "历史日记 0")
    def test_v13_migration_preserves_18_diaries_and_legacy_memories(self):
        legacy = ScheduleStore(Path(self.temp.name) / "legacy.sqlite3")
        try:
            legacy.upsert_remote([{
                "looki_id": "looki-1", "date": "2026-11-20",
                "start": "2026-11-20T09:00:00+08:00", "end": "2026-11-20T10:00:00+08:00",
                "title": "喜欢咖啡", "keywords": ["咖啡"],
            }])
            for number in range(1, 19):
                day = f"2026-11-{number:02d}"
                legacy.diary_save(day, f"旧日记 {number}", day, day)
            legacy.memory_add("喜欢咖啡", "looki-1", "2026-11-20", "咖啡", "uncertain")
            with legacy.db:
                legacy.db.executescript("""
                    DROP TABLE observer_notes;
                    DROP TABLE observer_turns;
                    DELETE FROM sync_meta WHERE key='observer_binding_v1';
                    PRAGMA user_version=13;
                """)
        finally:
            legacy.close()

        migrated = ScheduleStore(Path(self.temp.name) / "legacy.sqlite3")
        try:
            self.assertEqual(len(migrated.diary_density(2026, 11)), 18)
            self.assertEqual(migrated.diary_get("2026-11-18")["content"], "旧日记 18")
            self.assertEqual(migrated.memory_list("2026-11-21", 20)[0]["content"], "喜欢咖啡")
            self.assertEqual(migrated.observer_binding(), {})
            self.assertEqual(migrated.observer_turns(UMO, "2026-11-20"), [])
        finally:
            migrated.close()


class ObserverGenerationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = ScheduleStore(Path(self.temp.name) / "test.sqlite3")
        self.store.set_meta(INITIAL_IMPORT_META_KEY, "skipped")
        self.turn_id = self.store.observer_capture(turn(), binding())

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def plugin(self, response_text, continuous=True):
        plugin = LookiCompanionPlugin.__new__(LookiCompanionPlugin)
        plugin.config = {
            "looki_api_key": "fake",
            "enable_bot_diary": True,
            "enable_continuous_memory": continuous,
            "timezone": "Asia/Shanghai",
        }
        plugin.store = self.store
        plugin._sync_lock = asyncio.Lock()
        plugin._diary_lock = asyncio.Lock()
        plugin.schedule_provider = SimpleNamespace(fetch=AsyncMock(return_value=[]), last_sync_error="")
        provider = SimpleNamespace(text_chat=AsyncMock(return_value=SimpleNamespace(completion_text=response_text)))
        conversation = SimpleNamespace(
            cid="conversation-1", user_id=UMO, persona_id="session-persona",
            history=json.dumps([{"role": "user", "content": "昨天的共同经历"}, {"role": "assistant", "content": "我记得"}]),
        )
        context = SimpleNamespace(
            get_using_provider=MagicMock(return_value=provider),
            get_provider_by_id=MagicMock(return_value=provider),
            get_config=MagicMock(return_value={"provider_settings": {}}),
            persona_manager=SimpleNamespace(resolve_selected_persona=AsyncMock(
                return_value=("session-persona", {"prompt": "真实会话人格"}, None, False)
            )),
            conversation_manager=SimpleNamespace(
                get_curr_conversation_id=AsyncMock(return_value="conversation-1"),
                get_conversation=AsyncMock(return_value=conversation),
            ),
        )
        plugin.context = context
        return plugin, provider, context

    def test_generation_uses_session_identity_history_and_one_model_call(self):
        response = "```json\n" + json.dumps({
            "diary": "基于真实经历的日记",
            "observations": [{
                "source_turn_id": self.turn_id, "kind": "user_stated",
                "content": "用户说当天喝了一杯咖啡", "evidence": "一杯咖啡",
            }],
            "superseded_observation_ids": [],
        }, ensure_ascii=False) + "\n```"
        plugin, provider, context = self.plugin(response)

        result = asyncio.run(plugin.generate_diary(date(2026, 11, 20), umo=UMO))

        self.assertTrue(result["saved"])
        self.assertEqual(result["observations"], 1)
        self.assertEqual(provider.text_chat.await_count, 1)
        kwargs = provider.text_chat.await_args.kwargs
        self.assertEqual(kwargs["system_prompt"], "真实会话人格")
        self.assertEqual(kwargs["model"], "session-model")
        self.assertEqual(kwargs["contexts"], [
            {"role": "user", "content": "我今天只喝了一杯咖啡"},
            {"role": "assistant", "content": "我记住了，是一杯。"},
        ])
        self.assertNotIn("session_id", kwargs)
        self.assertNotIn("func_tool", kwargs)
        self.assertNotIn("superseded_observation_ids", kwargs["prompt"])
        self.assertNotIn("用户纠正优先", kwargs["prompt"])
        context.get_using_provider.assert_called_once_with(umo=UMO)
        self.assertTrue(all(call.args == (UMO, "conversation-1") and call.kwargs == {"create_if_not_exists": False}
                            for call in context.conversation_manager.get_conversation.await_args_list))
        self.assertEqual(result["identity"]["persona_id"], "session-persona")
        self.assertEqual(self.store.diary_get("2026-11-20")["content"], "基于真实经历的日记")
        self.assertEqual(self.store.observer_notes(UMO)[0]["content"], "用户说当天喝了一杯咖啡")
        again = asyncio.run(plugin.generate_diary(date(2026, 11, 20), umo=UMO))
        self.assertEqual(again["reason"], "exists")
        self.assertEqual(provider.text_chat.await_count, 1)
        self.assertEqual(len(self.store.observer_notes(UMO)), 1)

    def test_historical_diary_excludes_future_chat_and_observations(self):
        plugin, provider, _ = self.plugin('{"diary":"历史日记","observations":[]}')
        self.store.observer_save_notes(UMO, [{
            "source_turn_id": self.turn_id, "kind": "user_stated",
            "content": "事后才提取的咖啡观察", "evidence": "咖啡",
        }])
        later = self.store.observer_capture(turn("future", day="2026-11-21", user_text="明天才知道的秘密"), binding())
        self.store.observer_save_notes(UMO, [{
            "source_turn_id": later, "kind": "user_stated", "content": "未来秘密", "evidence": "秘密",
        }])
        with self.store.db:
            self.store.db.execute("UPDATE observer_notes SET created_at='2026-11-20T10:00:00+08:00' WHERE source_turn_id=?", (later,))

        asyncio.run(plugin.generate_diary(date(2026, 11, 20), umo=UMO))

        kwargs = provider.text_chat.await_args.kwargs
        self.assertNotIn("未来秘密", kwargs["prompt"])
        self.assertNotIn("事后才提取", kwargs["prompt"])
        self.assertEqual(kwargs["contexts"], [
            {"role": "user", "content": "我今天只喝了一杯咖啡"},
            {"role": "assistant", "content": "我记住了，是一杯。"},
        ])

    def test_deleted_conversation_cannot_generate_diary(self):
        plugin, provider, context = self.plugin('{"diary":"不应生成","observations":[]}')
        context.conversation_manager.get_conversation.return_value = None
        result = asyncio.run(plugin.generate_diary(date(2026, 11, 20), umo=UMO))
        self.assertEqual(result["reason"], "no_material")
        provider.text_chat.assert_not_awaited()
        self.assertEqual(self.store.observer_turns(UMO, "2026-11-20"), [])

    def test_deleting_conversation_during_model_call_does_not_save(self):
        plugin, provider, context = self.plugin("")
        async def respond(**kwargs):
            context.conversation_manager.get_conversation.return_value = None
            return SimpleNamespace(completion_text='{"diary":"已删除来源","observations":[]}')
        provider.text_chat.side_effect = respond
        result = asyncio.run(plugin.generate_diary(date(2026, 11, 20), umo=UMO))
        self.assertFalse(result["saved"])
        self.assertIsNone(self.store.diary_get("2026-11-20"))

    def test_existing_foreign_diary_is_not_returned_or_overwritten(self):
        self.store.diary_save("2026-11-20", "别人的私密正文", "2026-11-20", "2026-11-20", owner_umo=OTHER_UMO)
        plugin, provider, _ = self.plugin("不应调用")
        for overwrite in (False, True):
            result = asyncio.run(plugin.generate_diary(date(2026, 11, 20), overwrite=overwrite, umo=UMO))
            self.assertFalse(result["saved"])
            self.assertEqual(result["reason"], "owner_conflict")
            self.assertNotIn("别人的私密正文", json.dumps(result, ensure_ascii=False))
        provider.text_chat.assert_not_awaited()

    def test_continuous_memory_rejects_plain_text_before_saving(self):
        plugin, provider, _ = self.plugin("旧版纯文本日记")
        plugin.config["enable_continuous_memory"] = True

        with self.assertRaisesRegex(ValueError, "未按 JSON"):
            asyncio.run(plugin.generate_diary(date(2026, 11, 20), umo=UMO))

        self.assertEqual(provider.text_chat.await_count, 1)
        self.assertIsNone(self.store.diary_get("2026-11-20"))

    def test_4_30_3_persona_signature_and_provider_override(self):
        plugin, default_provider, _ = self.plugin("不应使用默认 Provider")
        special_provider = SimpleNamespace(
            meta=lambda: SimpleNamespace(id="special-provider", model="special-model"),
            text_chat=AsyncMock(return_value=SimpleNamespace(completion_text='{"diary":"指定 Provider 的日记"}')),
        )
        plugin.context.get_provider_by_id = MagicMock(return_value=special_provider)
        binding_data = self.store.observer_binding()
        binding_data["provider_override"] = "special-provider"
        self.store.set_meta("observer_binding_v1", json.dumps(binding_data, ensure_ascii=False))

        async def resolve_selected_persona(*, umo, platform_name):
            self.assertEqual(umo, UMO)
            self.assertEqual(platform_name, "test")
            return ("new-persona", {"prompt": "新版会话人格"}, False)

        plugin.context.persona_manager = SimpleNamespace(resolve_selected_persona=resolve_selected_persona)
        result = asyncio.run(plugin.generate_diary(date(2026, 11, 20), umo=UMO))

        plugin.context.get_provider_by_id.assert_called_once_with("special-provider")
        plugin.context.get_using_provider.assert_not_called()
        default_provider.text_chat.assert_not_awaited()
        kwargs = special_provider.text_chat.await_args.kwargs
        self.assertEqual(kwargs["system_prompt"], "新版会话人格")
        self.assertNotIn("conversation_persona_id", kwargs)
        self.assertEqual(result["identity"]["persona_id"], "new-persona")

    def test_no_material_means_no_model_request(self):
        empty = ScheduleStore(Path(self.temp.name) / "empty.sqlite3")
        empty.set_meta(INITIAL_IMPORT_META_KEY, "skipped")
        plugin, provider, _ = self.plugin("不应调用")
        plugin.store = empty

        result = asyncio.run(plugin.generate_diary(date(2026, 11, 20)))
        empty.close()

        self.assertEqual(result["reason"], "no_material")
        provider.text_chat.assert_not_awaited()

    def test_continuous_memory_off_disables_capture_and_observations(self):
        response = json.dumps({
            "diary": "只写日记",
            "observations": [{"source_turn_id": self.turn_id, "kind": "user_stated", "content": "不应保存", "evidence": "咖啡"}],
        }, ensure_ascii=False)
        plugin, provider, _ = self.plugin(response, continuous=False)

        result = asyncio.run(plugin.generate_diary(date(2026, 11, 20), umo=UMO))

        self.assertTrue(result["saved"])
        self.assertEqual(result["observations"], 0)
        self.assertEqual(self.store.observer_notes(UMO), [])
        self.assertNotIn("superseded_observation_ids", provider.text_chat.await_args.kwargs["prompt"])


class ObserverInteractionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = ScheduleStore(Path(self.temp.name) / "test.sqlite3")
        self.provider = SimpleNamespace(text_chat=AsyncMock())
        self.plugin = LookiCompanionPlugin.__new__(LookiCompanionPlugin)
        self.plugin.config = {
            "enable_continuous_memory": True,
            "enable_bot_diary": True,
            "clue_scope": "关闭",
            "timezone": "Asia/Shanghai",
        }
        self.plugin.store = self.store
        self.plugin._pending_observer = {}
        self.plugin.context = SimpleNamespace(
            get_using_provider=MagicMock(return_value=self.provider),
            conversation_manager=SimpleNamespace(
                get_curr_conversation_id=AsyncMock(return_value="conversation-1"),
                get_conversation=AsyncMock(return_value=SimpleNamespace(user_id=UMO)),
            ),
        )

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def event(self, umo=UMO, text="我今天喝了一杯咖啡", private=True, message_id="1"):
        return SimpleNamespace(
            unified_msg_origin=umo, message_str=text,
            message_obj=SimpleNamespace(message_id=message_id),
            is_admin=lambda: True,
            is_private_chat=lambda: private,
            get_message_str=lambda: text,
            get_platform_name=lambda: "test",
            get_extra=lambda key: "",
        )

    def request(self, umo=UMO):
        return SimpleNamespace(
            conversation=SimpleNamespace(cid="conversation-1", user_id=umo),
            model="session-model", extra_user_content_parts=[],
        )

    def test_recall_does_not_filter_old_note_as_automatic_correction(self):
        old = self.store.observer_capture(turn(user_text='水彩画叫《蓝色港口》'), binding())
        for n in range(14):
            self.store.observer_capture(turn(str(n), user_text='随便聊聊'), binding())
        new = self.store.observer_capture(turn('correction', user_text='我刚才说错了，水彩画的最终名字是《雨后码头》，不是《蓝色港口》。'), binding())
        self.store.observer_save_notes(UMO, [
            dict(source_turn_id=new, kind='user_stated', content='水彩画已更名', evidence='雨后码头'),
            dict(source_turn_id=old, kind='user_stated', content='水彩画叫蓝色港口', evidence='蓝色港口'),
        ])
        req = self.request()
        asyncio.run(self.plugin._add_observer_notes(self.event(text='水彩画最后叫什么名字？'), req))
        text = req.extra_user_content_parts[0].text
        self.assertIn('雨后码头', text)
        self.assertIn('蓝色港口', text)
        self.assertNotIn('最新纠正', text)
        self.assertEqual(self.store.observer_turns(UMO, '2026-11-20', 12)[-1]['id'], new)

    def seed_note(self):
        turn_id = self.store.observer_capture(turn(), binding())
        self.store.observer_save_notes(UMO, [{
            "source_turn_id": turn_id, "kind": "user_stated",
            "content": "用户喜欢咖啡", "evidence": "咖啡",
        }])
        self.store.diary_save("2026-11-20", "当天聊到咖啡", "2026-11-20", "2026-11-20", owner_umo=UMO)

    def test_capture_binds_only_after_successful_response_and_respects_off_switch(self):
        event = self.event()
        asyncio.run(self.plugin.add_schedule_clues(event, self.request()))
        self.assertEqual(self.store.observer_binding(), {})
        self.assertEqual(self.store.observer_turns(UMO, "2026-11-20"), [])

        asyncio.run(self.plugin.capture_observer_response(event, SimpleNamespace(completion_text="我记住了，是一杯", role="")))
        self.assertEqual(self.store.observer_binding()["umo"], UMO)
        self.assertEqual(self.store.observer_binding()["model_override"], "session-model")
        self.assertEqual(len(self.store.observer_turns(UMO, date.today().isoformat())), 1)

        other = self.event(umo=OTHER_UMO, message_id="2")
        asyncio.run(self.plugin.add_schedule_clues(other, self.request(OTHER_UMO)))
        asyncio.run(self.plugin.capture_observer_response(other, SimpleNamespace(completion_text="不应写入", role="")))
        self.assertEqual(self.store.observer_turns(OTHER_UMO, "2026-11-20"), [])

        self.plugin.config["enable_continuous_memory"] = False
        disabled = self.event(message_id="3")
        asyncio.run(self.plugin.add_schedule_clues(disabled, self.request()))
        asyncio.run(self.plugin.capture_observer_response(disabled, SimpleNamespace(completion_text="不应写入", role="")))
        self.assertEqual(len(self.store.observer_turns(UMO, date.today().isoformat())), 1)
        self.assertEqual(self.plugin._pending_observer, {})
        self.provider.text_chat.assert_not_awaited()

    def test_error_response_does_not_bind(self):
        event = self.event()
        asyncio.run(self.plugin._capture_observer_request(event, self.request()))
        asyncio.run(self.plugin.capture_observer_response(event, SimpleNamespace(completion_text="失败", role="err")))
        self.assertEqual(self.store.observer_binding(), {})
        self.assertEqual(self.store.observer_turns(UMO, "2026-11-20"), [])

    def test_recall_is_relevant_private_and_same_umo(self):
        self.seed_note()
        req = self.request()
        asyncio.run(self.plugin._add_observer_notes(self.event(text="还记得咖啡吗"), req))
        self.assertEqual(len(req.extra_user_content_parts), 1)
        self.assertIn("用户自述", req.extra_user_content_parts[0].text)
        self.assertIn("咖啡", req.extra_user_content_parts[0].text)

        unrelated = self.request()
        asyncio.run(self.plugin._add_observer_notes(self.event(text="今天天气怎么样"), unrelated))
        self.assertEqual(unrelated.extra_user_content_parts, [])
        other = self.request(OTHER_UMO)
        asyncio.run(self.plugin._add_observer_notes(self.event(umo=OTHER_UMO, text="还记得咖啡吗"), other))
        self.assertEqual(other.extra_user_content_parts, [])
        group = self.request()
        asyncio.run(self.plugin._add_observer_notes(self.event(text="还记得咖啡吗", private=False), group))
        self.assertEqual(group.extra_user_content_parts, [])

    def test_deleted_conversation_is_not_recalled_and_other_conversation_survives(self):
        self.seed_note()
        other = self.store.observer_capture(turn("other-cid", cid="conversation-2"), binding())
        self.store.observer_save_notes(UMO, [{"source_turn_id": other, "kind": "user_stated", "content": "还记得一杯咖啡", "evidence": "咖啡"}])
        self.plugin.context.conversation_manager.get_conversation = AsyncMock(
            side_effect=lambda umo, cid, **kwargs: SimpleNamespace(user_id=UMO) if cid == "conversation-2" else None
        )
        req = self.request()
        asyncio.run(self.plugin._add_observer_notes(self.event(text="咖啡"), req))
        self.assertNotIn("用户喜欢咖啡", req.extra_user_content_parts[0].text)
        self.assertIn("还记得一杯咖啡", req.extra_user_content_parts[0].text)
        self.assertEqual(len(self.store.observer_turns(UMO, "2026-11-20")), 1)

    def test_rebinding_never_exposes_previous_or_legacy_diary(self):
        self.seed_note()
        self.store.diary_save("2026-11-19", "无归属的旧日记", "2026-11-19", "2026-11-19")
        self.store.observer_delete_session(UMO)
        self.store.observer_capture(turn("other", umo=OTHER_UMO, cid="other"), binding())
        ctx = SimpleNamespace(context=SimpleNamespace(event=self.event(umo=OTHER_UMO), context=object()))
        with patch("astrbot_plugin_looki_companion.main._get_plugin", return_value=self.plugin):
            result = json.loads(asyncio.run(QueryDiaryTool().call(ctx, start_date="2026-11-19", end_date="2026-11-20")))
        self.assertEqual(result["diaries"], [])

    def test_diary_tool_returns_same_umo_observations_only(self):
        self.seed_note()
        event = self.event(text="咖啡")
        context = SimpleNamespace(context=SimpleNamespace(event=event, context=object()))
        tool = QueryDiaryTool()
        with patch("astrbot_plugin_looki_companion.main._get_plugin", return_value=self.plugin):
            payload = json.loads(asyncio.run(tool.call(context, start_date="2026-11-20", end_date="2026-11-20", query="咖啡")))
            self.assertEqual(payload["diaries"][0]["content"], "当天聊到咖啡")
            self.assertEqual(payload["observations"][0]["kind"], "user_stated")

            other_context = SimpleNamespace(context=SimpleNamespace(event=self.event(umo=OTHER_UMO), context=object()))
            denied = asyncio.run(tool.call(other_context, start_date="2026-11-20", end_date="2026-11-20"))
            self.assertIn("只有观察者日记绑定", denied)

            self.plugin.config["enable_continuous_memory"] = False
            legacy = json.loads(asyncio.run(tool.call(context, start_date="2026-11-20", end_date="2026-11-20")))
            self.assertNotIn("observations", legacy)

            self.store.set_meta("observer_binding_v1", "")
            unbound = asyncio.run(tool.call(context, start_date="2026-11-20", end_date="2026-11-20"))
            self.assertIn("只有观察者日记绑定", unbound)


if __name__ == "__main__":
    unittest.main()
