# 抖音个人助理 运行与部署指南

一个替你打理抖音评论区的个人助理：服务器通过 adb 操控一台安卓手机，助理在评论区回评论、发语音、发表情包、按要求画图。仓库里不带角色设定：`config.json` 的 `persona`、`personas/*.md`，以及代码里标着 `<<占位：…>>` 的几处（名字身份、外形、语音口吻），按你自己的角色填。

没有用抖音开放平台接口，全部是界面自动化：`uiautomator dump` 读界面，`input tap / swipe` 点按，ADBKeyboard 输入中文。

> 风险提示：抖音的社区规范禁止未经许可的自动化评论行为。用这套代码的账号有被限流、吞评论甚至封号的风险，请自行判断。本项目与抖音、Google、OpenAI、Anthropic 均无关联。

## 能做什么

- **回评论**：优先从「我的主页 → 最新作品 → 评论管理 → 未回复」里回。最新的视频先回完（有意思的、再普通的），才轮到第二、第三新；也能从互动消息列表回。
- **先回有意思的**：小模型给每条评论打 0–10 分，有创意的先回，只喊名字的靠后。
- **看不懂的不回**：乱码、没头没尾的梗、语音转写出来像乱唱的打 0 分，不回；只发图、只发表情的默认也不回（建 `wordless-replies.enabled` 才回）。
- **合着写，省额度**：普通评论最多 5 条合一次写；只说「发语音」「喊一声名字」这类常见请求，从提前写好的现成回话库里拿。
- **点名换人**：评论里点名 ChatGPT（傻龙）或 Claude（小克），由对应的拟人角色来回；Claude 一律用英文。
- **语音回复**：只有对方说了要语音才发，用自定义音色合成后在手机上发语音评论。
- **表情包和画图**：从自带表情库挑表情回；有人说「画一张……」就排队画，画好贴到回复里。
- **认图**：评论里的图片、表情先在本地图库匹配，认不出再交给多模态模型。
- **查资料、总结视频**：有人明确要求时才做。
- **风控拦截**：
  - 涉政和近现代政治人物、擦边画图请求：词表先拦，拿不准的再问模型；拦下就不回、不画、不解释。
  - 她自己嘴里不说容易被吞评论的词（骂人、引流、钱、点赞关注、「第一」「绝对」等）。写的时候提醒，写出来了重写，发送前最后再拦一道。
- **自己控制速度**：每天、每小时都有上限；被抖音限了（回复没落到评论区）就停下歇一会儿；这一小时名额用完就不再翻评论。

## 目录

```
bot/                      助理本体（跑在离手机近的服务器上）
  douyin.py               主程序和命令行，回评规则、生成、审稿
  douyin_events.py        常驻循环：收到通知唤醒手机，高峰模式，后台提前写稿
  douyin_video_page.py    评论管理页「未回复」：翻页、名额、核对、被限后歇
  douyin_new_video.py     新视频的评论优先
  douyin_fun.py           给评论打分，先回有意思的
  douyin_safety.py        涉政、擦边、违禁词拦截
  douyin_personas.py      点名换人（personas/ 里是两位客串角色的设定）
  douyin_voice.py         语音回复
  douyin_voice_pool.py    现成回话库
  douyin_comment_drawing.py / douyin_drawing_bridge.py / douyin_drawing_photo.py  画图排队、交接、贴图
  douyin_stickers.py      表情包
  douyin_vision.py        认图
  douyin_comment_tasks.py 查资料、总结视频
  douyin_reply_target.py / douyin_thread_context.py  找原评论、读楼中楼上文
  douyin_liveliness.py / douyin_hot_memes.py         口吻、对话记忆、常见梗
  qq_comment_drawing.py   画图队列（QQ 那边共用）
  config.example.json     配置样例
remote/                   另一台服务器上的配套程序
  douyin-comment-draft          用 Antigravity CLI（Gemini）写回评草稿
  douyin-codex-comment-draft    用 Codex CLI 识图、替补写稿
  douyin_drawing_worker.py      画图 worker：从助理取任务、用 Codex 画、传回去
  douyin_comment_drawing.py     worker 那边的画图规则（和 bot/ 里的不是同一份）
```

## 需要什么

| 项 | 说明 |
|---|---|
| 安卓手机 | 开 USB 调试（MIUI 还要开「USB 调试（安全设置）」），装好抖音并登录要运营的账号，装 ADBKeyboard |
| 服务器 | Linux，Python 3.10，adb；手机通过 adb 隧道连到服务器，用环境变量 `ADB_SERIAL` 指定设备（比如 `127.0.0.1:15555`） |
| 写稿 | 一台装了 Antigravity CLI 的机器，助理通过受限 SSH 调用 `remote/douyin-comment-draft` |
| 画图、识图 | 装了 Codex CLI 的机器（可以和写稿是同一台） |
| 审稿、打分、小判断 | 一个兼容 OpenAI 或 Gemini 格式的模型接口，填在 `config.json` 的 `llm` |
| 语音 | 自己的 TTS 音色（我们用的是 Breeze），`cp personas/voices.example.json personas/voices.json` 后填进音色编号 |

