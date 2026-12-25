## [Unreleased]

## 0.15.8 - 2026-12-26

### 优化与修复

- 修复真实语音交付和音色缓存/选择，稳定本地音色与 FishAudio 明确音色ID实际对应；远端音色没有本地示例也可走真实合成试听。

### 此前未归档的变更

- 补全 FishAudio 显式参考模型 ID 在公开合成接口与试听工作台的实际路由；选定角色与本地音色不静默回退成不同音色，本地上传音色按稳定 ID 选择。修复无本地样本时 FishAudio 试听按钮仍被禁用、就绪面板错误展示 MiMo 的问题，支持接口默认音色试听。
- 内联参考音频不再请求默认远端模型；声明实际 msgpack 运行依赖，覆盖本地真实 HTTP/msgpack 合成请求。未改变默认配置及公开 PCM 契约。

## 0.15.7 - 2026-12-04

### 修复

- 补全语音工具分段参数的对象结构，确保模型可以传入文本、情绪、音色和风格。
- 兼容 AstrBot 的 func_tool 请求结构，在过滤语音工具时避免修改共享工具集。

### 修复

- **`shared_path` 抢占导致 silk 永远轮不到**：`audio_transport=shared_path` 的分支排在 silk 判断之前并直接 `return`，两者同时开启时 silk 一次都不会执行，NapCat 照样要跑 `ntsilk_s16le` 转换。现在 silk 优先（它走 base64 直传，本来就不需要共享目录），shared_path 退到 silk 之后作为回退。
- **silk 直发补上体积上限**：直发路径自己构造 base64，绕过了 `base64_max_mb`。现在超过上限按失败处理并回退，避免把超大 payload 塞进 OneBot。
- **OneBot 返回值不再默认成功**：`aiocqhttp` 的 `api_impl` 对 `status=failed` 会抛 `ActionFailed`，但不同 OneBot 实现可能只回 dict。现在对返回的 dict 检查 `status`/`retcode`，`failed` 或非 0 `retcode` 一律当失败，避免误报"已送达"。
- **`_can_send_silk` 去掉未参与判断的 `event` 参数**：它只看 umo 与平台管理器，留个 `event` 形参会让人以为还检查了 bot。

- **silk 直发一次都没执行过（`platform_meta.id` 被当成平台类型）**：0.15.5 的 `_can_send_silk` 取 umo 首段和字符串 `"aiocqhttp"` 比较，但 umo 首段是 `platform_meta.id`，也就是配置里的**实例 ID**；平台**类型**在 `platform_meta.name` 里。本机实例 ID 是 `default`，所以条件恒为假，silk 分支被整段跳过，且没有任何日志。
  容器内用 AstrBot 真实类复现：
  ```
  meta.name (类型) = aiocqhttp
  meta.id   (实例) = default
  umo='default:FriendMessage:1483904397'   -> found=True   type='aiocqhttp'
  umo='aiocqhttp:FriendMessage:1483904397' -> found=False  type=''
  ```
  （0.15.5 曾把这归因为 `event.bot is None`，那是错的：`create_event` 里明确 `bot=self.bot`。）
  现在改为：按 umo 首段在 `platform_manager` 里定位平台实例，再用 `meta.name` 判断类型；客户端优先 `event.bot`，取不到用 `get_client()`。`_ensure_shared_path_platform` 有同样的错误比较，一并修正，并在定位不到平台时明确报错而不是放行。
- **跳过 silk 时记录原因**：静默降级正是这个问题藏了两轮的原因。现在第一次跳过会打一条 warning 说明具体原因（平台类型不是 aiocqhttp / 缺少 pysilk 或 ffmpeg / 会话无法解析 / 找不到平台实例），不再无声退回。
- **测试与实现不能共享同一个错误前提**：测试里原本也用 `aiocqhttp:...` 拼 umo，等于替错误实现背书。现全部改用真实形状 `default:...`，并新增锚点用例：实例 ID 与平台类型不同时仍必须走 silk。

- **语音发不出去（真实根因：NapCat 的 ffmpeg 缺 ntsilk 格式）**：NapCat 收到 WAV 语音会先判断要不要转成 silk，需要转换时它执行
  `ffmpeg -f ntsilk_s16le`，而 Ubuntu 22.04 自带的 ffmpeg 4.4.2 没有这个 muxer，命令必然失败：
  `Requested output format 'ntsilk_s16le' is not a suitable output format`。容器内用标准正常 WAV 复现，`EXIT=1`，与输入无关。
  时间线也吻合：NapCat 的 `napcat.mjs` 在 2026-10-28 00:14:51 被自动更新，最后一次转换成功是 10-25 22:44，首次失败是 10-28 13:53。
  现在插件自己把音频编码成 silk（新增 `core/silk_codec.py`：ffmpeg 重采样到 24 kHz + `pysilk` 编腾讯 silk），
  产出头为 `\x02#!SILK_V3`，NapCat 的 `isSilk` 命中就跳过转换、直接走它本来正常的发送路径。
  实测同一份真实音频：wav 499756 B → silk 15678 B，解码回环 5.66 s（时长正确、语速正常）。
  新增配置项 `silk_direct_send`（默认开启）；缺少 pysilk 或 ffmpeg 时自动按原方式发送。
- **silk 必须重采样到 24 kHz**：silk 只接受 8/12/16/24 kHz，直接喂 44.1 kHz 报 `ENC_INPUT_INVALID_NO_OF_SAMPLES`；
  把 44.1 kHz 数据谎报成 24 kHz 虽能编码成功，播放却慢 1.84 倍。因此固定用 ffmpeg 重采样后再编码，并把"头不对"也当成失败（否则 NapCat 会再转一次，等于没修）。

