from __future__ import annotations

import asyncio
import base64
import copy
import functools
import json
import pathlib
import random
import re
import shutil
import time
import wave
from pathlib import PureWindowsPath
from datetime import datetime, timezone
from typing import Any

from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import File
from astrbot.api.star import Context, Star, StarTools, register

try:
    from astrbot.api.message_components import Plain, Record
except Exception:  # pragma: no cover - AstrBot versions differ here.
    Plain = None
    Record = None

try:  # TextPart 用于不破坏 prompt 缓存的动态上下文注入
    from astrbot.core.agent.message import TextPart
except Exception:  # pragma: no cover
    TextPart = None

from .core.silk_codec import silk_available, wav_to_silk
from .core.audio_codec import (
    AudioMergeError,
    PCMOutputValidationError,
    repair_streamed_wav_header,
    encode_voice_file_data_url,
    estimate_base64_chars,
    inspect_pcm16_wav,
    merge_wav_files,
)
from .core.api_server import MimoTTSApiServer
from .core.config import build_plugin_config, normalize_config
from .core.emotion import SUPPORTED_EMOTIONS, EmotionRouter, normalize_emotion
from .core.fishaudio_client import FishAudioClient, FishAudioError, is_valid_reference_id
from .core.fishaudio_expression import (
    apply_emotion_control,
    expression_direction,
    normalize_cues,
)
from .core.mimo_official_client import MimoOfficialClient, MimoTTSConfig
from .core.model_router import resolve_model_route as resolve_routed_model_route
from .core.model_router import resolve_provider_id as resolve_routed_provider_id
from .core.request_context import (
    OWNER_CONVERSATION_FLOW,
    OWNER_VOICE_HUB,
    PHASE_DECORATING_RESULT,
    PHASE_LLM_REQUEST,
    add_reason,
    ensure_context,
    get_artifact,
    peek_context,
    set_artifact,
    set_flag,
)
from .core.style_director import StyleDirectorInput, generate_style_plan
from .core.synthesis_context import (
    TTSContextResult,
    build_style_director_cache_key,
    clip_log_text,
    merge_directed_context,
)
from .core.text_processing import (
    clean_tts_text,
    contains_url,
    replace_urls_for_tts,
    split_tts_text,
)
from .core.voice_store import VoiceProfile, VoiceStore
from .pages_api import PagesAPIMixin
from .series_webui import SeriesWebUIPanels
from .series_diagnostics import (
    diagnostic_clear as clear_diagnostic_events,
    diagnostic_event,
    diagnostic_events as read_diagnostic_events,
    logger,
)

__version__ = "0.15.8"


