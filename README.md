# 《酒鬼女神的酒诡》GameJack 桥接插件

这是一个给《酒鬼女神的酒诡》（*PUKEY GODDESS SHOT TRICK*）准备的 **GameJack v0.4** 接口（向后兼容 `0.2` / `0.3` 同主版本族），用来把游戏画面背后的数据翻译给 AI，并把 AI 的操作传回游戏里。

## 相关链接

- **原版游戏（Steam）**：[PUKEY GODDESS SHOT TRICK](https://store.steampowered.com/app/4150720/PUKEY_GODDESS_SHOT_TRICK/)
- **协议主仓库**：[Chunmyao/gamejack-protocol](https://github.com/Chunmyao/gamejack-protocol)
- **前置依赖**：[UE4SS-RE/RE-UE4SS](https://github.com/UE4SS-RE/RE-UE4SS)（安装于游戏目录 `PUKEY_GODDESS_SHOT_TRICK\Binaries\Win64\`）
- **Windows 单文件版下载**：[GitHub Releases](https://github.com/Chunmyao/pukey-goddess-gj-mod/releases)

> **免责声明**：本仓库仅提供开源桥接插件与协议适配器，不包含任何游戏本体、美术/音频素材或反编译文件；请先通过 [Steam](https://store.steampowered.com/app/4150720/PUKEY_GODDESS_SHOT_TRICK/) 支持正版游戏。

## 开发路线（两步走）

1. **第一步（当前）**：先把**人类玩家位（`player_1`）**跑通——菜单/开局、酒桌对决、以及 3D 酒吧探索房间。
2. **第二步（已预留结构）**：再把**恶魔酒保位（`player_2`）**接进来，实现「真人 vs AI 恶魔」或「两个 AI 互灌」。

> **防作弊原则**：
> - 洗牌后没翻开的酒杯、以及探索房里没调查过的点位，**绝不会提前透露给 AI 或普通观众**；只有上帝视角观战者能看到全部真相。
> - 双座位模式下，人类和恶魔各自只能看到自己知道的信息（恶魔看不到玩家手牌，也看不到只对玩家翻开的酒杯）。

---

## 里面有什么

| 文件 / 目录 | 作用 |
| :--- | :--- |
| `ue4ss_mod/GameJackBridge/` | 放进游戏里的插件（Lua）：读取界面、酒桌、双方醉酒值、手牌、3D 探索房间交互点，并执行动作 |
| `pukey_gj_server.py` | 对外服务（Python）：把插件数据转成标准 GameJack v0.4 接口（默认端口 `8767`，支持 `--players 1` 或 `2`、结算回执 `settled_frame_id` / `feedback`、`get_asset` 标准响应与 `capabilities.error_recovery: "legal_list"`） |
| `pukey_spectator_web.py` | 旁观与人类指挥台网页 UI：支持 AI/上帝视角切换、同屏对比、回放时间轴/导入导出、人类导演指令与「接入 AI」统一弹窗（API Key 直玩 / MCP 配置 / Mod 管理） |
| `mod_manager.py` / `install_mod.bat` / `uninstall_mod.bat` | Steam 游戏目录自动探测与 UE4SS Mod 一键安装/卸载/启动 |
| `builtin_ai_driver.py` | 内置多模型 AI 玩家驱动（支持 DeepSeek / OpenAI / Gemini / Anthropic Claude / OpenRouter / 自定义 OpenAI 兼容端点，API Key 仅驻留内存，支持 `legal_list` 拒单自纠） |
| `start.bat` | 玩家向一键启动器：自动准备虚拟环境、检测并更新 Mod、同时拉起 GameJack 服务（`8767`）与网页指挥台（`8780`） |
| `start_suite.ps1` / `start_suite.bat` | MCP 套件启动器：同时拉起 `pukey_gj_server.py`（8767）、`pukey_spectator_web.py`（8780）与 `mcp_http_gateway.py`（8781），Ctrl+C 自动清理后台进程 |
| `test_pukey_server.py` | 11 组离线测试套件：覆盖防剧透、双座位黑盒体检、3D 探索、技能/规则描述与弃牌门控、v0.4 `error_recovery` 与内置 AI 假 LLM 端到端闭环 |
| `deploy.ps1` | 开发期快速部署脚本：把 `GameJackBridge` 复制到游戏目录并启用 |
| `.github/workflows/release.yml` | GitHub Actions 自动测试与打包流程：推送 `v*` 标签时构建 Windows 单文件版（`PukeyGoddess-AI-Windows.exe`）与脚本压缩包 |
| `LICENSE` | MIT 开源协议 |
| `dump/` | 之前导出的游戏结构文件（不提交到 Git） |
| `third_party/` | 调研时下载的 3 个参考项目（不提交到 Git） |

---

## 3D 探索房间怎么处理

AI **不需要**像人一样搓方向键、转镜头。插件直接把 3D 酒吧房间翻译成一个**可调查地点列表**（比如留声机、酒架、返回吧台的门，以及剩余可调查次数），AI 只需要发一条 `search_interact(spot)` 指令，插件就会帮它前往并触发调查。

---

## 不用开游戏也能测试

在 `pukey-goddess-gj-mod/` 目录下运行全部 11 组离线测试（含单人 & 双人黑盒体检与内置 AI 假 LLM 闭环）：

```powershell
..\gamejack-protocol\.venv\Scripts\python.exe test_pukey_server.py
```

也可以一键启动整套模拟服务 + 旁观网页 + MCP 网关试玩：

```powershell
# 一键模拟酒桌对决（自动打开旁观网页）
.\start_suite.ps1 -Mock -Scenario duel

# 一键模拟 3D 探索房间
.\start_suite.ps1 -Mock -Scenario search
```

---

## 玩家一键启动（内置 AI 模式）

1. 确保游戏目录 `PUKEY_GODDESS_SHOT_TRICK\Binaries\Win64\` 下已安装 [RE-UE4SS](https://github.com/UE4SS-RE/RE-UE4SS)。
2. 选择以下任一方式启动：
   - **免 Python 单文件版（推荐）**：前往 [GitHub Releases](https://github.com/Chunmyao/pukey-goddess-gj-mod/releases) 下载 `PukeyGoddess-AI-Windows.exe`，直接双击运行（自动更新 Mod、启动内嵌 GameJack 服务并打开观战控制台）。
   - **源码/脚本版**：直接双击 `start.bat`（会首次自动创建本地 `.venv`、更新 `GameJackBridge` Mod、启动 `8767` 服务并自动打开本地 `8780` 端口的网页指挥台）。
3. 在网页顶部点击 **「接入 AI」**，在 **「API Key 直玩」** 页签下可一键 **「启动游戏」**、选择模型服务商并填入 API Key（仅驻留当前进程内存，不落盘），点击 **「启动内置 AI」** 即可开始观战与实时发指令。
4. 如需单独安装或卸载 Mod，可分别双击 `install_mod.bat` / `uninstall_mod.bat`。

## 外部 MCP 客户端模式（如 Muse / Claude Code）

1. 如果改过 `ue4ss_mod/GameJackBridge/` 里的文件，先运行一次 `.\deploy.ps1` 或双击 `install_mod.bat`。
2. 从 **Steam** 正常启动《酒鬼女神的酒诡》。
3. 双击 `start_suite.bat` 或运行 `.\start_suite.ps1` 一键拉起服务端（`8767`）、旁观网页（`8780`）和 MCP 网关（`8781`，令牌保存在 `mcp_token.txt`）。
4. 让支持 GameJack 的 AI 客户端连接本地 `8767` 端口（WS）或 `8781` 端口的 `/mcp` 端点即可；按 `Ctrl+C` 会自动收尾关闭后台进程。

---

## 当前状态

- ✅ 已升级至 GameJack `v0.4`（兼容 `0.2`/`0.3`）：落地 `action_ack.settled_frame_id`、`action_ack.feedback`、`get_asset` 标准响应及 `capabilities.error_recovery: "legal_list"` 拒单合法表自纠。
- ✅ `player_1` 完整单人实机闭环已跑通（标题/菜单防误触 → 3D 酒吧探索 → 酒桌决斗与洗牌防剧透 → 手牌/恶魔规则中文描述与弃牌门控 → 败北过场与确认弹窗 → 成长结算与返回标题），离线测试 11/11 全过。
- ✅ 已对齐玩家向开箱体验：提供 `mod_manager.py`、`builtin_ai_driver.py`、`start.bat` / `install_mod.bat` / `uninstall_mod.bat` 与对齐 `wordgame-gj-mod` 的旁观/回放/接入 AI 控制台。
- ⏳ 第二步“拦截并接管恶魔行动（`player_2`）”预留结构已就绪，暂缓推进。

---

## 安全与隐私默认值

- 服务端默认仅监听本机回环地址 `127.0.0.1`，WebSocket 与网页控制台默认校验 `Host` / `Origin`；网页 `POST` 控制接口校验 `X-GJ-Token`。
- 全知观战（`omniscient`）默认关闭，在线座位默认拦截无凭证顶号（`seat_occupied` / `room_full`）。
- 内置 AI 填入的 API Key 仅保存在当前进程内存中，不写入磁盘、不进入回放文件。

---

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。