- **语音发送失败但原因丢失**：`_send_audio_result` 把 `Record` 阶段的异常吞成一条 warning，再抛一句不含原因的 `RuntimeError`。更糟的是本插件的 logger 被 `isolate_logger()` 关闭了 propagate 且没接主日志，`docker logs` 里一条 voice-hub 日志都没有——于是现场只剩「语音未能发送，且 file_fallback_enabled 已禁用文件回退」，真实原因永久丢失。现在 `RuntimeError` 会带上 `Record` 的原始异常类型与文本，并用 `raise ... from` 挂上 cause。
- **插件日志接入 AstrBot 主日志**：新增 `AstrBotLogBridge`，在保留诊断缓冲的同时把日志转发给 AstrBot logger，`docker logs` 从此能看到 voice-hub 的输出。
- **WAV 长度字段回填（不是 NapCat 那条失败的原因，但是 qq_official 的真实隐患）**：FishAudio 流式输出不回填长度，产物头里 `data size=0xFFFFFF00`、`RIFF size=0xFFFFFF24`，解析出来时长是 48695 秒（约 13.5 小时）。多段语音因此只在第一段之后失败，用户只听到前半句。新增 `repair_streamed_wav_header()`：在 FishAudio 写完文件后、以及发送前各回填一次，只改两个长度字段，不动 PCM 与 fmt。实测同一个真实损坏文件：修复前解析 48695.8 秒 → 修复后 5.67 秒，文件字节数不变。
  上游有同源问题与同思路修复：AstrBotDevs/AstrBot#10706（DashScope TTS 头为占位值，`qq_official` 转 SILK 时抛 MemoryError、整条消息静默丢失）/#10708（遍历 RIFF chunk 按实际字节数重写 RIFF size 与 data size，**尚未合并**）。本实现与之思路一致，且只按文件实际大小回填、不依赖占位值具体取值，实测对 FishAudio 的 `0xFFFFFF24` 与 DashScope 的 `0x7FFFFFFE` 都有效。
- **部分发送失败时如实报告进度**：原来第 2 段失败会直接抛异常，但第 1 段其实已经播出，模型可能整段重发导致重复。现在失败会返回「已送达 N 段 / 共 M 段，第 N+1 段失败」并要求不要重发已播部分；首段就失败时明确说明「没有任何音频送达」，不再给假确认。

- **撤销按文本丢弃消息的做法**：上一版为消除"语音后补发文字汇报"，在 `on_decorating_result` 用正则/关键词判断并丢弃整条结果。实测会误删有效消息——「语音发过去啦，明天取消」「…别点链接」「…了吗？」都被误判，而「我已经把语音发给你啦」反而漏拦。现已整体移除该过滤器与相关常量，并把上述案例固化为「必须保留」回归测试。
- **占位符清理收敛到自家协议串**：`_TTS_COMPLETION_PLACEHOLDER_RE` 现在同时认领升级前后两版协议串，并新增测试锁定它**永不匹配自然语言**（这是"不按文本丢弃模型输出"的底线）。
- **工具回执改为交付语义**：返回串由「audio already sent … do not resend」改为说明「语音本身就是回复、已把话带给用户」，并只在有语音承载不了的新信息（链接、必须写出来的名字、投递异常）时才要求补文字；不再声称"用户已经听到"（系统只能确认发送成功）。

## 0.15.1 - 2026-10-25

### 修复

- **FishAudio 试听不再崩溃**：fishaudio 后端没有本地音色时（音色来自参考模型 ID / 角色名回退），试听返回结构里的 `voice` 为 `None`，此前会抛 `AttributeError: 'NoneType' object has no attribute 'to_dict'` 导致页面 500。

### 修复

- **AI 导演模板花括号**：修复自定义模板含 JSON 花括号时 `str.format` 静默失败、`{max_chars}` 原样发给 LLM 的问题（移植上游 f16419b4），改为字面替换。
- **假确认杜绝**：`Record` 发送失败且文件回退关闭时显式抛错，不再静默跳过导致工具返回"已发送"但用户一条语音都没收到（移植上游 5d624b17）；`audio_transport=base64` 下 Record 构建失败同样向上抛。

### 新增

- **音频传输方式**（移植上游 0.7.x 传输层）：新增 `audio_transport` 配置——`path`（默认，本地路径）、`base64`（Record 内嵌 `base64://`，跨机/容器部署不再要求共享文件系统，带单段大小上限 `base64_max_mb`）、`shared_path`（WSL/Linux 生成后复制到共享目录，Windows 映射路径直接走 OneBot API 发送，配 `shared_path_linux` / `shared_path_windows`）。
- **shared_path 平台门禁**：仅 aiocqhttp 平台可用；其他平台（如 QQ 官方接口）提前报错并提示改用 base64 或 path。
- **FishAudio Drama 3 支持**：`fishaudio_model` 新增 `drama-3`（自建 fish-speech 服务器新模型），启用方括号表演指令与成对局部语气标签（`<soft>`、`<emphasis>` 等）的提示词注入，语义移植自临的上游 `astrbot_host/fish_audio.py`。
- **FishAudio 控制词语法提示**：fishaudio 后端时，主 LLM 的朗读判断提示与 `voice_hub_speak` 工具说明会带上当前模型对应的控制词语法（S2 方括号 / S1 圆括号 / Drama 3 表演指令），让模型能直接写出细粒度情绪控制词。
### 新增

