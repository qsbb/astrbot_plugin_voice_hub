'use strict';

const notify = (message, type = "ok") => {
  const mapped = (type === "error" || type === "err") ? "error" : "info";
  if (window.SeriesUI?.toast) {
    window.SeriesUI.toast(message, mapped);
    return;
  }
  const fallback = document.querySelector("[data-toast-fallback]");
  if (fallback) {
    fallback.textContent = String(message || "");
    fallback.hidden = false;
  } else {
    console.error(message);
  }
};

const $ = id => document.getElementById(id);
const FISHAUDIO_DEFAULT_OPTION = '__fishaudio_default__';
const BRIDGE_UNAVAILABLE_MESSAGE = '请在 AstrBot 插件管理页中打开本页面。普通浏览器预览只能查看 UI，不能上传、保存或试听。';
let bridge = null;

function fallbackBridge() {
  return {
    ready: async () => ({}),
    apiGet: async () => ({ success: false, error: BRIDGE_UNAVAILABLE_MESSAGE }),
    apiPost: async () => ({ success: false, error: BRIDGE_UNAVAILABLE_MESSAGE }),
    upload: async () => ({ success: false, error: BRIDGE_UNAVAILABLE_MESSAGE }),
  };
}

function getAstrBotBridge() {
  return window.AstrBotPluginPage || null;
}

function isUsableBridge(candidate) {
  return Boolean(
    candidate &&
    typeof candidate.apiGet === 'function' &&
    typeof candidate.apiPost === 'function' &&
    typeof candidate.upload === 'function'
  );
}

async function waitForAstrBotBridge(timeoutMs = 2000, intervalMs = 50) {
  const startedAt = Date.now();
  return new Promise(resolve => {
    const tick = () => {
      const candidate = getAstrBotBridge();
      if (isUsableBridge(candidate)) {
        resolve(candidate);
        return;
      }
      if (Date.now() - startedAt >= timeoutMs) {
        resolve(null);
        return;
      }
      setTimeout(tick, intervalMs);
    };
    tick();
  });
}

async function resolveBridge() {
  return await waitForAstrBotBridge() || fallbackBridge();
}

async function waitForBridgeReady(candidate, timeoutMs = 3000) {
  let timer;
  try {
    await Promise.race([
      Promise.resolve(candidate.ready()),
      new Promise((_, reject) => {
        timer = setTimeout(() => reject(new Error('页面连接超时，请刷新后重试')), timeoutMs);
      }),
    ]);
  } finally {
    clearTimeout(timer);
  }
}

let state = {
  config: {},
  voices: [],
  defaults: {},
  emotions: ['happy', 'sad', 'angry', 'neutral'],
  providers: [],
  ttsProviders: [],
  readiness: {},
};
let lastUploadedVoiceId = '';
let configDirty = false;
const showUnsavedConfirm = window.SeriesUI.confirm;

function hasUnsavedChanges() {
  return configDirty;
}

async function confirmDiscardChanges() {
  if (!hasUnsavedChanges()) return true;
  return (await showUnsavedConfirm({
    title: "未保存的修改",
    message: "当前页面还有未保存的改动，离开将放弃这些改动。",
    confirmText: "放弃修改",
    cancelText: "继续编辑",
    danger: true,
  })) === true;
}

const EMOTION_LABELS = {
  happy: '开心',
  sad: '难过',
  angry: '生气',
  neutral: '平静',
};

function emotionLabel(emotion) {
  const key = String(emotion || '');
  return EMOTION_LABELS[key] || key || '未设置';
}



function extractErrorMessage(error, fallback = '操作失败') {
  const data = error && error.response && error.response.data;
  if (data && data.error) return data.error;
  if (data && data.message) return data.message;
  if (error && error.data && error.data.error) return error.data.error;
  return String((error && error.message) || error || fallback);
}

function setActionState(message, type = 'idle') {
  const el = $('save-state');
  el.textContent = message;
  el.className = `action-state ${type}`;
}

function markDirty() {
  configDirty = true;
  setActionState('有未保存更改', 'is-dirty');
}

function markClean() {
  configDirty = false;
  setActionState('配置已同步', 'is-clean');
}

function setPageLoading(loading) {
  const shell = document.querySelector('.studio-shell');
  if (!shell) return;
  if (loading) {
    shell.setAttribute('aria-busy', 'true');
    setActionState('正在读取配置…', 'is-loading');
    return;
  }
  shell.removeAttribute('aria-busy');
}

function setUploadHint(message, type = 'info') {
  const el = $('upload-hint');
  el.textContent = message;
  el.className = `field-hint ${type}`;
}

function setPreviewHint(message, type = 'info') {
  const el = $('preview-hint');
  el.textContent = message;
  el.className = `field-hint ${type}`;
}

function setBusy(button, busy, busyText = '处理中...') {
  if (!button) return;
  if (busy) {
    button.dataset.idleText = button.textContent;
    button.textContent = busyText;
    button.disabled = true;
    button.classList.add('is-busy');
    button.setAttribute('aria-busy', 'true');
    return;
  }
  button.textContent = button.dataset.idleText || button.textContent;
  button.disabled = false;
  button.classList.remove('is-busy');
  button.removeAttribute('aria-busy');
}

async function runAction(button, busyText, handler) {
  setBusy(button, true, busyText);
  try {
    await handler();
  } catch (error) {
    notify(extractErrorMessage(error), 'err');
  } finally {
    setBusy(button, false);
    updateActionAvailability();
  }
}

