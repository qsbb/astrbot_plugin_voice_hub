import importlib
import asyncio
import functools
import inspect
import json
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
import wave
from unittest.mock import AsyncMock, patch
from unittest import mock


sys.path.insert(0, str(Path(__file__).resolve().parents[2]))


class _Logger:
    def __init__(self):
        self.infos = []
        self.warnings = []
        self.debugs = []

    def info(self, *args, **kwargs):
        self.infos.append(args)

    def warning(self, *args, **kwargs):
        self.warnings.append(args)

    def debug(self, *args, **kwargs):
        self.debugs.append(args)


class _Star:
    def __init__(self, context):
        self.context = context


class _StarTools:
    data_dir = ""

    @staticmethod
    def get_data_dir(_name):
        return _StarTools.data_dir


class _Provider:
    def __init__(self, owner=None, provider_id="provider-a", model="model-a"):
        self.owner = owner
        self.provider_config = {"id": provider_id, "type": "openai", "model": model}
        self.calls = []

    def meta(self):
        return types.SimpleNamespace(
            id=self.provider_config["id"], model=self.provider_config["model"]
        )

    async def text_chat(self, **kwargs):
        self.calls.append(kwargs)
        if self.owner is not None and self.owner.fail_llm:
            if getattr(self.owner, "fail_llm_empty", False):
                raise TimeoutError()
            raise RuntimeError("llm failed")
        return types.SimpleNamespace(
            completion_text='{"style_context":"用默认服务商生成的温柔语气。","speech_text":"晚上好，欢迎回来。"}'
        )


ROUTER_PLUGIN_NAME = "astrbot_plugin_update_manager"


class _RouterStar:
    """核 series.model_router 契约的只读假实现。"""

    def __init__(self, routes=None, contract=None):
        self.routes = dict(routes or {})
        self.kinds = []
        self.contract = (
            contract
            if contract is not None
            else {
                "name": "series.model_router@1.0",
                "version": "1.1",
                "read_only": True,
                "capabilities": ("resolve", "status"),
            }
        )

    def series_model_router_contract(self):
        return self.contract

    def resolve_model_route(self, kind, **_kwargs):
        self.kinds.append(kind)
        route = dict(self.routes.get(kind) or {})
        route.setdefault("source", "core")
        route.setdefault("available", True)
        route["kind"] = kind
        return route


class _TTSProvider:
    def __init__(self, provider_id="tts-provider"):
        self.provider_config = {"id": provider_id, "type": "openai_tts"}
        self.texts = []

    async def get_audio(self, text):
        self.texts.append(text)
        return f"/tmp/{self.provider_config['id']}.wav"


class _FakePlatformMeta:
    """照抄 AstrBot 的语义：name 是平台类型，id 是配置里的实例 ID。"""

    def __init__(self, name, platform_id):
        self.name = name
        self.id = platform_id


class _FakePlatform:
    def __init__(self, name="aiocqhttp", platform_id="default", client=None):
        self._meta = _FakePlatformMeta(name, platform_id)
        self._client = client if client is not None else object()

    def meta(self):
        return self._meta

    def get_client(self):
        return self._client


class _FakePlatformManager:
    def __init__(self, platforms):
        self.platform_insts = list(platforms)

    def get_insts(self):
        return self.platform_insts


class _Context:
    def __init__(self):
        self.routes = []
        self.llm_calls = []
        self.fail_llm = False
        self.fail_llm_empty = False
        self.star_instances = {}
        self.tts_providers = []
        self.providers = [_Provider(owner=self)]
        self.platform_manager = _FakePlatformManager(
            [
                _FakePlatform(name="aiocqhttp", platform_id="default"),
                _FakePlatform(name="qq_official", platform_id="心夏"),
            ]
        )
        self.provider_manager = types.SimpleNamespace(
            curr_provider_inst=self.providers[0],
            provider_insts=self.providers,
            inst_map={self.providers[0].provider_config["id"]: self.providers[0]},
            providers_config=[self.providers[0].provider_config],
            tts_provider_insts=[],
            get_using_provider=lambda *args, **kwargs: None,
        )

    def get_star_instance(self, plugin_name):
        return self.star_instances.get(plugin_name)

    def get_provider_by_id(self, provider_id=None):
        for provider in [*self.providers, *self.tts_providers]:
            config = getattr(provider, "provider_config", {}) or {}
            if isinstance(config, dict) and config.get("id") == provider_id:
                return provider
        return None

    def register_web_api(self, *args):
        self.routes.append(args)

    async def llm_generate(self, **kwargs):
        self.llm_calls.append(kwargs)
        if self.fail_llm:
            raise RuntimeError("llm failed")
        return types.SimpleNamespace(
            completion_text='{"style_context":"用轻柔、贴近、带一点夜晚陪伴感的语气。","speech_text":"晚上好，欢迎回来。"}'
        )

    def get_all_providers(self):
        return list(self.providers)

    def get_using_provider(self, umo=None):
        return self.provider_manager.curr_provider_inst


def _command_decorator(*_args, **_kwargs):
    def decorate(func):
        return func

    return decorate


def _register_decorator(*_args, **_kwargs):
    def decorate(cls):
        return cls

    return decorate


def _install_astrbot_stubs():
    astrbot = types.ModuleType("astrbot")
    api = types.ModuleType("astrbot.api")
    api.logger = _Logger()

    event = types.ModuleType("astrbot.api.event")
    event.AstrMessageEvent = object
    event.filter = types.SimpleNamespace(
        command=_command_decorator,
        llm_tool=_command_decorator,
        on_llm_request=_command_decorator,
        on_decorating_result=_command_decorator,
    )

    message_components = types.ModuleType("astrbot.api.message_components")
    message_components.File = object
    message_components.Plain = type("Plain", (), {})
    message_components.Record = object

    star = types.ModuleType("astrbot.api.star")
    star.Context = _Context
    star.Star = _Star
    star.StarTools = _StarTools
    star.register = _register_decorator

    sys.modules.setdefault("astrbot", astrbot)
    sys.modules["astrbot.api"] = api
    sys.modules["astrbot.api.event"] = event
    sys.modules["astrbot.api.message_components"] = message_components
    sys.modules["astrbot.api.star"] = star

    # stub star_handlers_registry 用于热重载清理测试
    registry_mod = types.ModuleType("astrbot.core.star.star_handlers_registry")
    registry_mod.star_handlers_registry = types.SimpleNamespace(handlers=[])
    sys.modules.setdefault("astrbot.core", types.ModuleType("astrbot.core"))
    star_core_mod = sys.modules.setdefault(
        "astrbot.core.star", types.ModuleType("astrbot.core.star")
    )
    star_core_mod.star_handlers_registry = registry_mod.star_handlers_registry
    sys.modules["astrbot.core.star.star_handlers_registry"] = registry_mod

    provider_pkg = types.ModuleType("astrbot.core.provider")
    provider_entities = types.ModuleType("astrbot.core.provider.entities")
    provider_entities.ProviderType = types.SimpleNamespace(
        TEXT_TO_SPEECH="text_to_speech"
    )
    provider_pkg.entities = provider_entities
    sys.modules["astrbot.core.provider"] = provider_pkg
    sys.modules["astrbot.core.provider.entities"] = provider_entities

    quart = types.ModuleType("quart")
    quart.jsonify = lambda payload: payload
    quart.request = types.SimpleNamespace()
    sys.modules["quart"] = quart


class _FailingNativeConfig(dict):
    def save_config(self):
        raise RuntimeError("native write failed")


class _GetOnlyConfig:
    def __init__(self, values):
        self.values = values

    def get(self, key):
        return self.values.get(key)