- **FishAudio 第三后端**：语音后端新增 `fishaudio` 选项，与 MiMo / AstrBot 并列切换；统一朗读、概率/LLM 自动语音、`voice_hub_speak` 工具和外部 `/v1/audio/speech` 接口均会使用此后端。接口口径与 AstrBot 官方 `fishaudio_tts_api` Provider 一致（`POST /tts` + msgpack，`model` 走 HTTP 请求头），支持官方 `api.fish.audio` / `api.fish-audio.cn` 与自建 fish-speech 兼容服务器（自建地址不发送 model 请求头）。
- **FishAudio 音色来源**：参考模型 ID（32 位十六进制，从 fish.audio/discovery 获取）、角色名回退（仅官方接口按标题查询）、上传参考音频内联克隆（`references` 字段，音色库现有音色可直接试听）三者并存，优先级为显式音色 > 参考模型 ID > 角色名回退 > 接口默认音色。
- **FishAudio 表现力控制**：从凝心溯溪“临”的 TTS 强化模块移植情绪控制层——S2/S2.1 使用方括号自然语言控制、S1 使用官方圆括号固定标签，别名（中日英）自动规范化，自动模式不添加喘息/喘气/呻吟等强呼吸效果、普通语气词不当作叹气、每句最多 3 个控制词且不连续堆叠；`balanced / expressive / manual` 三档策略，声的 `emotion` 参数（happy/sad/angry）会映射为对应控制词。
- 配置新增 `fishaudio_api_key`（秘密）、`fishaudio_api_base`、`fishaudio_reference_id`、`fishaudio_character`、`fishaudio_model`、`fishaudio_emotion_mode`、`fishaudio_timeout_seconds`（均仅 FishAudio 后端生效）；Pages 设置页新增 FishAudio 卡片，连接测试与试听支持 FishAudio 后端，API Key 只写不回显。
- **中转/自建接口 model 头兼容**：`fishaudio_model=auto` 时统一发送 `s2.1-pro` 请求头——实测部分 Fish Audio 中转（如 new-api 系）对空 model 头会挂起，fish-speech 服务器会忽略该头，行为对两端都安全。
- **FishAudio 劫持识别与代理支持**：NAS 直连 api.fish.audio 被 DNS 污染/运营商劫持或 Cloudflare 拦截时（连接测试返回 200 但内容是 HTML 网页），客户端现在会明确报「返回的是 HTML 网页而不是音频——请求没有到达 Fish Audio 服务器」并提示配置代理，不再把网页源码当错误响应展示；新增 `fishaudio_proxy` 配置（仅 FishAudio 后端）让 NAS 走本机代理。
- **试听工作台在 FishAudio 后端可见**（此前误标为 MiMo 专属会整个消失）：音色下拉注入"参考模型 ID / 角色名回退 / 上传参考音频"三类来源，核接管面板的诊断也适配 FishAudio 后端。

## 0.14.0 - 2026-10-10

### 优化

- 单句句界兜底关闭时收起仅供该功能使用的阈值，显式分段交付仍会使用的配置继续显示。
## 0.13.2 - 2026-10-10

### 修复

- 关闭单句句界兜底时收起仅供该功能使用的分段阈值；显式分段交付仍会使用的参数继续保留。
## 0.13.1 - 2026-09-29

### 修复

- 页头「更多 ▾」等下拉菜单被裁切：页头通用面此前是 `overflow: hidden`，绝对定位的面板只露出第一项；同时页面外壳 `.shell` 的 `backdrop-filter` 形成层叠上下文，把同级 `<main>` 画在页头之上，即使不裁也会被盖住。现在页头改为 `overflow: visible` + `isolation: isolate` + `z-index: 1`，页头内下拉面板 `z-index: 60`（仍低于弹窗层 1200/1300）。
- 需要裁剪溢出装饰的页面（如「声」的 hero 光斑）改为**自己声明** `overflow: hidden`，通用面不再替页面做裁剪决定。
- 该修复在共享层正本（`series-ui.css`）完成并同步到全部页面；新增回归测试锁死「页头不得裁切下拉 + 必须自带层叠上下文」。


## 0.13.0 - 2026-09-28

### 变更

- 展示名去掉系列前缀：`metadata.yaml` 的 `display_name` 由「凝心溯溪-声」改为单字 **声**；核的可信登记、页面标题、`desc` 前缀与文档同步（系列归属仍由 `desc` / `short_desc` 里的「凝心溯溪系列」措辞承载）。
- 补齐 `series_diagnostics.py` 缺失的 `import time`（ruff `F821` 未定义名：`_link_now()` 的兜底分支会 `NameError`）。
- `.gitignore` 增加 macOS / Windows 产物忽略（`.DS_Store`、`._*`、`Thumbs.db`、`Desktop.ini` 等）。

## 0.12.8 - 2026-09-21

### 变更

- AI 风格导演改走核的「快速模型」路由（原先按对话路由取，与内部兜底的 kind 不一致，实际用哪个模型取决于本地是否配置 provider）。
- 消费核里配置的具体模型（``text_chat(model=...)``，带 ``TypeError`` 兜底）；本地已配 provider 时不附带核模型。
- 核的 TTS 音色仅在克隆音色链路生效，作为部署级默认音色（匹配不到则完全不动本地默认链）；AstrBot 原生 TTS 不支持按次指定音色，代码中已注明。

### 修复

- 模型路由适配层补上 AstrBot 官方接口回退，修复官方环境下拿不到核实例、核路由从未生效的问题。

## 0.12.7 - 2026-09-19

### 变更

- 页面文案去重：「当前后端」×3、「统一朗读」×4、访问规则×3 等重复表述各保留一处；删去介绍界面自身机制的元注释与重复 kicker。
- 修复渲染重复：一次刷新不再重复渲染就绪状态与状态标签。
- 保存与上传收紧：保存后信任响应中的就绪信息，不再全量重拉；音色样本上传不再重复提交元数据；表单事件改为每元素单一绑定；桌面与移动端诊断按钮文案对齐。
- 断行兜底：运行条选项不折行，折叠条右侧指示不被压扁，长音色标识不再被裁切。
- 备注：`pages_api.py` 的 `save_config` 响应新增 `readiness` 字段，供前端保存后直接刷新就绪状态。

## 0.12.6 - 2026-09-16

### 变更

- 支持核接管「一键读取当前配置 / 一键固化到插件」：一键读取/固化：native_view/snapshot native_value；固化写入 data_dir/config.json（先备份、原子落盘、失败回滚），并同步刷新运行时。

## 0.12.5 - 2026-09-14

### 变更

- 11 个布尔开关（LLM 判断适读 / 失败回退文件 / URL 改写 / 句界兜底 / 外部 TTS API / AI 导演及其 3 个子项 / 情绪路由 / 授权确认）改用 series.ui 统一滑块开关。
- 语音后端二选一、触发模式二选一仍为单选（radio），语义不变。

## 0.12.4 - 2026-09-14

