# pukey-goddess-gj-mod

Steam 版《酒鬼女神的酒诡》（**PUKEY GODDESS SHOT TRICK**）的 **GameJack** 协议适配器。

已完成轻量化迁移：本仓库只保留游戏侧桥接层（UE4SS Lua 注入、文件 IPC 与 `GameJackInHost` + `AgentBackend` 适配器）；可视化控制台、多模型 AI 驱动、MCP 服务、回放与分屏对比统一交给 **`gamejack-dock`** 托管。

## 组件结构

- `ue4ss_mod/GameJackBridge/scripts/{main,json}.lua`：UE4SS 注入与文件 IPC 桥（`state.json` / `cmd.json` / `ack.json`）
- `pukey_ipc.py`：Windows 共享读、`state_seq` 单调防回退与发布屏障
- `pukey_game.py`：16 个离散动作定义（`ACTION_DEFS_PUKEY`）、视角隔离投影（`player_1` / `player_2`）、高危菜单保护与离线 `MockStateBackend`
- `pukey_gj_server.py`：默认仅回环监听的 WebSocket 服务端，支持动态 `GJ_PORT` 与本机零密钥自动发现
- `mod_manager.py` / `install_mod.bat` / `uninstall_mod.bat` / `deploy.ps1`：Mod 自动定位、安装与卸载

## 快速开始

> 前置要求：游戏目录 `PUKEY_GODDESS_SHOT_TRICK\Binaries\Win64\` 下已安装 RE-UE4SS。

```powershell
# 1. 安装依赖（若同级存在 gamejack-protocol/.venv 可直接复用）
python -m pip install -r requirements.txt

# 2. 启动适配器（真机 IPC + 自动装/更新 Mod）
.\start.bat

# 或启动离线 Mock 演示（支持 --scenario search 与 --players 2）
python pukey_gj_server.py --mock --port 8767
```

启动后打开 **`gamejack-dock`**，在「运行中实例」即可自动发现 `pukey-goddess` 并一键接入 AI / MCP / 回放；也可在 `gamejack-dock/games.example.json` 中由 Dock 直接托管拉起。

## 验收与测试

```powershell
python test_pukey_server.py   # 适配器、动作门控、视角隔离、自动发现与一致性回归
python test_ipc.py            # FileIPCBackend 与 Lua 契约回归
python check_mock.py          # 对 1P / 2P Mock 服务运行黑盒 `gj check`
```

## 许可

MIT（见 `LICENSE`）。
