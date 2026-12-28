# 《酒鬼女神的酒诡》GameJack 桥接插件

这是一个给《酒鬼女神的酒诡》（*PUKEY GODDESS SHOT TRICK*）准备的 **GameJack v0.4** 接口（向后兼容 `0.2` / `0.3` 同主版本族），用来把游戏画面背后的数据翻译给 AI，并把 AI 的操作传回游戏里。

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
| `pukey_gj_server.py` | 对外服务（Python）：把插件数据转成标准 GameJack v0.4 接口（默认端口 `8767`，支持 `--players 1` 或 `2`、结算回执 `settled_frame_id` / `feedback` 与 `get_asset` 标准错误响应） |
| `pukey_spectator_web.py` | 旁观与人类指挥台网页 UI：支持普通/上帝视角切换、SSE 实时状态流、人类指令下发与回放导出 |
| `test_pukey_server.py` | 离线测试脚本：不用开游戏也能验证酒桌防剧透、3D 探索点位、双座位隔离、v0.4 结算回执与黑盒体检 |
| `deploy.ps1` | 一键部署脚本：把 `GameJackBridge` 复制到游戏目录并启用 |
| `dump/` | 之前导出的游戏结构文件（不提交到 Git） |
| `third_party/` | 调研时下载的 3 个参考项目（不提交到 Git） |

---

## 3D 探索房间怎么处理

AI **不需要**像人一样搓方向键、转镜头。插件直接把 3D 酒吧房间翻译成一个**可调查地点列表**（比如留声机、酒架、返回吧台的门，以及剩余可调查次数），AI 只需要发一条 `search_interact(spot)` 指令，插件就会帮它前往并触发调查。

---

## 不用开游戏也能测试

在 `pukey-goddess-gj-mod/` 目录下运行全部 4 组离线测试（含单人 & 双人黑盒体检）：

```powershell
..\gamejack-protocol\.venv\Scripts\python.exe test_pukey_server.py
```

也可以单独启动模拟服务试玩：

```powershell
# 单人酒桌对决模拟（1 杯明牌、2 杯暗牌）
..\gamejack-protocol\.venv\Scripts\python.exe pukey_gj_server.py --mock --players 1 --scenario duel --port 8767

# 3D 探索房间模拟
..\gamejack-protocol\.venv\Scripts\python.exe pukey_gj_server.py --mock --players 1 --scenario search --port 8767

# 双座位模拟（人类 + 恶魔酒保，严格双向隔离）
..\gamejack-protocol\.venv\Scripts\python.exe pukey_gj_server.py --mock --players 2 --scenario duel --port 8767
```

---

## 以后开游戏怎么用

1. 如果改过 `ue4ss_mod/GameJackBridge/` 里的文件，先运行一次 `.\deploy.ps1`（目前已部署启用，不用重复运行）。
2. 从 **Steam** 正常启动《酒鬼女神的酒诡》。
3. 启动对外服务（当前先接人类位）：
   ```powershell
   ..\gamejack-protocol\.venv\Scripts\python.exe pukey_gj_server.py --port 8767
   ```
4. 让支持 GameJack 的 AI 客户端或 MCP 网关连接 `ws://127.0.0.1:8767` 即可。

---

## 当前状态

- ✅ 已升级至 GameJack `v0.4`（兼容 `0.2`/`0.3`）：新增 `action_ack.settled_frame_id`、`action_ack.feedback` 结算反馈枚举与 `get_asset` 标准响应。
- ✅ 游戏内插件已更新并部署启用，支持酒桌、菜单/对话、3D 探索地点列表，并预留了恶魔位数据结构。
- ⏳ 实机操作验证和第二步“拦截并接管恶魔行动”等你想开游戏的时候再推进。