### 变更

- 诊断契约升级到 series.diagnostics@1.1：新增只读 diagnostic_state() 与 record_link_state。
- 字段级 i18n（选项 labels + en-US）与页面未保存守卫。

## 0.12.3 - 2026-09-14

### 变更

- 语音后端选择升级为常驻运行条（所有分区跟随），Hero 压缩为一行，保存 / 诊断在桌面 sticky、移动端固定底栏。
- 四个任务页签保留；总览聚合后端、音色库、试听入口与关键开关摘要，高级配置进入折叠区。
- 42 项配置、音色 CRUD、试听、访问控制与整份保存语义保持不变。
- 诊断快照窗口修复：积压时按最早窗口返回并带 `has_more`，消费端可追平，不再静默丢事件。

## 0.12.2 - 2026-09-13

### 变更

- 页面改为总览 / 后端与音色 / 对话与交付 / 接口与权限四个任务页签，语音后端选择变为常驻作用域切换器。
- 修复试听栏被挤压的问题（输入框从约 31px 恢复为整行可用）。
- 访问控制改为规则表 + 编辑抽屉并实时统计人数；情绪路由并入 AI 风格导演。
- 术语汉化（访问密钥、接口地址、模型服务商标识、完整会话标识）并接入底部安全区。

## 0.12.1 - 2026-09-13

### 变更

- 语音页面后端选择前置、移动端 Hero 压缩、分区导航 sticky；补齐共享 UI 布局组件。

## 0.12.0 - 2026-09-13

### 新增

- 全面接入 `series.ui@1.0` Glass Aurora 组件库，统一音色卡片、上传区、波形、试听台和流程状态，保留语音业务专属布局。

### 既有未发布内容

## 0.11.0 - 2026-09-12

### 新增

- 将 managed `series.webui@2.0` 管理面扩展到音色创建、更新、删除、默认映射、情绪映射、参考音频上传、常用 TTS/AI 配置与连接测试；继续复用现有 `VoiceStore`、音频校验和合成服务。
- 新增文件制品、动作风险元数据、双层面板与脱敏错误投影；核接管模式下保留 `preview_voice` 并继续返回短时 `audio.data`。

## 0.10.0 - 2026-09-12

### 新增

- 接入 `series.module@1.0` 与 `series.webui@2.0`；核统一接管时可选择音色、填写文本并生成短时 WAV 制品试听。
- 语音导演辅助调用接入统一 `fast` 模型角色。

### 修复

- 修正模块契约中误写的 JSON 布尔字面量，避免运行时契约调用失败。

## 0.9.2 - 2026-09-12

### 新增

- 新增只读 `series.webui@1.0` 音色总览面板：核独立 WebUI 可查看音色、默认映射与就绪状态；现有 `pages/settings` 与全部 standalone 路由继续保留。

## 0.9.1 - 2026-08-21

- 接入 `series.control@1.0`，支持声的非秘密语音运行策略统一接管。

- AstrBot TTS 与 AI 语音导演在未配置本插件 Provider 时读取核的 `series.model_router@1.0`；核不可用时继续回退 AstrBot 原生默认。

## 0.9.0 - 2026-08-19

- 发布设置页可访问性、Bridge 恢复与动效优化。

### 设置页可访问性与恢复

- 设置页在 Bridge 初始化前绑定交互，初始化超时会显示可重试错误，不再让控件静默失效。
- 补充键盘焦点、触屏 hover 隔离、播放态波形和 reduced-motion 支持。

## 0.8.10 - 2026-08-19

- 交付边界增强：当其他插件已经在结果链放入 `Record`/明确音频组件时，声会记录
  `external_audio_present` 并跳过自动 TTS；普通 `File` 仍按附件处理，避免图片或文档被误判为音频。
- 继续消费言的交付计划与取消令牌；外部插件通过平台对象直接发送的内容不被声猜测或重复生成。

## 0.8.9 - 2026-08-10

- 修复外部 API 自诊断固定访问 `127.0.0.1` 且未区分 Token 缺失、服务启动竞态和连接失败的问题：诊断现在使用当前配置的 Bearer Token，等待本插件监听实例就绪，并按实际监听地址访问；外部 API 的鉴权要求保持不变。
- 外部 API 服务仅在端口成功绑定后报告就绪；绑定失败、连接失败和请求超时提供独立诊断原因码，并补充启动状态与 Pages 自诊断回归测试。

## 0.8.8 - 2026-08-09

- 系列诊断提供方补齐统一自声明字段，可由“核”动态发现并独立清空。
- README 的访问控制示例移除具体平台账号和会话号，统一使用语义占位符；运行时配置与访问控制行为不变。

## 0.8.7 - 2026-08-05

### 变更

- 同步系列诊断提供方契约，新增插件无需修改“核”即可被日志页发现。

## 0.8.6 - 2026-08-05

- 修复 `voice_hub_speak` 已直接发送语音后，模型把 `<audio already sent>` 或工具完成状态复述成用户可见文本的问题；清理仅对已成功发送语音且最终结果为纯内部占位符的事件生效，避免误删正常回复。

## 0.8.5 - 2026-08-03

### 变更

- 统一“凝心溯溪”系列页面色板和中文栏目，MiMo/AstrBot 专属设置、概率设置、外部 API 和 AI 导演按当前开关收起。
- 情绪内部值保持兼容，页面显示中文情绪名称；音色 ID 和情绪动态属性增加安全转义。
- 配置、AI 服务商和 TTS 服务商在同一轮并发读取，TTS 输出继续按 `voice.audio_output@1.0` PCM WAV 契约校验。

### 测试

- 补充页面中文化、动态属性转义和并发服务商加载回归测试。

## 0.8.4 - 2026-08-02

### 变更