function escapeHtml(value) {
  return String(value || '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

function parseJsonResponse(value) {
  if (typeof value !== 'string') return value;
  try {
    return JSON.parse(value);
  } catch (error) {
    return value;
  }
}

function listValue(id) {
  return $(id).value
    .replace(/，/g, ',')
    .split(/[,\r\n]/)
    .map(item => item.trim())
    .filter((item, index, items) => item && items.indexOf(item) === index);
}

function configPayload() {
  return {
    api_key: $('api-key').value.trim(),
    base_url: $('base-url').value.trim(),
    model: $('model').value.trim(),
    default_context: $('default-context').value,
    max_text_chars: Number($('max-text-chars').value || 500),
    max_concurrency: Number($('max-concurrency').value || 1),
    max_voice_file_mb: Number($('max-voice-file-mb').value || 10),
    reply_mode: $('reply-mode').value,
    tts_trigger_mode: document.querySelector('input[name="tts-trigger-mode"]:checked')?.value || 'probability',
    tts_backend: document.querySelector('input[name="tts-backend"]:checked')?.value || 'mimo',
    astrbot_tts_provider_id: $('astrbot-tts-provider-id').value,
    fishaudio_api_key: $('fishaudio-api-key').value.trim(),
    fishaudio_api_base: $('fishaudio-api-base').value.trim(),
    fishaudio_reference_id: $('fishaudio-reference-id').value.trim(),
    fishaudio_character: $('fishaudio-character').value.trim(),
    fishaudio_model: $('fishaudio-model').value || 'auto',
    fishaudio_emotion_mode: $('fishaudio-emotion-mode').value || 'balanced',
    fishaudio_timeout_seconds: Number($('fishaudio-timeout-seconds').value || 120),
    fishaudio_proxy: $('fishaudio-proxy').value.trim(),
    audio_transport: $('audio-transport').value || 'path',
    shared_path_linux: $('shared-path-linux').value.trim(),
    shared_path_windows: $('shared-path-windows').value.trim(),
    base64_max_mb: Number($('base64-max-mb').value || 50),
    auto_tts_probability: Number($('auto-tts-probability').value || 0),
    llm_tts_judge_enabled: $('llm-tts-judge-enabled').checked,
    auto_tts_group_whitelist: listValue('auto-tts-group-whitelist'),
    auto_tts_group_blacklist: listValue('auto-tts-group-blacklist'),
    auto_tts_private_whitelist: listValue('auto-tts-private-whitelist'),
    auto_tts_private_blacklist: listValue('auto-tts-private-blacklist'),
    admin_users: listValue('admin-users'),
    file_fallback_enabled: $('file-fallback-enabled').checked,
    replace_url_in_tts: $('replace-url-in-tts').checked,
    api_server_enabled: $('api-server-enabled').checked,
    api_server_host: $('api-server-host').value.trim() || '127.0.0.1',
    api_server_port: Number($('api-server-port').value || 9960),
    api_server_token: $('api-server-token').value.trim(),
    api_server_rate_limit_per_minute: Number($('api-server-rate-limit').value || 30),
    api_server_max_input_chars: Number($('api-server-max-input-chars').value || 500),
    output_retention_days: Number($('output-retention-days').value || 0),
    output_max_files: Number($('output-max-files').value || 0),
    emotion_routing_enabled: $('emotion-routing-enabled').checked,
    ai_style_director_enabled: $('ai-style-director-enabled').checked,
    ai_style_director_provider_id: $('ai-style-director-provider-id').value.trim(),
    ai_style_director_prompt: $('ai-style-director-prompt').value,
    ai_style_director_mode: $('ai-style-director-mode').value,
    ai_style_director_max_chars: Number($('ai-style-director-max-chars').value || 120),
    ai_style_director_optimize_text: $('ai-style-director-optimize-text').checked,
    ai_style_director_fallback_to_emotion: $('ai-style-director-fallback').checked,
    ai_style_director_debug_log: $('ai-style-director-debug-log').checked,
    segment_enabled: $('segment-enabled').checked,
    segment_threshold_chars: Number($('segment-threshold-chars').value || 180),
    segment_max_segments: Number($('segment-max-segments').value || 6),
    segment_delay_per_audio_second_ms: Number($('segment-delay-per-audio-second-ms').value || 0),
    segment_delay_ms: Number($('segment-delay-ms').value || 0),
  };
}

function fillEmotionSelect(select, includeAuto = false) {
  select.innerHTML = '';
  if (includeAuto) {
    const auto = document.createElement('option');
    auto.value = '';
    auto.textContent = '自动';
    select.appendChild(auto);
  }
  state.emotions.forEach(emotion => {
    const option = document.createElement('option');
    option.value = emotion;
    option.textContent = emotionLabel(emotion);
    select.appendChild(option);
  });
}

function renderProviderSelect() {
  const select = $('ai-style-director-provider-select');
  const hint = $('ai-provider-hint');
  const current = $('ai-style-director-provider-id').value.trim();
  select.innerHTML = '<option value="">当前默认 LLM</option>';
  state.providers.forEach(provider => {
    const option = document.createElement('option');
    option.value = provider.id;
    option.textContent = provider.label || provider.name || provider.id;
    select.appendChild(option);
  });
  if (current && !state.providers.some(provider => provider.id === current)) {
    const custom = document.createElement('option');
    custom.value = current;
    custom.textContent = `手填：${current}`;
    select.appendChild(custom);
  }
  select.value = current;
  if (state.providers.length) {
    hint.textContent = `已读取到 ${state.providers.length} 个 AstrBot AI 服务商；留空则使用当前默认 LLM。`;
    hint.className = 'field-hint ok';
  } else {
    hint.textContent = '未读取到 AstrBot AI 服务商。可先确认 AstrBot 已启用聊天模型，或在右侧手填模型服务商标识。';
    hint.className = 'field-hint warn';
  }
}

function updateStatus() {
  const backend = document.querySelector('input[name="tts-backend"]:checked')?.value || state.config.tts_backend || 'mimo';
  const triggerMode = document.querySelector('input[name="tts-trigger-mode"]:checked')?.value || state.config.tts_trigger_mode || 'probability';
  $('emotion-status').textContent = triggerMode === 'llm_decides' ? 'LLM 决定' : '概率触发';
  $('segment-status').textContent = state.config.segment_enabled === false ? '仅结构' : '结构优先';
  $('overview-director-status').textContent = $('ai-style-director-enabled').checked ? '开启' : '关闭';
  $('overview-api-status').textContent = $('api-server-enabled').checked ? '开启' : '关闭';
  const enabledVoices = Array.isArray(state.voices)
    ? state.voices.filter(voice => voice.enabled !== false).length
    : 0;
  const providerCount = Array.isArray(state.ttsProviders) ? state.ttsProviders.length : 0;
  $('hero-voice-count').textContent = backend === 'astrbot'
    ? (providerCount ? `${providerCount} 个提供商` : '未配置')
    : (backend === 'fishaudio'
      ? (state.config.fishaudio_reference_id ? '已配置音色' : '未配置')
      : (enabledVoices ? `${enabledVoices} 个音色` : '未配置'));
  const backendLabels = {
    mimo: 'MiMo 语音合成（克隆音色）',
    astrbot: 'AstrBot 内置语音合成',
    fishaudio: 'FishAudio 语音合成',
  };
  $('backend-run-summary').textContent = backendLabels[backend] || backendLabels.mimo;
}

function renderReadiness() {
  const readiness = state.readiness || {};
  const backend = document.querySelector('input[name="tts-backend"]:checked')?.value || state.config.tts_backend || 'mimo';
  const selectedProvider = $('astrbot-tts-provider-id').value;
  const enabledVoices = state.voices.filter(voice => voice.enabled !== false).length;
  const hasPreviewText = Boolean($('preview-text').value.trim());
  const hasPreviewVoice = Boolean($('preview-voice').value);
  const previewReady = backend === 'fishaudio'
    ? Boolean(readiness.fishaudio_api_key && hasPreviewText && hasPreviewVoice)
    : Boolean(enabledVoices && hasPreviewText && hasPreviewVoice);
  const items = backend === 'astrbot' ? [
    {
      title: '当前后端',
      ok: true,
      detail: 'AstrBot 内置 TTS 已选中，MiMo 专属配置已收起。',
    },
    {
      title: 'TTS 提供商',
      ok: Boolean(selectedProvider || state.ttsProviders.length),
      warn: !selectedProvider && !state.ttsProviders.length,
      detail: selectedProvider
        ? `使用 ${selectedProvider}。`
        : (state.ttsProviders.length ? `使用 AstrBot 默认提供商；检测到 ${state.ttsProviders.length} 个可选项。` : '未读取到可选提供商，将尝试使用 AstrBot 默认 TTS。'),
    },
    {
      title: '交付策略',
      ok: true,
      detail: state.config.segment_enabled === false ? '保留显式段落；不执行长度兜底。' : '显式段落优先，超长单段按句界兜底。',
    },
  ] : backend === 'fishaudio' ? [
    {
      title: 'FishAudio 访问密钥',
      ok: readiness.fishaudio_api_key,
      detail: readiness.fishaudio_api_key ? '已保存，可请求 FishAudio。' : '未保存，试听与自动语音会失败。',
    },
    {
      title: '音色来源',
      ok: hasPreviewVoice,
      detail: '可选择参考模型、配置角色、本地参考音频或当前默认音色。',
    },
    {
      title: '试听',
      ok: previewReady,
      warn: !previewReady,
      detail: previewReady ? '已就绪，可以生成预览音频。' : previewDisabledReason(),
    },
  ] : [
    {
      title: 'MiMo 访问密钥',
      ok: readiness.api_key,
      detail: readiness.api_key ? '已保存，可请求 MiMo。' : '未保存，试听和自动语音会失败。',
    },
    {
      title: '音色库',
      ok: readiness.voices,
      detail: enabledVoices ? `${enabledVoices} 个可用音色。` : '先上传并启用至少一个授权音色。',
    },
    {
      title: 'AI 导演',
      ok: !state.config.ai_style_director_enabled || readiness.ai_director,
      warn: state.config.ai_style_director_enabled && !readiness.ai_director,
      detail: state.config.ai_style_director_enabled
        ? (readiness.ai_director ? '已启用，会生成隐藏风格和朗读文本。' : '已启用，但未识别到可用 AI 服务商。')
        : '未启用，使用情绪/音色风格。',
    },
    {
      title: '试听',
      ok: previewReady,
      warn: !previewReady,
      detail: previewReady ? '已就绪，可以生成预览音频。' : previewDisabledReason(),
    },
  ];

  $('readiness-list').innerHTML = items.map(item => `
    <article class="readiness-item ${item.ok ? 'is-ok' : item.warn ? 'is-warn' : ''}">
      <strong>${escapeHtml(item.title)}</strong>
      <span>${escapeHtml(item.detail)}</span>
    </article>
  `).join('');
  updateAccessCounts();
}

function updateAccessCounts() {
  const values = {
    "access-count-admin": listValue("admin-users").length,
    "access-count-group-allow": listValue("auto-tts-group-whitelist").length,
    "access-count-group-deny": listValue("auto-tts-group-blacklist").length,
    "access-count-private-allow": listValue("auto-tts-private-whitelist").length,
    "access-count-private-deny": listValue("auto-tts-private-blacklist").length,
  };
  Object.entries(values).forEach(([id, value]) => {
    const node = $(id);
    if (node) node.textContent = String(value);
  });
}

function previewDisabledReason() {
  const backend = currentTtsBackend();
  if (backend === 'fishaudio') {
    if (!state.readiness?.fishaudio_api_key) return '请先保存 FishAudio API Key。';
    if (!$('preview-voice').value) return '请选择一个试听音色。';
    if (!$('preview-text').value.trim()) return '请输入试听文本。';
    return '准备中，请稍候。';
  }
  if (!state.voices.some(voice => voice.enabled !== false)) return '需要先上传并启用音色。';
  if (!$('preview-voice').value) return '请选择一个试听音色。';
  if (!$('preview-text').value.trim()) return '请输入试听文本。';
  return '准备中，请稍候。';
}

function updateActionAvailability() {
  const uploadFile = $('voice-file').files[0];
  const hasName = Boolean($('voice-name').value.trim());
  const hasConsent = $('voice-consent').checked;
  $('upload-voice').disabled = !(uploadFile && hasName && hasConsent);

  if (!uploadFile) {
    setUploadHint('先选择一段已授权的 mp3 / wav 参考音频。');
  } else if (!hasName) {
    setUploadHint(`已选择 ${uploadFile.name}，请填写音色名称，方便后续在指令和情绪路由里识别。`, 'warn');
  } else if (!hasConsent) {
    setUploadHint(`已选择 ${uploadFile.name}，请确认已获得声音使用授权后再上传。`, 'warn');
  } else {
    const sizeMb = (uploadFile.size / 1024 / 1024).toFixed(2);
    setUploadHint(`准备就绪：${uploadFile.name}，${sizeMb}MB。上传后会自动加入音色库并选中用于试听。`, 'ok');
  }

  const canPreview = Boolean(
    (currentTtsBackend() === 'fishaudio'
      ? state.readiness?.fishaudio_api_key
      : state.voices.some(voice => voice.enabled !== false)) &&
    $('preview-text').value.trim() &&
    $('preview-voice').value
  );
  $('preview-btn').disabled = !canPreview;
  setPreviewHint(
    canPreview
      ? '试听已就绪；开启 AI 导演时，这次试听也会走隐藏导演链路。'
      : previewDisabledReason(),
    canPreview ? 'ok' : 'warn'
  );
}

function updateTriggerModeUI() {
  const selected = document.querySelector('input[name="tts-trigger-mode"]:checked')?.value || 'probability';
  const probabilityMode = selected === 'probability';
  $('auto-tts-probability').disabled = !probabilityMode;
  $('probability-settings').hidden = !probabilityMode;
  $('auto-tts-probability-field').classList.toggle('is-disabled', !probabilityMode);
  $('llm-tts-judge-enabled').disabled = !probabilityMode;
  $('llm-tts-judge-field').classList.toggle('is-disabled', !probabilityMode);
}

function updateSegmentUI() {
  const enabled = $('segment-enabled')?.checked === true;
  const thresholdField = $('segment-threshold-field');
  if (thresholdField) thresholdField.hidden = !enabled;
}

function currentTtsBackend() {
  return document.querySelector('input[name="tts-backend"]:checked')?.value || state.config.tts_backend || 'mimo';
}

function currentVoiceTask() {
  return document.querySelector('[data-voice-tab].active')?.dataset.voiceTab || 'overview';
}

function applyPanelVisibility() {
  const task = currentVoiceTask();
  const backend = currentTtsBackend();
  document.querySelectorAll('[data-voice-panel]').forEach(panel => {
    const inTask = panel.dataset.voicePanel === task;
    const scopes = (panel.dataset.backendScope || 'shared').split(/\s+/).filter(Boolean);
    const inBackend = scopes.includes('shared') || scopes.includes(backend);
    panel.hidden = !(inTask && inBackend);
  });
}

function updateTtsBackendUI() {
  const backend = currentTtsBackend();
  document.querySelectorAll('[data-backend-scope]').forEach(element => {
    if (element.dataset.voicePanel) return; // 任务 tab 与后端 scope 的组合显隐交给 applyPanelVisibility
    const scopes = element.dataset.backendScope.split(/\s+/);
    element.hidden = !scopes.includes('shared') && !scopes.includes(backend);
  });
  applyPanelVisibility();
  const diagnoseLabels = {
    mimo: '诊断 MiMo 后端',
    astrbot: '诊断 AstrBot 后端',
    fishaudio: '诊断 FishAudio 后端',
  };
  $('test-connection').textContent = diagnoseLabels[backend] || diagnoseLabels.mimo;
  const mobileDiagnose = $('mobile-test-connection');
  if (mobileDiagnose) mobileDiagnose.textContent = $('test-connection').textContent;
  const testHints = {
    mimo: '诊断会检查 MiMo Key、模型、音色和网络，并在完成后清理测试文件。',
    astrbot: '诊断会调用当前 AstrBot TTS 提供商生成短音频，并在完成后清理测试文件。',
    fishaudio: '诊断会调用 FishAudio 接口生成短音频，并在完成后清理测试文件。',
  };
  $('test-hint').textContent = testHints[backend] || testHints.mimo;
  $('test-hint').className = 'field-hint status-hint';
  const activeNotes = {
    mimo: '当前只显示 MiMo 的专属设置；AstrBot 提供商设置已收起。',
    astrbot: '当前只显示 AstrBot 内置 TTS 的专属设置；MiMo 的 Key、音色和导演设置已收起。',
    fishaudio: '当前只显示 FishAudio 的专属设置；MiMo 的 Key、音色和导演设置已收起。',
  };
  $('backend-active-note').textContent = activeNotes[backend] || activeNotes.mimo;
}

function updateApiServerUI() {
  const enabled = $('api-server-enabled').checked;
  $('api-server-settings').hidden = !enabled;
  $('api-server-state-hint').textContent = enabled
    ? '外部接口已开启；保存后请用下方地址和令牌访问。'
    : '外部接口未开启；连接设置已收起。';
  updateApiServerUrl();
}

function updateAiDirectorUI() {
  const enabled = $('ai-style-director-enabled').checked;
  $('ai-style-director-settings').hidden = !enabled;
  $('ai-director-state-hint').textContent = enabled
    ? 'AI 调整已开启；下面可以选择模型和调整方式。'
    : 'AI 调整未开启；语音会使用情绪和音色自带的风格。';
}

async function migrateOldPlugin() {
  let res;
  try {
    res = await bridge.apiPost('migrate_old_plugin', {});
  } catch (error) {
    throw new Error(extractErrorMessage(error, '迁移失败'));
  }
  if (!res.success) {
    throw new Error(res.error || '迁移失败');
  }
  // 迁移成功后刷新页面状态
  await refresh();
  const detail = res.errors && res.errors.length
    ? `（部分错误：${res.errors.join('; ')}）`
    : '';
  notify(`迁移成功：${res.message || '已完成'}${detail}`);
}

function renderTtsProviders(selectedId) {
  const select = $('astrbot-tts-provider-id');
  select.innerHTML = '<option value="">使用 AstrBot 默认</option>';
  for (const provider of state.ttsProviders) {
    const option = document.createElement('option');
    option.value = provider.id;
    option.textContent = `${provider.id || provider.type} (${provider.type})`;
    if (provider.id === selectedId) option.selected = true;
    select.appendChild(option);
  }
}

function updateApiServerUrl() {
  const urlField = $('api-server-url');
  if (!urlField) return;
  const enabled = $('api-server-enabled').checked;
  if (!enabled) {
    urlField.value = '';
    return;
  }
  const port = $('api-server-port').value || '9960';
  const host = $('api-server-host').value.trim();
  const displayHost = (!host || host === '0.0.0.0' || host === '::')
    ? (location.hostname || '127.0.0.1')
    : host;
  urlField.value = `http://${displayHost}:${port}/v1`;
}

async function copyApiServerUrl() {
  const urlField = $('api-server-url');
  const url = urlField.value;
  if (!url) {
    notify('请先开启外部 TTS API 开关', 'warn');
    return;
  }
  try {
    await navigator.clipboard.writeText(url);
    notify('API 链接已复制');
  } catch (error) {
    urlField.select();
    try {
      document.execCommand('copy');
      notify('API 链接已复制');
    } catch (fallbackError) {
      notify('复制失败，请手动选中地址复制', 'err');
    }
  }
}

function applyState(payload) {
  state.config = payload.config || {};
  state.voices = payload.voices || [];
  state.defaults = payload.defaults || {};
  state.emotions = payload.emotions || state.emotions;
  state.readiness = payload.readiness || {};

  $('api-key').value = '';
  $('api-key').placeholder = state.readiness.api_key ? '已配置，留空保持不变' : '填入 MiMo API Key';
  $('base-url').value = state.config.base_url || 'https://api.xiaomimimo.com/v1';
  $('model').value = state.config.model || 'mimo-v2.5-tts-voiceclone';
  $('default-context').value = state.config.default_context || '';
  $('max-text-chars').value = state.config.max_text_chars || 500;
  $('max-concurrency').value = state.config.max_concurrency || 1;
  $('max-voice-file-mb').value = state.config.max_voice_file_mb || 10;
  $('reply-mode').value = state.config.reply_mode || 'audio_only';
  const triggerMode = ['probability', 'llm_decides'].includes(state.config.tts_trigger_mode)
    ? state.config.tts_trigger_mode
    : 'probability';
  document.querySelector(`input[name="tts-trigger-mode"][value="${triggerMode}"]`).checked = true;
  $('auto-tts-probability').value = state.config.auto_tts_probability ?? 0;
  $('llm-tts-judge-enabled').checked = state.config.llm_tts_judge_enabled === true;
  updateTriggerModeUI();
  // TTS backend 选择与提供商列表
  const ttsBackend = ['mimo', 'astrbot', 'fishaudio'].includes(state.config.tts_backend)
    ? state.config.tts_backend
    : 'mimo';
  document.querySelector(`input[name="tts-backend"][value="${ttsBackend}"]`).checked = true;
  $('fishaudio-api-key').value = '';
  $('fishaudio-api-key').placeholder = state.readiness.fishaudio_api_key
    ? '已配置，留空保持不变'
    : '填入 FishAudio API Key';
  $('fishaudio-api-base').value = state.config.fishaudio_api_base || 'https://api.fish-audio.cn/v1';
  $('fishaudio-reference-id').value = state.config.fishaudio_reference_id || '';
  $('fishaudio-character').value = state.config.fishaudio_character || '';
  $('fishaudio-model').value = ['auto', 's2.1-pro-free', 's2.1-pro', 's2-pro', 's1', 'drama-3'].includes(state.config.fishaudio_model)
    ? state.config.fishaudio_model
    : 'auto';
  $('fishaudio-emotion-mode').value = ['balanced', 'expressive', 'manual'].includes(state.config.fishaudio_emotion_mode)
    ? state.config.fishaudio_emotion_mode
    : 'balanced';
  $('fishaudio-timeout-seconds').value = state.config.fishaudio_timeout_seconds ?? 120;
  $('fishaudio-proxy').value = state.config.fishaudio_proxy || '';
  $('audio-transport').value = ['path', 'base64', 'shared_path'].includes(state.config.audio_transport)
    ? state.config.audio_transport
    : 'path';
  $('base64-max-mb').value = state.config.base64_max_mb ?? 50;
  $('shared-path-linux').value = state.config.shared_path_linux || '/mnt/c/Users/Public/mimo_tts_audio';
  $('shared-path-windows').value = state.config.shared_path_windows || 'C:\\Users\\Public\\mimo_tts_audio';
  updateTtsBackendUI();
  renderTtsProviders(state.config.astrbot_tts_provider_id || '');
  $('auto-tts-group-whitelist').value = (state.config.auto_tts_group_whitelist || []).join('\n');
  $('auto-tts-group-blacklist').value = (state.config.auto_tts_group_blacklist || []).join('\n');
  $('auto-tts-private-whitelist').value = (state.config.auto_tts_private_whitelist || []).join('\n');
  $('auto-tts-private-blacklist').value = (state.config.auto_tts_private_blacklist || []).join('\n');
  $('admin-users').value = (state.config.admin_users || []).join('\n');
  $('file-fallback-enabled').checked = state.config.file_fallback_enabled !== false;
  $('replace-url-in-tts').checked = state.config.replace_url_in_tts !== false;
  $('api-server-enabled').checked = state.config.api_server_enabled === true;
  $('api-server-host').value = state.config.api_server_host || '127.0.0.1';
  $('api-server-port').value = state.config.api_server_port ?? 9960;
  $('api-server-token').value = '';
  $('api-server-token').placeholder = state.readiness.api_server_token
    ? '已配置，留空保持不变'
    : '填写独立访问令牌';
  $('api-server-rate-limit').value = state.config.api_server_rate_limit_per_minute ?? 30;
  $('api-server-max-input-chars').value = state.config.api_server_max_input_chars ?? 500;
  updateApiServerUI();
  $('output-retention-days').value = state.config.output_retention_days ?? 7;
  $('output-max-files').value = state.config.output_max_files ?? 100;
  $('emotion-routing-enabled').checked = state.config.emotion_routing_enabled !== false;
  $('ai-style-director-enabled').checked = state.config.ai_style_director_enabled === true;
  $('ai-style-director-provider-id').value = state.config.ai_style_director_provider_id || '';
  updateAiDirectorUI();
  renderProviderSelect();
  $('ai-style-director-prompt').value = state.config.ai_style_director_prompt || '';
  $('ai-style-director-mode').value = state.config.ai_style_director_mode || 'direct';
  $('ai-style-director-max-chars').value = state.config.ai_style_director_max_chars || 120;
  $('ai-style-director-optimize-text').checked = state.config.ai_style_director_optimize_text !== false;
  $('ai-style-director-fallback').checked = state.config.ai_style_director_fallback_to_emotion !== false;
  $('ai-style-director-debug-log').checked = state.config.ai_style_director_debug_log !== false;
  $('segment-enabled').checked = state.config.segment_enabled !== false;
  $('segment-threshold-chars').value = state.config.segment_threshold_chars || 180;
  $('segment-max-segments').value = state.config.segment_max_segments || 6;
  $('segment-delay-per-audio-second-ms').value = state.config.segment_delay_per_audio_second_ms ?? 700;
  $('segment-delay-ms').value = state.config.segment_delay_ms ?? 350;
  updateSegmentUI();

  fillEmotionSelect($('voice-emotion'), true);
  fillEmotionSelect($('preview-emotion'), true);
  renderEmotionDefaults();
  renderVoices();
  markClean();
  setPageLoading(false);
  // 渲染链收口：status 与 readiness 每轮各渲染一次，不再由子函数重复触发。
  updateStatus();
  renderReadiness();
  updateActionAvailability();
}

function renderEmotionDefaults() {
  const wrap = $('emotion-defaults');
  wrap.innerHTML = '';
  const defaults = state.defaults.emotion_defaults || {};

  state.emotions.forEach(emotion => {
    const selected = defaults[emotion] || '';
    const safeEmotion = escapeHtml(emotion);
    const safeEmotionLabel = escapeHtml(emotionLabel(emotion));
    const options = ['<option value="">未设置</option>'].concat(
      state.voices.map(voice => (
        `<option value="${escapeHtml(voice.id)}" ${voice.id === selected ? 'selected' : ''}>${escapeHtml(voice.name)}</option>`
      ))
    ).join('');

    const card = document.createElement('div');
    card.className = 'emotion-card';
    card.innerHTML = `
      <strong>${safeEmotionLabel}</strong>
      <span class="voice-meta">${selected ? '已绑定情绪默认音色' : '跟随用户/群/全局默认'}</span>
      <select data-emotion="${safeEmotion}">${options}</select>
    `;
    wrap.appendChild(card);
  });
}

function renderVoices() {
  const backend = currentTtsBackend();
  $('voice-count').textContent = `${state.voices.length} 个音色`;
  const list = $('voice-list');
  const select = $('preview-voice');
  list.innerHTML = '';
  select.innerHTML = '';

  // fishaudio 后端：音色来源是参考模型 ID / 角色名回退，不依赖本地音色库
  if (backend === 'fishaudio') {
    const refId = (state.config.fishaudio_reference_id || '').trim();
    const character = (state.config.fishaudio_character || '').trim();
    if (refId) {
      const option = document.createElement('option');
      option.value = refId;
      option.textContent = `参考模型 ID：${refId.slice(0, 12)}…`;
      select.appendChild(option);
    }
    if (character) {
      const option = document.createElement('option');
      option.value = character;
      option.textContent = `角色名回退：${character}`;
      select.appendChild(option);
    }
    if (!select.options.length) {
      const option = document.createElement('option');
      option.value = FISHAUDIO_DEFAULT_OPTION;
      option.textContent = '当前默认音色（由 FishAudio 决定）';
      select.appendChild(option);
    }
    // 本地音色库仍可作为上传参考音频来源
    state.voices.filter(voice => voice.enabled !== false).forEach(voice => {
      const option = document.createElement('option');
      option.value = voice.id;
      option.textContent = `参考音频：${voice.name}`;
      select.appendChild(option);
    });
    renderEmotionDefaults();
    return;
  }

  if (!state.voices.length) {
    list.innerHTML = '<div class="empty-state">暂无音色。上传已授权的 mp3 / wav 样本后，MiMo 会按该样本进行 voiceclone。</div>';
    select.innerHTML = '<option value="">暂无音色</option>';
    renderEmotionDefaults();
    return;
  }

  state.voices.forEach(voice => {
    const isDefault = voice.id === state.defaults.global_default_voice_id;
    const disabled = !voice.enabled;
    const emotionDefaults = Object.entries(state.defaults.emotion_defaults || {})
      .filter(([, voiceId]) => voiceId === voice.id)
      .map(([emotion]) => emotionLabel(emotion));
    const safeVoiceId = escapeHtml(voice.id);

    const card = document.createElement('div');
    card.className = `voice-card${disabled ? ' is-disabled' : ''}`;
    card.innerHTML = `
      <div>
        <div class="voice-title">
          <span>${escapeHtml(voice.name)}</span>
          ${isDefault ? '<span class="tag">全局默认</span>' : ''}
          ${disabled ? '<span class="tag">已禁用</span>' : ''}
        </div>
        <div class="voice-meta">${escapeHtml(voice.description || '无说明')} · ${escapeHtml(voice.id)}</div>
      </div>
      <div class="tag-row">
        <span class="tag">建议情绪：${escapeHtml(emotionLabel(voice.emotion))}</span>
        <span class="tag">情绪默认：${escapeHtml(emotionDefaults.join(', ') || '无')}</span>
        ${voice.style_tags ? `<span class="tag">标签：${escapeHtml(voice.style_tags)}</span>` : ''}
      </div>
      <div class="voice-meta">风格指令：${escapeHtml(voice.style_context || '无')}</div>
      <div class="voice-actions">
        <button data-action="default" data-id="${safeVoiceId}">设为默认</button>
        <button data-action="toggle" data-id="${safeVoiceId}">${disabled ? '启用' : '禁用'}</button>
        <button class="danger" data-action="delete" data-id="${safeVoiceId}">删除</button>
      </div>
    `;
    list.appendChild(card);

    if (!disabled) {
      const option = document.createElement('option');
      option.value = voice.id;
      option.textContent = voice.name;
      select.appendChild(option);
    }
  });
  if (lastUploadedVoiceId && state.voices.some(voice => voice.id === lastUploadedVoiceId)) {
    select.value = lastUploadedVoiceId;
    lastUploadedVoiceId = '';
  }
  updateActionAvailability();
}

async function refresh() {
  const [rawPayload, rawProvidersPayload, rawTtsProvidersPayload] = await Promise.all([
    bridge.apiGet('get_config'),
    bridge.apiGet('list_ai_providers').catch(() => ({ success: false, providers: [] })),
    bridge.apiGet('list_tts_providers').catch(() => ({ success: false, providers: [] })),
  ]);
  const payload = parseJsonResponse(rawPayload);
  const providersPayload = parseJsonResponse(rawProvidersPayload);
  const ttsProvidersPayload = parseJsonResponse(rawTtsProvidersPayload);
  if (!payload || !payload.success) throw new Error((payload && payload.error) || '加载配置失败');
  state.providers = providersPayload && providersPayload.success ? providersPayload.providers || [] : [];
  state.ttsProviders = ttsProvidersPayload && ttsProvidersPayload.success && Array.isArray(ttsProvidersPayload.providers)
    ? ttsProvidersPayload.providers
    : [];
  applyState(payload);
}

async function saveConfig() {
  setActionState('正在保存…', 'is-loading');
  try {
    const payload = configPayload();
    const res = parseJsonResponse(await bridge.apiPost('save_config', payload));
    if (!res || !res.success) throw new Error((res && res.error) || '保存失败');
    configDirty = false;
    // 信任保存响应：配置以刚提交的内容为准，readiness 直接由响应更新；
    // 保存后不再全量重拉 providers 列表。
    state.config = { ...state.config, ...payload };
    if (res.readiness) {
      state.readiness = res.readiness;
      $('api-key').placeholder = state.readiness.api_key ? '已配置，留空保持不变' : '填入 MiMo API Key';
      $('api-server-token').placeholder = state.readiness.api_server_token
        ? '已配置，留空保持不变'
        : '填写独立访问令牌';
    }
    updateStatus();
    renderReadiness();
    if (res.warning) {
      setActionState('已保存到本地；运行时同步失败', 'is-warning');
      notify(res.warning, 'warn');
      return;
    }
    markClean();
    notify('配置已保存');
  } catch (error) {
    setActionState('保存失败，改动仍未保存', 'is-error');
    throw error;
  }
}

function validateVoiceUpload() {
  const file = $('voice-file').files[0];
  const name = $('voice-name').value.trim();
  if (!file) throw new Error('请选择音频文件');
  if (!/\.(mp3|wav)$/i.test(file.name)) throw new Error('只支持 mp3 / wav 音频');
  if (file.size > Number($('max-voice-file-mb').value || 10) * 1024 * 1024) {
    throw new Error('音频文件超过大小限制');
  }
  if (!name) throw new Error('请填写音色名称');
  if (!$('voice-consent').checked) throw new Error('请先确认已获得声音使用授权');
  return { file, name };
}

function voiceMetadataPayload(name) {
  return {
    name,
    description: $('voice-desc').value.trim(),
    emotion: $('voice-emotion').value,
    style_tags: $('voice-style-tags').value.trim(),
    style_context: $('voice-style-context').value.trim(),
    consent_confirmed: $('voice-consent').checked ? 'true' : 'false',
  };
}

function readFileAsBase64(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      const result = String(reader.result || '');
      resolve(result.includes(',') ? result.split(',', 2)[1] : result);
    };
    reader.onerror = () => reject(new Error('读取音频文件失败'));
    reader.readAsDataURL(file);
  });
}