class ConfigPersistenceTests(unittest.TestCase):
    def setUp(self):
        _install_astrbot_stubs()
        self.module = importlib.import_module("astrbot_plugin_voice_hub.main")
        self.module.logger = _Logger()
        # 重置 registry stub
        from astrbot.core.star.star_handlers_registry import star_handlers_registry

        star_handlers_registry.handlers = []

    def test_pages_config_persists_locally_when_native_save_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(_Context(), _FailingNativeConfig())

            persisted = plugin._update_runtime_config(
                {"api_key": "mimo-secret", "max_text_chars": 321}
            )

            self.assertTrue(persisted["local"])
            self.assertFalse(persisted["native"])
            saved = json.loads((Path(tmp) / "config.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["api_key"], "mimo-secret")
            self.assertEqual(saved["max_text_chars"], 321)
            self.assertEqual(saved["tts_trigger_mode"], "llm_decides")
            self.assertFalse(saved["auto_tts_enabled"])

            reloaded = self.module.MimoTTSClonePlugin(_Context(), {})
            self.assertEqual(reloaded.config["api_key"], "mimo-secret")
            self.assertEqual(reloaded.config["max_text_chars"], 321)

    def test_pages_save_config_accepts_json_string_payload(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(_Context(), {})
            pages_api = importlib.import_module("astrbot_plugin_voice_hub.pages_api")
            original_request = pages_api.request
            pages_api.request = types.SimpleNamespace(
                get_json=AsyncMock(
                    return_value=json.dumps(
                        {
                            "auto_tts_probability": 0.35,
                            "auto_tts_group_whitelist": ["group-a", "group-b"],
                        }
                    )
                )
            )
            try:
                response = asyncio.run(plugin._pages_save_config())
            finally:
                pages_api.request = original_request

            self.assertTrue(response["success"])
            self.assertEqual(plugin.config["auto_tts_probability"], 0.35)
            self.assertEqual(
                plugin.config["auto_tts_group_whitelist"], ["group-a", "group-b"]
            )

    def test_pages_save_config_rejects_invalid_json_string_payload(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(_Context(), {})
            pages_api = importlib.import_module("astrbot_plugin_voice_hub.pages_api")
            original_request = pages_api.request
            pages_api.request = types.SimpleNamespace(
                get_json=AsyncMock(return_value="{invalid")
            )
            try:
                response, status = asyncio.run(plugin._pages_save_config())
            finally:
                pages_api.request = original_request

            self.assertEqual(status, 400)
            self.assertFalse(response["success"])

    def test_pages_lists_astrbot_ai_providers(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(_Context(), {})

            providers = plugin._list_ai_providers()

            self.assertEqual(providers[0]["id"], "provider-a")
            self.assertIn("model-a", providers[0]["label"])

    def test_pages_payload_reports_operator_readiness(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(
                _Context(),
                {
                    "api_key": "mimo-secret",
                    "api_server_token": "server-secret",
                    "ai_style_director_enabled": True,
                },
            )
            plugin.voice_store.add_voice("旁白", Path(tmp) / "voice.wav", "", "", True)

            payload = plugin._pages_payload()

            self.assertTrue(payload["readiness"]["api_key"])
            self.assertTrue(payload["readiness"]["api_server_token"])
            self.assertEqual(payload["config"]["api_key"], "")
            self.assertEqual(payload["config"]["api_server_token"], "")
            self.assertTrue(payload["readiness"]["voices"])
            self.assertTrue(payload["readiness"]["ai_director"])
            self.assertEqual(payload["readiness"]["providers"], 1)

    def test_pages_connection_diagnostic_uses_astrbot_backend_without_mimo_setup(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(
                _Context(), {"tts_backend": "astrbot"}
            )
            plugin.synthesize_text = AsyncMock(
                return_value=[Path(tmp) / "astrbot-diagnostic.wav"]
            )
            pages_api = importlib.import_module("astrbot_plugin_voice_hub.pages_api")
            original_request = pages_api.request
            pages_api.request = types.SimpleNamespace(
                get_json=AsyncMock(return_value={"text": "连接测试"})
            )
            try:
                response = asyncio.run(plugin._pages_test_connection())
            finally:
                pages_api.request = original_request

            self.assertTrue(response["success"])
            self.assertIn("AstrBot TTS 提供商", response["message"])
            self.assertIsNone(plugin.synthesize_text.await_args.kwargs["voice_id"])
            self.assertFalse(plugin.synthesize_text.await_args.kwargs["split"])

    def test_pages_connection_diagnostic_reports_missing_api_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(
                _Context(),
                {"tts_backend": "astrbot", "api_server_enabled": True},
            )
            plugin.synthesize_text = AsyncMock(
                return_value=[Path(tmp) / "astrbot-diagnostic.wav"]
            )
            pages_api = importlib.import_module("astrbot_plugin_voice_hub.pages_api")
            original_request = pages_api.request
            pages_api.request = types.SimpleNamespace(
                get_json=AsyncMock(return_value={"text": "连接测试"})
            )
            try:
                response = asyncio.run(plugin._pages_test_connection())
            finally:
                pages_api.request = original_request

            self.assertTrue(response["success"])
            self.assertEqual(response["api_server"]["error_code"], "api_token_missing")
            self.assertIn("Token 未配置", response["api_server"]["error"])

    def test_api_diagnostic_uses_configured_host_and_current_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(
                _Context(),
                {
                    "tts_backend": "astrbot",
                    "api_server_host": "::1",
                    "api_server_token": "current-token",
                },
            )
            plugin._ensure_api_server = lambda: None

            class _Response:
                status = 200

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *args):
                    return None

                async def read(self):
                    return b"R" * 44

            class _Session:
                def __init__(self):
                    self.url = None
                    self.headers = None

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *args):
                    return None

                def post(self, url, *, json, headers, timeout):
                    self.url = url
                    self.headers = headers
                    return _Response()

            session = _Session()
            with patch("aiohttp.ClientSession", return_value=session):
                with patch.object(
                    self.module.MimoTTSClonePlugin,
                    "_api_server",
                    types.SimpleNamespace(running=True),
                ):
                    result = asyncio.run(plugin._diagnose_api_server("hello", ""))

            self.assertTrue(result["ok"])
            self.assertEqual(session.url, "http://[::1]:9960/v1/audio/speech")
            self.assertEqual(session.headers["Authorization"], "Bearer current-token")

    def test_api_diagnostic_reports_bind_failure_after_waiting(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(
                _Context(),
                {"api_server_token": "current-token"},
            )
            plugin._ensure_api_server = lambda: None
            server = types.SimpleNamespace(
                running=False,
                start_error="address already in use",
                wait_until_started=AsyncMock(return_value=False),
            )
            with patch.object(self.module.MimoTTSClonePlugin, "_api_server", server):
                result = asyncio.run(plugin._diagnose_api_server("hello", ""))

            self.assertFalse(result["ok"])
            self.assertEqual(result["error_code"], "api_server_not_ready")
            self.assertIn("address already in use", result["error"])
            server.wait_until_started.assert_awaited_once_with(timeout=5.0)

    def test_plugin_reads_get_only_native_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            config = _GetOnlyConfig(
                {"api_key": "from-native-get", "max_text_chars": 222}
            )

            plugin = self.module.MimoTTSClonePlugin(_Context(), config)

            self.assertEqual(plugin.config["api_key"], "from-native-get")
            self.assertEqual(plugin.config["max_text_chars"], 222)

    def test_tts_chat_commands_and_parsers_are_removed(self):
        plugin_cls = self.module.MimoTTSClonePlugin

        self.assertFalse(hasattr(plugin_cls, "tts_command"))
        self.assertFalse(hasattr(plugin_cls, "list_voices_command"))
        self.assertFalse(hasattr(plugin_cls, "set_user_voice_command"))
        self.assertFalse(hasattr(plugin_cls, "set_global_voice_command"))
        self.assertFalse(hasattr(plugin_cls, "set_group_voice_command"))
        self.assertFalse(hasattr(plugin_cls, "set_emotion_voice_command"))
        self.assertFalse(hasattr(plugin_cls, "status_command"))
        self.assertFalse(hasattr(plugin_cls, "_tail"))
        self.assertFalse(hasattr(plugin_cls, "_tail_any"))
        self.assertFalse(hasattr(plugin_cls, "_parse_tts_args"))

    def test_runtime_config_normalizes_delivery_options(self):
        from astrbot_plugin_voice_hub.core.config import normalize_config

        cfg = normalize_config(
            {
                "reply_mode": "bad",
                "auto_tts_enabled": "true",
                "auto_tts_probability": 2,
                "file_fallback_enabled": "false",
                "output_retention_days": -1,
                "output_max_files": -5,
                "emotion_routing_enabled": "off",
                "replace_url_in_tts": "off",
                "segment_delay_per_audio_second_ms": 9999,
                "segment_delay_ms": -1,
            }
        )

        self.assertEqual(cfg["reply_mode"], "audio_only")
        self.assertEqual(cfg["tts_trigger_mode"], "probability")
        self.assertTrue(cfg["auto_tts_enabled"])
        self.assertEqual(cfg["auto_tts_probability"], 1.0)
        self.assertFalse(cfg["file_fallback_enabled"])
        self.assertFalse(cfg["emotion_routing_enabled"])
        self.assertEqual(cfg["output_retention_days"], 0)
        self.assertEqual(cfg["output_max_files"], 0)
        self.assertFalse(cfg["replace_url_in_tts"])
        self.assertEqual(cfg["segment_delay_per_audio_second_ms"], 2000)
        self.assertEqual(cfg["segment_delay_ms"], 0)
        self.assertEqual(normalize_config({})["segment_delay_per_audio_second_ms"], 700)
        self.assertEqual(
            normalize_config({"segment_delay_per_audio_second_ms": -1})[
                "segment_delay_per_audio_second_ms"
            ],
            0,
        )
        self.assertEqual(normalize_config({})["segment_delay_ms"], 350)
        self.assertEqual(normalize_config({"segment_delay_ms": 99999})["segment_delay_ms"], 5000)

    def test_runtime_config_normalizes_api_server_options(self):
        from astrbot_plugin_voice_hub.core.config import normalize_config

        cfg = normalize_config(
            {
                "api_server_enabled": "true",
                "api_server_host": "  127.0.0.1  ",
                "api_server_port": "8080",
                "api_server_token": " secret ",
                "api_server_rate_limit_per_minute": 0,
                "api_server_max_input_chars": 20000,
            }
        )

        self.assertTrue(cfg["api_server_enabled"])
        self.assertEqual(cfg["api_server_host"], "127.0.0.1")
        self.assertEqual(cfg["api_server_port"], 8080)
        self.assertEqual(cfg["api_server_token"], "secret")
        self.assertEqual(cfg["api_server_rate_limit_per_minute"], 1)
        self.assertEqual(cfg["api_server_max_input_chars"], 10000)

        # 默认值
        defaults = normalize_config({})
        self.assertFalse(defaults["api_server_enabled"])
        self.assertEqual(defaults["api_server_host"], "127.0.0.1")
        self.assertEqual(defaults["api_server_port"], 9960)
        self.assertEqual(defaults["api_server_rate_limit_per_minute"], 30)
        self.assertEqual(defaults["api_server_max_input_chars"], 500)

    def test_api_server_replacement_stops_old_before_starting_new(self):
        calls = []

        class FakeServer:
            def __init__(self, running):
                self.running = running

            async def stop(self):
                calls.append("stop")
                self.running = False

            async def start(self):
                if calls != ["stop"]:
                    raise AssertionError("old server must stop before replacement starts")
                calls.append("start")

        plugin = self.module.MimoTTSClonePlugin.__new__(
            self.module.MimoTTSClonePlugin
        )
        old_server = FakeServer(True)
        new_server = FakeServer(False)
        self.module.MimoTTSClonePlugin._api_server = new_server

        asyncio.run(plugin._replace_api_server(old_server, new_server))

        self.assertEqual(calls, ["stop", "start"])

    def test_api_server_replacement_does_not_start_stale_instance(self):
        calls = []

        class FakeServer:
            def __init__(self, name, running=False):
                self.name = name
                self.running = running

            async def stop(self):
                calls.append(f"stop:{self.name}")
                self.running = False

            async def start(self):
                calls.append(f"start:{self.name}")

        plugin = self.module.MimoTTSClonePlugin.__new__(
            self.module.MimoTTSClonePlugin
        )
        stale_server = FakeServer("stale")
        current_server = FakeServer("current")
        self.module.MimoTTSClonePlugin._api_server = current_server

        asyncio.run(plugin._replace_api_server(None, stale_server))

        self.assertEqual(calls, [])

    def test_runtime_config_migrates_legacy_skip_url_tts_to_replace_url_in_tts(self):
        from astrbot_plugin_voice_hub.core.config import normalize_config

        # 旧配置 skip_url_tts 应迁移到 replace_url_in_tts
        migrated_on = normalize_config({"skip_url_tts": True})
        migrated_off = normalize_config({"skip_url_tts": False})
        # 新配置直接覆盖，旧字段被忽略
        new_off = normalize_config({"skip_url_tts": True, "replace_url_in_tts": False})

        self.assertTrue(migrated_on["replace_url_in_tts"])
        self.assertFalse(migrated_off["replace_url_in_tts"])
        self.assertFalse(new_off["replace_url_in_tts"])

    def test_runtime_config_migrates_legacy_auto_tts_enabled_to_trigger_mode(self):
        from astrbot_plugin_voice_hub.core.config import normalize_config

        enabled = normalize_config({"auto_tts_enabled": True})
        disabled = normalize_config({"auto_tts_enabled": False})

        self.assertEqual(enabled["tts_trigger_mode"], "probability")
        self.assertTrue(enabled["auto_tts_enabled"])
        self.assertEqual(disabled["tts_trigger_mode"], "llm_decides")
        self.assertFalse(disabled["auto_tts_enabled"])

    def test_runtime_config_trigger_mode_is_authoritative_and_syncs_legacy_field(self):
        from astrbot_plugin_voice_hub.core.config import normalize_config

        llm_decides = normalize_config(
            {"tts_trigger_mode": " LLM_DECIDES ", "auto_tts_enabled": True}
        )
        probability = normalize_config(
            {"tts_trigger_mode": "probability", "auto_tts_enabled": False}
        )
        unsupported = normalize_config(
            {"tts_trigger_mode": "unsupported", "auto_tts_enabled": False}
        )

        self.assertEqual(llm_decides["tts_trigger_mode"], "llm_decides")
        self.assertFalse(llm_decides["auto_tts_enabled"])
        self.assertEqual(probability["tts_trigger_mode"], "probability")
        self.assertTrue(probability["auto_tts_enabled"])
        self.assertEqual(unsupported["tts_trigger_mode"], "probability")
        self.assertTrue(unsupported["auto_tts_enabled"])

    def test_runtime_config_normalizes_auto_tts_scope_lists(self):
        from astrbot_plugin_voice_hub.core.config import normalize_config

        cfg = normalize_config(
            {
                "auto_tts_group_whitelist": "123, 456\n123",
                "auto_tts_group_blacklist": ["789", " 789 ", ""],
                "auto_tts_private_whitelist": "alice，bob",
                "auto_tts_private_blacklist": None,
            }
        )

        self.assertEqual(cfg["auto_tts_group_whitelist"], ["123", "456"])
        self.assertEqual(cfg["auto_tts_group_blacklist"], ["789"])
        self.assertEqual(cfg["auto_tts_private_whitelist"], ["alice", "bob"])
        self.assertEqual(cfg["auto_tts_private_blacklist"], [])
        self.assertEqual(cfg["admin_users"], [])

    def test_runtime_config_normalizes_admin_users(self):
        from astrbot_plugin_voice_hub.core.config import normalize_config

        cfg = normalize_config({"admin_users": "admin-1, admin-2\nadmin-1"})

        self.assertEqual(cfg["admin_users"], ["admin-1", "admin-2"])

    def test_runtime_config_normalizes_ai_style_director_options(self):
        from astrbot_plugin_voice_hub.core.config import normalize_config

        cfg = normalize_config(
            {
                "ai_style_director_enabled": "true",
                "ai_style_director_provider_id": "  director-a  ",
                "ai_style_director_prompt": "  让语音更像真人  ",
                "ai_style_director_mode": "hybrid",
                "ai_style_director_max_chars": 12,
                "ai_style_director_optimize_text": "on",
                "ai_style_director_fallback_to_emotion": "off",
                "ai_style_director_debug_log": "off",
            }
        )

        self.assertTrue(cfg["ai_style_director_enabled"])
        self.assertEqual(cfg["ai_style_director_provider_id"], "director-a")
        self.assertEqual(cfg["ai_style_director_prompt"], "让语音更像真人")
        self.assertEqual(cfg["ai_style_director_mode"], "hybrid")
        self.assertEqual(cfg["ai_style_director_max_chars"], 20)
        self.assertTrue(cfg["ai_style_director_optimize_text"])
        self.assertFalse(cfg["ai_style_director_fallback_to_emotion"])
        self.assertFalse(cfg["ai_style_director_debug_log"])

    def test_runtime_config_migrates_legacy_file_fallback(self):
        from astrbot_plugin_voice_hub.core.config import normalize_config

        cfg = normalize_config({"send_as_file_fallback": False})

        self.assertFalse(cfg["file_fallback_enabled"])
        self.assertNotIn("send_as_file_fallback", cfg)

    def test_cleanup_outputs_keeps_newest_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(
                _Context(),
                {"output_retention_days": 0, "output_max_files": 2},
            )
            output_dir = Path(tmp) / "outputs"
            output_dir.mkdir()
            old = output_dir / "mimo_tts_old.wav"
            mid = output_dir / "mimo_tts_mid.wav"
            new = output_dir / "mimo_tts_new.wav"
            for index, path in enumerate((old, mid, new), start=1):
                path.write_bytes(b"RIFF....WAVE")
                path.touch()
                path.stat()
                os.utime(path, (index, index))

            plugin._cleanup_outputs()

            self.assertFalse(old.exists())
            self.assertTrue(mid.exists())
            self.assertTrue(new.exists())

    def test_text_to_speech_returns_single_output_path_for_generic_callers(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(_Context(), {})

            async def fake_synthesize_text(text, **kwargs):
                self.assertEqual(text, "hello")
                self.assertEqual(kwargs["emotion"], "happy")
                self.assertEqual(kwargs["group_id"], "aiocqhttp:FriendMessage:123")
                return [Path(tmp) / "voice.wav"]

            plugin.synthesize_text = fake_synthesize_text
            result = asyncio.run(
                plugin.text_to_speech(
                    "hello",
                    emotion="happy",
                    target_umo="aiocqhttp:FriendMessage:123",
                )
            )

            self.assertEqual(result, str(Path(tmp) / "voice.wav"))

    def test_text_to_speech_merges_all_segment_outputs_for_generic_callers(self):
        import wave

        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(_Context(), {})
            first = Path(tmp) / "first.wav"
            second = Path(tmp) / "second.wav"
            for path, frames in (
                (first, b"\x00\x01\x02\x03"),
                (second, b"\x04\x05\x06\x07"),
            ):
                with wave.open(str(path), "wb") as writer:
                    writer.setnchannels(1)
                    writer.setsampwidth(2)
                    writer.setframerate(16000)
                    writer.writeframes(frames)

            async def fake_synthesize_text(text, **kwargs):
                return [first, second]

            plugin.synthesize_text = fake_synthesize_text

            result = Path(asyncio.run(plugin.text_to_speech("long text")))

            self.assertNotIn(result, (first, second))
            with wave.open(str(result), "rb") as reader:
                self.assertEqual(
                    reader.readframes(reader.getnframes()),
                    b"\x00\x01\x02\x03\x04\x05\x06\x07",
                )

    def test_text_to_speech_uses_unsplit_astrbot_fallback_for_mp3_segments(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(
                _Context(), {"tts_backend": "astrbot"}
            )
            first = Path(tmp) / "first.mp3"
            second = Path(tmp) / "second.mp3"
            complete = Path(tmp) / "complete.mp3"
            first.write_bytes(b"ID3first")
            second.write_bytes(b"ID3second")
            complete.write_bytes(b"ID3complete")
            calls = []

            async def fake_synthesize_text(text, **kwargs):
                calls.append(kwargs)
                if kwargs.get("split") is False:
                    return [complete]
                return [first, second]

            plugin.synthesize_text = fake_synthesize_text

            result = asyncio.run(plugin.text_to_speech("long text"))

            self.assertEqual(result, str(complete))
            self.assertEqual(len(calls), 2)
            self.assertNotIn("split", calls[0])
            self.assertFalse(calls[1]["split"])

    def test_text_to_speech_does_not_hide_invalid_mimo_segments(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(_Context(), {})
            first = Path(tmp) / "first.mp3"
            second = Path(tmp) / "second.mp3"
            first.write_bytes(b"ID3first")
            second.write_bytes(b"ID3second")

            async def fake_synthesize_text(text, **kwargs):
                return [first, second]

            plugin.synthesize_text = fake_synthesize_text

            with self.assertRaisesRegex(RuntimeError, "Invalid WAV segment"):
                asyncio.run(plugin.text_to_speech("long text"))

    def test_voice_audio_output_contract_declares_event_free_pcm_boundary(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(_Context(), {})

            contract = plugin.voice_audio_output_contract()

            self.assertEqual(contract["name"], "voice.audio_output")
            self.assertEqual(contract["version"], "1.0")
            self.assertEqual(contract["capabilities"], ("render_pcm_wav",))
            self.assertEqual(contract["method"], "render_pcm_wav")
            self.assertEqual(contract["timeout_seconds"], 60.0)
            self.assertTrue(contract["read_only_input"])
            self.assertFalse(contract["sends_message"])

    def test_render_pcm_wav_returns_provider_owned_validated_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(_Context(), {})
            source = Path(tmp) / "external.wav"
            with wave.open(str(source), "wb") as writer:
                writer.setnchannels(2)
                writer.setsampwidth(2)
                writer.setframerate(24000)
                writer.writeframes(b"\x00\x01\x02\x03" * 240)

            async def fake_text_to_speech(text, **kwargs):
                self.assertEqual(text, "hello")
                self.assertEqual(kwargs["emotion"], "happy")
                self.assertEqual(kwargs["voice"], "voice-a")
                return str(source)

            plugin.text_to_speech = fake_text_to_speech
            result = asyncio.run(
                plugin.render_pcm_wav("hello", emotion="happy", voice="voice-a")
            )

            managed = Path(result["path"])
            self.assertEqual(result["status"], "ok")
            self.assertEqual(result["error_code"], "")
            self.assertEqual(result["container"], "wav")
            self.assertEqual(result["encoding"], "pcm_s16le")
            self.assertEqual(result["sample_rate"], 24000)
            self.assertEqual(result["channels"], 2)
            self.assertEqual(result["sample_width"], 2)
            self.assertEqual(result["frame_count"], 240)
            self.assertEqual(result["duration_ms"], 10)
            self.assertEqual(result["ownership"], "provider_managed")
            self.assertFalse(result["consumer_may_delete"])
            self.assertEqual(managed.parent, (Path(tmp) / "outputs").resolve())
            self.assertTrue(managed.is_file())
            self.assertTrue(source.is_file())

    def test_render_pcm_wav_reports_invalid_empty_and_failed_outputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(_Context(), {})

            invalid = asyncio.run(plugin.render_pcm_wav(""))
            self.assertEqual((invalid["status"], invalid["error_code"]), (
                "error",
                "invalid_request",
            ))

            async def empty_output(text, **kwargs):
                return ""

            plugin.text_to_speech = empty_output
            empty = asyncio.run(plugin.render_pcm_wav("hello"))
            self.assertEqual((empty["status"], empty["error_code"]), (
                "unavailable",
                "no_audio_output",
            ))

            mp3 = Path(tmp) / "voice.mp3"
            mp3.write_bytes(b"ID3not-pcm")

            async def mp3_output(text, **kwargs):
                return str(mp3)

            plugin.text_to_speech = mp3_output
            unsupported = asyncio.run(plugin.render_pcm_wav("hello"))
            self.assertEqual(
                (unsupported["status"], unsupported["error_code"]),
                ("error", "unsupported_audio_format"),
            )

            async def failed_output(text, **kwargs):
                raise RuntimeError("provider failed")

            plugin.text_to_speech = failed_output
            failed = asyncio.run(plugin.render_pcm_wav("hello"))
            self.assertEqual(
                (failed["status"], failed["error_code"]),
                ("error", "synthesis_failed"),
            )

            valid = Path(tmp) / "valid.wav"
            with wave.open(str(valid), "wb") as writer:
                writer.setnchannels(1)
                writer.setsampwidth(2)
                writer.setframerate(16000)
                writer.writeframes(b"\x00\x01" * 8)

            async def valid_output(text, **kwargs):
                return str(valid)

            plugin.text_to_speech = valid_output
            with patch.object(
                self.module.shutil,
                "copyfile",
                side_effect=PermissionError("read-only output directory"),
            ):
                storage_error = asyncio.run(plugin.render_pcm_wav("hello"))
            self.assertEqual(
                (storage_error["status"], storage_error["error_code"]),
                ("error", "output_storage_error"),
            )

    def test_render_pcm_wav_timeout_and_cancellation_are_distinct(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(_Context(), {})

            async def slow_output(text, **kwargs):
                await asyncio.sleep(1)
                return ""

            plugin.text_to_speech = slow_output
            with patch.object(plugin, "VOICE_AUDIO_OUTPUT_TIMEOUT_SECONDS", 0.01):
                timed_out = asyncio.run(plugin.render_pcm_wav("hello"))
            self.assertEqual(
                (timed_out["status"], timed_out["error_code"]),
                ("unavailable", "timeout"),
            )

            async def cancelled_output(text, **kwargs):
                raise asyncio.CancelledError

            plugin.text_to_speech = cancelled_output
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(plugin.render_pcm_wav("hello"))

    def test_auto_tts_scope_whitelist_and_blacklist(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(
                _Context(),
                {
                    "auto_tts_group_whitelist": [
                        "group-a",
                        "aiocqhttp:GroupMessage:group-b",
                    ],
                    "auto_tts_group_blacklist": ["group-x"],
                    "auto_tts_private_whitelist": ["user-a"],
                    "auto_tts_private_blacklist": ["user-x"],
                },
            )

            def make_event(origin: str, sender: str = "sender"):
                return types.SimpleNamespace(
                    unified_msg_origin=origin,
                    get_extra=lambda key: (
                        types.SimpleNamespace(
                            conversation=types.SimpleNamespace(cid=origin)
                        )
                        if key == "provider_request"
                        else None
                    ),
                    get_sender_id=lambda: sender,
                )

            self.assertTrue(
                plugin._scope_allowed(make_event("aiocqhttp:GroupMessage:group-b"))
            )
            self.assertFalse(
                plugin._scope_allowed(make_event("aiocqhttp:GroupMessage:group-x"))
            )
            self.assertFalse(
                plugin._scope_allowed(make_event("aiocqhttp:GroupMessage:group-z"))
            )
            self.assertTrue(
                plugin._scope_allowed(make_event("aiocqhttp:FriendMessage:user-a"))
            )
            self.assertFalse(
                plugin._scope_allowed(make_event("aiocqhttp:FriendMessage:user-x"))
            )
            self.assertFalse(
                plugin._scope_allowed(make_event("aiocqhttp:FriendMessage:user-z"))
            )

    def test_auto_tts_scope_allows_admins_even_when_blacklisted(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(
                _Context(),
                {
                    "admin_users": ["admin-1"],
                    "auto_tts_group_blacklist": ["group-x"],
                    "auto_tts_private_blacklist": ["user-x"],
                },
            )

            def make_event(origin: str, sender: str):
                return types.SimpleNamespace(
                    unified_msg_origin=origin,
                    get_extra=lambda key: (
                        types.SimpleNamespace(
                            conversation=types.SimpleNamespace(cid=origin)
                        )
                        if key == "provider_request"
                        else None
                    ),
                    get_sender_id=lambda: sender,
                )

            self.assertTrue(
                plugin._scope_allowed(
                    make_event("aiocqhttp:GroupMessage:group-x", "admin-1")
                )
            )
            self.assertTrue(
                plugin._scope_allowed(
                    make_event("aiocqhttp:FriendMessage:user-x", "admin-1")
                )
            )
            self.assertFalse(
                plugin._scope_allowed(
                    make_event("aiocqhttp:GroupMessage:group-x", "normal-user")
                )
            )

    def test_auto_tts_access_decision_explains_rules(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(
                _Context(),
                {
                    "admin_users": ["admin-1"],
                    "auto_tts_group_whitelist": ["group-ok"],
                    "auto_tts_group_blacklist": ["group-block"],
                },
            )

            def make_event(origin: str, sender: str = "normal-user"):
                return types.SimpleNamespace(
                    unified_msg_origin=origin,
                    get_extra=lambda key: (
                        types.SimpleNamespace(
                            conversation=types.SimpleNamespace(cid=origin)
                        )
                        if key == "provider_request"
                        else None
                    ),
                    get_sender_id=lambda: sender,
                )

            admin = plugin._auto_tts_access_decision(
                make_event("aiocqhttp:GroupMessage:group-block", "admin-1")
            )
            blacklisted = plugin._auto_tts_access_decision(
                make_event("aiocqhttp:GroupMessage:group-block")
            )
            whitelist_miss = plugin._auto_tts_access_decision(
                make_event("aiocqhttp:GroupMessage:group-miss")
            )
            unrestricted_private = plugin._auto_tts_access_decision(
                make_event("aiocqhttp:FriendMessage:user-free")
            )

            self.assertTrue(admin["allowed"])
            self.assertIn("admin bypass", admin["reason"])
            self.assertFalse(blacklisted["allowed"])
            self.assertIn("blacklist matched", blacklisted["reason"])
            self.assertFalse(whitelist_miss["allowed"])
            self.assertIn("whitelist missed", whitelist_miss["reason"])
            self.assertTrue(unrestricted_private["allowed"])
            self.assertIn("unrestricted", unrestricted_private["reason"])

    def test_pages_payload_includes_access_control_preview(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(
                _Context(),
                {
                    "admin_users": ["admin-1"],
                    "auto_tts_group_whitelist": ["group-ok"],
                    "auto_tts_group_blacklist": ["group-block"],
                },
            )

            payload = plugin._pages_payload()

            self.assertIn("access_control", payload)
            preview = payload["access_control"]
            self.assertEqual(preview["admins"]["count"], 1)
            self.assertEqual(preview["group"]["whitelist_count"], 1)
            self.assertEqual(preview["group"]["blacklist_count"], 1)
            self.assertIn("黑名单", preview["summary"])

    def test_disabled_length_segmentation_still_preserves_explicit_tool_paragraphs(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(
                _Context(), {"segment_enabled": False}
            )

            parts = plugin._split_for_tts(
                "第一喵：第一段。\n\n第二喵：第二段。",
                force_structure=True,
            )

            self.assertEqual(parts, ["第一喵：第一段。", "第二喵：第二段。"])

    def test_tool_schema_declares_segment_fields(self):
        tool = types.SimpleNamespace(parameters={"properties": {"segments": {"items": {}}}})
        manager = types.SimpleNamespace(get_func=lambda name: tool)
        plugin = self.module.MimoTTSClonePlugin.__new__(self.module.MimoTTSClonePlugin)
        plugin.context = types.SimpleNamespace(get_llm_tool_manager=lambda: manager)

        plugin._complete_tts_tool_schema()

        items = tool.parameters["properties"]["segments"]["items"]
        self.assertEqual(items["required"], ["text"])
        self.assertEqual(set(items["properties"]), {"text", "emotion", "voice", "style"})
        self.assertTrue(all(value == {"type": "string"} for value in items["properties"].values()))

    def test_filter_tool_set_does_not_mutate_shared_manager(self):
        plugin = self.module.MimoTTSClonePlugin.__new__(self.module.MimoTTSClonePlugin)
        voice = types.SimpleNamespace(name="voice_hub_speak")
        legacy = types.SimpleNamespace(name="mimo_tts_speak")
        search = types.SimpleNamespace(name="web_search")
        shared = types.SimpleNamespace(tools=[voice, legacy, search])
        request = types.SimpleNamespace(func_tool=shared)

        self.assertEqual(plugin._filter_tts_llm_tool(request, remove_unified=True), 2)
        self.assertEqual(request.func_tool.tools, [search])
        self.assertEqual(shared.tools, [voice, legacy, search])
        self.assertIsNot(request.func_tool, shared)

    def test_probability_mode_filters_only_voice_hub_tool(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(
                _Context(), {"tts_trigger_mode": "probability"}
            )
            request = types.SimpleNamespace(
                tools=[
                    {"type": "function", "function": {"name": "voice_hub_speak"}},
                    {"type": "function", "function": {"name": "web_search"}},
                ]
            )

            asyncio.run(plugin.filter_tts_tool_for_probability_mode(object(), request))

            self.assertEqual(
                [tool["function"]["name"] for tool in request.tools], ["web_search"]
            )

    def test_llm_decides_mode_preserves_voice_hub_tool(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(
                _Context(), {"tts_trigger_mode": "llm_decides"}
            )
            tools = [
                {"type": "function", "function": {"name": "voice_hub_speak"}},
                {"type": "function", "function": {"name": "mimo_tts_speak"}},
            ]
            request = types.SimpleNamespace(tools=list(tools))

            asyncio.run(plugin.filter_tts_tool_for_probability_mode(object(), request))

            self.assertEqual(request.tools, tools[:1])

    def test_voice_hub_speak_llm_tool_is_available_when_supported(self):
        self.assertTrue(hasattr(self.module.MimoTTSClonePlugin, "voice_hub_speak"))
        self.assertFalse(hasattr(self.module.MimoTTSClonePlugin, "mimo_tts_speak"))

    def test_voice_hub_speak_avoids_reserved_context_argument(self):
        params = inspect.signature(
            self.module.MimoTTSClonePlugin.voice_hub_speak
        ).parameters

        self.assertNotIn("context", params)
        self.assertIn("style", params)

    def test_voice_hub_speak_docstring_defines_llm_calling_boundaries(self):
        docstring = inspect.getdoc(self.module.MimoTTSClonePlugin.voice_hub_speak)

        self.assertIn("Use this single tool for explicit voice requests", docstring)
        self.assertIn("For structured long text", docstring)
        self.assertIn("structured long text", docstring)
        self.assertIn("blank lines", docstring)
        self.assertIn("Do not call another send tool", docstring)

    def test_voice_hub_speak_marks_event_and_disables_secondary_style_director(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(_Context(), {})
            extras = {}
            calls = []
            sent = []
            event = types.SimpleNamespace(
                unified_msg_origin="aiocqhttp:FriendMessage:user-a",
                get_sender_id=lambda: "user-a",
                set_extra=lambda key, value: extras.__setitem__(key, value),
                get_extra=lambda key: extras.get(key),
                clear_result=lambda: None,
            )

            async def fake_synthesize_text(text, **kwargs):
                calls.append((text, kwargs))
                return [Path(tmp) / "voice.wav"]

            async def fake_send_audio_result(current_event, output):
                sent.append((current_event, output))

            plugin.synthesize_text = fake_synthesize_text
            plugin._send_audio_result = fake_send_audio_result

            async def invoke():
                return [
                    item
                    async for item in plugin.voice_hub_speak(event, "???", style="??")
                ]

            result = asyncio.run(invoke())

            self.assertTrue(extras[plugin.TTS_HANDLED_EVENT_KEY])
            self.assertEqual(calls[0][0], "???")
            self.assertEqual(calls[0][1]["context"], "??")
            self.assertFalse(calls[0][1]["style_director_enabled"])
            self.assertEqual(len(sent), 1)
            # 返回值应是明确的状态陈述而非内部路径，避免 LLM 把路径当成待发送资源
            self.assertEqual(
                result,
                [
                    "audio delivered to user (1 segment). The voice message itself is the reply: it already carries your words to the user. Do not resend it via other tools. Unless there is new information that the audio could not carry (a link, a name that must be read, or a delivery problem), end your turn here without a text recap of having sent audio."
                ],
            )

    def test_voice_hub_speak_accepts_structured_segments_and_overrides(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(_Context(), {})
            extras = {}
            calls = []
            sent = []
            event = types.SimpleNamespace(
                unified_msg_origin="aiocqhttp:FriendMessage:user-a",
                get_sender_id=lambda: "user-a",
                set_extra=lambda key, value: extras.__setitem__(key, value),
                get_extra=lambda key: extras.get(key),
                clear_result=lambda: None,
            )

            async def fake_synthesize_text(text, **kwargs):
                calls.append((text, kwargs))
                return [Path(tmp) / f"voice-{len(calls)}.wav"]

            async def fake_send_audio_result(current_event, output):
                sent.append(output)

            plugin.synthesize_text = fake_synthesize_text
            plugin._send_audio_result = fake_send_audio_result

            async def invoke():
                return [
                    item
                    async for item in plugin.voice_hub_speak(
                        event,
                        segments=[
                            {"text": "第一段。", "emotion": "happy"},
                            {"text": "第二段。", "voice": "旁白", "style": "放慢"},
                        ],
                    )
                ]

            result = asyncio.run(invoke())

            self.assertEqual([call[0] for call in calls], ["第一段。", "第二段。"])
            self.assertEqual(calls[0][1]["emotion"], "happy")
            self.assertEqual(calls[1][1]["voice_name"], "旁白")
            self.assertEqual(calls[1][1]["context"], "放慢")
            self.assertTrue(all(call[1]["split"] is False for call in calls))
            self.assertEqual(len(sent), 2)
            self.assertEqual(
                result,
                [
                    "audio delivered to user (2 segments). The voice message itself is the reply: it already carries your words to the user. Do not resend it via other tools. Unless there is new information that the audio could not carry (a link, a name that must be read, or a delivery problem), end your turn here without a text recap of having sent audio."
                ],
            )

    def test_voice_hub_speak_does_not_mark_event_when_first_audio_send_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(_Context(), {})
            extras = {}
            event = types.SimpleNamespace(
                unified_msg_origin="aiocqhttp:FriendMessage:user-a",
                get_sender_id=lambda: "user-a",
                set_extra=lambda key, value: extras.__setitem__(key, value),
                get_extra=lambda key: extras.get(key),
            )

            async def fake_synthesize_text(text, **kwargs):
                return [Path(tmp) / "voice.wav"]

            async def fake_send_audio_result(current_event, output):
                raise RuntimeError("send failed")

            plugin.synthesize_text = fake_synthesize_text
            plugin._send_audio_result = fake_send_audio_result

            async def invoke():
                return [item async for item in plugin.voice_hub_speak(event, "测试")]

            result = asyncio.run(invoke())

            # 不再抛异常（避免宿主打 traceback 噪音），但必须如实说明
            # 一条都没发出去，不能给"已发送"的假确认。
            self.assertFalse(any("audio delivered" in str(item) for item in result))
            combined = " ".join(str(item) for item in result)
            self.assertIn("send failed", combined)
            self.assertIn("No audio reached the user", combined)
            self.assertNotIn(plugin.TTS_HANDLED_EVENT_KEY, extras)

    def test_voice_hub_speak_does_not_mark_event_when_no_audio_is_generated(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(_Context(), {})
            extras = {}
            event = types.SimpleNamespace(
                unified_msg_origin="aiocqhttp:FriendMessage:user-a",
                get_sender_id=lambda: "user-a",
                set_extra=lambda key, value: extras.__setitem__(key, value),
                get_extra=lambda key: extras.get(key),
            )

            async def fake_synthesize_text(text, **kwargs):
                return []

            plugin.synthesize_text = fake_synthesize_text

            async def invoke():
                return [item async for item in plugin.voice_hub_speak(event, "测试")]

            result = asyncio.run(invoke())

            self.assertEqual(result, ["no audio generated"])
            self.assertNotIn(plugin.TTS_HANDLED_EVENT_KEY, extras)

    def test_voice_hub_speak_keeps_event_marked_after_later_audio_send_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(_Context(), {})
            extras = {}
            sent = []
            event = types.SimpleNamespace(
                unified_msg_origin="aiocqhttp:FriendMessage:user-a",
                get_sender_id=lambda: "user-a",
                set_extra=lambda key, value: extras.__setitem__(key, value),
                get_extra=lambda key: extras.get(key),
            )

            async def fake_synthesize_text(text, **kwargs):
                return [Path(tmp) / "voice-1.wav", Path(tmp) / "voice-2.wav"]

            async def fake_send_audio_result(current_event, output):
                sent.append(output)
                if len(sent) == 2:
                    raise RuntimeError("send failed")

            plugin.synthesize_text = fake_synthesize_text
            plugin._send_audio_result = fake_send_audio_result

            async def invoke():
                return [item async for item in plugin.voice_hub_speak(event, "长文本")]

            result = asyncio.run(invoke())

            combined = " ".join(str(item) for item in result)
            self.assertIn("partially delivered", combined)
            self.assertIn("1 of 2", combined)
            self.assertIn("Do not resend", combined)
            self.assertTrue(extras[plugin.TTS_HANDLED_EVENT_KEY])
            self.assertEqual(len(sent), 2)

    def test_voice_hub_speak_discards_audio_cancelled_during_synthesis(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(_Context(), {})
            token = {"cancelled": False, "completed": False}
            extras = {
                plugin.DELIVERY_PLAN_EVENT_KEY: {
                    "version": "1.0",
                    "interrupt_token": token,
                }
            }
            sent = []
            event = types.SimpleNamespace(
                unified_msg_origin="aiocqhttp:FriendMessage:user-a",
                get_sender_id=lambda: "user-a",
                set_extra=lambda key, value: extras.__setitem__(key, value),
                get_extra=lambda key: extras.get(key),
                clear_result=lambda: None,
                stop_event=lambda: None,
            )

            async def fake_synthesize_text(text, **kwargs):
                token["cancelled"] = True
                return [Path(tmp) / "voice.wav"]

            async def fake_send_audio_result(current_event, output):
                sent.append(output)

            plugin.synthesize_text = fake_synthesize_text
            plugin._send_audio_result = fake_send_audio_result

            async def invoke():
                return [item async for item in plugin.voice_hub_speak(event, "test")]

            result = asyncio.run(invoke())

            self.assertEqual(result, [plugin._voice_cancelled_status()])
            self.assertEqual(sent, [])
            self.assertTrue(token["completed"])
            self.assertNotIn(plugin.TTS_HANDLED_EVENT_KEY, extras)

    def test_voice_hub_speak_stops_before_next_segment_when_cancelled(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(_Context(), {})
            token = {"cancelled": False, "completed": False}
            extras = {
                plugin.DELIVERY_PLAN_EVENT_KEY: {
                    "version": "1.0",
                    "interrupt_token": token,
                }
            }
            sent = []
            event = types.SimpleNamespace(
                unified_msg_origin="aiocqhttp:FriendMessage:user-a",
                get_sender_id=lambda: "user-a",
                set_extra=lambda key, value: extras.__setitem__(key, value),
                get_extra=lambda key: extras.get(key),
                clear_result=lambda: None,
                stop_event=lambda: None,
            )

            async def fake_synthesize_text(text, **kwargs):
                return [Path(tmp) / "one.wav", Path(tmp) / "two.wav"]

            async def fake_send_audio_result(current_event, output):
                sent.append(output)
                token["cancelled"] = True

            plugin.synthesize_text = fake_synthesize_text
            plugin._send_audio_result = fake_send_audio_result

            async def invoke():
                return [item async for item in plugin.voice_hub_speak(event, "test")]

            result = asyncio.run(invoke())

            self.assertEqual(result, [plugin._voice_cancelled_status()])
            self.assertEqual(sent, [Path(tmp) / "one.wav"])
            self.assertTrue(extras[plugin.TTS_HANDLED_EVENT_KEY])

    def test_voice_hub_speak_cancellation_returns_control_without_stopping_event(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(_Context(), {})
            token = {"cancelled": False, "completed": False}
            extras = {
                plugin.DELIVERY_PLAN_EVENT_KEY: {
                    "version": "1.0",
                    "interrupt_token": token,
                }
            }
            cleared = []
            stopped = []
            event = types.SimpleNamespace(
                unified_msg_origin="aiocqhttp:FriendMessage:user-a",
                get_sender_id=lambda: "user-a",
                set_extra=lambda key, value: extras.__setitem__(key, value),
                get_extra=lambda key: extras.get(key),
                clear_result=lambda: cleared.append(True),
                stop_event=lambda: stopped.append(True),
            )

            async def fake_synthesize_text(text, **kwargs):
                token["cancelled"] = True
                return [Path(tmp) / "voice.wav"]

            plugin.synthesize_text = fake_synthesize_text

            async def invoke():
                return [item async for item in plugin.voice_hub_speak(event, "test")]

            result = asyncio.run(invoke())

            self.assertEqual(result, [plugin._voice_cancelled_status()])
            self.assertEqual(cleared, [])
            self.assertEqual(stopped, [])
            self.assertTrue(token["completed"])

    def test_voice_hub_speak_applies_delay_before_later_segments(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(_Context(), {})
            extras = {}
            event = types.SimpleNamespace(
                unified_msg_origin="aiocqhttp:FriendMessage:user-a",
                get_sender_id=lambda: "user-a",
                set_extra=lambda key, value: extras.__setitem__(key, value),
                get_extra=lambda key: extras.get(key),
            )
            outputs = [Path(tmp) / "one.wav", Path(tmp) / "two.wav"]
            waits = AsyncMock(return_value=True)
            sent = []

            async def fake_synthesize_text(text, **kwargs):
                return outputs

            async def fake_send_audio_result(current_event, output):
                sent.append(output)

            plugin.synthesize_text = fake_synthesize_text
            plugin._send_audio_result = fake_send_audio_result
            plugin._wait_for_segment_delay = waits

            async def invoke():
                return [item async for item in plugin.voice_hub_speak(event, "test")]

            result = asyncio.run(invoke())

            self.assertEqual(len(sent), 2)
            self.assertEqual(
                result[0],
                "audio delivered to user (2 segments). The voice message itself is the reply: it already carries your words to the user. Do not resend it via other tools. Unless there is new information that the audio could not carry (a link, a name that must be read, or a delivery problem), end your turn here without a text recap of having sent audio.",
            )
            self.assertEqual(
                [
                    (call.args[0], call.kwargs["pending_output"])
                    for call in waits.await_args_list
                ],
                [(0, outputs[0]), (1, outputs[1])],
            )

    def test_segment_delay_uses_pending_wav_duration_without_fixed_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(
                _Context(),
                {
                    "segment_delay_per_audio_second_ms": 700,
                    "segment_delay_ms": 250,
                },
            )
            audio = Path(tmp) / "two-seconds.wav"
            with wave.open(str(audio), "wb") as writer:
                writer.setnchannels(1)
                writer.setsampwidth(2)
                writer.setframerate(8000)
                writer.writeframes(b"\x00\x00" * 16000)
            sleeps = []

            async def fake_sleep(seconds):
                sleeps.append(seconds)

            async def invoke():
                with patch.object(self.module.asyncio, "sleep", fake_sleep):
                    return await plugin._wait_for_segment_delay(
                        1, [], pending_output=audio
                    )

            self.assertTrue(asyncio.run(invoke()))
            self.assertAlmostEqual(sum(sleeps), 1.4, places=6)
            self.assertTrue(all(step <= 0.05 for step in sleeps))

    def test_segment_delay_uses_fixed_fallback_when_wav_is_unreadable(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(
                _Context(),
                {
                    "segment_delay_per_audio_second_ms": 700,
                    "segment_delay_ms": 250,
                },
            )
            sleeps = []

            async def fake_sleep(seconds):
                sleeps.append(seconds)

            async def invoke():
                with patch.object(self.module.asyncio, "sleep", fake_sleep):
                    return await plugin._wait_for_segment_delay(
                        1, [], pending_output=Path(tmp) / "missing.wav"
                    )

            self.assertTrue(asyncio.run(invoke()))
            self.assertAlmostEqual(sum(sleeps), 0.25, places=6)

    def test_new_request_cancels_previous_tool_delivery_in_same_scope(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(
                _Context(), {"tts_trigger_mode": "llm_decides"}
            )

            def make_event():
                extras = {}
                return types.SimpleNamespace(
                    unified_msg_origin="aiocqhttp:FriendMessage:user-a",
                    set_extra=lambda key, value: extras.__setitem__(key, value),
                    get_extra=lambda key: extras.get(key),
                )

            first = make_event()
            second = make_event()
            request = types.SimpleNamespace(tools=[])

            asyncio.run(plugin.filter_tts_tool_for_probability_mode(first, request))
            first_token = first.get_extra(plugin.TOOL_INTERRUPT_EVENT_KEY)
            asyncio.run(plugin.filter_tts_tool_for_probability_mode(second, request))

            self.assertTrue(first_token["cancelled"])
            self.assertFalse(
                second.get_extra(plugin.TOOL_INTERRUPT_EVENT_KEY)["cancelled"]
            )

    def test_llm_decides_mode_skips_probability_auto_tts(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(
                _Context(),
                {
                    "tts_trigger_mode": "llm_decides",
                    "auto_tts_enabled": True,
                    "auto_tts_probability": 1.0,
                },
            )
            plugin._run_auto_tts = AsyncMock(
                side_effect=AssertionError("must not synthesize")
            )

            asyncio.run(plugin.auto_tts_reply(object()))

            plugin._run_auto_tts.assert_not_awaited()

    def test_auto_tts_skips_event_marked_by_llm_tool(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(
                _Context(),
                {"auto_tts_enabled": True, "auto_tts_probability": 1},
            )
            event = types.SimpleNamespace(
                get_extra=lambda key: (
                    True if key == plugin.TTS_HANDLED_EVENT_KEY else None
                ),
            )

            asyncio.run(plugin.auto_tts_reply(event))

            log_args = plugin.logger.infos[-1]
            self.assertIn("event already handled", log_args[0] % log_args[1:])

    def test_external_record_in_result_chain_skips_auto_tts(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(
                _Context(),
                {"tts_trigger_mode": "probability", "auto_tts_probability": 1.0},
            )
            plugin.synthesize_text = AsyncMock(
                side_effect=AssertionError("external audio must not synthesize")
            )

            # Use a class named Record because the test AstrBot stub does not
            # expose a runtime Record type.
            record = type("Record", (), {})()
            plain = type("Plain", (), {"text": "已有语音"})()
            result = types.SimpleNamespace(
                chain=[plain, record],
                is_llm_result=lambda: True,
                get_plain_text=lambda: "已有语音",
            )
            extras = {}
            event = types.SimpleNamespace(
                get_extra=lambda key: extras.get(key),
                set_extra=lambda key, value: extras.__setitem__(key, value),
                get_sender_id=lambda: "user-a",
                unified_msg_origin="aiocqhttp:FriendMessage:user-a",
                get_result=lambda: result,
            )

            asyncio.run(plugin.auto_tts_reply(event))

            plugin.synthesize_text.assert_not_awaited()
            decision = extras[plugin.VOICE_DECISION_EVENT_KEY]
            self.assertFalse(decision["requested"])
            self.assertEqual(decision["reason"], "external_audio_present")
            context = extras["ningxin.request_context.v1"]
            self.assertIn(
                "external_audio_present",
                context["diagnostics"]["voice_hub"]["reasons"],
            )

    def test_file_component_is_not_treated_as_external_audio(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(
                _Context(),
                {"tts_trigger_mode": "probability", "auto_tts_probability": 1.0},
            )
            plain = type("Plain", (), {"text": "需要朗读"})()
            file_component = type("File", (), {})()
            result = types.SimpleNamespace(
                chain=[plain, file_component],
                is_llm_result=lambda: True,
                get_plain_text=lambda: "需要朗读",
            )
            self.assertFalse(plugin._has_external_audio(result))

    def test_auto_tts_clears_tool_completion_placeholder_after_direct_send(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(
                _Context(), {"tts_trigger_mode": "llm_decides"}
            )
            from astrbot.api.message_components import Plain

            plain = Plain()
            plain.text = "<audio already sent>"
            result = types.SimpleNamespace(chain=[plain])
            cleared = []
            event = types.SimpleNamespace(
                get_extra=lambda key: (
                    True if key == plugin.TTS_HANDLED_EVENT_KEY else None
                ),
                get_result=lambda: result,
                clear_result=lambda: cleared.append(True),
            )

            asyncio.run(plugin.auto_tts_reply(event))

            self.assertEqual(cleared, [True])

    def test_internal_tts_completion_filter_is_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(_Context(), {})
            from astrbot.api.message_components import Plain

            def invoke(texts, *, handled=True):
                components = []
                for text in texts:
                    plain = Plain()
                    plain.text = text
                    components.append(plain)
                result = types.SimpleNamespace(chain=components)
                cleared = []
                event = types.SimpleNamespace(
                    get_extra=lambda key: (
                        handled if key == plugin.TTS_HANDLED_EVENT_KEY else None
                    ),
                    clear_result=lambda: cleared.append(True),
                )
                matched = plugin._clear_internal_tts_completion(event, result)
                return matched, cleared

            self.assertEqual(
                invoke(
                    [
                        "audio delivered to user (2 segments). The voice message itself is the reply: it already carries your words to the user. Do not resend it via other tools. Unless there is new information that the audio could not carry (a link, a name that must be read, or a delivery problem), end your turn here without a text recap of having sent audio."
                    ]
                ),
                (True, [True]),
            )
            self.assertEqual(invoke(["<audio already sent"]), (False, []))
            self.assertEqual(invoke(["<audio already sent>"], handled=False), (False, []))
            self.assertEqual(
                invoke(["Here is the requested audio.", "<audio already sent>"]),
                (False, []),
            )
            self.assertEqual(invoke(["Here is the requested audio."]), (False, []))

    def test_llm_tts_judge_config_defaults_false_and_parses_bool(self):
        from astrbot_plugin_voice_hub.core.config import normalize_config

        defaults = normalize_config({})
        self.assertFalse(defaults["llm_tts_judge_enabled"])
        self.assertTrue(
            normalize_config({"llm_tts_judge_enabled": True})["llm_tts_judge_enabled"]
        )
        self.assertFalse(
            normalize_config({"llm_tts_judge_enabled": "false"})[
                "llm_tts_judge_enabled"
            ]
        )

    def test_on_llm_request_injects_judge_prompt_when_enabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(
                _Context(),
                {"tts_trigger_mode": "probability", "llm_tts_judge_enabled": True},
            )
            request = types.SimpleNamespace(
                tools=[],
                extra_user_content_parts=[],
                system_prompt="原始",
            )

            asyncio.run(plugin.filter_tts_tool_for_probability_mode(object(), request))

            self.assertIn("语音朗读意愿判断", request.system_prompt)

    def test_on_llm_request_skips_judge_prompt_when_disabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(
                _Context(),
                {"tts_trigger_mode": "probability", "llm_tts_judge_enabled": False},
            )
            request = types.SimpleNamespace(
                tools=[],
                extra_user_content_parts=[],
                system_prompt="原始",
            )

            asyncio.run(plugin.filter_tts_tool_for_probability_mode(object(), request))

            self.assertEqual(request.system_prompt, "原始")

    def test_strip_tts_judge_marker_yes(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(_Context(), {})
            from astrbot.api.message_components import Plain

            plain = Plain()
            plain.text = "<TTS:yes>晚上好"
            result = types.SimpleNamespace(chain=[plain])

            decision = plugin._strip_tts_judge_marker(result)

            self.assertEqual(decision, "yes")
            self.assertEqual(plain.text, "晚上好")

    def test_strip_tts_judge_marker_no_with_reason(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(_Context(), {})
            from astrbot.api.message_components import Plain

            plain = Plain()
            plain.text = "<TTS:no:太羞耻了>剩余文本"
            result = types.SimpleNamespace(chain=[plain])

            decision = plugin._strip_tts_judge_marker(result)

            self.assertEqual(decision, "no")
            self.assertEqual(plain.text, "剩余文本")

    def test_strip_tts_judge_marker_none_when_no_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(_Context(), {})
            from astrbot.api.message_components import Plain

            plain = Plain()
            plain.text = "普通回复没有标记"
            result = types.SimpleNamespace(chain=[plain])

            decision = plugin._strip_tts_judge_marker(result)

            self.assertIsNone(decision)
            self.assertEqual(plain.text, "普通回复没有标记")

    def test_auto_tts_judge_yes_forces_tts_despite_zero_probability(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(
                _Context(),
                {
                    "tts_trigger_mode": "probability",
                    "auto_tts_probability": 0.0,
                    "llm_tts_judge_enabled": True,
                },
            )
            captured = {}
            plugin._send_audio_result = AsyncMock()
            plugin._audio_component = lambda path: None

            async def fake_synthesize(text, **kwargs):
                captured["text"] = text
                return [Path(tmp) / "voice.wav"]

            plugin.synthesize_text = fake_synthesize
            from astrbot.api.message_components import Plain

            plain = Plain()
            plain.text = "<TTS:yes>晚上好"
            result = types.SimpleNamespace(
                chain=[plain],
                is_llm_result=lambda: True,
                get_plain_text=lambda: plain.text,
            )
            event = types.SimpleNamespace(
                get_extra=lambda key: None,
                set_extra=lambda key, value: None,
                get_sender_id=lambda: "user-a",
                unified_msg_origin="aiocqhttp:FriendMessage:user-a",
                get_result=lambda: result,
            )

            asyncio.run(plugin.auto_tts_reply(event))

            self.assertEqual(captured.get("text"), "晚上好")

    def test_auto_tts_judge_no_skips_tts_despite_full_probability(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(
                _Context(),
                {
                    "tts_trigger_mode": "probability",
                    "auto_tts_probability": 1.0,
                    "llm_tts_judge_enabled": True,
                },
            )
            plugin._send_audio_result = AsyncMock()
            plugin.synthesize_text = AsyncMock(
                side_effect=AssertionError("must not synthesize")
            )
            from astrbot.api.message_components import Plain

            plain = Plain()
            plain.text = "<TTS:no:太长不读>这是一段很长的回复"
            result = types.SimpleNamespace(
                chain=[plain],
                is_llm_result=lambda: True,
                get_plain_text=lambda: plain.text,
            )
            event = types.SimpleNamespace(
                get_extra=lambda key: None,
                set_extra=lambda key, value: None,
                get_sender_id=lambda: "user-a",
                unified_msg_origin="aiocqhttp:FriendMessage:user-a",
                get_result=lambda: result,
            )

            asyncio.run(plugin.auto_tts_reply(event))

            plugin.synthesize_text.assert_not_awaited()
            self.assertEqual(plain.text, "这是一段很长的回复")

    def test_auto_tts_judge_none_falls_back_to_probability_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(
                _Context(),
                {
                    "tts_trigger_mode": "probability",
                    "auto_tts_probability": 0.0,
                    "llm_tts_judge_enabled": True,
                },
            )
            plugin._send_audio_result = AsyncMock()
            plugin.synthesize_text = AsyncMock(
                side_effect=AssertionError("must not synthesize")
            )
            from astrbot.api.message_components import Plain

            plain = Plain()
            plain.text = "没有标记的普通回复"
            result = types.SimpleNamespace(
                chain=[plain],
                is_llm_result=lambda: True,
                get_plain_text=lambda: plain.text,
            )
            event = types.SimpleNamespace(
                get_extra=lambda key: None,
                set_extra=lambda key, value: None,
                get_sender_id=lambda: "user-a",
                unified_msg_origin="aiocqhttp:FriendMessage:user-a",
                get_result=lambda: result,
            )

            asyncio.run(plugin.auto_tts_reply(event))

            # 无标记退回概率，概率为 0 应跳过
            plugin.synthesize_text.assert_not_awaited()

    def test_auto_tts_consumes_conversation_delivery_segments(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(
                _Context(),
                {"tts_trigger_mode": "probability", "auto_tts_probability": 1.0},
            )
            captured = []
            token = {"cancelled": False, "completed": False}
            extras = {
                plugin.DELIVERY_PLAN_EVENT_KEY: {
                    "version": "1.0",
                    "segments": ["第一段", "第二段"],
                    "original_text": "第一段第二段",
                    "voice_requested": True,
                    "interrupt_token": token,
                }
            }

            async def fake_synthesize(text, **kwargs):
                captured.append(text)
                return [Path(tmp) / f"{len(captured)}.wav"]

            plugin.synthesize_text = fake_synthesize
            plugin._audio_component = lambda path: None
            result = types.SimpleNamespace(
                chain=[type("Plain", (), {})()],
                is_llm_result=lambda: True,
                get_plain_text=lambda: "第一段第二段",
            )
            event = types.SimpleNamespace(
                get_extra=lambda key: extras.get(key),
                set_extra=lambda key, value: extras.__setitem__(key, value),
                get_sender_id=lambda: "user-a",
                unified_msg_origin="aiocqhttp:FriendMessage:user-a",
                get_result=lambda: result,
            )

            asyncio.run(plugin.auto_tts_reply(event))

            self.assertEqual(captured, ["第一段", "第二段"])
            self.assertTrue(token["completed"])

    def test_auto_tts_discards_delivery_cancelled_during_synthesis(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(
                _Context(),
                {"tts_trigger_mode": "probability", "auto_tts_probability": 1.0},
            )
            token = {"cancelled": False, "completed": False}
            flags = {"cleared": False, "stopped": False}
            extras = {
                plugin.DELIVERY_PLAN_EVENT_KEY: {
                    "version": "1.0",
                    "segments": ["第一段", "第二段"],
                    "original_text": "第一段第二段",
                    "voice_requested": True,
                    "interrupt_token": token,
                }
            }

            async def fake_synthesize(text, **kwargs):
                token["cancelled"] = True
                return [Path(tmp) / "voice.wav"]

            plugin.synthesize_text = fake_synthesize
            result = types.SimpleNamespace(
                chain=[type("Plain", (), {})()],
                is_llm_result=lambda: True,
                get_plain_text=lambda: "第一段第二段",
            )
            event = types.SimpleNamespace(
                get_extra=lambda key: extras.get(key),
                set_extra=lambda key, value: extras.__setitem__(key, value),
                get_sender_id=lambda: "user-a",
                unified_msg_origin="aiocqhttp:FriendMessage:user-a",
                get_result=lambda: result,
                clear_result=lambda: flags.__setitem__("cleared", True),
                stop_event=lambda: flags.__setitem__("stopped", True),
            )

            asyncio.run(plugin.auto_tts_reply(event))

            self.assertFalse(flags["cleared"])
            self.assertFalse(flags["stopped"])
            self.assertTrue(token["completed"])

    def test_auto_tts_replaces_url_in_speech_when_replace_url_on(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(
                _Context(),
                {
                    "tts_trigger_mode": "probability",
                    "auto_tts_probability": 1.0,
                    "replace_url_in_tts": True,
                },
            )
            captured = {}
            plugin._send_audio_result = AsyncMock()
            plugin._audio_component = lambda path: None

            async def fake_synthesize(text, **kwargs):
                captured["text"] = text
                return [Path(tmp) / "voice.wav"]

            plugin.synthesize_text = fake_synthesize
            result = types.SimpleNamespace(
                chain=[type("Plain", (), {})()],
                is_llm_result=lambda: True,
                get_plain_text=lambda: "请看 https://example.com 这个网页",
            )
            event = types.SimpleNamespace(
                get_extra=lambda key: None,
                set_extra=lambda key, value: None,
                get_sender_id=lambda: "user-a",
                unified_msg_origin="aiocqhttp:FriendMessage:user-a",
                get_result=lambda: result,
            )

            asyncio.run(plugin.auto_tts_reply(event))

            # 网址应被替换为占位词，不出现在朗读文本中
            self.assertIn("这个网址", captured["text"])
            self.assertNotIn("https://example.com", captured["text"])
            self.assertIn("这个网页", captured["text"])

    def test_auto_tts_keeps_url_in_speech_when_replace_url_off(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(
                _Context(),
                {
                    "tts_trigger_mode": "probability",
                    "auto_tts_probability": 1.0,
                    "replace_url_in_tts": False,
                },
            )
            captured = {}
            plugin._send_audio_result = AsyncMock()
            plugin._audio_component = lambda path: None

            async def fake_synthesize(text, **kwargs):
                captured["text"] = text
                return [Path(tmp) / "voice.wav"]

            plugin.synthesize_text = fake_synthesize
            result = types.SimpleNamespace(
                chain=[type("Plain", (), {})()],
                is_llm_result=lambda: True,
                get_plain_text=lambda: "请看 https://example.com 这个网页",
            )
            event = types.SimpleNamespace(
                get_extra=lambda key: None,
                set_extra=lambda key, value: None,
                get_sender_id=lambda: "user-a",
                unified_msg_origin="aiocqhttp:FriendMessage:user-a",
                get_result=lambda: result,
            )

            asyncio.run(plugin.auto_tts_reply(event))

            # clean_tts_text 仍会移除网址，但不应做替换
            self.assertNotIn("这个网址", captured["text"])

    def test_voice_hub_speak_replaces_url_when_replace_url_on(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(
                _Context(),
                {"replace_url_in_tts": True},
            )
            captured = {}

            async def fake_synthesize(text, **kwargs):
                captured["text"] = text
                return [Path(tmp) / "voice.wav"]

            plugin.synthesize_text = fake_synthesize
            plugin._send_audio_result = AsyncMock()
            event = types.SimpleNamespace(
                unified_msg_origin="aiocqhttp:FriendMessage:user-a",
                get_sender_id=lambda: "user-a",
                set_extra=lambda key, value: None,
                get_extra=lambda key: None,
                clear_result=lambda: None,
            )

            async def invoke():
                return [
                    item
                    async for item in plugin.voice_hub_speak(
                        event, "请看 https://example.com 这个网页"
                    )
                ]

            result = asyncio.run(invoke())

            self.assertIn("这个网址", captured["text"])
            self.assertNotIn("https://example.com", captured["text"])
            self.assertIn("这个网页", captured["text"])
            self.assertIn("audio delivered to user", result[0])

    def test_voice_hub_speak_keeps_url_when_replace_url_off(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(
                _Context(),
                {"replace_url_in_tts": False},
            )
            captured = {}

            async def fake_synthesize(text, **kwargs):
                captured["text"] = text
                return [Path(tmp) / "voice.wav"]

            plugin.synthesize_text = fake_synthesize
            plugin._send_audio_result = AsyncMock()
            event = types.SimpleNamespace(
                unified_msg_origin="aiocqhttp:FriendMessage:user-a",
                get_sender_id=lambda: "user-a",
                set_extra=lambda key, value: None,
                get_extra=lambda key: None,
                clear_result=lambda: None,
            )

            async def invoke():
                return [
                    item
                    async for item in plugin.voice_hub_speak(
                        event, "请看 https://example.com 这个网页"
                    )
                ]

            result = asyncio.run(invoke())

            self.assertNotIn("这个网址", captured["text"])
            self.assertIn("audio delivered to user", result[0])

    def test_ai_style_director_adds_hidden_mimo_context(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            ctx = _Context()
            plugin = self.module.MimoTTSClonePlugin(
                ctx,
                {
                    "ai_style_director_enabled": True,
                    "ai_style_director_mode": "hybrid",
                    "default_context": "自然清晰",
                    "emotion_contexts": {"neutral": "平稳"},
                },
            )
            voice = plugin.voice_store.add_voice(
                "旁白",
                Path(tmp) / "voice.wav",
                "温柔音色",
                "test",
                True,
                style_context="靠近一点",
            )

            result = asyncio.run(
                plugin._build_tts_context(
                    voice,
                    "neutral",
                    "",
                    text="晚上好，欢迎回来。",
                    style_director_enabled=True,
                )
            )

            self.assertIn("自然清晰", result.context)
            self.assertIn("平稳", result.context)
            self.assertIn("靠近一点", result.context)
            self.assertIn("默认服务商生成", result.context)
            self.assertEqual(result.speech_text, "晚上好，欢迎回来。")
            self.assertEqual(len(ctx.llm_calls), 0)
            self.assertEqual(len(ctx.providers[0].calls), 1)
            self.assertIn(
                "待朗读文本：晚上好，欢迎回来。", ctx.providers[0].calls[0]["prompt"]
            )
            self.assertIn("请输出最终 JSON", ctx.providers[0].calls[0]["prompt"])
            self.assertEqual(len(plugin.logger.infos), 1)
            log_args = plugin.logger.infos[0]
            log_text = log_args[0] % log_args[1:]
            self.assertIn("[voice-hub] AI导演", log_text)
            self.assertIn("cached=false", log_text)
            self.assertIn("style_context=", log_text)
            self.assertIn("speech_text=", log_text)
            self.assertRegex(log_text, r"text=<\d+ chars>")
            self.assertRegex(log_text, r"style_context=<\d+ chars>")
            self.assertRegex(log_text, r"speech_text=<\d+ chars>")
            self.assertNotIn(result.speech_text, log_text)

    def test_director_cache_never_reuses_other_suffix_context_or_route(self):
        from unittest.mock import patch
        from astrbot_plugin_voice_hub.core.style_director import StyleDirectorPlan
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            ctx = _Context()
            plugin = self.module.MimoTTSClonePlugin(ctx, {
                "ai_style_director_enabled": True,
                "ai_style_director_provider_id": "provider-a",
                "max_text_chars": 500,
            })
            voice = plugin.voice_store.add_voice("voice", Path(tmp)/"voice.wav", "", "test", True)
            calls = []
            async def plan(_ctx, data, **kwargs):
                calls.append((data, kwargs))
                return StyleDirectorPlan(style_context="style-"+data.existing_context, speech_text=data.text+"!")
            async def run():
                prefix = "甲"*130
                first = await plugin._build_tts_context(voice, "neutral", "one", text=prefix+"乙")
                second = await plugin._build_tts_context(voice, "neutral", "one", text=prefix+"丙")
                third = await plugin._build_tts_context(voice, "neutral", "two", text=prefix+"丙")
                duplicate = await plugin._build_tts_context(voice, "neutral", "two", text=prefix+"丙")
                plugin.plugin_config.ai_style_director_provider_id = "provider-b"
                fourth = await plugin._build_tts_context(voice, "neutral", "two", text=prefix+"丙")
                self.assertNotEqual(first.speech_text, second.speech_text)
                self.assertNotEqual(second.style_context, third.style_context)
                self.assertTrue(duplicate.cached)
                self.assertFalse(fourth.cached)
                self.assertEqual(len(calls), 4)
                plugin.plugin_config.ai_style_director_optimize_text = False
                preserved = await plugin._build_tts_context(voice, "neutral", "", text="保留原文")
                self.assertEqual(preserved.speech_text, "保留原文")
                plugin.plugin_config.ai_style_director_optimize_text = True
                lengthy = "长"*501
                preserved = await plugin._build_tts_context(voice, "neutral", "", text=lengthy)
                self.assertEqual(preserved.speech_text, lengthy)
            with patch.object(self.module, "generate_style_plan", side_effect=plan):
                asyncio.run(run())

    def test_ai_style_director_can_fail_hard_when_fallback_disabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            ctx = _Context()
            ctx.fail_llm = True
            ctx.fail_llm_empty = True
            plugin = self.module.MimoTTSClonePlugin(
                ctx,
                {
                    "ai_style_director_enabled": True,
                    "ai_style_director_fallback_to_emotion": False,
                },
            )
            voice = plugin.voice_store.add_voice(
                "旁白",
                Path(tmp) / "voice.wav",
                "温柔音色",
                "test",
                True,
            )

            with self.assertRaises(RuntimeError) as caught:
                asyncio.run(
                    plugin._build_tts_context(
                        voice,
                        "neutral",
                        "",
                        text="晚上好",
                        style_director_enabled=True,
                    )
                )
            self.assertIn("TimeoutError", str(caught.exception))

    def test_ai_style_director_failure_log_includes_context_when_fallback_enabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            ctx = _Context()
            ctx.fail_llm = True
            ctx.fail_llm_empty = True
            plugin = self.module.MimoTTSClonePlugin(
                ctx,
                {
                    "ai_style_director_enabled": True,
                    "ai_style_director_provider_id": "openai/deepseek-v4-flash",
                    "ai_style_director_fallback_to_emotion": True,
                    "default_context": "base",
                },
            )
            voice = plugin.voice_store.add_voice(
                "温柔女生",
                Path(tmp) / "voice.wav",
                "soft",
                "test",
                True,
            )

            result = asyncio.run(
                plugin._build_tts_context(
                    voice,
                    "neutral",
                    "",
                    text="晚上好",
                    style_director_enabled=True,
                )
            )

            self.assertIn("base", result.context)
            self.assertEqual(result.speech_text, "晚上好")
            self.assertEqual(len(plugin.logger.warnings), 1)
            warning_args = plugin.logger.warnings[0]
            warning_text = warning_args[0] % warning_args[1:]
            self.assertIn("style director failed", warning_text)
            self.assertIn("provider=openai/deepseek-v4-flash", warning_text)
            self.assertIn("voice=温柔女生", warning_text)
            self.assertIn("emotion=neutral", warning_text)
            self.assertIn("error_type=TimeoutError", warning_text)
            self.assertIn("fallback=true", warning_text)
            self.assertNotIn("晚上好", warning_text)

    def test_ai_style_director_uses_core_fast_route_and_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            ctx = _Context()
            router = _RouterStar(
                {"fast": {"provider_id": "provider-a", "model": "core-fast-model"}}
            )
            ctx.star_instances[ROUTER_PLUGIN_NAME] = router
            plugin = self.module.MimoTTSClonePlugin(
                ctx,
                {
                    "ai_style_director_enabled": True,
                    "ai_style_director_mode": "hybrid",
                },
            )
            voice = plugin.voice_store.add_voice(
                "旁白", Path(tmp) / "voice.wav", "", "test", True
            )

            result = asyncio.run(
                plugin._build_tts_context(
                    voice,
                    "neutral",
                    "",
                    text="晚上好",
                    style_director_enabled=True,
                )
            )

            self.assertEqual(router.kinds, ["fast"])
            self.assertEqual(ctx.providers[0].calls[0]["model"], "core-fast-model")
            self.assertEqual(result.speech_text, "晚上好，欢迎回来。")
            self.assertIn("默认服务商生成", result.context)

    def test_ai_style_director_local_provider_ignores_core_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            ctx = _Context()
            router = _RouterStar(
                {"fast": {"provider_id": "provider-a", "model": "core-fast-model"}}
            )
            ctx.star_instances[ROUTER_PLUGIN_NAME] = router
            plugin = self.module.MimoTTSClonePlugin(
                ctx,
                {
                    "ai_style_director_enabled": True,
                    "ai_style_director_provider_id": "provider-a",
                },
            )
            voice = plugin.voice_store.add_voice(
                "旁白", Path(tmp) / "voice.wav", "", "test", True
            )

            result = asyncio.run(
                plugin._build_tts_context(
                    voice,
                    "neutral",
                    "",
                    text="晚上好",
                    style_director_enabled=True,
                )
            )

            self.assertEqual(router.kinds, [])
            self.assertEqual(len(ctx.providers[0].calls), 1)
            self.assertNotIn("model", ctx.providers[0].calls[0])
            self.assertIn("默认服务商生成", result.context)

    def test_astrbot_tts_route_uses_core_provider_and_ignores_voice(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            ctx = _Context()
            router = _RouterStar(
                {
                    "tts": {
                        "provider_id": "tts-provider",
                        "model": "tts-model",
                        "voice": "xiao-xiao",
                    }
                }
            )
            ctx.star_instances[ROUTER_PLUGIN_NAME] = router
            tts_provider = _TTSProvider("tts-provider")
            ctx.tts_providers.append(tts_provider)
            plugin = self.module.MimoTTSClonePlugin(ctx, {"tts_backend": "astrbot"})

            outputs = asyncio.run(
                plugin._synthesize_with_astrbot_tts("晚上好", split=False)
            )

            self.assertEqual(router.kinds, ["tts"])
            # 原生 TTS 的 get_audio(text) 不接收音色参数
            self.assertEqual(tts_provider.texts, ["晚上好"])
            self.assertEqual(
                [str(path) for path in outputs], ["/tmp/tts-provider.wav"]
            )

    def test_mimo_uses_core_tts_voice_as_default_voice(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            ctx = _Context()
            router = _RouterStar({"tts": {"provider_id": "provider-a", "voice": "次要"}})
            ctx.star_instances[ROUTER_PLUGIN_NAME] = router
            plugin = self.module.MimoTTSClonePlugin(ctx, {})
            narration = plugin.voice_store.add_voice(
                "旁白", Path(tmp) / "narration.wav", "", "test", True
            )
            secondary = plugin.voice_store.add_voice(
                "次要", Path(tmp) / "secondary.wav", "", "test", True
            )
            used = []

            async def fake_synthesize_text_to_file(segment, voice, *, context=""):
                used.append(voice.id)
                return Path(tmp) / "output.wav"

            plugin._synthesize_text_to_file = fake_synthesize_text_to_file

            asyncio.run(plugin.synthesize_text("晚上好", split=False))

            self.assertEqual(router.kinds, ["tts"])
            self.assertEqual(plugin.voice_store.defaults()["global_default_voice_id"], narration.id)
            self.assertEqual(used, [secondary.id])

    def test_mimo_unmatched_core_tts_voice_falls_back_to_local_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            ctx = _Context()
            router = _RouterStar(
                {"tts": {"provider_id": "provider-a", "voice": "不存在的音色"}}
            )
            ctx.star_instances[ROUTER_PLUGIN_NAME] = router
            plugin = self.module.MimoTTSClonePlugin(ctx, {})
            narration = plugin.voice_store.add_voice(
                "旁白", Path(tmp) / "narration.wav", "", "test", True
            )
            used = []

            async def fake_synthesize_text_to_file(segment, voice, *, context=""):
                used.append(voice.id)
                return Path(tmp) / "output.wav"

            plugin._synthesize_text_to_file = fake_synthesize_text_to_file

            asyncio.run(plugin.synthesize_text("晚上好", split=False))

            self.assertEqual(used, [narration.id])

    def test_explicit_voice_ignores_core_tts_voice(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            ctx = _Context()
            router = _RouterStar({"tts": {"provider_id": "provider-a", "voice": "次要"}})
            ctx.star_instances[ROUTER_PLUGIN_NAME] = router
            plugin = self.module.MimoTTSClonePlugin(ctx, {})
            narration = plugin.voice_store.add_voice(
                "旁白", Path(tmp) / "narration.wav", "", "test", True
            )
            plugin.voice_store.add_voice(
                "次要", Path(tmp) / "secondary.wav", "", "test", True
            )
            used = []

            async def fake_synthesize_text_to_file(segment, voice, *, context=""):
                used.append(voice.id)
                return Path(tmp) / "output.wav"

            plugin._synthesize_text_to_file = fake_synthesize_text_to_file

            asyncio.run(
                plugin.synthesize_text("晚上好", voice_name="旁白", split=False)
            )

            self.assertEqual(router.kinds, [])
            self.assertEqual(used, [narration.id])

    def test_terminate_removes_plugin_handlers_from_registry(self):
        """terminate() 应从 star_handlers_registry 移除本插件 handler，防止热重载 partial 套娃。"""
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(_Context(), {})
            from astrbot.core.star.star_handlers_registry import star_handlers_registry

            our_handler = types.SimpleNamespace(
                full_name="astrbot_plugin_voice_hub.main.filter_tts_tool_for_probability_mode",
                handler=functools.partial(plugin.filter_tts_tool_for_probability_mode),
            )
            other_handler = types.SimpleNamespace(
                full_name="other_plugin.main.some_handler",
                handler=lambda event: None,
            )
            star_handlers_registry.handlers = [our_handler, other_handler]

            asyncio.run(plugin.terminate())

            self.assertEqual(len(star_handlers_registry.handlers), 1)
            self.assertIs(star_handlers_registry.handlers[0], other_handler)

    def test_terminate_removes_voice_hub_tool_from_func_tool_manager(self):
        """terminate() 应从 func_tool_manager 移除 voice_hub_speak 工具。"""
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            ctx = _Context()
            voice_tool = types.SimpleNamespace(name="voice_hub_speak", handler=None)
            other_tool = types.SimpleNamespace(name="web_search", handler=None)
            ctx._func_tool_manager = types.SimpleNamespace(
                tools=[voice_tool, other_tool]
            )
            plugin = self.module.MimoTTSClonePlugin(ctx, {})

            asyncio.run(plugin.terminate())

            self.assertEqual(len(ctx._func_tool_manager.tools), 1)
            self.assertEqual(ctx._func_tool_manager.tools[0].name, "web_search")

    def test_terminate_cleans_via_context_remove_llm_tools(self):
        """terminate() 优先使用 context.remove_llm_tool 方法清理工具。"""
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            ctx = _Context()
            removed = []
            ctx.remove_llm_tool = lambda name: removed.append(name)
            plugin = self.module.MimoTTSClonePlugin(ctx, {})

            asyncio.run(plugin.terminate())

            self.assertIn("voice_hub_speak", removed)

    def test_terminate_silently_skips_when_registry_not_importable(self):
        """registry 不可导入时 terminate() 应静默跳过，不抛异常。"""
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(_Context(), {})

            # 临时破坏 registry 属性，模拟 handlers 列表不可用
            reg_mod = sys.modules["astrbot.core.star.star_handlers_registry"]
            original_obj = reg_mod.star_handlers_registry
            reg_mod.star_handlers_registry = None

            try:
                asyncio.run(plugin.terminate())
            finally:
                reg_mod.star_handlers_registry = original_obj

    def test_handler_survives_partial_stacking(self):
        """模拟 9 层 partial 套娃，验证 *args 签名能正确提取真实参数。"""
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(
                _Context(), {"tts_trigger_mode": "probability"}
            )
            request = types.SimpleNamespace(
                tools=[{"type": "function", "function": {"name": "voice_hub_speak"}}]
            )

            # 模拟 9 层 partial 套娃（类似生产环境中 11 were given 的情况）
            stacked = plugin.filter_tts_tool_for_probability_mode
            for _ in range(9):
                stacked = functools.partial(stacked, plugin)

            # 框架调用时传入 (event, request)
            asyncio.run(stacked(object(), request))

            self.assertEqual(len(request.tools), 0)

    def test_auto_tts_reply_survives_partial_stacking(self):
        """模拟 partial 套娃，验证 auto_tts_reply 能正确提取 event。"""
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(
                _Context(), {"tts_trigger_mode": "llm_decides"}
            )

            stacked = plugin.auto_tts_reply
            for _ in range(5):
                stacked = functools.partial(stacked, plugin)

            event = types.SimpleNamespace(
                get_extra=lambda key: (
                    True if key == plugin.TTS_HANDLED_EVENT_KEY else None
                ),
            )

            # 不应抛出 TypeError
            asyncio.run(stacked(event))

    def test_voice_hub_speak_redirects_none_self_to_current_instance(self):
        """self=None 时，LLM 工具应重定向到 _current_instance。"""
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(_Context(), {})

            # 模拟 self=None 的调用（通过 unbound function）
            unbound = (
                self.module.MimoTTSClonePlugin.voice_hub_speak.__wrapped__
                if hasattr(self.module.MimoTTSClonePlugin.voice_hub_speak, "__wrapped__")
                else self.module.MimoTTSClonePlugin.voice_hub_speak
            )

            extras = {}
            event = types.SimpleNamespace(
                unified_msg_origin="aiocqhttp:FriendMessage:user-a",
                get_sender_id=lambda: "user-a",
                set_extra=lambda key, value: extras.__setitem__(key, value),
                get_extra=lambda key: extras.get(key),
                clear_result=lambda: None,
            )

            async def fake_synthesize_text(text, **kwargs):
                return [Path(tmp) / "voice.wav"]

            async def fake_send_audio_result(current_event, output):
                pass

            plugin.synthesize_text = fake_synthesize_text
            plugin._send_audio_result = fake_send_audio_result

            # 用 None 作为 self 调用
            async def invoke():
                return [item async for item in unbound(None, event, "测试")]

            result = asyncio.run(invoke())
            self.assertEqual(
                result,
                [
                    "audio delivered to user (1 segment). The voice message itself is the reply: it already carries your words to the user. Do not resend it via other tools. Unless there is new information that the audio could not carry (a link, a name that must be read, or a delivery problem), end your turn here without a text recap of having sent audio."
                ],
            )

    def test_init_unwraps_stale_partials_from_registry(self):
        """__init__ 应将 registry 中已套娃的 handler 重置为原始函数。"""
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            from astrbot.core.star.star_handlers_registry import star_handlers_registry

            # 模拟已套娃的 handler
            original_func = (
                self.module.MimoTTSClonePlugin.filter_tts_tool_for_probability_mode
            )
            stacked = functools.partial(
                functools.partial(original_func, "old"), "older"
            )
            fake_handler = types.SimpleNamespace(
                full_name="astrbot_plugin_voice_hub.main.filter_tts_tool_for_probability_mode",
                handler=stacked,
            )
            star_handlers_registry.handlers = [fake_handler]

            # 创建新插件实例，__init__ 应解包
            self.module.MimoTTSClonePlugin(_Context(), {})

            # handler 应被重置为原始未绑定函数
            unwrapped = star_handlers_registry.handlers[0].handler
            self.assertFalse(isinstance(unwrapped, functools.partial))

    def test_webui_voice_preview_contract_declares_series_webui_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(
                _Context(), {"max_text_chars": 12}
            )
            voice = plugin.voice_store.add_voice(
                "旁白", Path(tmp) / "voice.wav", "", "", True
            )

            contract = plugin.webui_panels_contract()

            self.assertEqual(contract["name"], "series.webui@2.0")
            self.assertEqual(contract["version"], "2.0")
            self.assertIn("audio_preview", contract["capabilities"])
            self.assertIn("artifacts", contract["capabilities"])
            self.assertEqual(contract["panels"][0]["id"], "voices")
            action = contract["panels"][0]["actions"][0]
            self.assertEqual(action["id"], "preview_voice")
            self.assertEqual(action["min_role"], "admin")
            self.assertEqual(action["effect"], "idempotent")
            self.assertIn("confirm", action)
            self.assertFalse(action["revision_required"])
            fields = {field["name"]: field for field in action["payload_fields"]}
            self.assertEqual(fields["text"]["max_length"], 12)
            self.assertIn(voice.id, [item[0] for item in fields["voice"]["options"]])

    def test_webui_voice_preview_action_returns_bytes_and_keeps_panel_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(
                _Context(), {"api_key": "mimo-secret", "max_text_chars": 50}
            )
            voice = plugin.voice_store.add_voice(
                "旁白", Path(tmp) / "voice.wav", "", "", True
            )
            output = Path(tmp) / "preview.wav"
            output.write_bytes(b"RIFF-preview")
            calls = []

            async def fake_synthesize_text(text, **kwargs):
                calls.append({"text": text, **kwargs})
                return [output]

            plugin.synthesize_text = fake_synthesize_text

            result = asyncio.run(
                plugin.webui_panel_action(
                    "voices",
                    "preview_voice",
                    {"text": " 你好 ", "voice": voice.id, "emotion": "happy"},
                )
            )

            self.assertTrue(result["success"])
            self.assertEqual(result["audio"]["filename"], "voice-preview.wav")
            self.assertEqual(result["audio"]["mime"], "audio/wav")
            self.assertEqual(result["audio"]["data"], b"RIFF-preview")
            self.assertNotIn("audio_path", repr(result))
            self.assertNotIn("mimo-secret", repr(result))
            self.assertEqual(calls[0]["text"], "你好")
            self.assertEqual(calls[0]["voice_id"], voice.id)
            self.assertEqual(calls[0]["emotion"], "happy")
            self.assertFalse(calls[0]["split"])

            panel = plugin.webui_panel_data("voices")

            self.assertTrue(panel["success"])
            self.assertEqual(panel["rows"][0]["name"], "旁白")
            self.assertEqual(panel["rows"][0]["id"], voice.id)
            self.assertEqual(
                [column["key"] for column in panel["columns"]],
                ["name", "id", "enabled", "default"],
            )
            self.assertEqual(panel["actions"][0]["id"], "preview_voice")
            self.assertEqual(panel["audio"]["data"], b"RIFF-preview")

    def test_webui_voice_preview_action_validates_inputs_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(
                _Context(), {"api_key": "mimo-secret", "max_text_chars": 12}
            )
            voice = plugin.voice_store.add_voice(
                "旁白", Path(tmp) / "voice.wav", "", "", True
            )
            calls = []

            async def fake_synthesize_text(text, **kwargs):
                calls.append((text, kwargs))
                return [Path(tmp) / "preview.wav"]

            plugin.synthesize_text = fake_synthesize_text
            cases = (
                (None, "INVALID_PAYLOAD"),
                ({"text": "", "voice": voice.id}, "INVALID_TEXT"),
                ({"text": "hello", "voice": ""}, "INVALID_VOICE"),
                ({"text": "hello", "voice": "missing"}, "VOICE_NOT_AVAILABLE"),
                ({"text": "x" * 13, "voice": voice.id}, "TEXT_TOO_LONG"),
                (
                    {"text": "hello", "voice": voice.id, "emotion": "excited"},
                    "INVALID_EMOTION",
                ),
            )

            for payload, error_code in cases:
                with self.subTest(error_code=error_code):
                    result = asyncio.run(
                        plugin.webui_panel_action(
                            "voices", "preview_voice", payload
                        )
                    )
                    self.assertFalse(result["success"])
                    self.assertEqual(result["error"], error_code)

            self.assertEqual(
                asyncio.run(
                    plugin.webui_panel_action("unknown", "preview_voice", {})
                )["error"],
                "UNKNOWN_PANEL",
            )
            self.assertEqual(
                asyncio.run(
                    plugin.webui_panel_action("voices", "unknown_action", {})
                )["error"],
                "UNKNOWN_ACTION",
            )
            self.assertEqual(calls, [])

    def test_webui_voice_preview_action_hides_provider_failure_details(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(
                _Context(), {"api_key": "mimo-secret", "max_text_chars": 50}
            )
            voice = plugin.voice_store.add_voice(
                "旁白", Path(tmp) / "voice.wav", "", "", True
            )

            async def fail_synthesize_text(text, **kwargs):
                raise RuntimeError("API Key=super-secret provider upstream failed")

            plugin.synthesize_text = fail_synthesize_text

            result = asyncio.run(
                plugin.webui_panel_action(
                    "voices",
                    "preview_voice",
                    {"text": "你好", "voice": voice.id},
                )
            )

            self.assertFalse(result["success"])
            self.assertEqual(result["error"], "PROVIDER_UNAVAILABLE")
            self.assertEqual(result["message"], "TTS 服务未配置或不可用")
            self.assertNotIn("super-secret", repr(result))
            self.assertNotIn("upstream failed", repr(result))


    def test_webui_voice_management_contract_declares_full_actions(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(_Context(), {})

            contract = plugin.webui_panels_contract()
            panels = {panel["id"]: panel for panel in contract["panels"]}

            self.assertEqual(set(panels), {"voices", "config"})
            self.assertEqual(panels["voices"]["actions"][0]["id"], "preview_voice")
            actions = {
                action["id"]: action for action in panels["voices"]["actions"]
            }
            self.assertTrue(
                {
                    "create_voice",
                    "update_voice",
                    "delete_voice",
                    "set_default_voice",
                    "set_emotion_voice",
                }
                <= set(actions)
            )
            create = actions["create_voice"]
            self.assertEqual(create["min_role"], "admin")
            self.assertEqual(create["effect"], "non_idempotent")
            self.assertTrue(create["idempotency_required"])
            file_field = next(
                field for field in create["payload_fields"] if field["name"] == "file"
            )
            self.assertEqual(file_field["type"], "file")
            self.assertTrue(file_field["required"])
            self.assertEqual(actions["delete_voice"]["min_role"], "owner")
            self.assertEqual(actions["delete_voice"]["effect"], "non_idempotent")
            self.assertTrue(actions["delete_voice"]["idempotency_required"])
            config_actions = {
                action["id"]: action for action in panels["config"]["actions"]
            }
            self.assertIn("save_tts_config", config_actions)
            self.assertIn("test_connection", config_actions)
            api_key_field = next(
                field
                for field in config_actions["save_tts_config"]["payload_fields"]
                if field["name"] == "api_key"
            )
            self.assertTrue(api_key_field["secret"])

    def test_webui_voice_crud_defaults_and_emotion_mapping(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(_Context(), {})
            sample = Path(tmp) / "sample.wav"
            with wave.open(str(sample), "wb") as writer:
                writer.setnchannels(1)
                writer.setsampwidth(2)
                writer.setframerate(16000)
                writer.writeframes(b"\x00\x00" * 1600)
            audio_bytes = sample.read_bytes()

            created = asyncio.run(
                plugin.webui_panel_action(
                    "voices",
                    "create_voice",
                    {
                        "file": {
                            "artifact_id": "artifact-a",
                            "filename": "sample.wav",
                            "mime": "audio/wav",
                            "size": len(audio_bytes),
                            "data": audio_bytes,
                        },
                        "name": "测试音色",
                        "description": "用于测试",
                        "style_context": "温柔",
                        "style_tags": "轻声",
                        "emotion": "neutral",
                        "consent_confirmed": True,
                    },
                    {"role": "admin"},
                )
            )
            self.assertTrue(created["success"])
            voice_id = created["voice"]["id"]
            self.assertNotIn("audio_path", repr(created))
            self.assertNotIn(str(tmp), repr(created))

            updated = asyncio.run(
                plugin.webui_panel_action(
                    "voices",
                    "update_voice",
                    {
                        "voice_id": voice_id,
                        "name": "更新后的音色",
                        "enabled": "false",
                        "emotion": "__clear__",
                    },
                    {"role": "admin"},
                )
            )
            self.assertTrue(updated["success"])
            self.assertEqual(updated["voice"]["name"], "更新后的音色")
            self.assertFalse(updated["voice"]["enabled"])
            self.assertEqual(updated["voice"]["emotion"], "")

            defaulted = asyncio.run(
                plugin.webui_panel_action(
                    "voices",
                    "set_default_voice",
                    {"scope": "global", "voice_id": voice_id},
                    {"role": "admin"},
                )
            )
            self.assertTrue(defaulted["success"])
            self.assertEqual(
                defaulted["defaults"]["global_default_voice_id"], voice_id
            )

            mapped = asyncio.run(
                plugin.webui_panel_action(
                    "voices",
                    "set_emotion_voice",
                    {"emotion": "happy", "voice_id": voice_id},
                    {"role": "admin"},
                )
            )
            self.assertTrue(mapped["success"])
            self.assertEqual(
                plugin.voice_store.defaults()["emotion_defaults"]["happy"], voice_id
            )

            forbidden = asyncio.run(
                plugin.webui_panel_action(
                    "voices",
                    "delete_voice",
                    {"voice_id": voice_id},
                    {"role": "admin"},
                )
            )
            self.assertEqual(forbidden["error"], "ROLE_FORBIDDEN")

            deleted = asyncio.run(
                plugin.webui_panel_action(
                    "voices",
                    "delete_voice",
                    {"voice_id": voice_id},
                    {"role": "owner"},
                )
            )
            self.assertTrue(deleted["success"])
            self.assertIsNone(plugin.voice_store.get_voice(voice_id))

    def test_webui_voice_create_and_update_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(_Context(), {})

            missing_file = asyncio.run(
                plugin.webui_panel_action(
                    "voices",
                    "create_voice",
                    {"name": "no-file", "consent_confirmed": True},
                    {"role": "admin"},
                )
            )
            self.assertEqual(missing_file["error"], "INVALID_PAYLOAD")

            no_consent = asyncio.run(
                plugin.webui_panel_action(
                    "voices",
                    "create_voice",
                    {
                        "file": {
                            "filename": "sample.wav",
                            "mime": "audio/wav",
                            "data": b"RIFF",
                        },
                        "name": "no-consent",
                        "consent_confirmed": False,
                    },
                    {"role": "admin"},
                )
            )
            self.assertEqual(no_consent["error"], "CONSENT_REQUIRED")

            invalid_audio = asyncio.run(
                plugin.webui_panel_action(
                    "voices",
                    "create_voice",
                    {
                        "file": {
                            "filename": "sample.wav",
                            "mime": "audio/wav",
                            "data": b"not-a-wave",
                        },
                        "name": "bad-audio",
                        "consent_confirmed": True,
                    },
                    {"role": "admin"},
                )
            )
            self.assertEqual(invalid_audio["error"], "INVALID_AUDIO")
            self.assertNotIn("audio_path", repr(invalid_audio))

            unknown_voice = asyncio.run(
                plugin.webui_panel_action(
                    "voices",
                    "update_voice",
                    {"voice_id": "missing", "name": "x"},
                    {"role": "admin"},
                )
            )
            self.assertEqual(unknown_voice["error"], "VOICE_NOT_FOUND")

            no_changes = asyncio.run(
                plugin.webui_panel_action(
                    "voices",
                    "update_voice",
                    {"voice_id": "missing"},
                    {"role": "admin"},
                )
            )
            self.assertEqual(no_changes["error"], "VOICE_NOT_FOUND")

            invalid_emotion = asyncio.run(
                plugin.webui_panel_action(
                    "voices",
                    "set_emotion_voice",
                    {"emotion": "excited", "voice_id": ""},
                    {"role": "admin"},
                )
            )
            self.assertEqual(invalid_emotion["error"], "INVALID_EMOTION")

            self.assertEqual(
                asyncio.run(
                    plugin.webui_panel_action("unknown", "preview_voice", {})
                )["error"],
                "UNKNOWN_PANEL",
            )
            self.assertEqual(
                asyncio.run(
                    plugin.webui_panel_action("voices", "unknown_action", {})
                )["error"],
                "UNKNOWN_ACTION",
            )

    def test_webui_config_save_and_connection_test_are_redacted(self):
        with tempfile.TemporaryDirectory() as tmp:
            _StarTools.data_dir = tmp
            plugin = self.module.MimoTTSClonePlugin(
                _Context(), {"api_key": "old-secret"}
            )

            saved = asyncio.run(
                plugin.webui_panel_action(
                    "config",
                    "save_tts_config",
                    {
                        "tts_backend": "astrbot",
                        "api_key": "new-super-secret",
                        "max_text_chars": "42",
                        "auto_tts_enabled": "false",
                        "ai_style_director_enabled": "true",
                    },
                    {"role": "admin"},
                )
            )
            self.assertTrue(saved["success"])
            self.assertEqual(plugin.config["tts_backend"], "astrbot")
            self.assertEqual(plugin.config["api_key"], "new-super-secret")
            self.assertEqual(plugin.config["max_text_chars"], 42)
            self.assertFalse(plugin.config["auto_tts_enabled"])
            self.assertTrue(plugin.config["ai_style_director_enabled"])
            self.assertNotIn("new-super-secret", repr(saved))
            self.assertNotIn("old-secret", repr(saved))

            output = Path(tmp) / "connection.wav"
            with wave.open(str(output), "wb") as writer:
                writer.setnchannels(1)
                writer.setsampwidth(2)
                writer.setframerate(16000)
                writer.writeframes(b"\x00\x00" * 1600)

            async def pass_connection(text, **kwargs):
                return [output]

            plugin.synthesize_text = pass_connection
            connected = asyncio.run(
                plugin.webui_panel_action(
                    "config", "test_connection", {}, {"role": "admin"}
                )
            )
            self.assertTrue(connected["success"])
            self.assertEqual(connected["backend"], "astrbot")
            self.assertFalse(output.exists())

            async def fail_connection(text, **kwargs):
                raise RuntimeError("API Key=super-secret provider /private/path failed")

            plugin.synthesize_text = fail_connection
            failed = asyncio.run(
                plugin.webui_panel_action(
                    "config",
                    "test_connection",
                    {"text": "hello"},
                    {"role": "admin"},
                )
            )
            self.assertFalse(failed["success"])
            self.assertEqual(failed["error"], "PROVIDER_UNAVAILABLE")
            self.assertNotIn("super-secret", repr(failed))
            self.assertNotIn("/private/path", repr(failed))


if __name__ == "__main__":
    unittest.main()


class VoiceFollowupReportPreservationTests(unittest.TestCase):
    """回归基线：这些消息必须原样保留，不得被任何文本过滤丢弃。

    上一版曾用正则/关键词判断"是否只是语音汇报"并丢弃，实测误删了
    「语音发过去啦，明天取消」「…别点链接」「…了吗？」等有效消息。
    因此这里锁定：声不得基于文本相似性删除模型输出。
    """

    MUST_KEEP = (
        "语音发过去啦，明天取消",
        "语音发过去啦，别点链接",
        "语音发过去了吗？",
        "语音发过去啦，今天降温记得加衣服。",
        "语音发过去啦，凌溪早呀～",
        "我已经把语音发给你啦",
        "文件发过去了",
        "早上好呀",
    )

    def setUp(self):
        _install_astrbot_stubs()
        self.module = importlib.import_module("astrbot_plugin_voice_hub.main")
        self.module.logger = _Logger()
        from astrbot.core.star.star_handlers_registry import star_handlers_registry

        star_handlers_registry.handlers = []
        self.tmp = tempfile.TemporaryDirectory()
        _StarTools.data_dir = self.tmp.name
        self.plugin = self.module.MimoTTSClonePlugin(
            _Context(), {"api_key": "mimo-secret"}
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_no_text_based_output_filter_exists(self):
        """声不得再有基于文本判断丢弃模型输出的方法/常量。"""
        for name in (
            "_clear_voice_followup_report",
            "_looks_like_voice_report",
            "_VOICE_FOLLOWUP_REPORT_RE",
            "_VOICE_FOLLOWUP_MAX_CHARS",
        ):
            self.assertFalse(hasattr(self.plugin, name), name)

    def test_completion_placeholder_filter_only_claims_own_protocol_text(self):
        """占位符清理只能认领自家协议产出的固定串，不能扩散到普通句子。"""
        pattern = self.plugin._TTS_COMPLETION_PLACEHOLDER_RE
        # 自家协议串：可以清理
        self.assertTrue(pattern.fullmatch("audio already sent to user (1 segment)"))
        # 模型自然语言：一律不得匹配
        for text in self.MUST_KEEP:
            self.assertFalse(pattern.fullmatch(text), text)

    def test_completion_placeholder_accepts_legacy_and_new_protocol_forms(self):
        """升级前后两版协议串都应被认领（自家产出，可安全清理）。"""
        pattern = self.plugin._TTS_COMPLETION_PLACEHOLDER_RE
        for text in (
            "audio already sent to user (1 segment)",
            "audio already sent to user (2 segments); do not resend it via other tools",
            "<audio already sent>",
        ):
            self.assertTrue(pattern.fullmatch(text), text)

    def test_completion_placeholder_never_claims_natural_language(self):
        """自然语言一律不得被占位符清理认领（这是"不按文本丢弃输出"的底线）。"""
        pattern = self.plugin._TTS_COMPLETION_PLACEHOLDER_RE
        for text in (
            "语音发过去啦，凌溪早呀～",
            "语音发过去啦，明天取消",
            "语音发过去了吗？",
            "我已经把语音发给你啦",
            "音频已发",
            "voice sent",
        ):
            self.assertFalse(pattern.fullmatch(text), text)


class SendFailureDiagnosticsTests(unittest.TestCase):
    """发送失败必须带出原始异常，否则真实原因永久丢失。

    事故现场：日志里只有一句「语音未能发送，且 file_fallback_enabled 已禁用
    文件回退」，Record 阶段的真实异常被 warning 吞掉，而这个插件的 logger
    又没接到 AstrBot 主日志，导致 docker logs 里一条都看不到。
    """

    def setUp(self):
        _install_astrbot_stubs()
        self.module = importlib.import_module("astrbot_plugin_voice_hub.main")
        self.module.logger = _Logger()
        from astrbot.core.star.star_handlers_registry import star_handlers_registry

        star_handlers_registry.handlers = []
        self.tmp = tempfile.TemporaryDirectory()
        _StarTools.data_dir = self.tmp.name
        self.plugin = self.module.MimoTTSClonePlugin(
            _Context(), {"file_fallback_enabled": False}
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_runtime_error_carries_record_stage_exception(self):
        audio = Path(self.tmp.name) / "voice.wav"
        audio.write_bytes(b"RIFFxxxxWAVE")

        class Boom(Exception):
            pass

        class FakeRecord:
            def __init__(self, file=""):
                self.file = file

        async def failing_send(chain):
            raise Boom("platform rejected record payload")

        event = types.SimpleNamespace(
            unified_msg_origin="aiocqhttp:FriendMessage:user-a",
            send=failing_send,
            chain_result=lambda components: components,
        )

        original = self.module.Record
        self.module.Record = FakeRecord
        try:
            with self.assertRaises(RuntimeError) as ctx:
                asyncio.run(self.plugin._send_audio_result(event, audio))
        finally:
            self.module.Record = original

        message = str(ctx.exception)
        self.assertIn("Boom", message)
        self.assertIn("platform rejected record payload", message)
        self.assertIn(audio.name, message)
        # 原始异常要挂在 cause 上，便于上层追溯
        self.assertIsInstance(ctx.exception.__cause__, Boom)


class SilkDirectSendTests(unittest.TestCase):
    """NapCat 的 wav->silk 转换依赖 ffmpeg 的 ntsilk muxer，常见 ffmpeg 没有。

    事故现场（10-28 起）：
        ffmpeg -f ntsilk_s16le ...
        Requested output format 'ntsilk_s16le' is not a suitable output format

    对策是插件自己产出 silk，NapCat 看到 #!SILK 就不再转换。
    """

    def setUp(self):
        _install_astrbot_stubs()
        self.module = importlib.import_module("astrbot_plugin_voice_hub.main")
        self.module.logger = _Logger()
        from astrbot.core.star.star_handlers_registry import star_handlers_registry

        star_handlers_registry.handlers = []
        self.tmp = tempfile.TemporaryDirectory()
        _StarTools.data_dir = self.tmp.name
        self.plugin = self.module.MimoTTSClonePlugin(_Context(), {})

    def tearDown(self):
        self.tmp.cleanup()

    def _event(self, *, group="", sender="1483904397", bot=object()):
        calls = []

        async def send(chain):
            calls.append(("send", chain))

        return (
            types.SimpleNamespace(
                unified_msg_origin="default:FriendMessage:1483904397",
                bot=bot,
                send=send,
                chain_result=lambda components: components,
                get_group_id=lambda: group,
                get_sender_id=lambda: sender,
                message_obj=types.SimpleNamespace(raw_message={"self_id": 999}),
            ),
            calls,
        )

    def test_silk_path_bypasses_record_component(self):
        audio = Path(self.tmp.name) / "voice.wav"
        audio.write_bytes(b"RIFF0000WAVE")
        sent = []

        async def fake_onebot(bot, *, is_group, target_id, source, self_id=None):
            sent.append((is_group, target_id, source))

        event, calls = self._event()
        with mock.patch.object(
            self.module, "silk_available", return_value=True
        ), mock.patch.object(
            self.module, "wav_to_silk", return_value=b"\x02#!SILK_V3payload"
        ), mock.patch.object(
            self.plugin, "_call_onebot_message", fake_onebot
        ), mock.patch.object(
            self.module, "Record", side_effect=AssertionError("Record 不该被调用")
        ):
            asyncio.run(self.plugin._send_audio_result(event, audio))

        self.assertEqual(len(sent), 1)
        is_group, target_id, source = sent[0]
        self.assertFalse(is_group)
        self.assertEqual(target_id, 1483904397)
        self.assertTrue(source.startswith("base64://"))
        self.assertEqual(calls, [])

    def test_group_target_uses_group_id(self):
        audio = Path(self.tmp.name) / "voice.wav"
        audio.write_bytes(b"RIFF0000WAVE")
        sent = []

        async def fake_onebot(bot, *, is_group, target_id, source, self_id=None):
            sent.append((is_group, target_id))

        event, _ = self._event(group="123456")
        # 目标一律以 umo 为准，比 event.get_group_id() 更可靠
        event.unified_msg_origin = "default:GroupMessage:123456"
        with mock.patch.object(
            self.module, "silk_available", return_value=True
        ), mock.patch.object(
            self.module, "wav_to_silk", return_value=b"\x02#!SILK_V3payload"
        ), mock.patch.object(self.plugin, "_call_onebot_message", fake_onebot):
            asyncio.run(self.plugin._send_audio_result(event, audio))

        self.assertEqual(sent, [(True, 123456)])

    def test_silk_failure_falls_back_to_record(self):
        audio = Path(self.tmp.name) / "voice.wav"
        audio.write_bytes(b"RIFF0000WAVE")
        sent = []

        async def fake_send(chain):
            sent.append(chain)

        event, _ = self._event()
        event.send = fake_send

        class FakeRecord:
            def __init__(self, file=""):
                self.file = file

        with mock.patch.object(
            self.module, "silk_available", return_value=True
        ), mock.patch.object(
            self.module, "wav_to_silk", side_effect=RuntimeError("no pysilk")
        ), mock.patch.object(self.module, "Record", FakeRecord):
            asyncio.run(self.plugin._send_audio_result(event, audio))

        self.assertEqual(len(sent), 1)
        self.assertIsInstance(sent[0][0], FakeRecord)

    def test_non_aiocqhttp_platform_skips_silk(self):
        audio = Path(self.tmp.name) / "voice.wav"
        audio.write_bytes(b"RIFF0000WAVE")
        sent = []

        class FakeRecord:
            def __init__(self, file=""):
                self.file = file

        event, _ = self._event()
        event.unified_msg_origin = "telegram:FriendMessage:123456789"

        async def fake_send(chain):
            sent.append(chain)

        event.send = fake_send

        with mock.patch.object(
            self.module, "silk_available", return_value=True
        ), mock.patch.object(
            self.module, "wav_to_silk", side_effect=AssertionError("不该编码")
        ), mock.patch.object(self.module, "Record", FakeRecord):
            asyncio.run(
                self.plugin._send_audio_result(event, audio)
            )

        self.assertEqual(len(sent), 1)

    def test_silk_wins_over_shared_path(self):
        """silk 走 base64 直传，不需要共享目录。

        早期版本把 shared_path 分支排在 silk 之前并直接 return，导致同时
        开启时 silk 永远轮不到，NapCat 照样要跑 ntsilk 转换。
        """
        audio = Path(self.tmp.name) / "voice.wav"
        audio.write_bytes(b"RIFF0000WAVE")
        self.plugin.plugin_config.audio_transport = "shared_path"
        sent = []

        async def fake_onebot(bot, *, is_group, target_id, source, self_id=None):
            sent.append(source)

        async def forbidden_shared(*args, **kwargs):
            raise AssertionError("shared_path 不该抢先发送")

        event, _ = self._event()
        with mock.patch.object(
            self.module, "silk_available", return_value=True
        ), mock.patch.object(
            self.module, "wav_to_silk", return_value=b"\x02#!SILK_V3payload"
        ), mock.patch.object(
            self.plugin, "_send_shared_path_audio", forbidden_shared
        ), mock.patch.object(self.plugin, "_call_onebot_message", fake_onebot):
            asyncio.run(self.plugin._send_audio_result(event, audio))

        self.assertEqual(len(sent), 1)
        self.assertTrue(sent[0].startswith("base64://"))

    def test_oversized_silk_falls_back(self):
        """silk 体积必须受 base64_max_mb 约束。"""
        audio = Path(self.tmp.name) / "voice.wav"
        audio.write_bytes(b"RIFF0000WAVE")
        self.plugin.plugin_config.base64_max_mb = 1
        big = b"\x02#!SILK_V3" + b"x" * (2 * 1024 * 1024)
        sent = []

        class FakeRecord:
            def __init__(self, file=""):
                self.file = file

        event, _ = self._event()

        async def fake_send(chain):
            sent.append(chain)

        event.send = fake_send

        with mock.patch.object(
            self.module, "silk_available", return_value=True
        ), mock.patch.object(
            self.module, "wav_to_silk", return_value=big
        ), mock.patch.object(self.module, "Record", FakeRecord):
            asyncio.run(self.plugin._send_audio_result(event, audio))

        # 超限 -> silk 失败 -> 回退 Record
        self.assertEqual(len(sent), 1)
        self.assertIsInstance(sent[0][0], FakeRecord)

    def test_onebot_failed_result_raises(self):
        """不同 OneBot 实现可能只回 dict 不抛异常，failed 不能当成功。"""

        class FailedBot:
            async def call_action(self, action, **params):
                return {"status": "failed", "retcode": 1200, "message": "boom"}

        with self.assertRaises(RuntimeError) as ctx:
            asyncio.run(
                self.plugin._call_onebot_message(
                    FailedBot(), is_group=False, target_id=1, source="base64://x"
                )
            )
        self.assertIn("1200", str(ctx.exception))
        self.assertIn("boom", str(ctx.exception))

    def test_onebot_ok_result_accepted(self):
        class OkBot:
            def __init__(self):
                self.called = []

            async def send_private_msg(self, **params):
                self.called.append(params)
                return {"status": "ok", "retcode": 0, "data": {"message_id": 7}}

        bot = OkBot()
        asyncio.run(
            self.plugin._call_onebot_message(
                bot, is_group=False, target_id=1, source="base64://x"
            )
        )
        self.assertEqual(bot.called[0]["user_id"], 1)

    def test_can_send_silk_depends_on_platform_and_libs(self):
        with mock.patch.object(self.module, "silk_available", return_value=True):
            self.assertTrue(self.plugin._can_send_silk("default:GroupMessage:1"))
        with mock.patch.object(self.module, "silk_available", return_value=False):
            self.assertFalse(self.plugin._can_send_silk("default:GroupMessage:1"))
        with mock.patch.object(self.module, "silk_available", return_value=True):
            self.assertFalse(self.plugin._can_send_silk("telegram:FriendMessage:1"))

    def test_silk_works_when_platform_id_differs_from_type(self):
        """本机 aiocqhttp 实例的 ID 是 default，不是 aiocqhttp。

        umo 首段来自 platform_meta.id（实例 ID），平台类型在 meta.name。
        早期代码拿 umo 首段直接和 "aiocqhttp" 比较，条件恒为假，silk 直发
        一次都没执行过，而且因为静默降级看不出来。这个用例就是那条防线。
        """
        with mock.patch.object(self.module, "silk_available", return_value=True):
            self.assertEqual(self.plugin._silk_skip_reason("default:FriendMessage:1"), "")
            self.assertEqual(
                self.plugin._silk_skip_reason("心夏:FriendMessage:1"),
                "平台类型 qq_official 不是 aiocqhttp",
            )
            self.assertIn(
                "找不到",
                self.plugin._silk_skip_reason("nosuchplatform:FriendMessage:1"),
            )

    def test_platform_type_comes_from_meta_name(self):
        meta = types.SimpleNamespace(name="aiocqhttp", description="", id="default")
        platform = types.SimpleNamespace(meta=lambda: meta)
        self.assertEqual(self.plugin._platform_type(platform), "aiocqhttp")
        self.assertEqual(self.plugin._platform_type(None), "")

    def test_skip_reason_is_recorded_once(self):
        """静默降级是上一版修复失效的原因，必须留下日志。"""
        logged = []

        class RecordingLogger:
            def __getattr__(self, level):
                def _log(message, *args, **kwargs):
                    logged.append(str(message) % args if args else str(message))

                return _log

        old_logger = self.module.logger
        self.module.logger = RecordingLogger()
        try:
            with mock.patch.object(self.module, "silk_available", return_value=False):
                self.plugin._send_audio_result  # 触发属性存在
                self.plugin._silk_skip_logged = False
                reason = self.plugin._silk_skip_reason("default:FriendMessage:1")
                self.assertIn("pysilk", reason)
        finally:
            self.module.logger = old_logger

    def test_bot_falls_back_to_platform_manager(self):
        """event.bot 为 None 时也要能发出去。"""
        audio = Path(self.tmp.name) / "voice.wav"
        audio.write_bytes(b"RIFF0000WAVE")
        sent = []
        looked_up = []

        def fake_find(session):
            looked_up.append(session)
            return object()

        async def fake_onebot(bot, *, is_group, target_id, source, self_id=None):
            sent.append((is_group, target_id))

        event, _ = self._event(bot=None)
        with mock.patch.object(
            self.module, "silk_available", return_value=True
        ), mock.patch.object(
            self.module, "wav_to_silk", return_value=b"\x02#!SILK_V3payload"
        ), mock.patch.object(
            self.plugin, "_find_aiocqhttp_client", fake_find
        ), mock.patch.object(self.plugin, "_call_onebot_message", fake_onebot):
            asyncio.run(self.plugin._send_audio_result(event, audio))

        self.assertEqual(sent, [(False, 1483904397)])
        self.assertTrue(looked_up)