- Pages 重构为通用“声 / 统一语音中心”：后端选择独立成区，统一朗读工具、触发策略、结构化分段、等待、取消和输出清理归入跨后端区域。
- MiMo Key、模型、AI 导演、情绪路由、旧配置迁移、音色库和试听工作台仅在 MiMo 后端显示；AstrBot 模式只展示对应 TTS 提供商设置，工作台状态与连接诊断随当前后端切换。
- 配置 schema 将语音后端提升为首要选项，并明确标注 MiMo/AstrBot 专属字段；现有配置键和 Pages 保存 API 保持兼容。

### 验证说明

- 单元测试、静态检查、JavaScript 语法、HTML ID 和响应式 CSS 规则均已验证；真实 Playwright 截图验证因本机 Chrome 运行时阻塞未完成。

## 0.8.3 - 2026-08-02

### 变更

- 统一模型可见的 TTS 工具为 `voice_hub_speak`，后端按插件配置在 MiMo 与 AstrBot TTS 提供商之间选择；兼容原有 `text` 参数，并新增可选的结构化 `segments`（逐段支持文本、情绪、音色和风格覆盖）。
- 朗读分段改为显式空行/编号段落优先，单段超长时才按句界兜底；不再跨段合并以满足分段上限，并保留原有逐段延迟与取消语义。
- 移除仓库内未发现外部调用的 `mimo_tts_speak` 模型工具注册，避免同一能力向模型暴露重复工具。

## 0.8.2 - 2026-08-01

### 变更

- 长文本分段新增可调智能等待：第一条立即发送，后续每条按自身 WAV 时长乘“每 1 秒语音等待毫秒数”；无法按时长计算时回退到可调固定等待；等待期间继续响应取消令牌。

## 0.8.1 - 2026-08-01

### 变更

- 为当前衍生版本补充英文版权署名 `qsbb`，同时保留 Justice-ocr 的真实上游版权与致谢。
- 新增长文本语音段间等待：默认 350 毫秒，可在“长文本分段”设置中调整或关闭；等待期间继续响应取消令牌。
- 完善系列诊断日志：捕获范围扩展到 `DEBUG`-`CRITICAL`，单插件内存缓冲上限为 1000 条；自动捕获事件现在保留最长 2000 字符的脱敏日志正文，供“核”点击展开，且继续不读取 AstrBot 全局日志。

- 长文本语音分段取消时只停止尚未发送的语音并把控制权交回当前 LLM，不再由声直接终止整轮事件。

## 0.8.0 - 2026-07-31

### 头像

- 更新凝心溯溪-声 的插件头像为本次发布的 `logo.png`。

### 新增

- 新增 `series.diagnostics@1.0` 系列诊断日志接口：只在内存中保留有限数量的启动状态、关键运行节点和异常告警，供“核”的日志页统一读取；未安装或未运行“核”时不影响本插件正常工作。

### 变更

- 发布元数据与运行时注册的当前维护者统一为凌溪；继续保留 Justice-ocr 的原项目版权与致谢。

### 安全

- 诊断日志与 AstrBot 主日志隔离，写入前会脱敏敏感标识并截断过长内容，不保存聊天正文、令牌或异常堆栈；日志不落盘，插件重载或 AstrBot 重启后自动清空。
- 自动告警仅暴露结构化定位信息；AI 导演调试只记录文本长度，不记录三段正文。清空会轮换诊断流标识，避免新旧实例事件混合。

## 0.7.8 - 2026-07-29

### 修复

- `mimo_tts_speak` 工具链现在登记独立交付令牌，并在合成前后、逐段发送前后检查取消；新消息到达后旧请求停止发送后续语音并清理未交付结果。
- `text_to_speech()` 和 OpenAI 兼容 API 的多段 WAV 改为完整解析与合并，不再把第一段当作完整长音频；格式无效或参数不兼容时明确失败，AstrBot 内置 TTS 可关闭分段重试一次。

### 变更

- 同步统一请求上下文的结构化提示片段 helper，保持六个系列插件的契约副本字节一致；声不生产或消费提示片段。

### 测试

- 新增工具取消、合成后取消、逐段取消、临时文件清理、WAV 完整合并、参数失配、外部 API 错误及畸形提示片段读取回归测试。

## 0.7.7 - 2026-07-28

### Security

- OpenAI 兼容 API 默认只监听 `127.0.0.1`，强制独立 Bearer Token，并加入模型白名单、每 IP 限流、1 MiB 请求体和输入长度限制；错误响应不再泄露上游异常。
- MiMo API Key 与外部 API Token 在 Pages 和 AstrBot 原生配置中均按秘密字段处理，读取接口只返回是否已配置；空白保存保留旧密钥。

### Added

- 接入 `voice.delivery` 1.0 与 `ningxin.request_context` 1.0：消费言发布的逻辑分段和中断令牌，合成前后检查取消状态，失败时保留原文字回复。
- 声明 `plugin.health@1.0` 供核执行更新后业务健康检查。

### Fixed

- 外部 API 配置热更新改为等待旧监听完全停止后再启动新实例，并忽略快速连续保存留下的过期启动任务，避免端口绑定竞态。

### Tests

- 新增认证、模型、限流、输入限制、错误脱敏、密钥遮罩、交付取消及 API 串行重启测试。

## 0.7.6 - 2026-07-28

### Changed

- 音频校验改为按文件内容嗅探真实格式：新增 `sniff_audio_format()`，可识别 wav、mp3、silk、amr、ogg、flac、m4a。平台侧语音（QQ/微信常见的 silk、amr）被命名成 `.wav`/`.mp3` 时，报错会指出真实格式并提示需转码，不再笼统报「音频头无效」而误导为文件损坏。
- README 插件信息表不再登记具体版本号，改为指向 `metadata.yaml`（本次整改前停留在 `0.7.5`）；`AstrBot 版本` 一栏由 `>=4.16.0,<5` 统一为系列写法 `>=4.16,<5`。两种写法在 PEP 440 下语义等价，但六个仓库不一致时，读者会误以为下界差异是有意为之，从而推断出错误的兼容性结论。

### Tests

- `tests/test_audio_codec.py` 新增格式嗅探用例与两个诊断用例：silk 内容伪装 `.wav` 应提示真实格式，内容完全无法识别时应给出明确说明。