async function uploadVoiceSample(file, metadata) {
  try {
    return await bridge.upload('upload_voice_sample', file, metadata);
  } catch (error) {
    setUploadHint('常规上传遇到网络错误，正在切换兼容上传...', 'warn');
    const audioBase64 = await readFileAsBase64(file);
    return await bridge.apiPost('upload_voice_sample_json', {
      filename: file.name,
      audio_base64: audioBase64,
      ...metadata,
    });
  }
}

async function uploadVoice() {
  const { file, name } = validateVoiceUpload();
  const metadata = voiceMetadataPayload(name);

  const res = await uploadVoiceSample(file, metadata);
  if (!res.success || !res.voice) throw new Error(res.error || '上传失败');
  lastUploadedVoiceId = res.voice.id;

  ['voice-file', 'voice-name', 'voice-desc', 'voice-style-tags', 'voice-style-context'].forEach(id => {
    $(id).value = '';
  });
  $('voice-emotion').value = '';
  $('voice-consent').checked = false;
  try {
    await refresh();
    setUploadHint('音色已上传，并已自动选中用于试听。', 'ok');
    notify('音色已上传');
  } catch (error) {
    setUploadHint('音色已上传，但刷新列表失败；请手动刷新页面查看。', 'warn');
    notify(`音色已上传，但刷新列表失败：${error.message || error}`, 'warn');
  }
}