@register(
    "astrbot_plugin_voice_hub",
    "凌溪",
    "声，双 TTS 后端、多音色管理、AI 语音导演与外部 API",
    __version__,
)
class MimoTTSClonePlugin(PagesAPIMixin, Star):
    PLUGIN_HEALTH_CONTRACT = "plugin.health@1.0"
    TTS_HANDLED_EVENT_KEY = "mimo_tts_handled"
    TTS_TOOL_NAME = "voice_hub_speak"
    VOICE_DECISION_EVENT_KEY = "voice_hub.delivery_decision"
    DELIVERY_PLAN_EVENT_KEY = "conversation_flow.delivery_plan"
    TOOL_INTERRUPT_EVENT_KEY = "voice_hub.tool_interrupt_token"
    VOICE_DELIVERY_CONTRACT_NAME = "voice.delivery"
    VOICE_DELIVERY_CONTRACT_VERSION = "1.0"
    VOICE_AUDIO_OUTPUT_CONTRACT_NAME = "voice.audio_output"
    VOICE_AUDIO_OUTPUT_CONTRACT_VERSION = "1.0"
    VOICE_AUDIO_OUTPUT_CAPABILITY = "render_pcm_wav"
    VOICE_AUDIO_OUTPUT_TIMEOUT_SECONDS = 60.0
    _current_instance: Any = None
    _api_server: Any = None
    # LLM 朗读意愿判断标记：<TTS:yes> 或 <TTS:no:原因>，仅匹配回复开头
    _TTS_JUDGE_MARKER_RE = re.compile(
        r"^\s*<TTS:(yes|no)(?::[^>]*?)?>\s*", re.IGNORECASE
    )
    _TTS_COMPLETION_PLACEHOLDER_RE = re.compile(
        r"^\s*<?\s*audio\s+(?:already\s+sent|delivered)"
        r"(?:\s+to\s+(?:the\s+)?user)?"
        r"(?:\s*\(\s*\d+\s+segments?\s*\))?"
        # 旧版协议串（do not resend …）与新版长串都认领，避免升级后残留
        r"(?:\s*;\s*do\s+not\s+resend\s+it\s+via\s+other\s+tools"
        r"[\s\S]*?)?"
        r"(?:\s*\.\s*The\s+voice\s+message\s+itself\s+is\s+the\s+reply"
        r"[\s\S]*?end\s+your\s+turn\s+here\s+without\s+a\s+text\s+recap"
        r"[\s\S]*?)?"
        r"\s*>?\s*[.!\u3002\uFF01]?\s*$",
        re.IGNORECASE,
    )

    _TTS_JUDGE_PROMPT = (
        "【语音朗读意愿判断】\n"
        "请在回复最开头输出一个朗读意愿标记，紧跟实际回复内容。"
        "标记会被系统自动剥离，对用户不可见，不要解释标记的存在。\n"
        "- 适合朗读：<TTS:yes>\n"
        "- 不适合朗读：<TTS:no:简短原因>\n\n"
        "适合朗读：简短自然的口语对话、问候、关心、情绪表达、有温度的回应。\n"
        "不适合朗读：回复过长（超过约80字）、含代码块/表格/列表等结构化内容、"
        "纯链接或命令说明、内容羞耻尴尬不适合开口朗读、纯功能性的确认或否认。\n"
        "不确定时默认输出 <TTS:no:不确定>。标记之后直接跟回复正文。"
    )

    def __init__(self, context: Context, config: dict):
        super().__init__(context)
        self.context = context
        self.logger = logger
        diagnostic_event("plugin.init", "语音插件开始初始化")
        self._tool_delivery_tokens: dict[
            str, tuple[float, dict[str, Any]]
        ] = {}
        self._native_config = config if hasattr(config, "save_config") else None
        self.data_dir = StarTools.get_data_dir("astrbot_plugin_voice_hub")
        pathlib.Path(self.data_dir).mkdir(parents=True, exist_ok=True)
        # 从旧插件名迁移数据（如果存在）
        old_data_dir = (
            pathlib.Path(self.data_dir).parent / "astrbot_plugin_mimo_tts_clone"
        )
        if (
            old_data_dir.is_dir()
            and not (pathlib.Path(self.data_dir) / "config.json").exists()
        ):
            import shutil

            try:
                for item in old_data_dir.iterdir():
                    dest = pathlib.Path(self.data_dir) / item.name
                    if not dest.exists():
                        if item.is_dir():
                            shutil.copytree(item, dest)
                        else:
                            shutil.copy2(item, dest)
                logger.info("[voice-hub] migrated data from %s", old_data_dir)
            except Exception as exc:
                logger.warning(
                    "[voice-hub] failed to migrate data from %s: %s", old_data_dir, exc
                )
        self._config_file = pathlib.Path(self.data_dir) / "config.json"
        native_config = self._coerce_config(config)
        persisted_config = self._load_persisted_config()
        self.config = normalize_config({**native_config, **persisted_config})
        self.plugin_config = build_plugin_config(self.config)
        self.emotion_router = EmotionRouter(
            emotion_contexts=self.plugin_config.emotion_contexts
        )
        self.voice_store = VoiceStore(self.data_dir)
        self._series_webui = SeriesWebUIPanels(self)
        self._tts_sem = asyncio.Semaphore(self.plugin_config.max_concurrency)
        self._style_director_cache: dict[Any, TTSContextResult] = {}
        MimoTTSClonePlugin._current_instance = self
        self._unwrap_stale_partials()
        self._register_pages_web_api()
        self._ensure_api_server()
        diagnostic_event(
            "plugin.ready",
            "语音插件初始化完成",
            details={
                "api_enabled": self.plugin_config.api_server_enabled,
                "reply_mode": self.plugin_config.reply_mode,
                "trigger_mode": self.plugin_config.tts_trigger_mode,
            },
        )

    async def initialize(self) -> None:
        self._complete_tts_tool_schema()
        self._ensure_api_server()

    def _complete_tts_tool_schema(self) -> None:
        get_manager = getattr(self.context, "get_llm_tool_manager", None)
        if not callable(get_manager):
            return
        tool = get_manager().get_func(self.TTS_TOOL_NAME)
        if tool is None:
            return
        # The decorator can declare an array of objects but cannot describe their fields.
        tool.parameters["properties"]["segments"]["items"] = {
            "type": "object",
            "properties": {
                name: {"type": "string"}
                for name in ("text", "emotion", "voice", "style")
            },
            "required": ["text"],
        }

    def plugin_health(self) -> dict[str, object]:
        api_enabled = bool(getattr(self.plugin_config, "api_server_enabled", False))
        api_server = MimoTTSClonePlugin._api_server
        api_ready = not api_enabled or bool(
            getattr(self.plugin_config, "api_server_token", "")
            and api_server is not None
            and api_server.running
        )
        checks = {
            "config_ready": getattr(self, "plugin_config", None) is not None,
            "voice_store_ready": getattr(self, "voice_store", None) is not None,
            "api_server_ready": api_ready,
        }
        reasons = [name.upper() for name, passed in checks.items() if not passed]
        return {
            "status": "ok" if not reasons else "degraded",
            "checks": checks,
            "reasons": reasons,
            "version": __version__,
        }

    def series_module_contract(self) -> dict[str, object]:
        """series.module@1.0：声明模块身份、独立入口与统一接管能力。"""
        return {
            "name": "series.module@1.0",
            "version": "1.0",
            "series_id": "ningxin_suxi",
            "plugin_id": "astrbot_plugin_voice_hub",
            "display_name": "声",
            "role": "voice",
            "standalone": {
                "available": True,
                "entry": "/pages/settings",
                "pages": ["settings"],
            },
            "capabilities": ["control", "webui", "diagnostics", "model_router"],
            "panels": ["voices"],
        }

    def diagnostic_log_contract(self) -> dict[str, object]:
        return {
            "name": "series.diagnostics",
            "version": "1.1",
            "series_id": "ningxin_suxi",
            "plugin_id": "astrbot_plugin_voice_hub",
            "plugin_name": "声",
            "capabilities": ("read", "clear", "read_state", "read_events", "clear_events"),
            "storage": "memory_only",
            "astrbot_log_propagation": False,
        }

    def diagnostic_state(self) -> dict[str, Any]:
        """series.diagnostics@1.1 可选能力：返回当前联动状态（纯读，不产生事件）。"""
        from .series_diagnostics import diagnostic_state_payload

        return diagnostic_state_payload()
    def diagnostic_events(self, after_seq: int = 0, limit: int = 200) -> dict[str, Any]:
        return read_diagnostic_events(after_seq=after_seq, limit=limit)

    def diagnostic_clear(self) -> None:
        clear_diagnostic_events()

    @staticmethod
    def _coerce_config(config: Any) -> dict[str, Any]:
        if isinstance(config, dict):
            return dict(config)
        items = getattr(config, "items", None)
        if callable(items):
            try:
                return dict(items())
            except Exception:
                return {}
        getter = getattr(config, "get", None)
        if callable(getter):
            values = {}
            for key in normalize_config({}):
                try:
                    value = getter(key)
                except Exception:
                    continue
                if value is not None:
                    values[key] = value
            return values
        return {}

    def _load_persisted_config(self) -> dict[str, Any]:
        try:
            if not self._config_file.is_file():
                return {}
            data = json.loads(self._config_file.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception as exc:
            self.logger.warning("[voice-hub] failed to read persisted config: %s", exc)
            return {}

    def _persist_local_config(self) -> None:
        self._config_file.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self._config_file.with_suffix(".json.tmp")
        tmp_path.write_text(
            json.dumps(self.config, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        tmp_path.replace(self._config_file)

    def _backup_native_config(self) -> str:
        """写原生配置前先备份 config.json，返回 backup_id。

        文件不存在时（全新安装）回退为当前内存配置快照；失败返回空串并
        记录 warning，不阻断固化流程。
        """
        try:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
            backup = self._config_file.with_name(f"native-backup-{stamp}.json")
            if self._config_file.is_file():
                payload = self._config_file.read_text(encoding="utf-8")
            else:
                payload = json.dumps(self.config, ensure_ascii=False, indent=2)
            tmp_path = backup.with_suffix(".json.tmp")
            tmp_path.write_text(payload, encoding="utf-8")
            tmp_path.replace(backup)
            return stamp
        except Exception as exc:
            self.logger.warning("[voice-hub] native backup failed: %s", exc)
            return ""

    def _sync_native_config(self, changes: dict[str, Any]) -> bool:
        """把固化值镜像到 AstrBot 原生配置对象（best effort）。"""
        native_config = getattr(self, "_native_config", None)
        if native_config is None:
            return False
        try:
            native_config.update(changes)
            save = getattr(native_config, "save_config", None)
            if callable(save):
                save()
            return True
        except Exception as exc:
            self.logger.warning("[voice-hub] native config mirror failed: %s", exc)
            return False

    def _apply_native_series_control_values(self, values: dict[str, Any]) -> dict[str, Any]:
        """一键固化：把 values 合并进原生配置、同步运行时并原子落盘。

        本插件以 data_dir/config.json 为运行主配置（启动时覆盖 AstrBot
        原生值），因此这里以它作为固化落点，AstrBot 配置只做 best-effort
        镜像。任何一步失败都回滚内存并返回 error。
        """
        if not isinstance(values, dict) or not values:
            return {"status": "error", "reason": "INVALID_PATCH"}
        from .series_control import FIELDS, native_view, sync_runtime

        clean = {
            str(name): value for name, value in values.items() if name in FIELDS
        }
        if not clean:
            return {"status": "error", "reason": "UNKNOWN_FIELD"}
        backup_id = self._backup_native_config()
        previous_config = self.config
        previous_plugin_config = self.plugin_config
        previous_native_memory = dict(
            getattr(self, "_series_control_native_values", {}) or {}
        )
        candidate = native_view(self)
        candidate.update(clean)
        try:
            normalized = normalize_config(candidate)
            built = build_plugin_config(normalized)
        except Exception as exc:
            return {"status": "error", "reason": f"INVALID_CONFIG:{exc}"}

        remembered = dict(previous_native_memory)
        remembered.update(clean)
        self.config = normalized
        self.plugin_config = built
        self._series_control_native_values = remembered
        try:
            self._persist_local_config()
        except Exception as exc:
            self.config = previous_config
            self.plugin_config = previous_plugin_config
            self._series_control_native_values = previous_native_memory
            try:
                sync_runtime(self)
            except Exception:
                pass
            return {"status": "error", "reason": f"PERSIST_FAILED:{exc}"}
        self._sync_native_config(clean)
        try:
            sync_runtime(self)
        except Exception as exc:
            self.logger.warning(
                "[voice-hub] series control runtime sync failed: %s", exc
            )
        return {
            "status": "ok",
            "written": sorted(clean),
            "skipped": [],
            "backup_id": backup_id,
        }

    def _update_runtime_config(self, changes: dict[str, Any]) -> dict[str, Any]:
        merged = dict(self.config)
        for key in normalize_config({}):
            if key in changes:
                merged[key] = changes[key]
        self.config = normalize_config(merged)
        self.plugin_config = build_plugin_config(self.config)
        self.emotion_router = EmotionRouter(
            emotion_contexts=self.plugin_config.emotion_contexts
        )
        self._tts_sem = asyncio.Semaphore(self.plugin_config.max_concurrency)
        self._style_director_cache.clear()
        persisted = {"local": False, "native": False, "warning": ""}
        try:
            self._persist_local_config()
            persisted["local"] = True
        except Exception as exc:
            persisted["warning"] = f"failed to persist local config: {exc}"
            self.logger.warning("[voice-hub] failed to persist local config: %s", exc)
        if self._native_config is not None:
            try:
                self._native_config.update(self.config)
                self._native_config.save_config()
                persisted["native"] = True
            except Exception as exc:
                persisted["warning"] = f"failed to persist native config: {exc}"
                self.logger.warning(
                    "[voice-hub] failed to persist native config: %s", exc
                )
        self._ensure_api_server()
        return persisted

    def _client(self) -> MimoOfficialClient:
        return MimoOfficialClient(
            MimoTTSConfig(
                api_key=self.plugin_config.api_key,
                base_url=self.plugin_config.base_url,
                model=self.plugin_config.model,
                output_format=self.plugin_config.output_format,
            )
        )

    async def _synthesize_text_to_file(
        self,
        text: str,
        voice: VoiceProfile,
        *,
        context: str = "",
    ) -> pathlib.Path:
        assistant_text = text.strip()
        if voice.style_tags.strip():
            assistant_text = f"{voice.style_tags.strip()} {assistant_text}".strip()
        if len(assistant_text) > self.plugin_config.max_text_chars:
            raise RuntimeError(f"文本过长，最大 {self.plugin_config.max_text_chars} 字")

        voice_data_url = await asyncio.to_thread(
            encode_voice_file_data_url,
            pathlib.Path(voice.audio_path),
            max_bytes=self.plugin_config.max_voice_file_bytes,
            max_base64_chars=estimate_base64_chars(
                self.plugin_config.max_voice_file_bytes
            ),
        )
        output_dir = pathlib.Path(self.data_dir) / "outputs"
        output_path = output_dir / f"mimo_tts_{time.time_ns()}.wav"
        async with self._tts_sem:
            result = await self._client().synthesize_to_file(
                text=assistant_text,
                voice_data_url=voice_data_url,
                output_path=output_path,
                context=context or self.plugin_config.default_context,
            )
        await asyncio.to_thread(self._cleanup_outputs)
        return result

    def _cleanup_outputs(self) -> None:
        output_dir = pathlib.Path(self.data_dir) / "outputs"
        if not output_dir.is_dir():
            return
        files = [
            path
            for path in output_dir.glob("mimo_tts_*")
            if path.is_file()
        ]
        files.extend(
            path
            for path in output_dir.glob("fishaudio_tts_*")
            if path.is_file()
        )
        now = time.time()
        retention_days = self.plugin_config.output_retention_days
        if retention_days > 0:
            cutoff = now - retention_days * 86400
            for path in files:
                try:
                    if path.stat().st_mtime < cutoff:
                        path.unlink(missing_ok=True)
                except OSError:
                    pass
            files = [path for path in files if path.exists()]
        max_files = self.plugin_config.output_max_files
        if max_files > 0 and len(files) > max_files:
            files.sort(key=lambda path: path.stat().st_mtime, reverse=True)
            for path in files[max_files:]:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass

    def list_available_voices(
        self, *, include_disabled: bool = False
    ) -> list[dict[str, Any]]:
        """Public service helper for other plugins that need voice metadata."""
        return [
            voice.to_dict()
            for voice in self.voice_store.list_voices(include_disabled=include_disabled)
        ]

    def resolve_voice_id(
        self,
        voice_selector: str | None = None,
        *,
        user_id: str = "",
        group_id: str = "",
        emotion: str | None = None,
    ) -> str | None:
        """Resolve the effective voice id using the same priority as chat commands."""
        return self.voice_store.resolve_voice_id(
            voice_selector,
            user_id,
            group_id,
            emotion=emotion,
        )

    def _select_voice(
        self,
        voice_selector: str | None = None,
        *,
        user_id: str = "",
        group_id: str = "",
        emotion: str | None = None,
    ) -> VoiceProfile | None:
        voice = (
            self.voice_store.find_voice(voice_selector or "")
            if voice_selector
            else None
        )
        if voice is not None:
            return voice
        resolved_voice_id = self.resolve_voice_id(
            voice_selector,
            user_id=user_id,
            group_id=group_id,
            emotion=emotion,
        )
        return (
            self.voice_store.get_voice(resolved_voice_id or "")
            if resolved_voice_id
            else None
        )

    async def synthesize_text(
        self,
        text: str,
        *,
        voice_id: str | None = None,
        voice_name: str | None = None,
        emotion: str | None = None,
        context: str = "",
        user_id: str = "",
        group_id: str = "",
        split: bool = True,
        style_director_enabled: bool | None = None,
    ) -> list[pathlib.Path]:
        """Public service helper for Pages and other plugins."""
        cleaned = clean_tts_text(text, preserve_newlines=True)
        if not cleaned:
            raise RuntimeError("请输入要合成的文本")

        # 多后端分发：astrbot/fishaudio 模式跳过 MiMo 音色克隆链路
        if self.plugin_config.tts_backend == "astrbot":
            return await self._synthesize_with_astrbot_tts(cleaned, split=split)

        resolved_emotion = self._resolve_emotion(cleaned, emotion)

        if self.plugin_config.tts_backend == "fishaudio":
            # fishaudio 分支不查本地音色库：voice_id/name 由 _synthesize_with_fishaudio
            # 自行解释（FishAudio 参考模型 ID 或本地参考音频）。
            selector = voice_id or voice_name
            reference_voice = (
                self.voice_store.find_voice(selector) if selector else None
            )
            return await self._synthesize_with_fishaudio(
                cleaned,
                split=split,
                reference_voice=reference_voice,
                reference_selector=str(selector or "").strip(),
                emotion=resolved_emotion,
            )

        selector = voice_id or voice_name
        if not selector:
            # 核的 tts.voice 只对 MiMo 克隆音色链路有意义，作为默认音色名使用；
            # 调用方显式指定音色时核不参与，名字不在本地音色库时照旧回落本地默认链。
            selector = await self._resolve_core_tts_voice()
        voice = self._select_voice(
            selector,
            user_id=user_id,
            group_id=group_id,
            emotion=resolved_emotion,
        )
        if voice is None:
            raise RuntimeError("暂无可用音色，请先在插件 Pages 中上传参考音频。")
        tts_result = await self._build_tts_context(
            voice,
            resolved_emotion,
            context,
            text=cleaned,
            style_director_enabled=style_director_enabled,
        )
        final_text = tts_result.speech_text or cleaned
        segments = (
            self._split_for_tts(final_text, force_structure=True)
            if split
            else [clean_tts_text(final_text)]
        )
        return [
            await self._synthesize_text_to_file(
                segment, voice, context=tts_result.context
            )
            for segment in segments
        ]

    def _fishaudio_model_for_request(self) -> str:
        """解析本次请求应携带的 model 头。

        auto：官方接口按文档补 s2.1-pro-free；自建/中转接口实测对空 model 头
        行为不稳定（中转会间歇挂起），也统一补 s2.1-pro —— 已知 fish-speech
        服务器忽略该头，因此带上不会破坏自建直连场景。
        """
        model = self.plugin_config.fishaudio_model
        if model != "auto":
            return model
        return "s2.1-pro-free"

    def _fishaudio_client(self) -> FishAudioClient:
        config = self.plugin_config
        return FishAudioClient(
            api_key=config.fishaudio_api_key,
            api_base=config.fishaudio_api_base,
            model=self._fishaudio_model_for_request(),
            reference_id=config.fishaudio_reference_id,
            character=config.fishaudio_character,
            timeout=float(config.fishaudio_timeout_seconds),
            proxy=config.fishaudio_proxy,
        )

    def _fishaudio_expression_note(self) -> str:
        """fishaudio 后端时返回给主模型的控制词语法说明；其他后端返回空串。"""
        config = self.plugin_config
        if config.tts_backend != "fishaudio":
            return ""
        return expression_direction(
            model=config.fishaudio_model,
            mode=config.fishaudio_emotion_mode,
        )

    def _fishaudio_readiness(self, *, check_default_reference: bool = True) -> str:
        """返回空串表示可用，否则返回可读原因。"""
        config = self.plugin_config
        if not str(config.fishaudio_api_key or "").strip():
            return "尚未配置 FishAudio API Key"
        if (
            check_default_reference
            and str(config.fishaudio_reference_id or "").strip()
            and not is_valid_reference_id(config.fishaudio_reference_id)
        ):
            return "FishAudio 参考模型 ID 格式无效（需 32 位十六进制）"
        return ""

    def _fishaudio_prepared_text(self, text: str, *, emotion: str) -> str:
        """清洗 + Fish 情绪控制；语义与临的 TTS 强化模块保持一致。"""
        config = self.plugin_config
        s1 = config.fishaudio_model == "s1"  # drama-3 沿用方括号自然语言指令
        spoken = normalize_cues(
            str(text or ""),
            s1=s1,
            mode=config.fishaudio_emotion_mode,
        ).strip()
        if not spoken:
            return ""
        spoken, applied = apply_emotion_control(
            spoken,
            s1=s1,
            mode=config.fishaudio_emotion_mode,
            source_text=text,
            emotion=emotion,
        )
        if applied:
            self.logger.info(
                "[voice-hub] FishAudio 情绪控制: model=%s mode=%s cues=%s",
                self._fishaudio_model_for_request() or ("s1" if s1 else "s2-compatible"),
                config.fishaudio_emotion_mode,
                "".join(f"({cue})" if s1 else f"[{cue}]" for cue in applied),
            )
        return spoken

    async def _synthesize_with_fishaudio(
        self,
        text: str,
        *,
        split: bool = True,
        reference_voice: Any = None,
        reference_selector: str = "",
        emotion: str | None = None,
    ) -> list[pathlib.Path]:
        """通过 Fish Audio 官方/兼容接口合成语音。

        音色优先级：显式音色（reference_id 音色或上传的参考音频）>
        配置的 fishaudio_reference_id > 角色名回退 > 接口默认音色。
        """
        selected_source = (
            reference_voice is not None
            or is_valid_reference_id(reference_selector)
            or bool(reference_selector and reference_selector == str(
                self.plugin_config.fishaudio_character or ""
            ).strip())
        )
        readiness_error = self._fishaudio_readiness(check_default_reference=not selected_source)
        if readiness_error:
            raise RuntimeError(f"FishAudio 后端不可用：{readiness_error}")

        client = self._fishaudio_client()
        # 显式指定音色时：voice_id/name 命中 32 位参考模型 ID 则直接用作
        # reference_id；否则当作本地参考音频做内联克隆（references 字段）。
        reference_audio: tuple[bytes, str] | None = None
        override_reference_id = ""
        # A remote model ID is a service-level selector, not a local profile.
        # Preserve local profile precedence for a deliberately selected sample.
        if reference_voice is None and is_valid_reference_id(reference_selector):
            override_reference_id = reference_selector
        elif (
            reference_voice is None
            and reference_selector
            and reference_selector == str(self.plugin_config.fishaudio_character or "").strip()
        ):
            # The Page offers the configured character separately from the
            # configured reference ID; a preview must actually exercise that
            # source, not silently synthesize the other one.
            if not client._is_official_api(client.api_base):
                raise RuntimeError("自建 FishAudio 接口不支持按角色名查找音色")
            original_reference_id = client.reference_id
            try:
                client.reference_id = ""
                override_reference_id = await client._resolve_reference_id(client._headers())
            finally:
                client.reference_id = original_reference_id
            if not override_reference_id:
                raise RuntimeError("未找到配置角色对应的 FishAudio 参考模型")
        if reference_voice is not None:
            voice_id = str(getattr(reference_voice, "id", "") or "").strip()
            voice_name = str(getattr(reference_voice, "name", "") or "").strip()
            transcript = str(getattr(reference_voice, "description", "") or "").strip()
            audio_path = str(getattr(reference_voice, "audio_path", "") or "").strip()
            if audio_path:
                audio_bytes = await asyncio.to_thread(
                    pathlib.Path(audio_path).read_bytes
                )
                if not audio_bytes:
                    raise RuntimeError("所选 FishAudio 参考音频为空")
                reference_audio = (audio_bytes, transcript or voice_name)
            elif is_valid_reference_id(voice_name or voice_id):
                # Backward compatibility for an old reference-ID profile.
                override_reference_id = voice_name or voice_id
            else:
                raise RuntimeError("所选 FishAudio 参考音频不可用")

        segments = (
            self._split_for_tts(text, force_structure=True)
            if split
            else [clean_tts_text(text)]
        )
        results: list[pathlib.Path] = []
        output_dir = pathlib.Path(self.data_dir) / "outputs"
        for segment in segments:
            spoken = self._fishaudio_prepared_text(
                segment,
                emotion=emotion or "neutral",
            )
            if not spoken:
                continue
            if override_reference_id:
                original_reference_id = client.reference_id
                client.reference_id = override_reference_id
                try:
                    output_path = client.output_path_for(output_dir)
                    async with self._tts_sem:
                        result = await client.synthesize_to_file(
                            spoken,
                            output_path=output_path,
                            reference_audio=reference_audio,
                        )
                finally:
                    client.reference_id = original_reference_id
            else:
                output_path = client.output_path_for(output_dir)
                async with self._tts_sem:
                    result = await client.synthesize_to_file(
                        spoken,
                        output_path=output_path,
                        reference_audio=reference_audio,
                    )
            results.append(result)
        if not results:
            raise RuntimeError("FishAudio 合成结果为空")
        await asyncio.to_thread(self._cleanup_outputs)
        return results

    async def _synthesize_with_astrbot_tts(
        self,
        text: str,
        *,
        split: bool = True,
    ) -> list[pathlib.Path]:
        """通过 AstrBot 内置 TTS 提供商合成语音。"""
        try:
            from astrbot.core.provider.entities import ProviderType
        except ImportError as exc:
            raise RuntimeError("当前 AstrBot 版本不支持 TTS 提供商调用") from exc

        provider_id = self.plugin_config.astrbot_tts_provider_id.strip()
        if not provider_id:
            route = await self._resolve_core_model_route("tts")
            provider_id = str(route.get("provider_id") or "").strip()
            # 核的 tts.voice 在这里被有意忽略：AstrBot 原生 TTS 的
            # TTSProvider.get_audio(text) 不接收音色参数，音色只能由 provider
            # 自身配置决定。voice 仅对 MiMo 克隆音色链路有意义。
        provider = None
        if provider_id:
            provider = self.context.get_provider_by_id(provider_id)
            if provider is None:
                raise RuntimeError(f"未找到 TTS 提供商：{provider_id}")
        else:
            provider = self.context.provider_manager.get_using_provider(
                ProviderType.TEXT_TO_SPEECH
            )
            if provider is None:
                raise RuntimeError(
                    "AstrBot 未配置默认 TTS 提供商，请在插件设置中指定提供商 ID "
                    "或在 AstrBot 中启用 TTS"
                )

        segments = (
            self._split_for_tts(text, force_structure=True)
            if split
            else [clean_tts_text(text)]
        )
        results: list[pathlib.Path] = []
        for segment in segments:
            audio_path = await provider.get_audio(segment)
            results.append(pathlib.Path(audio_path))
        return results

    async def _resolve_core_model_provider(self, kind: str) -> str:
        """Use 核's optional model router before AstrBot's native default."""
        return await resolve_routed_provider_id(self.context, kind)

    async def _resolve_core_model_route(self, kind: str) -> dict[str, Any]:
        """Read 核's full route so provider/model/voice are not dropped."""
        return await resolve_routed_model_route(self.context, kind)

    async def _resolve_core_tts_voice(self) -> str:
        """核 tts 路由里的默认音色名，供 MiMo 克隆音色链路消费。"""
        route = await self._resolve_core_model_route("tts")
        return str(route.get("voice") or "").strip()

    def list_astrbot_tts_providers(self) -> list[dict[str, str]]:
        """列出 AstrBot 已配置的 TTS 提供商。

        优先读取 provider 配置（providers_config），这样即使提供商实例化失败
        （如 Missing credentials）也能列出来供用户选择。再补充已实例化的列表。
        """
        result: list[dict[str, str]] = []
        seen_ids: set[str] = set()

        # 优先从配置读取（覆盖实例化失败的情况）
        try:
            providers_config = self.context.provider_manager.providers_config or []
        except Exception:
            providers_config = []
        for cfg in providers_config:
            if not isinstance(cfg, dict):
                continue
            ptype = str(cfg.get("type", "") or "")
            # 只保留 TTS 类型：openai_tts / edge_tts / fish_speech 等
            if not ptype.endswith("_tts") and ptype not in {
                "edge_tts",
                "fish_speech_tts",
            }:
                continue
            pid = str(cfg.get("id", "") or "")
            if pid in seen_ids:
                continue
            seen_ids.add(pid)
            model_config = cfg.get("model_config", {}) if isinstance(cfg, dict) else {}
            model_value = ""
            if isinstance(model_config, dict):
                model_value = str(model_config.get("model", "") or "")
            result.append(
                {
                    "id": pid,
                    "type": ptype,
                    "model": model_value,
                }
            )

        # 补充已实例化但配置读取不到的提供商
        try:
            insts = self.context.provider_manager.tts_provider_insts
        except Exception:
            insts = []
        for prov in insts:
            cfg = getattr(prov, "provider_config", {}) or {}
            pid = str(cfg.get("id", "") or "")
            if pid in seen_ids:
                continue
            seen_ids.add(pid)
            model_config = cfg.get("model_config", {}) if isinstance(cfg, dict) else {}
            model_value = str(getattr(prov, "model_name", "") or "")
            if not model_value and isinstance(model_config, dict):
                model_value = str(model_config.get("model", "") or "")
            result.append(
                {
                    "id": pid,
                    "type": str(cfg.get("type", "") or ""),
                    "model": model_value,
                }
            )
        return result

    def migrate_from_old_plugin(self) -> dict:
        """从旧插件 astrbot_plugin_mimo_tts_clone 读取配置并迁移到本插件。

        读取旧插件的 config.json 和音色数据，合并到当前插件。已存在的配置不会被覆盖。
        """
        import shutil

        old_data_dir = (
            pathlib.Path(self.data_dir).parent / "astrbot_plugin_mimo_tts_clone"
        )
        if not old_data_dir.is_dir():
            return {
                "success": False,
                "error": f"未找到旧插件数据目录：{old_data_dir}",
            }

        migrated: list[str] = []
        errors: list[str] = []

        # 迁移 config.json（合并而非覆盖）
        old_config_file = old_data_dir / "config.json"
        if old_config_file.is_file():
            try:
                old_config = json.loads(old_config_file.read_text(encoding="utf-8"))
                if isinstance(old_config, dict):
                    merged = dict(self.config)
                    # 只迁移旧配置中存在且当前不存在的键
                    for key, value in old_config.items():
                        if key not in merged or merged.get(key) in (None, "", [], {}):
                            merged[key] = value
                    self.config = normalize_config(merged)
                    self.plugin_config = build_plugin_config(self.config)
                    self.emotion_router = EmotionRouter(
                        emotion_contexts=self.plugin_config.emotion_contexts
                    )
                    self._persist_local_config()
                    migrated.append("config.json")
            except Exception as exc:
                errors.append(f"config.json: {exc}")

        # 迁移音色目录（voices）
        old_voices_dir = old_data_dir / "voices"
        new_voices_dir = pathlib.Path(self.data_dir) / "voices"
        if old_voices_dir.is_dir():
            try:
                new_voices_dir.mkdir(parents=True, exist_ok=True)
                for item in old_voices_dir.iterdir():
                    dest = new_voices_dir / item.name
                    if not dest.exists():
                        if item.is_dir():
                            shutil.copytree(item, dest)
                        else:
                            shutil.copy2(item, dest)
                migrated.append("voices/")
            except Exception as exc:
                errors.append(f"voices/: {exc}")

        # 迁移音色库索引文件
        old_index = old_data_dir / "voices.json"
        if old_index.is_file():
            try:
                dest = pathlib.Path(self.data_dir) / "voices.json"
                if not dest.exists():
                    shutil.copy2(old_index, dest)
                migrated.append("voices.json")
            except Exception as exc:
                errors.append(f"voices.json: {exc}")

        # 刷新内存中的音色库
        self.voice_store = VoiceStore(self.data_dir)

        if not migrated:
            return {
                "success": False,
                "error": "旧插件目录中没有可迁移的数据",
            }

        return {
            "success": True,
            "migrated": migrated,
            "errors": errors,
            "message": f"已迁移 {', '.join(migrated)}",
        }

    async def text_to_speech(
        self,
        text: str,
        *,
        emotion: str = "",
        target_umo: str = "",
        session: str = "",
        session_id: str = "",
        voice: str = "",
        voice_name: str = "",
        context: str = "",
        session_state: Any = None,
    ) -> str:
        """Compatibility helper for generic TTS callers such as daily_sharing."""
        del session_state
        group_id = str(target_umo or session or session_id or "").strip()
        synthesis_options = {
            "voice_name": voice_name or voice or None,
            "emotion": emotion or None,
            "context": context,
            "group_id": group_id,
        }
        outputs = await self.synthesize_text(text, **synthesis_options)
        if not outputs:
            return ""
        if len(outputs) == 1:
            return str(outputs[0])
        output_dir = pathlib.Path(self.data_dir) / "outputs"
        merged_path = output_dir / f"mimo_tts_merged_{time.time_ns()}.wav"
        try:
            merged = await asyncio.to_thread(merge_wav_files, outputs, merged_path)
            return str(merged)
        except AudioMergeError:
            # mimo 输出可能是 mp3，无法合并时保持原样抛错；
            # astrbot/fishaudio 后端输出 wav，回退为整体单段重合成。
            if self.plugin_config.tts_backend == "mimo":
                raise
        fallback = await self.synthesize_text(text, split=False, **synthesis_options)
        if len(fallback) != 1:
            raise RuntimeError(
                "AstrBot TTS provider did not return one complete audio file."
            )
        return str(fallback[0])

    def voice_audio_output_contract(self) -> dict[str, object]:
        """Declare event-free PCM WAV rendering for explicit consumers."""
        return {
            "name": self.VOICE_AUDIO_OUTPUT_CONTRACT_NAME,
            "version": self.VOICE_AUDIO_OUTPUT_CONTRACT_VERSION,
            "plugin": "astrbot_plugin_voice_hub",
            "capabilities": (self.VOICE_AUDIO_OUTPUT_CAPABILITY,),
            "method": "render_pcm_wav",
            "timeout_seconds": self.VOICE_AUDIO_OUTPUT_TIMEOUT_SECONDS,
            "read_only_input": True,
            "sends_message": False,
            "request_schema": {
                "type": "object",
                "required": ("text",),
                "additionalProperties": False,
                "properties": {
                    "text": {"type": "string", "minLength": 1},
                    "emotion": {"type": "string", "default": ""},
                    "voice": {"type": "string", "default": ""},
                    "context": {"type": "string", "default": ""},
                    "session_id": {"type": "string", "default": ""},
                },
            },
            "response_schema": {
                "type": "object",
                "additionalProperties": False,
                "required": (
                    "contract_name",
                    "contract_version",
                    "capability",
                    "status",
                    "error_code",
                    "path",
                    "container",
                    "encoding",
                    "sample_rate",
                    "channels",
                    "sample_width",
                    "frame_count",
                    "duration_ms",
                    "ownership",
                    "consumer_may_delete",
                ),
                "status_values": ("ok", "unavailable", "error"),
                "error_codes": (
                    "",
                    "invalid_request",
                    "no_audio_output",
                    "timeout",
                    "unsupported_audio_format",
                    "output_storage_error",
                    "synthesis_failed",
                ),
                "container": "wav",
                "encoding": "pcm_s16le",
                "ownership": "provider_managed",
            },
        }

    @classmethod
    def _audio_output_response(
        cls,
        status: str,
        error_code: str,
        *,
        path: str = "",
        metadata: dict[str, int] | None = None,
    ) -> dict[str, object]:
        details = metadata or {}
        return {
            "contract_name": cls.VOICE_AUDIO_OUTPUT_CONTRACT_NAME,
            "contract_version": cls.VOICE_AUDIO_OUTPUT_CONTRACT_VERSION,
            "capability": cls.VOICE_AUDIO_OUTPUT_CAPABILITY,
            "status": status,
            "error_code": error_code,
            "path": path,
            "container": "wav" if status == "ok" else "",
            "encoding": "pcm_s16le" if status == "ok" else "",
            "sample_rate": int(details.get("sample_rate", 0)),
            "channels": int(details.get("channels", 0)),
            "sample_width": int(details.get("sample_width", 0)),
            "frame_count": int(details.get("frame_count", 0)),
            "duration_ms": int(details.get("duration_ms", 0)),
            "ownership": "provider_managed",
            "consumer_may_delete": False,
        }

    async def render_pcm_wav(
        self,
        text: str,
        *,
        emotion: str = "",
        voice: str = "",
        context: str = "",
        session_id: str = "",
    ) -> dict[str, object]:
        """Render one provider-owned, validated PCM16 WAV without sending it."""
        values = (text, emotion, voice, context, session_id)
        if any(not isinstance(value, str) for value in values) or not text.strip():
            return self._audio_output_response("error", "invalid_request")

        rendered: str | None = None
        timed_out = False
        for attempt in range(2):
            try:
                rendered = await asyncio.wait_for(
                    self.text_to_speech(
                        text,
                        emotion=emotion,
                        voice=voice,
                        context=context,
                        session_id=session_id,
                    ),
                    timeout=self.VOICE_AUDIO_OUTPUT_TIMEOUT_SECONDS,
                )
                break
            except asyncio.CancelledError:
                raise
            except asyncio.TimeoutError as exc:
                timed_out = True
                self.logger.warning(
                    "[voice-hub] render_pcm_wav timed out (attempt %d/2): %s",
                    attempt + 1,
                    exc,
                )
                break
            except Exception as exc:
                self.logger.warning(
                    "[voice-hub] render_pcm_wav synthesis failed "
                    "(attempt %d/2): %s: %s",
                    attempt + 1,
                    type(exc).__name__,
                    exc,
                )
                if attempt < 1:
                    await asyncio.sleep(0.4)
        if rendered is None:
            if timed_out:
                return self._audio_output_response("unavailable", "timeout")
            return self._audio_output_response("error", "synthesis_failed")

        if not isinstance(rendered, str) or not rendered.strip():
            return self._audio_output_response("unavailable", "no_audio_output")
        source = pathlib.Path(rendered).expanduser()
        if not source.is_file():
            return self._audio_output_response("unavailable", "no_audio_output")
        try:
            await asyncio.to_thread(inspect_pcm16_wav, source)
        except PCMOutputValidationError:
            return self._audio_output_response("error", "unsupported_audio_format")

        output_dir = (pathlib.Path(self.data_dir) / "outputs").resolve()
        try:
            source_resolved = source.resolve(strict=True)
            if source_resolved.parent != output_dir:
                output_dir.mkdir(parents=True, exist_ok=True)
                destination = output_dir / f"mimo_tts_contract_{time.time_ns()}.wav"
                await asyncio.to_thread(shutil.copyfile, source_resolved, destination)
                managed_path = destination.resolve(strict=True)
            else:
                managed_path = source_resolved
            metadata = await asyncio.to_thread(inspect_pcm16_wav, managed_path)
            await asyncio.to_thread(self._cleanup_outputs)
            if not managed_path.is_file():
                return self._audio_output_response("error", "output_storage_error")
        except PCMOutputValidationError:
            return self._audio_output_response("error", "unsupported_audio_format")
        except OSError:
            return self._audio_output_response("error", "output_storage_error")

        return self._audio_output_response(
            "ok", "", path=str(managed_path), metadata=metadata
        )

    @staticmethod
    def _normalize_tool_segments(
        text: str, segments: Any
    ) -> tuple[list[dict[str, str]], str]:
        normalized: list[dict[str, str]] = []
        if isinstance(segments, list):
            for item in segments:
                if not isinstance(item, dict):
                    continue
                segment_text = str(item.get("text") or "")
                if not segment_text.strip():
                    continue
                normalized.append(
                    {
                        "text": segment_text,
                        "emotion": str(item.get("emotion") or "").strip(),
                        "voice": str(item.get("voice") or "").strip(),
                        "style": str(item.get("style") or "").strip(),
                    }
                )
        if normalized:
            return normalized, "structured_segments"
        fallback = str(text or "")
        if not fallback.strip():
            return [], "text"
        return [
            {"text": fallback, "emotion": "", "voice": "", "style": ""}
        ], "text"

    def _prepare_tool_segments(
        self,
        text: str,
        segments: Any,
        *,
        emotion: str,
        voice: str,
        style: str,
    ) -> tuple[list[dict[str, str]], dict[str, Any]]:
        requested, source = self._normalize_tool_segments(text, segments)
        prepared: list[dict[str, str]] = []
        explicit_paragraphs = 0
        for index, item in enumerate(requested):
            raw_text = item["text"]
            if self.plugin_config.replace_url_in_tts and contains_url(raw_text):
                raw_text = replace_urls_for_tts(raw_text)
            paragraph_count = len(
                split_tts_text(
                    raw_text,
                    max_chars=0,
                    max_segments=0,
                    preserve_structure=True,
                )
            )
            explicit_paragraphs += max(0, paragraph_count - 1)
            chunks = self._split_for_tts(raw_text, force_structure=True)
            for chunk_index, chunk in enumerate(chunks):
                prepared.append(
                    {
                        "text": chunk,
                        "emotion": item["emotion"] or emotion,
                        "voice": item["voice"] or voice,
                        "style": item["style"] or style,
                        "source_index": str(index),
                        "chunk_index": str(chunk_index),
                    }
                )

        diagnostics = {
            "source": source,
            "requested_count": len(requested),
            "prepared_count": len(prepared),
            "explicit_paragraph_boundaries": explicit_paragraphs,
            "input_chars": sum(len(item["text"]) for item in requested),
            "input_newlines": sum(item["text"].count("\n") for item in requested),
            "segment_threshold_chars": self.plugin_config.segment_threshold_chars,
            "segment_enabled": self.plugin_config.segment_enabled,
        }
        return prepared, diagnostics

    async def _run_tts_tool(
        self,
        event: AstrMessageEvent,
        *,
        text: str = "",
        segments: Any = None,
        emotion: str = "neutral",
        voice: str = "",
        style: str = "",
    ):
        prepared, diagnostics = self._prepare_tool_segments(
            str(text or ""),
            segments,
            emotion=str(emotion or "neutral"),
            voice=str(voice or "").strip(),
            style=str(style or "").strip(),
        )
        if not prepared:
            yield "empty text: nothing to say"
            return

        request_context = ensure_context(event, PHASE_LLM_REQUEST)
        self._register_tool_delivery_request(event, request_context)
        interrupt_tokens = self._delivery_interrupt_tokens(event)
        outputs: list[pathlib.Path] = []
        diagnostic_event(
            "tts.tool.request",
            "统一朗读工具开始处理",
            details=diagnostics,
        )
        try:
            if self._interrupt_cancelled(interrupt_tokens):
                yield self._voice_cancelled_status()
                return

            for item in prepared:
                if self._interrupt_cancelled(interrupt_tokens):
                    self._remove_cancelled_outputs(outputs)
                    yield self._voice_cancelled_status()
                    return
                try:
                    generated = await self.synthesize_text(
                        item["text"],
                        voice_name=item["voice"] or None,
                        emotion=item["emotion"] or None,
                        context=item["style"],
                        user_id=str(
                            getattr(event, "get_sender_id", lambda: "")() or ""
                        ).strip(),
                        group_id=str(
                            getattr(event, "unified_msg_origin", "") or ""
                        ).strip()
                        or self._conversation_id(event),
                        split=False,
                        style_director_enabled=False,
                    )
                except Exception as exc:
                    backend = self.plugin_config.tts_backend
                    self.logger.warning(
                        "[voice-hub] tts tool synthesis failed: backend=%s error=%s",
                        backend,
                        exc,
                    )
                    diagnostic_event(
                        "tts.tool.synthesis_failed",
                        "统一朗读工具合成失败",
                        details={"backend": backend, "error": str(exc)[:400]},
                    )
                    yield f"tts failed ({backend} backend): {exc}"
                    return
                outputs.extend(generated)

            if self._interrupt_cancelled(interrupt_tokens):
                self._remove_cancelled_outputs(outputs)
                yield self._voice_cancelled_status()
                return

            sent = 0
            send_failure: Exception | None = None
            for segment_index, output in enumerate(outputs):
                if not await self._wait_for_segment_delay(
                    segment_index,
                    interrupt_tokens,
                    pending_output=output,
                ):
                    self._remove_cancelled_outputs(outputs[sent:])
                    yield self._voice_cancelled_status()
                    return
                try:
                    await self._send_audio_result(event, output)
                except Exception as exc:
                    # 已发出的段不能因为后面的失败被整体重发：把实际进度
                    # 报给模型，由它决定只补剩余内容。
                    send_failure = exc
                    self.logger.warning(
                        "[voice-hub] segment %d/%d send failed: %s",
                        segment_index + 1,
                        len(outputs),
                        exc,
                    )
                    break
                sent += 1
                if sent == 1:
                    self._mark_tts_handled(event)

            if send_failure is not None:
                self._remove_cancelled_outputs(outputs[sent + 1 :])
                if sent:
                    yield (
                        f"audio partially delivered: {sent} of {len(outputs)} "
                        f"segment(s) already reached the user; segment {sent + 1} "
                        f"failed ({type(send_failure).__name__}: {send_failure}). "
                        "Do not resend the segment(s) that already played. Tell the "
                        "user plainly that the rest could not be delivered, then stop."
                    )
                else:
                    yield (
                        f"tts send failed ({type(send_failure).__name__}: "
                        f"{send_failure}). No audio reached the user."
                    )
                return
            if hasattr(event, "clear_result"):
                event.clear_result()
            diagnostic_event(
                "tts.tool.completed",
                "统一朗读工具处理完成",
                details={**diagnostics, "sent_count": sent},
            )
            if sent == 0:
                yield "no audio generated"
            else:
                yield (
                    f"audio delivered to user ({sent} segment"
                    + ("s" if sent != 1 else "")
                    + "). The voice message itself is the reply: it already carries "
                    "your words to the user. Do not resend it via other tools. "
                    "Unless there is new information that the audio could not carry "
                    "(a link, a name that must be read, or a delivery problem), "
                    "end your turn here without a text recap of having sent audio."
                )
        finally:
            self._finish_tool_delivery_request(event, interrupt_tokens)

    @staticmethod
    def _llm_tool_name(tool: Any) -> str:
        if isinstance(tool, dict):
            function = tool.get("function")
            if isinstance(function, dict):
                return str(function.get("name") or "").strip()
            return str(tool.get("name") or "").strip()
        function = getattr(tool, "function", None)
        if isinstance(function, dict):
            return str(function.get("name") or "").strip()
        return str(
            getattr(function, "name", None) or getattr(tool, "name", None) or ""
        ).strip()

    def _filter_tts_llm_tool(
        self, request: Any, *, remove_unified: bool = False
    ) -> int:
        tool_set = getattr(request, "func_tool", None)
        tools = (
            tool_set.tools if tool_set is not None else getattr(request, "tools", None)
        )
        if not tools:
            return 0
        removed_names = {"mimo_tts_speak"}
        if remove_unified:
            removed_names.add(self.TTS_TOOL_NAME)
        remaining = [
            tool for tool in tools if self._llm_tool_name(tool) not in removed_names
        ]
        removed_count = len(tools) - len(remaining)
        if removed_count and tool_set is not None:
            request.func_tool = copy.copy(tool_set)
            request.func_tool.tools = remaining
        elif removed_count:
            request.tools = remaining
        return removed_count

    if hasattr(filter, "on_llm_request"):

        # priority=300：凝心溯溪系列 on_llm_request 区间为 200-800，数值越大越先执行。
        # 顺序为 序 800 > 知 700 > 情 600 > 言 500 > 声 300。本钩子只做工具集裁剪，
        # 不注入上下文，必须在其余模块完成注入后再执行，确保裁剪结果不被覆盖。
        @filter.on_llm_request(priority=300)
        async def filter_tts_tool_for_probability_mode(self, *args):
            # AstrBot 热重载时 functools.partial 可能套娃，导致额外实例参数被前置。
            # 真实参数 (event, request) 始终在 args 末尾，从末尾提取即可。
            plugin = MimoTTSClonePlugin._current_instance or self
            if not isinstance(plugin, MimoTTSClonePlugin):
                return
            # fallback：确保 __init__ 时未能启动的 API server 在事件循环中补启动
            plugin._ensure_api_server()
            if len(args) < 2:
                return
            event = args[-2]
            request = args[-1]
            request_context = ensure_context(event, PHASE_LLM_REQUEST)
            add_reason(
                request_context,
                OWNER_VOICE_HUB,
                "VOICE_REQUEST_FILTER_STARTED",
            )
            if plugin.plugin_config.tts_trigger_mode != "probability":
                plugin._filter_tts_llm_tool(request)
                plugin._register_tool_delivery_request(event, request_context)
                return
            removed = plugin._filter_tts_llm_tool(request, remove_unified=True)
            if removed:
                plugin.logger.info(
                    "[voice-hub] probability mode filtered %s TTS LLM tool(s)", removed
                )
            # probability 模式下可选：引导主 LLM 在回复开头输出朗读意愿标记
            if plugin.plugin_config.llm_tts_judge_enabled:
                plugin._inject_tts_judge_prompt(request)

    if hasattr(filter, "llm_tool"):

        @filter.llm_tool(name="voice_hub_speak")
        async def voice_hub_speak(
            self,
            event: AstrMessageEvent,
            text: str = "",
            segments: list[dict[str, str]] | None = None,
            emotion: str = "neutral",
            voice: str = "",
            style: str = "",
        ):
            """Generate and send speech through the configured voice-hub backend.

            Use this single tool for explicit voice requests. The plugin chooses MiMo or the
            configured AstrBot TTS provider from its settings, then sends every generated audio
            segment itself. Do not call another send tool for the same response.

            `text` is kept for compatibility with simple callers. For structured long text,
            prefer `segments`: each item must contain `text` and may override `emotion`, `voice`,
            or `style`. Preserve user-visible blank lines and numbered paragraphs in either form;
            the plugin sends explicit paragraphs separately and only splits one oversized paragraph
            at sentence boundaries. No extra LLM call is made for segmentation or style direction.

            Args:
                text(string): Complete text to read when `segments` is omitted. Keep internal
                    newlines and blank lines unchanged.
                segments(array[object]): Optional ordered objects with `text` and optional `emotion`,
                    `voice`, and `style` overrides.
                emotion(string): Default emotion, one of happy, sad, angry, neutral. When the
                    FishAudio backend is active you may instead write Fish control words inline
                    (e.g. [开心], [轻笑], [whispering] for S2/S2.1; official English parentheses
                    like (joyful) for S1; free-form brackets plus paired <soft>/<emphasis> tags
                    for drama-3). Keep each cue right before the phrase it applies to and never
                    stack multiple cues at the sentence start.
                voice(string): Default voice name or voice id.
                style(string): Default temporary delivery instruction.

            Returns:
                string: Status confirming that audio was sent. The internal audio paths must not
                    be passed to another send tool.
            """
            plugin = MimoTTSClonePlugin._current_instance or self
            if not isinstance(plugin, MimoTTSClonePlugin):
                yield "tts plugin is initializing, please try again"
                return
            async for status in plugin._run_tts_tool(
                event,
                text=text,
                segments=segments,
                emotion=emotion,
                voice=voice,
                style=style,
            ):
                yield status

    @classmethod
    def _mark_tts_handled(cls, event: AstrMessageEvent) -> None:
        setter = getattr(event, "set_extra", None)
        if callable(setter):
            setter(cls.TTS_HANDLED_EVENT_KEY, True)
            return
        setattr(event, cls.TTS_HANDLED_EVENT_KEY, True)

    @classmethod
    def _is_tts_handled(cls, event: AstrMessageEvent) -> bool:
        getter = getattr(event, "get_extra", None)
        if callable(getter):
            try:
                if getter(cls.TTS_HANDLED_EVENT_KEY):
                    return True
            except Exception:
                pass
        return bool(getattr(event, cls.TTS_HANDLED_EVENT_KEY, False))

    def _clear_internal_tts_completion(self, event: AstrMessageEvent, result: Any) -> bool:
        """Remove a tool completion placeholder after audio was sent directly."""
        if not self._is_tts_handled(event):
            return False
        chain = getattr(result, "chain", None)
        if not isinstance(chain, list) or not chain:
            return False

        texts: list[str] = []
        for component in chain:
            if not self._is_plain_component(component):
                return False
            text = str(getattr(component, "text", "") or "").strip()
            if text:
                texts.append(text)
        if not texts:
            return False
        candidate = "\n".join(texts).strip()
        if candidate.startswith("<") or candidate.endswith(">"):
            if not (candidate.startswith("<") and candidate.endswith(">")):
                return False
            candidate = candidate[1:-1].strip()
        texts = [candidate]
        if not self._TTS_COMPLETION_PLACEHOLDER_RE.fullmatch("\n".join(texts)):
            return False

        clear_result = getattr(event, "clear_result", None)
        if callable(clear_result):
            clear_result()
        else:
            chain.clear()
        return True

    @staticmethod
    def _event_extra(event: AstrMessageEvent, key: str) -> Any:
        getter = getattr(event, "get_extra", None)
        if callable(getter):
            try:
                return getter(key)
            except Exception:
                pass
        return getattr(event, key, None)

    @staticmethod
    def _set_event_extra(event: AstrMessageEvent, key: str, value: Any) -> None:
        setter = getattr(event, "set_extra", None)
        if callable(setter):
            try:
                setter(key, value)
                return
            except Exception:
                pass
        try:
            setattr(event, key, value)
        except Exception:
            pass

    def _tool_delivery_scope(self, event: AstrMessageEvent) -> str:
        return str(getattr(event, "unified_msg_origin", "") or "").strip() or str(
            self._conversation_id(event) or ""
        ).strip()

    def _register_tool_delivery_request(
        self,
        event: AstrMessageEvent,
        request_context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        existing = self._event_extra(event, self.TOOL_INTERRUPT_EVENT_KEY)
        if isinstance(existing, dict):
            return existing

        scope = self._tool_delivery_scope(event)
        now = time.monotonic()
        expired = [
            key
            for key, (created_at, token) in self._tool_delivery_tokens.items()
            if token.get("completed") or now - created_at > 600
        ]
        for key in expired:
            self._tool_delivery_tokens.pop(key, None)

        if scope:
            previous = self._tool_delivery_tokens.get(scope)
            if previous is not None:
                previous[1]["cancelled"] = True

        token: dict[str, Any] = {"cancelled": False, "completed": False}
        self._set_event_extra(event, self.TOOL_INTERRUPT_EVENT_KEY, token)
        context = request_context or ensure_context(event, PHASE_LLM_REQUEST)
        set_artifact(context, OWNER_VOICE_HUB, "tool_interrupt_token", token)
        if scope:
            self._tool_delivery_tokens[scope] = (now, token)
        return token

    def _delivery_interrupt_tokens(
        self, event: AstrMessageEvent
    ) -> list[dict[str, Any]]:
        tokens: list[dict[str, Any]] = []
        plan_token = self._delivery_plan(event).get("interrupt_token")
        own_token = self._event_extra(event, self.TOOL_INTERRUPT_EVENT_KEY)
        for token in (plan_token, own_token):
            if isinstance(token, dict) and all(token is not item for item in tokens):
                tokens.append(token)
        return tokens

    @staticmethod
    def _interrupt_cancelled(tokens: list[dict[str, Any]]) -> bool:
        return any(bool(token.get("cancelled")) for token in tokens)

    @staticmethod
    def _voice_cancelled_status() -> str:
        """Report a voice-only cancellation without stopping the whole LLM turn."""
        return (
            "tts cancelled: newer message arrived; decide whether to continue "
            "with text or another action"
        )

    async def _wait_for_segment_delay(
        self,
        segment_index: int,
        interrupt_tokens: list[dict[str, Any]],
        *,
        pending_output: pathlib.Path | None = None,
    ) -> bool:
        """Wait relative to the next audio while keeping cancellation responsive."""
        if self._interrupt_cancelled(interrupt_tokens):
            return False
        if segment_index <= 0:
            return True

        audio_seconds = 0.0
        if (
            pending_output is not None
            and self.plugin_config.segment_delay_per_audio_second_ms > 0
        ):
            audio_seconds = await asyncio.to_thread(
                self._wav_duration_seconds, pending_output
            )
        if audio_seconds > 0 and self.plugin_config.segment_delay_per_audio_second_ms > 0:
            remaining = (
                audio_seconds
                * self.plugin_config.segment_delay_per_audio_second_ms
                / 1000
            )
        else:
            remaining = self.plugin_config.segment_delay_ms / 1000
        while remaining > 0:
            if self._interrupt_cancelled(interrupt_tokens):
                return False
            step = min(0.05, remaining)
            await asyncio.sleep(step)
            remaining -= step
        return not self._interrupt_cancelled(interrupt_tokens)

    @staticmethod
    def _wav_duration_seconds(audio_path: pathlib.Path) -> float:
        """Return a local WAV duration without adding a media dependency."""
        try:
            with wave.open(str(audio_path), "rb") as reader:
                frame_rate = reader.getframerate()
                frame_count = reader.getnframes()
        except (EOFError, OSError, wave.Error):
            return 0.0
        if frame_rate <= 0 or frame_count <= 0:
            return 0.0
        return frame_count / frame_rate

    def _finish_tool_delivery_request(
        self, event: AstrMessageEvent, tokens: list[dict[str, Any]]
    ) -> None:
        for token in tokens:
            token["completed"] = True
        scope = self._tool_delivery_scope(event)
        current = self._tool_delivery_tokens.get(scope) if scope else None
        own_token = self._event_extra(event, self.TOOL_INTERRUPT_EVENT_KEY)
        if current is not None and current[1] is own_token:
            self._tool_delivery_tokens.pop(scope, None)

    def _remove_cancelled_outputs(self, outputs: list[pathlib.Path]) -> None:
        output_dir = (pathlib.Path(self.data_dir) / "outputs").resolve()
        for output in outputs:
            try:
                path = pathlib.Path(output).resolve()
                if path.is_relative_to(output_dir):
                    path.unlink(missing_ok=True)
            except (OSError, RuntimeError, ValueError):
                pass

    def voice_delivery_contract(self) -> dict[str, object]:
        return {
            "name": self.VOICE_DELIVERY_CONTRACT_NAME,
            "version": self.VOICE_DELIVERY_CONTRACT_VERSION,
            "plugin": "astrbot_plugin_voice_hub",
            "capabilities": ("plan_delivery", "consume_delivery_plan"),
        }

    def plan_voice_delivery(
        self, event: AstrMessageEvent, result: Any
    ) -> dict[str, object]:
        """只做一次自动语音门控，并把结果缓存到 event。"""
        request_context = ensure_context(event, PHASE_DECORATING_RESULT)
        cached = self._event_extra(event, self.VOICE_DECISION_EVENT_KEY)
        if isinstance(cached, dict) and cached.get("version") == "1.0":
            return cached

        decision: dict[str, object] = {
            "version": self.VOICE_DELIVERY_CONTRACT_VERSION,
            "requested": False,
            "reason": "not eligible",
            "scope": "unknown",
            "matched_rule": "",
        }
        if self._is_tts_handled(event):
            decision["reason"] = "event already handled"
        elif self.plugin_config.tts_trigger_mode != "probability":
            decision["reason"] = "trigger mode llm_decides"
        elif self.plugin_config.reply_mode == "text_only":
            decision["reason"] = "reply mode text_only"
        elif result is None or not getattr(result, "chain", None):
            decision["reason"] = "no result chain"
        elif self._has_external_audio(result):
            # 其他插件已经把语音放进结果链时，声只观察并跳过自动合成。
            # 普通 File 不会命中 _has_external_audio，避免图片/附件被误判。
            decision["reason"] = "external_audio_present"
        else:
            is_llm_result = getattr(result, "is_llm_result", None)
            if callable(is_llm_result) and not is_llm_result():
                decision["reason"] = "non-LLM result"
            else:
                access = self._auto_tts_access_decision(event)
                decision["scope"] = access["scope"]
                decision["matched_rule"] = access["matched_rule"]
                if not access["allowed"]:
                    decision["reason"] = access["reason"]
                else:
                    judge: str | None = None
                    if self.plugin_config.llm_tts_judge_enabled:
                        judge = self._strip_tts_judge_marker(result)
                    if judge == "no":
                        decision["reason"] = "llm judge no"
                    elif judge == "yes":
                        decision["requested"] = True
                        decision["reason"] = "llm judge yes"
                    else:
                        roll = random.random()
                        decision["roll"] = roll
                        if roll <= self.plugin_config.auto_tts_probability:
                            decision["requested"] = True
                            decision["reason"] = "probability gate passed"
                        else:
                            decision["reason"] = "probability gate rejected"
        self._set_event_extra(event, self.VOICE_DECISION_EVENT_KEY, decision)
        set_artifact(
            request_context,
            OWNER_VOICE_HUB,
            "delivery_decision",
            decision,
        )
        set_flag(
            request_context,
            OWNER_VOICE_HUB,
            "voice_requested",
            bool(decision.get("requested")),
        )

        if decision.get("reason") == "external_audio_present":
            add_reason(request_context, OWNER_VOICE_HUB, "external_audio_present")
        add_reason(
            request_context,
            OWNER_VOICE_HUB,
            "VOICE_DELIVERY_REQUESTED"
            if decision.get("requested")
            else "VOICE_DELIVERY_SKIPPED",
        )
        return decision

    def _series_webui_panels(self) -> SeriesWebUIPanels:
        """惰性获取 managed 面板适配层，兼容测试与热重载路径。"""
        adapter = getattr(self, "_series_webui", None)
        if adapter is None:
            adapter = SeriesWebUIPanels(self)
            self._series_webui = adapter
        return adapter

    def webui_panels_contract(self) -> dict[str, object]:
        """series.webui@2.0：核接管声的完整日常管理面。"""
        return self._series_webui_panels().contract()

    def webui_panel_data(self, panel: str) -> dict[str, object]:
        return self._series_webui_panels().panel_data(panel)

    async def webui_panel_action(
        self,
        panel: str,
        action: str,
        payload: dict[str, object],
        context: dict[str, object] | None = None,
    ) -> dict[str, object]:
        return await self._series_webui_panels().panel_action(
            panel, action, payload, context
        )

    def series_control_contract(self):
        from .series_control import contract
        return contract(self)

    def series_control_schema(self):
        from .series_control import schema
        return schema(self)

    def series_control_snapshot(self):
        from .series_control import snapshot
        return snapshot(self)

    def series_control_native_write(self, patch, *, expected_revision=None):
        """一键固化入口（核调用）：把值写进插件自身配置。"""
        from .series_control import native_write
        return native_write(self, patch, expected_revision=expected_revision)

    def series_control_set_mode(self, mode):
        from .series_control import set_mode
        return set_mode(self, mode)

    def validate_series_control_patch(self, patch, *, expected_revision):
        from .series_control import validate
        return validate(self, patch, expected_revision=expected_revision)

    def apply_series_control_patch(self, patch, *, expected_revision):
        from .series_control import apply
        return apply(self, patch, expected_revision=expected_revision)

    def reset_series_control_override(self, fields=None, *, expected_revision=None):
        from .series_control import reset
        return reset(self, fields, expected_revision=expected_revision)

    def build_plugin_config(self, config):
        return build_plugin_config(config)

    @classmethod
    def _delivery_plan(cls, event: AstrMessageEvent) -> dict[str, Any]:
        request_context = peek_context(event)
        if request_context is not None:
            shared = get_artifact(
                request_context,
                OWNER_CONVERSATION_FLOW,
                "delivery_plan",
            )
            if isinstance(shared, dict) and shared.get("version") == "1.0":
                return shared
        value = cls._event_extra(event, cls.DELIVERY_PLAN_EVENT_KEY)
        return value if isinstance(value, dict) and value.get("version") == "1.0" else {}

    @staticmethod
    def _delivery_cancelled(plan: dict[str, Any]) -> bool:
        token = plan.get("interrupt_token")
        return bool(isinstance(token, dict) and token.get("cancelled"))

    @staticmethod
    def _complete_delivery(plan: dict[str, Any]) -> None:
        token = plan.get("interrupt_token")
        if isinstance(token, dict):
            token["completed"] = True

    @staticmethod
    def _conversation_id(event: AstrMessageEvent) -> str:
        try:
            provider_request = event.get_extra("provider_request")
            conversation = getattr(provider_request, "conversation", None)
            return str(getattr(conversation, "cid", "") or "").strip()
        except Exception:
            return ""

    @staticmethod
    def _chat_scope(event: AstrMessageEvent) -> tuple[str, str]:
        conversation_id = MimoTTSClonePlugin._conversation_id(event)
        origin = str(getattr(event, "unified_msg_origin", "") or "").strip()
        if "FriendMessage" in origin or "FriendMessage" in conversation_id:
            return "private", origin or conversation_id
        if "GroupMessage" in origin or "GroupMessage" in conversation_id:
            return "group", origin or conversation_id
        return "unknown", origin or conversation_id

    @staticmethod
    def _matches_scope(target: str, candidate: str) -> bool:
        target = str(target or "").strip()
        candidate = str(candidate or "").strip()
        if not target or not candidate:
            return False
        return target == candidate or target in candidate or candidate in target

    def _auto_tts_access_preview(self) -> dict[str, Any]:
        group_whitelist = list(self.plugin_config.auto_tts_group_whitelist)
        group_blacklist = list(self.plugin_config.auto_tts_group_blacklist)
        private_whitelist = list(self.plugin_config.auto_tts_private_whitelist)
        private_blacklist = list(self.plugin_config.auto_tts_private_blacklist)
        admins = list(self.plugin_config.admin_users)

        def describe_scope(
            whitelist: list[str], blacklist: list[str], scope_name: str
        ) -> str:
            if whitelist and blacklist:
                return (
                    f"白名单 {len(whitelist)} 条，黑名单 {len(blacklist)} 条，"
                    "黑名单优先拦截，未命中黑名单后需命中白名单才放行"
                )
            if whitelist:
                return f"白名单 {len(whitelist)} 条，未设置黑名单，仅命中后放行"
            if blacklist:
                return f"未设置白名单，黑名单 {len(blacklist)} 条，默认放行，命中即拦截"
            return f"未设置{scope_name}名单，默认放行"

        return {
            "admins": {
                "count": len(admins),
                "detail": f"{len(admins)} 个管理员，始终放行"
                if admins
                else "未配置管理员",
            },
            "group": {
                "whitelist_count": len(group_whitelist),
                "blacklist_count": len(group_blacklist),
                "detail": describe_scope(group_whitelist, group_blacklist, "群聊"),
            },
            "private": {
                "whitelist_count": len(private_whitelist),
                "blacklist_count": len(private_blacklist),
                "detail": describe_scope(private_whitelist, private_blacklist, "私聊"),
            },
            "summary": "管理员始终放行；黑名单优先于白名单；白名单留空表示不限制。",
        }

    def _auto_tts_access_decision(self, event: AstrMessageEvent) -> dict[str, Any]:
        user_id = str(event.get_sender_id() or "").strip()
        if self._is_admin(event):
            return {
                "allowed": True,
                "reason": f"admin bypass: {clip_log_text(user_id)}",
                "scope": "admin",
                "scope_id": user_id,
                "matched_rule": "admin",
            }

        scope, scope_id = self._chat_scope(event)
        if scope not in {"group", "private"}:
            return {
                "allowed": True,
                "reason": f"scope bypass: {clip_log_text(scope or 'unknown')}",
                "scope": scope,
                "scope_id": scope_id,
                "matched_rule": "scope",
            }

        whitelist = (
            self.plugin_config.auto_tts_group_whitelist
            if scope == "group"
            else self.plugin_config.auto_tts_private_whitelist
        )
        blacklist = (
            self.plugin_config.auto_tts_group_blacklist
            if scope == "group"
            else self.plugin_config.auto_tts_private_blacklist
        )

        for item in blacklist:
            if self._matches_scope(scope_id, item):
                return {
                    "allowed": False,
                    "reason": f"{scope} blacklist matched: {clip_log_text(item)}",
                    "scope": scope,
                    "scope_id": scope_id,
                    "matched_rule": item,
                }

        if whitelist:
            for item in whitelist:
                if self._matches_scope(scope_id, item):
                    return {
                        "allowed": True,
                        "reason": f"{scope} whitelist matched: {clip_log_text(item)}",
                        "scope": scope,
                        "scope_id": scope_id,
                        "matched_rule": item,
                    }
            return {
                "allowed": False,
                "reason": f"{scope} whitelist missed: {clip_log_text(scope_id)}",
                "scope": scope,
                "scope_id": scope_id,
                "matched_rule": "",
            }

        return {
            "allowed": True,
            "reason": f"{scope} unrestricted: {clip_log_text(scope_id)}",
            "scope": scope,
            "scope_id": scope_id,
            "matched_rule": "",
        }

    def _scope_allowed(self, event: AstrMessageEvent) -> bool:
        return bool(self._auto_tts_access_decision(event)["allowed"])

    def _is_admin(self, event: AstrMessageEvent) -> bool:
        user_id = str(event.get_sender_id() or "").strip()
        return user_id in set(self.plugin_config.admin_users)

    def _resolve_emotion(self, text: str, requested: str | None) -> str:
        if not self.plugin_config.emotion_routing_enabled:
            return normalize_emotion(requested) or "neutral"
        return self.emotion_router.resolve(text, requested=requested)

    async def _build_tts_context(
        self,
        voice: VoiceProfile,
        emotion: str,
        command_context: str,
        *,
        text: str = "",
        style_director_enabled: bool | None = None,
    ) -> TTSContextResult:
        base_context = self.emotion_router.build_context(
            base_context=self.plugin_config.default_context,
            emotion=emotion,
            voice_context=voice.style_context,
            command_context=command_context,
        )
        use_style_director = (
            self.plugin_config.ai_style_director_enabled
            if style_director_enabled is None
            else bool(style_director_enabled)
        )
        if not use_style_director:
            return TTSContextResult(context=base_context, speech_text=text)

        style_provider_id = self.plugin_config.ai_style_director_provider_id.strip()
        style_model = ""
        if not style_provider_id:
            # 风格导演是低延迟轻量文本处理，走核的 fast 职责；
            # 本地显式配置的 provider 不使用核 model（避免本地配 A、核的 model 覆盖过来）。
            style_route = await self._resolve_core_model_route("fast")
            style_provider_id = str(style_route.get("provider_id") or "").strip()
            style_model = str(style_route.get("model") or "").strip()
        config = self.plugin_config
        # The planner sees clipped text and caps its output. Preserve all original
        # speech when a long input does not fit the planner's optimization budget.
        optimize_text = bool(config.ai_style_director_optimize_text) and len(text) <= config.max_text_chars
        cache_key = build_style_director_cache_key(
            voice_id=voice.id,
            emotion=emotion,
            text=text,
            optimize_text=optimize_text,
            voice_name=voice.name,
            voice_description=voice.description,
            voice_style_context=voice.style_context,
            existing_context=command_context or base_context,
            mode=config.ai_style_director_mode,
            max_chars=config.ai_style_director_max_chars,
            max_speech_chars=config.max_text_chars,
            template=config.ai_style_director_prompt,
            provider_id=style_provider_id,
            model=style_model,
        )
        cached = self._style_director_cache.pop(cache_key, None) if style_provider_id else None
        if cached:
            self._style_director_cache[cache_key] = cached
        if cached:
            result = TTSContextResult(
                context=self._merge_directed_context(
                    base_context, cached.style_context
                ),
                speech_text=cached.speech_text or text,
                style_context=cached.style_context,
                cached=True,
            )
            self._log_style_director_plan(
                voice=voice,
                emotion=emotion,
                text=text,
                style_context=result.style_context,
                speech_text=result.speech_text,
                cached=True,
            )
            return result

        directive = ""
        speech_text = text
        try:
            plan = await generate_style_plan(
                self.context,
                StyleDirectorInput(
                    text=text,
                    emotion=emotion,
                    voice_name=voice.name,
                    voice_description=voice.description,
                    voice_style_context=voice.style_context,
                    existing_context=command_context or base_context,
                    max_chars=self.plugin_config.ai_style_director_max_chars,
                    optimize_speech_text=optimize_text,
                    max_speech_chars=self.plugin_config.max_text_chars,
                ),
                template=self.plugin_config.ai_style_director_prompt,
                provider_id=style_provider_id,
                model=style_model,
            )
            directive = plan.style_context
            speech_text = (plan.speech_text or text) if optimize_text else text
        except Exception as exc:
            error_type, error_message = self._style_director_error_summary(exc)
            fallback_enabled = self.plugin_config.ai_style_director_fallback_to_emotion
            self.logger.warning(
                "[voice-hub] style director failed: provider=%s voice=%s(%s) emotion=%s error_type=%s fallback=%s",
                style_provider_id or "default",
                clip_log_text(voice.name),
                clip_log_text(voice.id),
                clip_log_text(emotion or "neutral"),
                error_type,
                str(bool(fallback_enabled)).lower(),
            )
            if not self.plugin_config.ai_style_director_fallback_to_emotion:
                raise RuntimeError(
                    f"AI 风格导演失败：{error_type}: {error_message}"
                ) from exc

        if directive:
            result = TTSContextResult(
                context=self._merge_directed_context(base_context, directive),
                speech_text=speech_text,
                style_context=directive,
            )
            if style_provider_id:
                self._style_director_cache[cache_key] = result
                while len(self._style_director_cache) > 256:
                    del self._style_director_cache[next(iter(self._style_director_cache))]
            self._log_style_director_plan(
                voice=voice,
                emotion=emotion,
                text=text,
                style_context=result.style_context,
                speech_text=result.speech_text,
                cached=False,
            )
            return result
        return TTSContextResult(context=base_context, speech_text=speech_text)

    def _log_style_director_plan(
        self,
        *,
        voice: VoiceProfile,
        emotion: str,
        text: str,
        style_context: str,
        speech_text: str,
        cached: bool,
    ) -> None:
        if not self.plugin_config.ai_style_director_debug_log:
            return
        text = f"<{len(text)} chars>"
        style_context = f"<{len(style_context)} chars>"
        speech_text = f"<{len(speech_text)} chars>"
        self.logger.info(
            "[voice-hub] AI导演 provider=%s voice=%s(%s) emotion=%s cached=%s text=%s style_context=%s speech_text=%s",
            self.plugin_config.ai_style_director_provider_id or "default",
            clip_log_text(voice.name),
            clip_log_text(voice.id),
            clip_log_text(emotion or "neutral"),
            str(bool(cached)).lower(),
            clip_log_text(text),
            clip_log_text(style_context),
            clip_log_text(speech_text),
        )

    @staticmethod
    def _style_director_error_summary(exc: Exception) -> tuple[str, str]:
        error_type = type(exc).__name__
        message = str(exc).strip()
        if not message:
            message = "empty exception message"
        if isinstance(exc, TimeoutError):
            message = "timeout while waiting for AstrBot AI provider"
        return error_type, message

    def _merge_directed_context(self, base_context: str, directive: str) -> str:
        return merge_directed_context(
            base_context,
            directive,
            self.plugin_config.ai_style_director_mode,
        )

    def _split_for_tts(self, text: str, *, force_structure: bool = False) -> list[str]:
        if not self.plugin_config.segment_enabled and not force_structure:
            return [text]
        if len(text) < self.plugin_config.segment_threshold_chars:
            if not force_structure:
                return [text]
        return split_tts_text(
            text,
            max_chars=(
                self.plugin_config.segment_threshold_chars
                if self.plugin_config.segment_enabled
                else 0
            ),
            max_segments=self.plugin_config.segment_max_segments,
            preserve_structure=True,
        )

    # ------------------------------------------------- 音频传输（上游 0.7.x 移植）

    def _audio_source(self, audio_path: pathlib.Path) -> str:
        """按 audio_transport 把本地文件转成 Record 可用的来源。

        path=原始路径；base64=base64:// 内嵌；shared_path 在 stage 后也是路径。
        """
        transport = self.plugin_config.audio_transport
        if transport == "path":
            return str(audio_path)
        if transport == "shared_path":
            return str(self._stage_shared_audio(audio_path))
        size = audio_path.stat().st_size
        max_bytes = max(1, int(self.plugin_config.base64_max_mb)) * 1024 * 1024
        if size > max_bytes:
            raise RuntimeError(
                f"音频 {audio_path.name} 大小 {size / 1024 / 1024:.1f} MB，"
                f"超过 Base64 上限 {self.plugin_config.base64_max_mb} MB。"
            )
        payload = base64.b64encode(audio_path.read_bytes()).decode("ascii")
        return f"base64://{payload}"

    def _stage_shared_audio(self, audio_path: pathlib.Path) -> PureWindowsPath:
        """复制音频到 Linux 共享目录，返回 NapCat 侧可见的 Windows 路径。"""
        linux_root = pathlib.Path(self.plugin_config.shared_path_linux).expanduser()
        windows_root = self.plugin_config.shared_path_windows
        if not str(linux_root) or not windows_root:
            raise RuntimeError("shared_path 模式需要同时配置 Linux 和 Windows 共享目录。")
        try:
            linux_root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise RuntimeError(f"无法创建 Linux 共享目录：{linux_root} ({exc})") from exc
        source = pathlib.Path(audio_path).resolve()
        try:
            relative = source.relative_to(linux_root.resolve())
        except ValueError:
            staged = linux_root / f"voice_hub_transport_{time.time_ns()}_{source.name}"
            try:
                shutil.copyfile(source, staged)
            except OSError as exc:
                raise RuntimeError(
                    f"无法将音频复制到 Linux 共享目录：{linux_root} ({exc})"
                ) from exc
            relative = staged.resolve().relative_to(linux_root.resolve())
        return PureWindowsPath(windows_root) / PureWindowsPath(relative.as_posix())

    @staticmethod
    def _parse_aiocqhttp_session(session: str) -> tuple[bool, int]:
        """解析 AstrBot aiocqhttp UMO 为（是否群聊, 数字 ID）。"""
        parts = str(session or "").split(":", 2)
        if len(parts) != 3 or not parts[0].strip():
            raise RuntimeError("shared_path 无法解析目标会话。")
        message_type = parts[1]
        if message_type not in {"GroupMessage", "FriendMessage"}:
            raise RuntimeError(f"shared_path 不支持会话类型：{message_type}")
        raw_id = parts[2].strip()
        if not raw_id.isdigit():
            raise RuntimeError(f"shared_path 目标 ID 无效：{raw_id}")
        return message_type == "GroupMessage", int(raw_id)

    def _platform_instances(self) -> list[Any]:
        """当前加载的全部平台实例。"""
        manager = getattr(self.context, "platform_manager", None)
        get_insts = getattr(manager, "get_insts", None)
        if callable(get_insts):
            try:
                instances = list(get_insts() or [])
            except Exception:
                instances = []
            if instances:
                return instances
        return list(getattr(manager, "platform_insts", []) or [])

    def _platform_for_umo(self, umo: str) -> Any:
        """按 umo 首段定位平台实例。

        umo 的第一段是 ``platform_meta.id``，也就是配置里的实例 ID（本机是
        ``default``），**不是**平台类型。类型在 ``platform_meta.name`` 里
        （``aiocqhttp``）。早期代码拿 umo 首段直接和 ``"aiocqhttp"`` 比较，
        条件永远不成立，导致 silk 直发一次都没跑过。
        """
        key = str(umo or "").split(":", 1)[0].strip()
        if not key:
            return None
        for platform in self._platform_instances():
            try:
                meta = platform.meta()
            except Exception:
                continue
            if str(getattr(meta, "id", "") or "") == key:
                return platform
        return None

    @staticmethod
    def _platform_type(platform: Any) -> str:
        """平台类型（aiocqhttp / qq_official / ...），取自 meta.name。"""
        if platform is None:
            return ""
        try:
            meta = platform.meta()
        except Exception:
            return ""
        return str(getattr(meta, "name", "") or "")

    def _find_aiocqhttp_client(self, session: str) -> Any:
        """找后台会话对应的 aiocqhttp bot 客户端。"""
        platform = self._platform_for_umo(session)
        if platform is None:
            platform_id = str(session or "").split(":", 1)[0]
            raise RuntimeError(f"platform_manager 里找不到平台实例：{platform_id or session}")
        get_client = getattr(platform, "get_client", None)
        client = get_client() if callable(get_client) else getattr(platform, "bot", None)
        if client is None:
            raise RuntimeError(f"平台没有可用的 OneBot 客户端：{session}")
        return client

    @staticmethod
    async def _call_onebot_message(
        bot: Any,
        *,
        is_group: bool,
        target_id: int,
        source: str,
        self_id: Any = None,
    ) -> None:
        """直接通过 OneBot API 发送 record，绕过 AstrBot 的路径转换。"""
        action = "send_group_msg" if is_group else "send_private_msg"
        params: dict[str, Any] = {
            "group_id" if is_group else "user_id": target_id,
            "message": [{"type": "record", "data": {"file": source}}],
        }
        if self_id not in (None, ""):
            params["self_id"] = self_id
        method = getattr(bot, action, None)
        if callable(method):
            result = await method(**params)
        else:
            call_action = getattr(bot, "call_action", None)
            if not callable(call_action):
                raise RuntimeError("aiocqhttp 客户端不支持 OneBot 消息发送接口。")
            result = await call_action(action, **params)
        # aiocqhttp 的 api_impl 对 status=failed 已经抛 ActionFailed，这里再兜一层：
        # 不同 OneBot 实现/封装可能只回 dict 而不抛，不能把 failed 当成功。
        if isinstance(result, dict):
            status = str(result.get("status", "") or "").lower()
            retcode = result.get("retcode")
            if status == "failed" or (retcode not in (None, 0)):
                raise RuntimeError(
                    f"OneBot {action} 返回失败：status={status or '?'} "
                    f"retcode={retcode!r} message={result.get('message') or result.get('wording') or ''}"
                )

    async def _send_shared_path_audio(
        self,
        *,
        source: str,
        event: Any = None,
        session: str = "",
    ) -> None:
        """通过 OneBot 客户端发送任意 audio source（共享路径、base64:// 等）。"""
        if event is not None:
            bot = getattr(event, "bot", None)
            if bot is None:
                raise RuntimeError("当前事件没有可用的 aiocqhttp 底层客户端。")
            get_group_id = getattr(event, "get_group_id", None)
            group_id = str(get_group_id() or "") if callable(get_group_id) else ""
            get_sender_id = getattr(event, "get_sender_id", None)
            sender_id = str(get_sender_id() or "") if callable(get_sender_id) else ""
            raw_message = getattr(getattr(event, "message_obj", None), "raw_message", None)
            self_id = raw_message.get("self_id") if isinstance(raw_message, dict) else None
            if group_id.isdigit():
                await self._call_onebot_message(
                    bot, is_group=True, target_id=int(group_id), source=source, self_id=self_id
                )
                return
            if sender_id.isdigit():
                await self._call_onebot_message(
                    bot, is_group=False, target_id=int(sender_id), source=source, self_id=self_id
                )
                return
            raise RuntimeError("当前事件缺少有效的群号或用户号。")

        is_group, target_id = self._parse_aiocqhttp_session(session)
        bot = self._find_aiocqhttp_client(session)
        await self._call_onebot_message(bot, is_group=is_group, target_id=target_id, source=source)

    def _ensure_shared_path_platform(self, umo: str) -> None:
        """shared_path 仅 aiocqhttp 可消费；其他平台提前报错并给出替代方案。"""
        session = str(umo or "")
        if not session:
            return
        platform = self._platform_for_umo(session)
        if platform is None:
            # 定位不到平台时不能放行：否则会在发送阶段才炸，原因更远。
            raise RuntimeError(
                f"shared_path 模式仅支持 aiocqhttp 平台，但定位不到 umo {session} "
                "对应的平台实例；请改用 audio_transport=base64 或 path。"
            )
        platform_type = self._platform_type(platform)
        if platform_type != "aiocqhttp":
            raise RuntimeError(
                f"shared_path 模式仅支持 aiocqhttp 平台，当前平台类型为 {platform_type}；"
                "请改用 audio_transport=base64 或 path。"
            )

    def _audio_component(self, audio_path: pathlib.Path, umo: str = ""):
        if self.plugin_config.audio_transport == "shared_path":
            self._ensure_shared_path_platform(umo)
        if Record is not None:
            try:
                return Record(file=self._audio_source(audio_path))
            except Exception as exc:
                if self.plugin_config.audio_transport == "base64":
                    # base64 是明确选择的传输方式，构建失败要暴露而不是悄悄回退
                    raise
                self.logger.warning(
                    "[voice-hub] failed to build Record payload, fallback to file: %s", exc
                )
        if self.plugin_config.file_fallback_enabled:
            return File(name=audio_path.name, file=str(audio_path))
        return None

    @staticmethod
    def _is_plain_component(component: Any) -> bool:
        if Plain is not None and isinstance(component, Plain):
            return True
        return component.__class__.__name__ == "Plain"

    @staticmethod
    def _is_audio_component(component: Any) -> bool:
        """识别结果链中已经交付的音频，避免重复 TTS。

        ``File`` 可能代表图片、文档或其他附件，不能因为它携带文件路径就
        当成语音。优先使用 AstrBot 的 ``Record`` 类型；在不同版本没有导出
        该类型时，仅接受明确命名为 ``Record``/``Audio`` 的组件类。
        """
        if component is None:
            return False
        if isinstance(Record, type) and Record is not object:
            try:
                if isinstance(component, Record):
                    return True
            except TypeError:
                pass
        return component.__class__.__name__.casefold() in {"record", "audio"}

    @classmethod
    def _has_external_audio(cls, result: Any) -> bool:
        chain = getattr(result, "chain", None)
        return bool(
            isinstance(chain, (list, tuple))
            and any(cls._is_audio_component(component) for component in chain)
        )

    def _inject_tts_judge_prompt(self, request: Any) -> None:
        """向 LLM 请求注入朗读意愿判断指令。

        优先追加到 extra_user_content_parts（不破坏 prompt 缓存），
        回退到 system_prompt 拼接。
        """
        prompt = self._TTS_JUDGE_PROMPT
        expression_note = self._fishaudio_expression_note()
        if expression_note:
            # fishaudio 后端：告诉主模型控制词语法，让它能直接写出细粒度情绪
            prompt = f"{prompt}\n\n{expression_note}"
        injected = False
        extra = getattr(request, "extra_user_content_parts", None)
        if extra is not None and TextPart is not None:
            try:
                extra.append(TextPart(text=prompt))
                injected = True
            except Exception as exc:
                self.logger.debug("[voice-hub] TextPart inject failed: %s", exc)
        if not injected:
            current = getattr(request, "system_prompt", "") or ""
            try:
                request.system_prompt = (
                    (current + "\n\n" + prompt) if current else prompt
                )
            except Exception as exc:
                self.logger.debug("[voice-hub] system_prompt inject failed: %s", exc)

    def _strip_tts_judge_marker(self, result: Any) -> str | None:
        """从结果链开头剥离 <TTS:yes/no> 标记。

        返回 'yes'/'no' 表示命中并已剥离；None 表示首个 Plain 组件无标记
        （LLM 未遵循指令，调用方应退回概率逻辑）。
        """
        chain = getattr(result, "chain", None)
        if not chain:
            return None
        for idx, comp in enumerate(chain):
            if not self._is_plain_component(comp):
                continue
            text = getattr(comp, "text", "") or ""
            match = self._TTS_JUDGE_MARKER_RE.match(text)
            if not match:
                return None
            decision = match.group(1).lower()
            new_text = text[match.end() :]
            # 优先原地更新 text 属性（兼容真实 Plain 与动态类实例）
            try:
                comp.text = new_text
            except Exception:
                # 原地更新失败（如 slots 限制）则重建 Plain 组件
                rebuilt = False
                if Plain is not None:
                    try:
                        chain[idx] = Plain(text=new_text)
                        rebuilt = True
                    except Exception:
                        pass
                if not rebuilt:
                    self.logger.debug("[voice-hub] failed to strip TTS judge marker")
            return decision
        return None

    def _silk_skip_reason(self, umo: str) -> str:
        """说明为什么不能走 silk 直发；空字符串表示可以走。"""
        session = str(umo or "")
        if not session:
            return "事件缺少统一消息来源"
        try:
            self._parse_aiocqhttp_session(session)
        except Exception as exc:
            return f"会话无法解析（{exc}）"
        if not silk_available():
            return "缺少 pysilk 或 ffmpeg"
        platform = self._platform_for_umo(session)
        if platform is None:
            return "platform_manager 里找不到该会话对应的平台"
        platform_type = self._platform_type(platform)
        if platform_type != "aiocqhttp":
            return f"平台类型 {platform_type or '未知'} 不是 aiocqhttp"
        get_client = getattr(platform, "get_client", None)
        if not callable(get_client) and getattr(platform, "bot", None) is None:
            return "平台没有可用的 OneBot 客户端"
        return ""

    def _can_send_silk(self, umo: str) -> bool:
        """silk 直发只对 aiocqhttp 有意义，其他平台仍走 Record 组件。"""
        return not self._silk_skip_reason(umo)

    async def _send_silk_audio(
        self,
        event: AstrMessageEvent,
        audio_path: pathlib.Path,
        umo: str = "",
    ) -> None:
        """自行编码 silk 后直接走 OneBot API 发送。

        NapCat 的 wav->silk 转换依赖 ``ffmpeg -f ntsilk_s16le``，而常见
        Ubuntu ffmpeg 没有这个 muxer，转换必然失败。这里改成插件自己
        产出 silk，NapCat 看到 ``#!SILK`` 就直接发，不再尝试转换。

        注意走的是底层 OneBot 接口，绕开了 AstrBot 的 Record 组件——因为
        ``Record.convert_to_base64()`` 会把 silk 又转回 wav。

        目标会话一律从 umo 解析、客户端优先取 ``event.bot``，取不到再从
        platform_manager 里找。早期版本只认 ``event.bot``，一旦它为 None
        就静默退回 Record，等于修复完全没生效，所以这里不再依赖它。
        """
        session = umo or str(getattr(event, "unified_msg_origin", "") or "")
        is_group, target_id = self._parse_aiocqhttp_session(session)
        silk_bytes = await asyncio.to_thread(wav_to_silk, audio_path)
        limit = max(1, int(self.plugin_config.base64_max_mb)) * 1024 * 1024
        if len(silk_bytes) > limit:
            raise RuntimeError(
                f"silk 体积 {len(silk_bytes)} 字节超过 base64 上限 {limit} 字节"
            )
        source = "base64://" + base64.b64encode(silk_bytes).decode("ascii")
        bot = getattr(event, "bot", None)
        if bot is None:
            bot = self._find_aiocqhttp_client(session)
        raw_message = getattr(getattr(event, "message_obj", None), "raw_message", None)
        self_id = raw_message.get("self_id") if isinstance(raw_message, dict) else None
        await self._call_onebot_message(
            bot,
            is_group=is_group,
            target_id=target_id,
            source=source,
            self_id=self_id,
        )
        self.logger.info(
            "[voice-hub] sent %s as silk (%d bytes)", audio_path.name, len(silk_bytes)
        )

    async def _send_audio_result(
        self, event: AstrMessageEvent, audio_path: pathlib.Path
    ) -> None:
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        # 发送前统一回填 WAV 长度字段：流式合成留下的占位值会让接收端
        # 以为音频有十几小时，转码阶段就可能整条拒发。
        try:
            repair_streamed_wav_header(audio_path)
        except Exception as exc:
            self.logger.debug("[voice-hub] wav header repair skipped: %s", exc)
        silk_error: Exception | None = None
        if self.plugin_config.silk_direct_send:
            skip_reason = self._silk_skip_reason(umo)
            if skip_reason:
                # 静默退回是上一次修复失效的原因，这里必须留下痕迹。
                if not getattr(self, "_silk_skip_logged", False):
                    self._silk_skip_logged = True
                    self.logger.warning(
                        "[voice-hub] silk 直发不可用（%s），本次按原方式发送。",
                        skip_reason,
                    )
            else:
                try:
                    await self._send_silk_audio(event, audio_path, umo)
                    return
                except Exception as exc:
                    silk_error = exc
                    self.logger.warning(
                        "[voice-hub] silk direct send failed, falling back: %s", exc
                    )
        if self.plugin_config.audio_transport == "shared_path":
            # 放在 silk 之后：silk 走 base64 直传，不需要共享目录；
            # 早期把它排在前面会直接 return，使 silk 永远轮不到。
            self._ensure_shared_path_platform(umo)
            source = self._audio_source(audio_path)
            await self._send_shared_path_audio(source=source, event=event)
            return
        record_error: Exception | None = None
        if Record is not None:
            try:
                await event.send(
                    event.chain_result([Record(file=self._audio_source(audio_path))])
                )
                return
            except Exception as exc:
                record_error = exc
                if self.plugin_config.audio_transport == "base64":
                    raise
                self.logger.warning(
                    "[voice-hub] Record send failed, fallback to file: %s", exc
                )
        if not self.plugin_config.file_fallback_enabled:
            # 上游 5d624b17：回退关闭时不能静默跳过，否则调用方会拿到
            # "已发送"的假确认，用户实际一条语音都没收到。
            # 必须带上 Record 阶段的原始异常，否则真实失败原因永久丢失，
            # 只剩一句"未能发送"无从排查。
            detail = (
                f" Record 阶段错误：{type(record_error).__name__}: {record_error}"
                if record_error is not None
                else " Record 组件不可用。"
            )
            if silk_error is not None:
                detail += f" silk 直发错误：{type(silk_error).__name__}: {silk_error}"
            raise RuntimeError(
                f"语音未能发送（文件 {audio_path.name}），"
                f"且 file_fallback_enabled 已禁用文件回退。{detail}"
            ) from record_error
        await event.send(
            event.chain_result([File(name=audio_path.name, file=str(audio_path))])
        )

    # 言在 priority=600 先发布交付计划，本插件在 400 消费；没有言时独立降级。
    @filter.on_decorating_result(priority=400)
    async def auto_tts_reply(self, *args):
        # AstrBot 热重载时 functools.partial 可能套娃，额外实例参数被前置。
        # 真实 event 始终是 args 末尾参数。
        plugin = MimoTTSClonePlugin._current_instance or self
        if not isinstance(plugin, MimoTTSClonePlugin):
            return
        if not args:
            return
        event = args[-1]
        delivery_plan = plugin._delivery_plan(event)
        handoff = bool(delivery_plan.get("voice_requested"))
        request_context = ensure_context(event, PHASE_DECORATING_RESULT)
        try:
            get_result = getattr(event, "get_result", None)
            result = get_result() if callable(get_result) else None
            if plugin._clear_internal_tts_completion(event, result):
                plugin.logger.info(
                    "[voice-hub] suppressed internal tts completion placeholder"
                )
                return
            is_stopped = getattr(event, "is_stopped", None)
            if callable(is_stopped) and is_stopped():
                plugin.logger.info("[voice-hub] auto tts skipped: event stopped upstream")
                return
            decision = plugin.plan_voice_delivery(event, result)
            if not decision.get("requested"):
                plugin.logger.info(
                    "[voice-hub] auto tts skipped: %s", decision.get("reason")
                )
                return
            if result is None:
                return
            raw_segments = delivery_plan.get("segments") if handoff else None
            if not isinstance(raw_segments, list) or not raw_segments:
                raw_segments = [result.get_plain_text()]
            texts: list[str] = []
            for raw_text in raw_segments:
                raw_text = str(raw_text or "")
                if plugin.plugin_config.replace_url_in_tts and contains_url(raw_text):
                    raw_text = replace_urls_for_tts(raw_text)
                cleaned = clean_tts_text(raw_text, preserve_newlines=True)
                if cleaned:
                    texts.append(cleaned)
            if not texts:
                plugin.logger.info("[voice-hub] auto tts skipped: empty plain text")
                return

            outputs: list[pathlib.Path] = []
            for text in texts:
                if plugin._delivery_cancelled(delivery_plan):
                    add_reason(
                        request_context,
                        OWNER_VOICE_HUB,
                        "VOICE_DELIVERY_CANCELLED",
                    )
                    return
                generated = await plugin.synthesize_text(
                    text,
                    user_id=str(event.get_sender_id() or "").strip(),
                    group_id=plugin._conversation_id(event),
                )
                outputs.extend(generated)
                if plugin._delivery_cancelled(delivery_plan):
                    add_reason(
                        request_context,
                        OWNER_VOICE_HUB,
                        "VOICE_DELIVERY_CANCELLED",
                    )
                    plugin._remove_cancelled_outputs(outputs)
                    return

            umo = str(getattr(event, "unified_msg_origin", "") or "")
            audio_components = [
                component
                for component in (plugin._audio_component(output, umo) for output in outputs)
                if component is not None
            ]
            if not audio_components:
                return
            if plugin.plugin_config.reply_mode == "audio_only":
                result.chain = [
                    comp for comp in result.chain if not plugin._is_plain_component(comp)
                ]
            result.chain.extend(audio_components)
            plugin.logger.info(
                "[voice-hub] auto tts generated: scope=%s matched=%s segments=%s outputs=%s",
                decision.get("scope"),
                clip_log_text(str(decision.get("matched_rule") or "none")),
                len(texts),
                len(outputs),
            )
        except Exception as exc:
            add_reason(
                request_context,
                OWNER_VOICE_HUB,
                "VOICE_DELIVERY_FAILED",
            )
            plugin.logger.warning("[voice-hub] auto tts failed: %s", exc)
        finally:
            if handoff:
                plugin._complete_delivery(delivery_plan)
                set_flag(
                    request_context,
                    OWNER_VOICE_HUB,
                    "delivery_completed",
                    True,
                )

    async def terminate(self):
        await self._stop_api_server()
        self._cleanup_plugin_handlers()
        diagnostic_event("plugin.terminated", "语音插件已卸载")

    def _ensure_api_server(self) -> None:
        """根据配置启动或停止外部 API 服务。

        只在事件循环实际运行时变更监听状态；异步钩子会作为启动 fallback。
        """
        server = MimoTTSClonePlugin._api_server
        enabled = self.plugin_config.api_server_enabled
        token = self.plugin_config.api_server_token
        if not enabled or not token:
            if server is not None and server.running:
                try:
                    loop = asyncio.get_running_loop()
                except RuntimeError:
                    return
                MimoTTSClonePlugin._api_server = None
                loop.create_task(server.stop())
            else:
                MimoTTSClonePlugin._api_server = None
            if enabled and not token:
                self.logger.warning(
                    "[voice-hub] api server not started: api_server_token is required"
                )
            return

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        # 已在运行且安全相关配置未变则不重启
        if (
            server is not None
            and server.running
            and server.host == self.plugin_config.api_server_host
            and server.port == self.plugin_config.api_server_port
            and server.api_token == token
            and server.rate_limit_per_minute
            == self.plugin_config.api_server_rate_limit_per_minute
            and server.max_input_chars
            == self.plugin_config.api_server_max_input_chars
        ):
            server.plugin = self
            return

        new_server = MimoTTSApiServer(
            self,
            host=self.plugin_config.api_server_host,
            port=self.plugin_config.api_server_port,
            api_token=token,
            rate_limit_per_minute=self.plugin_config.api_server_rate_limit_per_minute,
            max_input_chars=self.plugin_config.api_server_max_input_chars,
            logger=self.logger,
        )
        MimoTTSClonePlugin._api_server = new_server
        loop.create_task(self._replace_api_server(server, new_server))

    async def _replace_api_server(
        self,
        old_server: MimoTTSApiServer | None,
        new_server: MimoTTSApiServer,
    ) -> None:
        """串行替换监听实例，并忽略快速配置变更留下的过期启动任务。"""
        if old_server is not None and old_server.running:
            await old_server.stop()
        if MimoTTSClonePlugin._api_server is not new_server:
            return
        await new_server.start()

    async def _stop_api_server(self) -> None:
        server = MimoTTSClonePlugin._api_server
        MimoTTSClonePlugin._api_server = None
        if server is not None and server.running:
            try:
                await server.stop()
                self.logger.info("[voice-hub] api server stopped")
            except Exception as exc:
                self.logger.warning("[voice-hub] api server stop failed: %s", exc)

    def _unwrap_stale_partials(self) -> None:
        """在 __init__ 中调用：尝试将 registry 中本插件的 handler 重置为原始未绑定函数。

        AstrBot 加载流程：import 模块(装饰器注册) → 实例化(__init__) → 应用 partial 绑定。
        如果热重载时旧 handler 已被 partial 套娃，在 __init__ 中重置为原始函数，
        之后 AstrBot 只会应用一层 partial，避免套娃。

        所有操作 best-effort，失败时静默跳过。
        """
        try:
            self._unwrap_registry_handlers()
            self._unwrap_func_tool_handlers()
        except Exception as exc:
            self.logger.debug("[voice-hub] _unwrap_stale_partials skipped: %s", exc)

    def _unwrap_registry_handlers(self) -> None:
        registry = None
        for module_path in (
            "astrbot.core.star.star_handlers_registry",
            "astrbot.core.star",
        ):
            try:
                mod = __import__(module_path, fromlist=["star_handlers_registry"])
                registry = getattr(mod, "star_handlers_registry", None)
                if registry is not None:
                    break
            except Exception:
                continue

        if registry is None:
            return

        handlers = getattr(registry, "handlers", None)
        if not isinstance(handlers, list):
            return

        unwrapped = 0
        for handler in handlers:
            full_name = str(getattr(handler, "full_name", "") or "")
            if not any(ident in full_name for ident in self._PLUGIN_IDENTIFIERS):
                continue
            original = getattr(handler, "handler", None)
            while isinstance(original, functools.partial):
                original = original.func
            if original is not getattr(handler, "handler", None):
                try:
                    handler.handler = original
                    unwrapped += 1
                except Exception:
                    pass

        if unwrapped:
            self.logger.info(
                "[voice-hub] unwrapped %d stale partial(s) from registry handlers",
                unwrapped,
            )

    def _unwrap_func_tool_handlers(self) -> None:
        func_tool_manager = getattr(
            self.context, "_func_tool_manager", None
        ) or getattr(self.context, "func_tool_manager", None)
        if func_tool_manager is None:
            return

        tools = getattr(func_tool_manager, "tools", None)
        if not isinstance(tools, list):
            return

        unwrapped = 0
        for tool in tools:
            if getattr(tool, "name", "") != self.TTS_TOOL_NAME:
                continue
            original = getattr(tool, "handler", None)
            while isinstance(original, functools.partial):
                original = original.func
            if original is not getattr(tool, "handler", None):
                try:
                    tool.handler = original
                    unwrapped += 1
                except Exception:
                    pass

        if unwrapped:
            self.logger.info(
                "[voice-hub] unwrapped %d stale partial(s) from func_tool_manager",
                unwrapped,
            )

    _PLUGIN_IDENTIFIERS = (
        "astrbot_plugin_voice_hub",
        "MimoTTSClonePlugin",
    )

    def _cleanup_plugin_handlers(self) -> None:
        """Best-effort 清理本插件在 registry 中的旧 handler 和 LLM 工具绑定。

        AstrBot 热重载时，star_handlers_registry 可能复用旧 metadata，
        导致 functools.partial 套娃（partial(partial(func, old), new)），
        引发 ``TypeError: takes N positional arguments but N+1 were given``，
        或 LLM 工具的旧实例引用失效导致 ``self=None``。

        在 terminate() 中主动移除本插件相关条目，让框架 reload 时
        重新创建干净的 metadata，避免重复 partial 绑定。
        所有操作均包裹在 try/except 中，失败时静默跳过，不影响正常卸载。
        """
        self._cleanup_star_handlers_registry()
        self._cleanup_llm_tools()

    def _cleanup_star_handlers_registry(self) -> None:
        try:
            from astrbot.core.star.star_handlers_registry import (
                star_handlers_registry,
            )
        except Exception:
            try:
                from astrbot.core.star import star_handlers_registry  # type: ignore[import-not-found]
            except Exception:
                self.logger.debug(
                    "[voice-hub] star_handlers_registry not importable, skip cleanup"
                )
                return

        handlers = getattr(star_handlers_registry, "handlers", None)
        if not isinstance(handlers, list):
            self.logger.debug(
                "[voice-hub] star_handlers_registry.handlers is not a list, skip cleanup"
            )
            return

        def _is_our_handler(handler: Any) -> bool:
            full_name = str(getattr(handler, "full_name", "") or "")
            if not full_name:
                return False
            return any(ident in full_name for ident in self._PLUGIN_IDENTIFIERS)

        stale = [h for h in handlers if _is_our_handler(h)]
        if not stale:
            return

        try:
            star_handlers_registry.handlers = [
                h for h in handlers if not _is_our_handler(h)
            ]
            self.logger.info(
                "[voice-hub] cleanup: removed %d stale handler(s) from registry",
                len(stale),
            )
        except Exception as exc:
            self.logger.debug("[voice-hub] failed to reassign handlers list: %s", exc)

    def _cleanup_llm_tools(self) -> None:
        # The old name is removed as stale runtime state after upgrading from 0.8.2;
        # it is not registered as a compatibility alias.
        tool_names = {self.TTS_TOOL_NAME, "mimo_tts_speak"}

        for method_name in (
            "remove_llm_tool",
            "remove_llm_tools",
            "unregister_llm_tool",
        ):
            method = getattr(self.context, method_name, None)
            if not callable(method):
                continue
            try:
                for name in tool_names:
                    method(name)
                self.logger.info(
                    "[voice-hub] cleanup: removed LLM tools via %s", method_name
                )
                return
            except Exception as exc:
                self.logger.debug("[voice-hub] %s failed: %s", method_name, exc)

        try:
            func_tool_manager = getattr(
                self.context, "_func_tool_manager", None
            ) or getattr(self.context, "func_tool_manager", None)
            if func_tool_manager is None:
                return
            tools = getattr(func_tool_manager, "tools", None)
            if not isinstance(tools, list):
                return
            before = len(tools)
            func_tool_manager.tools = [
                t for t in tools if getattr(t, "name", "") not in tool_names
            ]
            after = len(func_tool_manager.tools)
            if before != after:
                self.logger.info(
                    "[voice-hub] cleanup: removed %d stale LLM tool(s) from func_tool_manager",
                    before - after,
                )
        except Exception as exc:
            self.logger.debug("[voice-hub] func_tool_manager cleanup skipped: %s", exc)