## 0.7.5 - 2026-07-27

### Changed

- `on_decorating_result` 钩子显式声明 `priority=400`，配合言插件（`astrbot_plugin_conversation_flow`，`priority=600`）先分段后合成的顺序约束，并加注释说明；上游已分段发送并停止事件时安全降级为不合成，异常先执行时也只在现有回复链上追加音频，不与分段逻辑冲突。
- 核对 `metadata.yaml` 的 `icon` 字段：插件根目录 `logo.png` 真实存在且为有效 PNG（256x256），声明保持不变；README 插件信息表中的 WebUI 图标说明与实际一致。
- 修正 README「开发与验证」一节：确认 Pages 目录实际为 `pages/settings/`，统一说明测试框架为 Python 标准库 `unittest`，测试命令精简为 `unittest discover`、`ruff check` 与 `node --check`。
- 版本号从 `v0.7.4` 迁移为三段式无 `v` 前缀格式，升为 `0.7.5`；同步 `metadata.yaml`、`main.py` 的 `__version__` 与 README 当前版本。

## v0.7.4 - 2026-07-27

### Changed

- 设置页视觉风格参考「凝心溯溪-核」更新管理页面，统一为深蓝暗色背景、青绿色强调色和紧凑实色卡片。
- 移除原有玻璃拟态、强装饰渐变和大面积柔和彩色背景，改用细边框、低对比度面板和更紧凑的圆角层级。
- 保留现有三类后端区块、响应式布局和交互状态，未改变设置字段及业务逻辑。
- 版本号从 `0.7.3` 提升至 `0.7.4`。

### Tests

- 更新设置页主题回归断言，覆盖暗色模式、深蓝面板、青绿色强调色及无模糊玻璃效果。

## v0.7.3 - 2026-07-24

### Fixed

- 修复情绪路由与长文本分段被放入两个独立网格后各自只占部分列宽、造成大面积右侧留白的问题。
- MiMo 模式下情绪路由与长文本分段改为同一行的 7/5 栅格；AstrBot 模式下分段卡片自动铺满整行。
- 桌面端分段开关、分段阈值和最大分段数改为横向排列，平板与移动端继续使用响应式单列布局。
- 版本号从 `0.7.2` 提升至 `0.7.3`。

### Tests

- 更新页面布局回归测试，覆盖合并栅格、后端作用域下移与 AstrBot 单卡全宽规则。

## v0.7.2 - 2026-07-24

### Changed

- 设置页按「共用」「MiMo」「AstrBot」三类重新组织：共用设置始终显示，后端专属配置与能力区块随当前 TTS 后端切换并直接隐藏不适用内容。
- 将情绪路由与长文本分段拆分为独立卡片；情绪路由归入 MiMo 专属，双后端均使用的长文本分段归入共用设置。
- AstrBot 模式下不再以灰化但可交互的方式展示 MiMo 音色库、AI 风格导演和试听工作台。
- 版本号从 `0.7.1` 提升至 `0.7.2`。

### Tests

- 新增三类后端作用域、统一显隐和混合卡片拆分的页面回归测试。

## v0.7.1 - 2026-07-24

### Added

- 音色库区块在选择「AstrBot 内置 TTS」后端时，标题下方新增说明条，明确提示当前后端下音色库不生效、音色仅在切换回「MiMo TTS」后端时使用；弱化范围限定在上传面板、音色列表与上传提示，标题区和说明条保持清晰可读。

### Changed

- 设置页「发送策略」卡片移动到「连接配置」卡片下方，两张卡片改为整行全宽、纵向堆叠布局；新增 `.span-12` 栅格全宽规则。
- 版本号从 `0.7.0` 提升至 `0.7.1`。

## v0.7.0 - 2026-07-25

### Added

- 新增 LLM 情绪化朗读判断（`llm_tts_judge_enabled`，默认关闭）。仅在 `probability` 触发方式下生效，开启后引导主 LLM 在回复开头输出 `<TTS:yes>` 或 `<TTS:no:原因>` 标记，太长/含代码/羞耻尴尬/纯功能性内容主动跳过，适合朗读的简短口语直接转语音（不再受概率限制）；标记自动剥离对用户不可见，LLM 未输出标记时退回概率逻辑。
- 新增 `_inject_tts_judge_prompt` 与 `_strip_tts_judge_marker` 辅助方法，分别负责在 `on_llm_request` 注入判断提示词、在 `auto_tts_reply` 中解析标记并执行对应决策。
- Pages 面板新增「LLM 情绪化朗读判断」开关，与触发方式联动，非 probability 模式下自动禁用弱化。
- 104 个单元测试全部通过，覆盖配置解析、提示词注入、标记剥离、yes/no/none 三个分支。

### Changed

- 版本号从 `0.6.2` 提升至 `0.7.0`。
- `main.py` 增加 `__version__` 模块变量，`@register` 版本改为引用该变量。

### Fixed

- 修复在 AstrBot 插件设置页保存配置时出现的 `AxiosError: Request failed with status code 400`：`_pages_save_config` 兼容 Bridge 传入的 JSON 字符串请求体，非法或非对象载荷返回明确的 400；前端对返回的 JSON 字符串做兼容解析。
- 群聊/私聊黑白名单与管理员名单改为在前端统一拆分为数组后提交，支持逗号、中文逗号与换行分隔并自动去重。
- `_conf_schema.json` 中 `auto_tts_probability` 的类型从 `string` 修正为 `float`，默认值同步为数值 `0.0`。
- 修复设置页布局问题：状态区迁移操作横跨整行、API 地址/端口双列排布、长开关说明文案不再被裁切，并补齐 761–1020px 平板断点响应式。

## v0.6.2 - 2026-07-22

### Fixed