function resetDeleteConfirmation(button) {
  if (!button) return;
  clearTimeout(button._confirmTimeout);
  button.dataset.confirming = 'false';
  button.textContent = button.dataset.originalText || '删除';
  button.classList.remove('confirming');
}

async function voiceAction(action, id, button = null) {
  const voice = state.voices.find(item => item.id === id);
  if (!voice) return;
  let lockedButton = null;
  if (button && action !== 'delete') {
    lockedButton = button;
    setBusy(lockedButton, true, '处理中...');
  }

  try {
    if (action === 'default') {
      const res = await bridge.apiPost('set_default_voice', { scope: 'global', voice_id: id });
      if (!res.success) throw new Error(res.error || '设置默认失败');
    } else if (action === 'toggle') {
      const res = await bridge.apiPost('update_voice', { voice_id: id, enabled: !voice.enabled });
      if (!res.success) throw new Error(res.error || '更新失败');
    } else if (action === 'delete') {
      if (!button) throw new Error('删除按钮状态不可用，请刷新页面后重试');
      if (button.dataset.confirming !== 'true') {
        button.dataset.confirming = 'true';
        button.dataset.originalText = button.textContent;
        button.textContent = '确定删除？';
        button.classList.add('confirming');
        button._confirmTimeout = setTimeout(() => resetDeleteConfirmation(button), 3000);
        notify(`再次点击确认删除「${voice.name}」`, 'warn');
        return;
      }
      resetDeleteConfirmation(button);
      lockedButton = button;
      setBusy(lockedButton, true, '删除中...');
      const res = await bridge.apiPost('delete_voice', { voice_id: id });
      if (!res.success) throw new Error(res.error || '删除失败');
    }

    await refresh();
  } finally {
    if (lockedButton && document.body.contains(lockedButton)) {
      setBusy(lockedButton, false);
    }
  }
}

