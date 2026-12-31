# 《酒鬼女神的酒诡》GameJack 1.0 桥接插件

把 [PUKEY GODDESS SHOT TRICK](https://store.steampowered.com/app/4150720/PUKEY_GODDESS_SHOT_TRICK/) 的菜单、酒桌、手牌和酒吧调查地点变成 AI 可以读取的状态与合法动作。Windows 实机通过 UE4SS 文件桥交互。macOS、Linux 和 Windows 均可运行离线模拟。仓库不含游戏、音画素材或反编译文件。

**模拟酒桌仅用于接入与流程演示，不代表实机完整胜负结算。** 演示使用固定酒杯组合和简化规则，达到酒量上限或没有后续动作时结束。双席轮流选杯用于 Mock 联调，实机目前由桥接脚本控制 `player_1`，尚未接管恶魔酒保。

## 本机试玩

需要 Python 3.10 及以上版本。在仓库根目录执行下列命令。使用刚创建的虚拟环境，首次安装需要联网。

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python pukey_spectator_web.py --mock --scenario duel --open-browser
```

Windows 可用 `start.bat -Mock`，或在 PowerShell 运行 `.\start_suite.ps1 -Mock -Scenario search`。启动器会在本项目的 `.venv` 安装 SDK。模拟模式不会安装 Mod 或启动游戏。默认网页在 [127.0.0.1:8780](http://127.0.0.1:8780/)，游戏服务为 `ws://127.0.0.1:8767`。端口占用时用 `--port` 调整网页，用 `--ws-port` 调整游戏服务。

网页先以观众身份连接，玩家入座后才出现酒桌。要在没有 API Key 的情况下看一次选杯，可另开终端，进入同一目录并激活虚拟环境，执行下列 Python 代码。此示例使用默认端口和空的单人模拟房间。

```python
import asyncio
from gamejack import GameJackClient

async def demo():
    async with GameJackClient("ws://127.0.0.1:8767") as p:
        joined = await p.connect(name="demo")
        assert joined["type"] == "joined", joined.get("code")
        first = await p.recv_frame()
        print(first["state"]["summary"])
        ack = await p.act("pick_cup", {"cup": "mid"}, seq=first["seq"])
        assert ack["ok"], ack.get("code")
        last = await p.recv_frame()
        assert last["seq"] == ack["seq"]
        print(last["state"]["summary"])

asyncio.run(demo())
```

观察酒量从 4/15 变成 9/15。点「时间轴」后从末尾播放，应先显示 4/15。点「重置模拟酒桌」后，观众留在原连接，画面清空并等待新玩家入座。断开普通玩家连接后，SDK 会暂时保留席位。要立刻换玩家或改用内置 AI，请先重置模拟房间。

- `--scenario search` 切换模拟酒吧。使用 `search_interact` 和动作表中的 `spot` 名称调查地点。
- `--players 2` 需要两个独立玩家连接。第二位酒保用 `bartender_pick_cup`。控制台自带一个 AI 驱动。
- 仅启动游戏服务可运行 `python pukey_gj_server.py --mock --port 8767`。旁观现有服务可运行 `python pukey_spectator_web.py --uri ws://127.0.0.1:8767 --open-browser`。独立观战页不能管理另一进程的服务选项或重置房间。
- 外部 MCP 客户端使用同一环境中的 `gj mcp --uri ws://127.0.0.1:8767 --session-file ""`。这是 SDK 的标准输入输出接口，省略会话文件选项时 SDK 可能保存重连凭据。控制台「接入 AI」里可复制配置。旧版 8781 HTTP 网关已移除。

## Windows 实机

1. 退出游戏，在 Steam 游戏目录 `PUKEY_GODDESS_SHOT_TRICK\Binaries\Win64\` 安装 [RE-UE4SS](https://github.com/UE4SS-RE/RE-UE4SS)。备份存档。
2. 双击 `start.bat`，或运行 `.\start_suite.ps1`。默认检测 Steam、安装或更新 `GameJackBridge`，启动服务并打开网页。也可通过 `install_mod.bat` 手动安装，再运行 `python pukey_spectator_web.py --with-server --open-browser`。自定义路径用 `--ipc-dir` 指向实际 Mod 的 `ipc` 目录。
3. 从 Steam 或「接入 AI」启动游戏。进入可交互界面后用内置 AI 或自己的 v1 客户端入座。关闭服务用 Ctrl+C。移除插件可使用 `uninstall_mod.bat`。
4. **必须同时升级 Lua、服务端及驱动**。旧脚本缺少 `state_seq`，服务端会拒绝过期或缺序号的快照。

桌面安装和发布打包为 Windows 专用。构建用现有的 PyInstaller 工具链执行 `tools/build_exe.ps1`。发布流程会跑离线测试、双模式 `gj check` 和 Windows 可执行文件启动检查。

## 内置 AI

「接入 AI」支持 OpenAI 兼容接口与 Anthropic Messages。发送给模型的内容包含规则、当前玩家可见信息和手动指令。使用付费服务会产生用量。密钥只用于当前驱动请求，请勿把密钥写进提示词、指令或录制文件。

- 驱动从 `joined.capabilities.error_recovery` 读取恢复模式。网页修改恢复模式在下次入座时生效。`stop` 首次拒绝即终止并显示错误。`legal_list` 按回执中的动作表纠正，`silent` 不附动作表。连续失败上限默认为 5，可在高级设置调为 1 到 100，达到后暂停。
- 决策期间持续接收推帧。帧号、状态或动作表变化时丢弃旧决定。仅需等待动画时优先等待推帧，4 秒未变化再用 `wait` 刷新，不请求模型。
- 重启先关闭旧连接，用原席位凭证重连。旧 HTTP 请求可能仍在模型供应商处完成，其返回值不会出招或改写新批次统计。单次指令首次交给模型即消费，持久指令保留到清空或重置模拟房间。
- 顶部「未接入」「运行中」「已暂停」「异常」反映内置驱动。外部 MCP 玩家单独运行，不受此暂停开关控制。默认从合法动作中移除标记为高危的菜单按钮。

### 控制 AI 思考与意图的可见范围

双击 `start.bat` 或 EXE 时，思考展示默认关闭。需要解说时，在「接入 AI」的「API Key 直玩」中找到「AI 思考与意图」，**入座前**选择「所有观众可见」并确认，再启动 AI。右栏会标明当前范围。关闭时仍显示动作和用量。

| 启动参数 | 观众能看到什么 |
| --- | --- |
| `--expose-thoughts off`（默认） | 不展示说明。内置 AI 的工具参数只包含动作名与参数，提示词不再要求生成解说。 |
| `--expose-thoughts restricted` | 授权的玩家视角仅接收该席位的说明，上帝视角接收全部席位的说明。需配置观战凭证。 |
| `--expose-thoughts public` | **未经认证的公开观众也能查看并录制各席位的说明。** 模型可能提及手牌或指令，敏感对局请保持关闭。 |

例如 `start.bat -Mock -ExposeThoughts public`、`PukeyGoddess-AI-Windows.exe --expose-thoughts public` 或 `python pukey_spectator_web.py --mock --expose-thoughts public`。命令行显式指定公开时直接生效。`--strict-isolation`（PowerShell 用 `-StrictIsolation`）优先级最高，禁用受限视角并锁定展示为关闭。

内置 AI 每次入座读取 `joined.capabilities.thoughts`，仅提交模型在动作中明确提供的简短目标与判断依据。SDK 按策略在观战帧附加 `intents` 和 `thoughts`，玩家帧不含这些字段。内置服务切换范围前需停止 AI、断开其他玩家，切换时会清空内存时间轴和上一轮说明，已导出的文件不受影响。使用 `--uri` 时由外接游戏服务管理展示权限，控制台开启严格隔离只约束本地显示、记录和内置 AI，无法改变外部服务对其他观众的分发策略。

## 1.0 协议与权限

目标为 [v1 RFC 草案](https://github.com/Chunmyao/gamejack-protocol/blob/03e612f00a6cafa3dca11b505ac4c33f6d848fd5/spec/RFC-1.0.zh-CN.md) 和[同版 Schema](https://github.com/Chunmyao/gamejack-protocol/blob/03e612f00a6cafa3dca11b505ac4c33f6d848fd5/spec/gamejack-1.0.schema.json)。`requirements.txt` 固定该提交的 Python SDK，运行时只有 SDK 和标准库，WebSocket 库由 SDK 管理。也可安装同级 v1 检出的版本 `python -m pip install ../gamejack-protocol/sdk/python`。参考实现见该提交的 `examples/game_2048.py`、`examples/ai_driver_2048.py` 与 `examples/mini_poker.py`。

| 文件 | 责任 |
| --- | --- |
| `pukey_game.py` | `GameAdapter`、可见性、动作、事件、演示后端。共享状态使用 `player` 和 `bartender`，给 SDK 的全知投影保留 `state.players`。 |
| `pukey_gj_server.py` | `GameJackServer` 子类与无参游戏类工厂，管理房间、IPC 变化和回环检查。使用的 SDK 内部推帧接口随版本固定。 |
| `pukey_ipc.py`、`ue4ss_mod/GameJackBridge/scripts/main.lua` | 文件桥、命令有效期、菜单二次核对和结算同步。Lua 保留明确返回的不可交互状态。 |
| `builtin_ai_driver.py`、`pukey_spectator_web.py` | 通过 `GameJackClient` 入座或观战，提供本地控制台、回放、指令和重置。 |

仅接受 v1 消息。以 `{"type":"join","v":"1.0"}` 入座，`joined` 返回规则、能力和个人凭证。`frame` 包含 `seq`、`state`、`actions`，可附 `self`、`events`、`phase`。仅在动作表非空时发送 `action`，使用决策时的 `seq` 和唯一 `id`。选杯参数为 `{"cup":{"type":"enum","values":["left","mid","right"]}}`，实际可选值由当前动作表决定。桥接层将 `mid` 映射到游戏槽位 `center`。对象参数用 `properties`。

`ack.seq` 指向结算帧，重发相同成功动作可得到 `duplicate`。局内拒绝码限定为 `stale_frame`、`illegal_action`、`invalid_params`、`not_your_turn`、`seat_invalid`，控制错误走 `error`。`sync` 只读。模拟局内 WS `reset` 保留玩家并递增帧号。控制台 `POST /mock/reset` 会停止驱动，清空指令、回放和旧席位凭证，替换房间并推送 `phase="waiting", seq=0`。

Lua 先写完整临时文件并重命名为 `state.json`，再写入同一 `state_seq` 的 `ack.json`。Windows 的重命名不允许覆盖时，先保留完整的 `.previous`，再换入新文件。主路径在两次重命名之间可能短暂缺失，Python 会读取完整备用文件并复查序号。选杯还需观察到游戏状态变化。4 秒内未等到符合条件的快照会返回失败，不能据此认定游戏内操作没有发生，重试前先检查当前状态。

实机模式下，独立线程串行执行 SDK 房间逻辑和文件桥轮询。等待 Lua 期间，网络线程仍响应 `/health` 和 WebSocket 心跳。后续动作、`sync`、状态查询和房间设置会等待本次结算完成。服务关闭时也会等待在途命令结束。离线测试用临时文件模拟慢回执，实际选杯动画耗时需在 Windows 游戏内测量。

### 本机与 Hub 配置

- 默认只监听 `127.0.0.1` 并检查 Host 和 Origin。控制台支持 `--host localhost` 和 `--host ::1`，后者对应 `http://[::1]:8780/`。游戏服务的监听地址和端口单独设置。支持 `GJ_HOST`、`GJ_PORT`、`GJ_PLAYERS`、`GJ_MOCK=1`、`GJ_SCENARIO`、`GJ_IPC_DIR` 和 `GJ_ERROR_RECOVERY`。
- 默认公开观战。Hub 注入独立的 `GJ_SPECTATOR_TOKEN` 后，可用 `join.token` 申请 `view="seat"`（另需 `seat`）或 `"omniscient"`，均只读。内嵌网页可用 `--allow-omniscient` 生成临时凭证。界面以服务确认的 `joined.view` 为准。
- 游戏服务的 `GET /health` 为无凭证探活。其余数据接口用 `Authorization: Bearer <token>`，拒绝 URL 令牌，默认无 CORS。`GET /query/state` 返回对应视角，`GET /query/hand` 仅玩家一可用，未知 `/assets/` 资源返回 404，模拟局结束后可访问 `GET /replay`。
- 独立模拟服务只有同时设置 `--allow-debug`（或 `GJ_ALLOW_DEBUG=1`）和独立的 `GJ_DEBUG_TOKEN` 才启用 `POST /debug/state`，仅接受有界整数 `coins`、`player_alc` 和 `bartender_alc`。调试凭证不得与观战凭证相同。
- 网页只在本机使用，首页提供该进程控制台的独立 Bearer 凭证。请勿端口转发。导出的回放和 `--record-jsonl` 文件可能包含指令、手牌与受限视角信息。切换视角会清空内存时间轴，已经写到磁盘的文件不会清除。

## 离线验证

```sh
python test_pukey_server.py
python check_mock.py
```

第一个命令发现所有 `test_*.py`。原测试 1–10 位于 `test_pukey_server.py`，原第 11 组假模型测试在 `test_driver_v1.py`。驱动测试覆盖审查 #1、#2、#4、#5，`test_ipc_v1.py` 覆盖 #1、#3、#11，服务端和 `test_web_v1.py` 覆盖 #6–10。测试只使用回环地址、临时 IPC 和本地假模型。

`schema_checks.py` 用标准库执行固定 Schema 中出现的校验关键字，并检查 SDK 发出的协议消息。存在同级 `gamejack-protocol` 时还会比对 SDK 内置 Schema 与规范源文件，运行正反例。第二个命令使用动态端口，分别对单人和双人新房间运行独立的 `gj check ws://127.0.0.1:<port> --players N`，保留 Origin 与 HTTP 检查。不要在正在使用的房间上运行黑盒验收。

已有 Node.js 时可额外运行 `python test_web_v1.py --smoke-js | node`，验证实际网页脚本的回放、视角清理和四态展示。Windows 游戏与 UE4SS 实机还需单独验证。

[MIT License](LICENSE)