- 全面修正品牌名称残留：Pages 页面标题从「MiMo Sound Studio」改为「Voice Hub 语音中枢」，eyebrow 文案从「Firefly Inspired Voice Console」改为「Dual Backend Voice Console」。
- metadata.yaml 的 `display_name` 改为「Voice Hub 语音中枢」，`short_desc` 同步更新。
- `core/api_server.py` 日志前缀和服务名从 `[mimo-tts]`/`mimo-tts` 改为 `[voice-hub]`/`voice-hub`。
- `pages_api.py` 日志前缀和路由描述从「MiMo TTS」改为「Voice Hub」。
- README 横幅 alt、项目来源、适合谁等章节更新，反映双 TTS 后端和外部 API 等新功能。
- `assets/readme-hero.svg` 标题和描述更新为「Voice Hub」。
- `docs/implementation-plan.md` 标题更新。
- 测试断言同步更新。

## v0.6.1 - 2026-07-22

### Added

- Pages 面板「工作台状态」区块新增「从旧插件迁移配置」按钮，一键读取旧插件 `astrbot_plugin_mimo_tts_clone` 的 config.json 和音色数据并合并到本插件，已存在的数据不会被覆盖。

### Fixed

- 修复 AstrBot TTS 提供商下拉列表为空的问题：`list_astrbot_tts_providers` 改为优先从 `providers_config` 读取配置，即使提供商实例化失败（如 Missing credentials）也能列出来供选择。
- 修正 TTS 后端选择器提示：明确说明只有「MiMo TTS」后端需要上传授权参考音频，「AstrBot 内置 TTS」无需上传音频；切换到 AstrBot 后端时音色库区块会自动弱化显示。

## v0.6.0 - 2026-07-22

### Added

- 新增双 TTS 后端切换：支持在 MiMo 音色克隆和 AstrBot 内置 TTS 提供商之间切换。
- 新增 `tts_backend` 配置项（`mimo` / `astrbot`），可在 Pages 面板选择。
- 新增 `astrbot_tts_provider_id` 配置项，可指定使用哪个 AstrBot TTS 提供商。
- Pages 面板新增 TTS 后端选择器和提供商下拉列表。
- 项目更名为 `astrbot_plugin_voice_hub`，旧数据目录自动迁移。

### Changed

- 项目从 `astrbot_plugin_mimo_tts_clone` 更名为 `astrbot_plugin_voice_hub`。
- 日志前缀从 `[mimo-tts]` 改为 `[voice-hub]`。
- 仓库地址改为 `https://github.com/qsbb/astrbot_plugin_voice_hub`。

## v0.5.3 - 2026-07-22

### Changed

- Pages 面板「API 调用地址」改用 `127.0.0.1` 而非 `window.location.hostname`，复制后可直接粘贴到本机 AstrBot openai_tts 提供商的 Base URL。
- 「一键诊断」在外部 TTS API 开启时，会顺带通过 HTTP 调用本地 `/v1/audio/speech` 接口验证可达性和响应，诊断结果（含耗时）追加到提示消息中。

## v0.5.2 - 2026-07-22

### Fixed

- 修复 `api_server_enabled` 开启后重启 AstrBot 时 API server 不自动启动的问题：`_ensure_api_server` 不再因事件循环未运行而跳过，改为创建 task 排队，循环开始运行后自动执行。
- 在 `on_llm_request` 钩子开头增加 `_ensure_api_server()` fallback 调用，确保 `__init__` 阶段未能启动的 server 在事件循环中补启动。
- `api_server.py` 的 `start()` 方法增加端口冲突保护，避免 `__init__` task 与钩子 fallback 竞态时重复绑定端口导致崩溃。

## v0.5.1 - 2026-07-22

### Added

- Pages 面板在 API 服务开关下方新增「API 调用地址」只读输入框和「复制链接」按钮，开启开关后自动生成 `http://当前主机:端口/v1` 地址，一键复制到剪贴板（带 `document.execCommand` 兜底）。
- 新增 API Key 填写提示：说明在 AstrBot 的 openai_tts 提供商配置中 API Key 填任意字符串（如 `sk-anything`）即可，避免触发 `Missing credentials` 实例化错误。

## v0.5.0 - 2026-07-22

### Added

- 新增 OpenAI 兼容的外部 TTS API 功能：开启 `api_server_enabled` 后插件启动独立 HTTP 服务，暴露 `POST /v1/audio/speech` 接口，可被任意 OpenAI TTS 客户端直接调用。
- 新增 `GET /v1/models` 接口，返回当前模型信息（兼容 OpenAI SDK 的模型列表请求）。
- 新增 `api_server_host` / `api_server_port` 配置项，默认监听 `0.0.0.0:9960`。
- Pages 面板新增 API 服务开关和监听地址/端口配置。
- `requirements.txt` 新增 `aiohttp>=3.9` 依赖。

### Notes

- API 不校验 Authorization 头和 model 字段，方便外部工具直接调用；`voice` 字段填插件音色名或 ID，匹配不到时使用默认音色。
- 响应为 `audio/wav` 二进制流，兼容 OpenAI Python SDK 的 `client.audio.speech.create(...)` 调用方式。
- 服务在插件 `terminate` 时自动关闭，热重载时若端口/host 未变则不重启。
- 默认关闭，需在 Pages 面板或配置中手动开启。

## v0.4.5 - 2026-07-22

### Changed

- 网址处理从"跳过整条 TTS"改为"替换网址为占位词"：开启后 TTS 会把网址替换为"这个网址"再朗读，原始网址仍随文字回复发送，不再缺失语音内容。
- 配置项 `skip_url_tts`（v0.4.4）改名为 `replace_url_in_tts`，旧配置会自动迁移。
- Pages 面板开关文案更新为"朗读时把网址替换为'这个网址'"。
- `mimo_tts_speak` 工具 docstring 更新：说明网址会被替换为占位词而非拒绝合成。

## v0.4.4 - 2026-07-22

### Added

- 新增 `skip_url_tts` 设置开关（默认开启）。开启后当 LLM 回复中包含网址时跳过 TTS 朗读，网址只随文字发送，不会出现在语音里。
- LLM 工具 `mimo_tts_speak` 在 `skip_url_tts` 开启时遇到含网址的文本会拒绝合成，提示 LLM 改用纯文本发送。
- Pages 面板新增"跳过含网址回复的语音化"开关。