async function setEmotionDefault(emotion, voiceId) {
  const res = await bridge.apiPost('set_emotion_voice', { emotion, voice_id: voiceId });
  if (!res.success) throw new Error(res.error || '设置情绪默认音色失败');
  await refresh();
  notify(voiceId ? `${emotion} 默认音色已更新` : `${emotion} 默认音色已清空`);
}

async function preview() {
  const text = $('preview-text').value.trim();
  const selectedVoiceId = $('preview-voice').value;
  const voiceId = selectedVoiceId === FISHAUDIO_DEFAULT_OPTION ? '' : selectedVoiceId;
  if (!text) throw new Error('请输入试听文本');
  if (!selectedVoiceId) throw new Error('请选择音色');

  let res;
  try {
    res = await bridge.apiPost('synthesize_preview', {
      text,
      voice_id: voiceId,
      emotion: $('preview-emotion').value,
      context: $('preview-context').value,
    });
  } catch (error) {
    throw new Error(extractErrorMessage(error, '试听失败'));
  }
  if (!res.success || !res.audio_data) throw new Error(res.error || '试听失败');

  $('preview-audio').src = res.audio_data;
  const playPromise = $('preview-audio').play();
  if (playPromise && typeof playPromise.catch === 'function') {
    playPromise.catch(() => {
      setPreviewHint('音频已生成；当前页面环境阻止自动播放，请手动点击播放器播放。', 'warn');
    });
  }
  notify(`试听生成成功，情绪：${emotionLabel(res.emotion || 'neutral')}`);
}

