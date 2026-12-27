---
description: Repository Git synchronization workflow (auto pull before tasks, auto commit and push after verified changes).
---

# GitHub 自动同步规则

在本仓库（`pukey-goddess-gj-mod`）中工作时，默认遵守以下两条规则：

1. **每次执行任务前，先从 GitHub 拉取最新代码**
   - 在修改代码或文档之前，先执行 `git pull --rebase origin main`（或当前追踪分支）。
   - 如果本地存在未提交改动或拉取发生冲突，先向用户说明并等待确认，**严禁**静默执行 `git reset --hard` 或丢弃本地改动。

2. **每次改动验证通过后，自动提交并推送到 GitHub**
   - 完成修改并通过对应测试/校验后，确认没有敏感密钥或应忽略目录（如 `.env`、`dump/`、`third_party/`、`tools/*.zip`、`ipc/`、`__pycache__/`、`*.log`）混入，直接执行 `git add`、`git commit` 与 `git push origin main`（无需再逐次询问确认）。
   - 如果远端有新提交导致推送被拒，先安全执行 `git pull --rebase origin main` 后再推送；若出现冲突则停止并通知用户。