## v0.4.3 - 2026-07-22

### Fixed

- 修复 LLM 调用 `mimo_tts_speak` 后误以为只生成不发送，又用 `send_message_to_user` 重发同一音频导致用户收到重复语音的问题。
- 重写 `mimo_tts_speak` 工具 docstring，明确强调"本工具自动发送音频给用户，禁止再用其他工具重发"。
- 工具返回值从内部 wav 路径改为明确的状态陈述（如 `audio already sent to user (1 segment); do not resend it via other tools`），避免 LLM 把路径当成待发送资源。

## v0.4.2 - 2026-07-22

### Fixed

- 彻底修复 AstrBot 热重载后 `functools.partial` 套娃导致 `TypeError: takes N positional arguments but N+1 were given` 的问题。
- 事件钩子 `filter_tts_tool_for_probability_mode` 和 `auto_tts_reply` 改用 `*args` 签名，从参数末尾提取真实 `event`/`request`，无论套娃多少层都能正确工作。
- LLM 工具 `mimo_tts_speak` 在入口处将 `self` 重定向到 `_current_instance`，修复热重载后 `self=None` 导致 `'NoneType' object has no attribute 'synthesize_text'` 的问题。
- 新增 `_current_instance` 类变量，始终指向最新的插件实例，确保热重载后使用最新配置。
- 新增 `_unwrap_stale_partials()`，在 `__init__` 中尝试将 registry 中已套娃的 handler 重置为原始函数，从根源阻止后续套娃。

### Notes

- 本版本不依赖 `terminate()` 清理，而是从方法签名层面兼容任意深度的 partial 套娃。
- 首次升级后建议完全重启 AstrBot 一次以清理已有的套娃绑定。

## v0.4.1 - 2026-07-20

### Fixed

- 修复 AstrBot 热重载后事件钩子 `filter_tts_tool_for_probability_mode` 和 `auto_tts_reply` 因 `functools.partial` 套娃导致 `TypeError: takes N positional arguments but N+1 were given` 的问题。
- 修复热重载后 LLM 工具 `mimo_tts_speak` 的插件实例引用失效为 `None`，导致 `'NoneType' object has no attribute 'synthesize_text'` 的问题。
- `terminate()` 现在会主动从 `star_handlers_registry` 移除本插件旧 handler metadata，并清理 `func_tool_manager` 中残留的 LLM 工具，使框架 reload 时重新创建干净的绑定。

### Notes

- 首次升级到本版本后，建议**完全重启 AstrBot 进程一次**以确保 registry 干净；之后的热重载也应能正常工作。

## v0.4.0 - 2026-06-16

### Added

- 新增普通 LLM 回复自动语音化的群聊/私聊黑白名单访问控制，并支持管理员 ID 绕过名单限制。
- Pages 新增自动语音访问控制规则预览，展示管理员、群聊、私聊三类规则当前生效状态。
- 新增自动语音访问控制日志，记录 allow / skip / denied 的具体原因，便于在真实 AstrBot 环境确认规则是否命中。
- README 新增黑白名单、管理员、UMO/纯 ID 填写说明和真实 AstrBot 环境测试清单。

### Changed

- `/tts状态` 增加自动语音访问控制摘要，便于命令行侧快速确认当前规则。
- 自动语音访问控制规则说明统一为“管理员优先、黑名单优先、白名单非空才收紧”。
- Pages 保存配置成功后会重新拉取最新状态，确保 readiness、访问控制预览和 provider 信息不滞后。

### Fixed

- 修复 Pages 访问控制预览在未配置私聊名单时可能触发未定义变量异常的问题。
- 修复 AstrBot WebUI iframe sandbox 环境下原生 `confirm()` 被拦截，导致删除音色按钮无响应的问题。
- 修复 AstrBot Pages iframe 环境下文档外链弹窗、试听自动播放失败提示和音色操作连点竞态的体验问题。
- 增强 AI 导演失败日志，空异常信息也会显示异常类型、provider、音色、情绪、fallback 状态和超时说明。

## v0.3.0 - 2026-06-15

### Added

- 新增发送前 AI 语音导演，可调用 AstrBot 已配置的 AI 服务商生成隐藏 MiMo 风格指令。
- 新增 AI 优化朗读文本能力，可剔除无意义口头填充并整理自然停顿，且不改写最终聊天文本。
- 新增 AI 服务商下拉选择、手填 provider id、导演模式、失败回退和调试日志开关。
- 新增 AstrBot 日志输出 AI 导演结果摘要，便于确认 `style_context` 与 `speech_text` 是否生效。
- 新增工作台 readiness 状态，提示 API Key、音色库、AI 导演、试听链路是否就绪。
- 新增面向其他插件复用的 `mimo_tts_speak` LLM 工具兼容链路和通用 TTS helper。

### Changed

- Pages 前端重构为 Firefly-inspired 清新玻璃卡片风格，保留原 AstrBot Pages 原生实现，不引入额外前端框架。
- 试听交互增强：不可用时显示明确原因，试听音色下拉仅展示启用中的音色。
- 后端合成上下文结构化，新增 `core/synthesis_context.py` 管理 AI 导演缓存键、上下文合并和日志裁剪。
- Pages AI provider 列表兼容更多 AstrBot provider manager 结构。

### Fixed

- 修复 `mimo_tts_speak` 工具参数与 AstrBot reserved `context` 参数冲突的问题。
- 修复 API Key 通过 Pages 填写后无法稳定持久化的问题。
- 修复上传/试听等 Pages 操作出现成功但前端误报 500 的部分场景。

## v0.2.0 - 2026-06-13

### Added

- 接入 MiMo v2.5 voiceclone 官方 TTS API。
- 新增 Pages 音色上传、音色库管理、试听诊断、多音色切换和默认音色设置。
- 新增情绪路由、长文本分段、输出文件清理、回复模式和自动语音化概率。
- 新增 README、metadata、插件图标、免责声明和基础测试覆盖。