async function testConnection() {
  let res;
  try {
    res = await bridge.apiPost('test_connection', {
      voice_id: $('preview-voice').value === FISHAUDIO_DEFAULT_OPTION ? '' : $('preview-voice').value,
      text: '连接测试，声音工作正常。',
    });
  } catch (error) {
    $('test-hint').textContent = extractErrorMessage(error, '连接诊断失败');
    $('test-hint').className = 'field-hint warn';
    throw error;
  }
  if (!res.success) {
    $('test-hint').textContent = res.error || '连接诊断失败';
    $('test-hint').className = 'field-hint warn';
    throw new Error(res.error || '连接诊断失败');
  }
  $('test-hint').textContent = `${res.message || '连接测试成功'} 耗时 ${res.elapsed_ms || 0}ms。`;
  $('test-hint').className = 'field-hint ok';
  notify('连接诊断通过');
}

function bind(id, handler, busyText = '处理中...') {
  $(id).addEventListener('click', event => {
    runAction(event.currentTarget, busyText, handler);
  });
}

// 同一元素只绑定一个变更事件：文本输入用 input，select / checkbox / file 用 change。
function bindValueChange(id, handler) {
  const el = $(id);
  const useChange = el.tagName === 'SELECT' || ['checkbox', 'radio', 'file'].includes(el.type);
  el.addEventListener(useChange ? 'change' : 'input', handler);
}