## 用到的模型

| 用途 | 首选 | 不行时 |
|---|---|---|
| 写回复（合写 5 条、单条） | Antigravity CLI `gemini-helium-medium`（Gemini Helium，2026-12-18 起；之前用过 Neon、Hydrogen） | Codex CLI `gpt-6.2-sol` |
| 小判断：想不想听语音、点名谁、挑表情、单条补写、查资料、总结视频 | `gemini-3.8-flash`（`llm.model`） | `gemini-4-hydrogen` → `gemini-3.5-flash-lite` |
| 打分、涉政审查、审稿 | `gemini-3.1-flash-lite`（`llm.check_model`） | `llm.fallback_model` |
| 认图 | Codex CLI（GPT 识图，带图时才联网） | 上一行的 Gemini 接口 |
| 画图 | Codex CLI 的 image_gen，附角色三视图做参考 | — |

写稿模型在 `remote/douyin-comment-draft` 里的 `--model` 改；`llm` 那一组在 `config.json` 里改，改完重启服务才生效。谷歌高峰时 Hydrogen、Helium 偶尔回 503（服务忙），会自动换下一个。

## 部署

1. 把 `bot/` 放到服务器上，比如 `/home/ubuntu/douyin-bot`。
2. `cp config.example.json config.json`，把 `<填你自己的>` 换成你的模型地址和 key；`persona` 是助理的人设，按你的账号改。
3. 写稿用的 SSH：在 `~/.ssh/douyin-comment-cli/` 放私钥 `id_ed25519`、`known_hosts`，以及 `destination.json`（`{"host": "...", "port": 22}`）。写稿机那边给这个 key 只开放 `douyin-comment-draft` / `douyin-codex-comment-draft` 两个命令。
4. 环境变量 `DOUYIN_OWNER_NAME` 设成号主自己的抖音昵称（要和助理所在的账号互相关注），助理会认出主人。语音的话再 `cp personas/voices.example.json personas/voices.json` 填好音色编号。
5. 用 systemd 常驻：

   ```ini
   [Service]
   WorkingDirectory=/home/ubuntu/douyin-bot
   Environment=ADB_SERIAL=127.0.0.1:15555
   ExecStart=/usr/bin/python3 -u -B douyin.py events
   Restart=on-failure
   ```

6. 先用不发送的方式看效果：`python3 douyin.py auto --once --dry`。

### 常用命令

```
python3 douyin.py dump               # 看当前界面有哪些可点元素（排错第一步）
python3 douyin.py interact           # 列出互动消息
python3 douyin.py interact 2 "文本"   # 回复第 2 条
python3 douyin.py auto --once --dry  # 跑一轮，只生成不发送
python3 douyin.py events             # 线上用的常驻模式
```

## 开关

在 bot 目录里放这些空文件就打开，删掉就关：

| 文件 | 作用 |
|---|---|
| `video-page.enabled` | 从评论管理页回（没有它就翻互动消息） |
| `guest-personas.enabled` | 点名换人 |
| `voice-replies.enabled` | 语音回复 |
| `.comment-drawings-enabled` | 画图 |
| `voice-check.enabled` | 发语音前先放一遍核对（默认关） |
| `vision-gpt.off` | 认图跳过 Codex，直接用备用模型 |
| `wordless-replies.enabled` | 只发图、只发表情的评论也回（默认不回） |

## 速度上限

写在 `douyin_video_page.py` 开头：一天 420 条，白天每小时 20 条，0–7 点每小时 10 条。

注意，日志里写「发送成功」不代表评论真的落上了，发送面板收起来也不算数。助理会等发出满 3 分钟后再看「未回复」列表里这条还在不在；还在就当作被限，停下歇一阵。回得多的那天会歇到第二天 00:01，否则按 1、2、4 小时递增地歇，歇完先试一条。

## 改口味

- 先回哪些评论：`douyin_fun.py` 的 `RULE` 和及格线 `GOOD`。
- 不能说的词：`douyin_safety.py` 的 `UNSAID`（只管助理自己说的话，不管观众）。
- 涉政拦截：`douyin_safety.py` 的 `HARD`、`_SOFT`。
- 回评风格：`douyin.py` 的 `COMMENT_REPLY_RULES`，以及 `config.json` 的 `persona`。
- 客串角色：`personas/chatgpt.md`、`personas/claude.md`（仓库里是占位，自己写）。
- 主角的名字身份、外形、客串角色的语音口吻：搜 `<<占位：`，`douyin.py`、`douyin_comment_tasks.py`、`douyin_personas.py` 里各有几处。
- 抖音更新会换界面元素的编号：评论管理入口、评论行、回复按钮都是「认得的编号先用，认不得按位置和长相找」，在 `douyin_video_page.py` 开头的 `ROW_IDS` 那几行。

## 省额度的经验

CLI 每调用一次，固定要读上万 token 的自带说明，正文只有几十个字，所以花费主要看**调用次数**。合着写、现成回话库、名额攒够 6 个才开一轮、名额用完不翻页，都是为了少调几次。