function bindConfigDirtyState() {
  [
    'api-key',
    'base-url',
    'model',
    'default-context',
    'max-text-chars',
    'max-concurrency',
    'max-voice-file-mb',
    'reply-mode',
    'auto-tts-probability',
    'llm-tts-judge-enabled',
    'auto-tts-group-whitelist',
    'auto-tts-group-blacklist',
    'auto-tts-private-whitelist',
    'auto-tts-private-blacklist',
    'admin-users',
    'file-fallback-enabled',
    'replace-url-in-tts',
    'output-retention-days',
    'output-max-files',
    'emotion-routing-enabled',
    'ai-style-director-enabled',
    'ai-style-director-provider-select',
    'ai-style-director-provider-id',
    'ai-style-director-prompt',
    'ai-style-director-mode',
    'ai-style-director-max-chars',
    'ai-style-director-optimize-text',
    'ai-style-director-fallback',
    'ai-style-director-debug-log',
    'segment-enabled',
    'segment-threshold-chars',
    'segment-max-segments',
    'segment-delay-per-audio-second-ms',
    'segment-delay-ms',
    'api-server-enabled',
    'api-server-host',
    'api-server-port',
    'api-server-token',
    'api-server-rate-limit',
    'api-server-max-input-chars',
  ].forEach(id => {
    bindValueChange(id, markDirty);
  });

  ['api-server-enabled', 'api-server-port', 'api-server-host'].forEach(id => {
    bindValueChange(id, updateApiServerUrl);
  });


  $('segment-enabled').addEventListener('change', updateSegmentUI);

  $('api-server-enabled').addEventListener('change', () => {
    updateApiServerUI();
    updateStatus();
  });
  $('ai-style-director-enabled').addEventListener('change', () => {
    updateAiDirectorUI();
    updateStatus();
  });
  document.querySelectorAll('input[name="tts-trigger-mode"]').forEach(input => {
    input.addEventListener('change', () => {
      updateTriggerModeUI();
      updateStatus();
      renderReadiness();
      markDirty();
    });
  });

  document.querySelectorAll('input[name="tts-backend"]').forEach(input => {
    input.addEventListener('change', () => {
      updateTtsBackendUI();
      updateStatus();
      renderReadiness();
      markDirty();
    });
  });

  $('astrbot-tts-provider-id').addEventListener('change', () => {
    renderReadiness();
    markDirty();
  });
}

function bindActionAvailability() {
  [
    'voice-file',
    'voice-name',
    'voice-consent',
    'preview-voice',
    'preview-text',
  ].forEach(id => {
    bindValueChange(id, updateActionAvailability);
  });
}

function bindProviderSelect() {
  $('ai-style-director-provider-select').addEventListener('change', event => {
    $('ai-style-director-provider-id').value = event.target.value;
    markDirty();
  });
  $('ai-style-director-provider-id').addEventListener('input', renderProviderSelect);
}

function bindPreviewPlaybackState() {
  const audio = $('preview-audio');
  const frame = audio.closest('.audio-frame');
  if (!frame) return;
  audio.addEventListener('play', () => frame.classList.add('is-playing'));
  ['pause', 'ended', 'emptied'].forEach(eventName => {
    audio.addEventListener(eventName, () => frame.classList.remove('is-playing'));
  });
}

const mobileFoldMedia = window.matchMedia("(max-width: 760px)");

function syncMobileFolds() {
  document.querySelectorAll(".mobile-fold").forEach((fold) => {
    if (!mobileFoldMedia.matches) {
      fold.open = true;
      return;
    }
    fold.open = fold.dataset.userOpen === "true";
  });
}

function bindMobileFolds() {
  syncMobileFolds();
  if (mobileFoldMedia.addEventListener) mobileFoldMedia.addEventListener("change", syncMobileFolds);
  else if (mobileFoldMedia.addListener) mobileFoldMedia.addListener(syncMobileFolds);
  document.querySelectorAll(".mobile-fold").forEach((fold) => {
    fold.addEventListener("toggle", () => {
      if (mobileFoldMedia.matches) fold.dataset.userOpen = fold.open ? "true" : "false";
    });
  });
}

async function switchVoiceTask(name) {
  const current = document.querySelector("[data-voice-tab].active")?.dataset.voiceTab;
  if (current && current !== name && !await confirmDiscardChanges()) return false;
  document.querySelectorAll("[data-voice-tab]").forEach((tab) => {
    const active = tab.dataset.voiceTab === name;
    tab.classList.toggle("active", active);
    tab.setAttribute("aria-selected", String(active));
    tab.tabIndex = active ? 0 : -1;
  });
  applyPanelVisibility();
  return true;
}

function bindVoiceTaskTabs() {
  const tabs = [...document.querySelectorAll("[data-voice-tab]")];
  tabs.forEach((tab, index) => {
    tab.addEventListener("click", () => switchVoiceTask(tab.dataset.voiceTab));
    tab.addEventListener("keydown", async (event) => {
      let next = index;
      if (event.key === "ArrowRight") next = (index + 1) % tabs.length;
      else if (event.key === "ArrowLeft") next = (index - 1 + tabs.length) % tabs.length;
      else if (event.key === "Home") next = 0;
      else if (event.key === "End") next = tabs.length - 1;
      else return;
      event.preventDefault();
      if (await switchVoiceTask(tabs[next].dataset.voiceTab)) tabs[next].focus();
    });
  });
  switchVoiceTask("overview");
}

function bindPageEvents() {
  bindVoiceTaskTabs();
  document.querySelectorAll('[data-goto-tab]').forEach((button) => {
    button.addEventListener('click', async () => {
      if (!await switchVoiceTask(button.dataset.gotoTab)) return;
      const target = button.dataset.focusTarget
        ? document.querySelector(button.dataset.focusTarget)
        : document.querySelector(`[data-voice-panel="${button.dataset.gotoTab}"]:not([hidden])`);
      if (!target) return;
      let disclosure = target.closest('details');
      while (disclosure) {
        disclosure.open = true;
        disclosure = disclosure.parentElement?.closest('details') || null;
      }
      target.scrollIntoView({ block: 'start', behavior: 'smooth' });
    });
  });
  $('mobile-save-config')?.addEventListener('click', () => $('save-config').click());
  $('mobile-test-connection')?.addEventListener('click', () => $('test-connection').click());
  bind('save-config', saveConfig, '保存中...');
  bind('upload-voice', uploadVoice, '上传中...');
  bind('preview-btn', preview, '生成中...');
  bind('test-connection', testConnection, '诊断中...');
  $('copy-api-url').addEventListener('click', () => {
    runAction($('copy-api-url'), '复制中...', copyApiServerUrl);
  });
  $('migrate-old-plugin').addEventListener('click', () => {
    runAction($('migrate-old-plugin'), '迁移中...', migrateOldPlugin);
  });
  bindConfigDirtyState();
  [
    'admin-users',
    'auto-tts-group-whitelist',
    'auto-tts-group-blacklist',
    'auto-tts-private-whitelist',
    'auto-tts-private-blacklist',
  ].forEach((id) => {
    $(id).addEventListener('input', updateAccessCounts);
  });
  bindActionAvailability();
  bindProviderSelect();
  bindPreviewPlaybackState();
  updateActionAvailability();

  $('voice-list').addEventListener('click', async event => {
    const button = event.target.closest('button[data-action]');
    if (!button) return;
    try {
      await voiceAction(button.dataset.action, button.dataset.id, button);
    } catch (error) {
      notify(extractErrorMessage(error), 'err');
    }
  });

  $('emotion-defaults').addEventListener('change', async event => {
    const select = event.target.closest('select[data-emotion]');
    if (!select) return;
    try {
      await setEmotionDefault(select.dataset.emotion, select.value);
    } catch (error) {
      notify(extractErrorMessage(error), 'err');
    }
  });
}

async function init() {
  bindMobileFolds();
  setPageLoading(true);
  bridge = await resolveBridge();
  bindPageEvents();

  try {
    await waitForBridgeReady(bridge);
    await refresh();
  } catch (error) {
    setPageLoading(false);
    setActionState('读取失败，请刷新页面重试', 'is-error');
    throw error;
  }
}

window.addEventListener("beforeunload", (event) => {
  if (!hasUnsavedChanges()) return;
  event.preventDefault();
  event.returnValue = "";
});

init().catch(error => notify(extractErrorMessage(error), 'err'));
