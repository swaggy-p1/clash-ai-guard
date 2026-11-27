# Clash AI Guard

AI 流量 fail-closed 守护：代理节点坏掉时自动切断 AI 流量，保护你的 AI 会员账号（Antigravity / ChatGPT / Claude / Gemini 等）不被劣质节点触发的风控连坐；节点恢复后自动切回，全程系统桌面通知。

## 为什么需要它

走代理使用 AI 服务时，最怕的不是断网，而是**静默劣化**：后台节点丢包、超时、IP 被标记，而你的 AI 会话还在持续用这个坏节点发请求——轻则对话中断，重则触发会员账号风控。

本工具的策略是 **fail-closed（故障即切断）**：

- 宁可让 AI 流量直接断掉（fail-closed），也不让它继续走坏节点（fail-open）
- Clash 本体挂掉时，应用连接的是 dead local port，天然 fail-closed，不会有直连泄漏

## 工作原理

```
                ┌──────────────────────────────┐
                │  Clash selector: 🛡️ AI 守护   │
                │  (只含真实节点 + REJECT)       │
                └──────────────┬───────────────┘
                               │
   每 10s 测速当前节点 ─────────┤  ai-guard.service (systemd --user)
   通过控制器 unix socket        │
                               │
   连续 2 次失败 ──→ 切到 REJECT + 断开组内全部连接 + 桌面通知
   连续 3 次成功 ──→ 自动切回之前的节点 + 桌面通知
   第 1 次失败   ──→ 立刻桌面预警（不用等切断）
```

- 分组是普通 `select` 类型，只包含真实节点和 `REJECT`，**没有 DIRECT、没有 url-test**，任何自动策略都不会绕过它
- 测速用 Clash 控制器 API（unix socket 优先，TCP 9097 兜底），守卫自身不依赖代理可用性
- 多测速地址容错：`gstatic 204` 主 + `google 204` 备，任一通即判定健康，减少误杀
- 测速超时 15s，避免家宽节点的正常抖动触发误切断
- 状态持久化（`state.json`）+ 文件锁，重启守护进程不丢状态，也不会出现双实例竞争

## 前提条件

- Linux + systemd user session
- Clash Verge Rev（或任何暴露 mihomo 控制器的 Clash 内核，默认探测 unix socket 和 `127.0.0.1:9097`）
- `notify-send`（桌面通知，可选但推荐）
- Clash 配置中已有一个 selector 分组（默认名 `🛡️ AI 守护`），把 AI 相关流量路由进去

### Clash 侧配置示例

在 Clash 配置（或 Verge 的 Merge/Script 增强）中加入：

```yaml
proxy-groups:
  - name: "🛡️ AI 守护"
    type: select
    proxies:
      - REJECT          # 放最前，缓存丢失时默认 fail-closed
      - 你的节点A
      - 你的节点B
      # ... 只放真实节点，不要 DIRECT / url-test

rules:
  # 本地/局域网先放行（进程规则内部通信需要）
  - IP-CIDR,127.0.0.0/8,DIRECT,no-resolve
  - IP-CIDR,192.168.0.0/16,DIRECT,no-resolve
  # AI 域名进守护分组
  - DOMAIN-SUFFIX,openai.com,🛡️ AI 守护
  - DOMAIN-SUFFIX,chatgpt.com,🛡️ AI 守护
  - DOMAIN-SUFFIX,claude.ai,🛡️ AI 守护
  - DOMAIN-SUFFIX,anthropic.com,🛡️ AI 守护
  - DOMAIN-SUFFIX,gemini.google.com,🛡️ AI 守护
  - DOMAIN-SUFFIX,antigravity.google,🛡️ AI 守护
  # 也可以按进程匹配，兜住未知 AI 端点
  - PROCESS-NAME,language_server,🛡️ AI 守护
```

## 安装

```sh
git clone https://github.com/<you>/clash-ai-guard.git
cd clash-ai-guard
./install.sh
```

或手动：

```sh
install -Dm755 ai-guard.py ~/.local/bin/ai-guard.py
install -Dm644 ai-guard.service ~/.config/systemd/user/ai-guard.service
systemctl --user daemon-reload
systemctl --user enable --now ai-guard.service
```

## 配置（环境变量）

| 变量 | 默认值 | 说明 |
|---|---|---|
| `AI_GUARD_GROUP` | `🛡️ AI 守护` | 守护的 selector 分组名 |
| `AI_GUARD_INTERVAL` | `10` | 检查间隔（秒） |
| `AI_GUARD_FAIL_THRESHOLD` | `2` | 连续失败多少次后切断 |
| `AI_GUARD_RECOVER_THRESHOLD` | `3` | 连续成功多少次后切回 |
| `AI_GUARD_DELAY_URLS` | gstatic/google 204 | 逗号分隔的测速地址，任一通即健康 |
| `AI_GUARD_DELAY_URL` | — | 单测速地址覆盖（调试用） |
| `AI_GUARD_DELAY_TIMEOUT_MS` | `15000` | 单次测速超时 |
| `AI_GUARD_CONTROLLER` | 自动探测 | 如 `unix:/path/to.sock` 或 `127.0.0.1:9090` |
| `AI_GUARD_SECRET_FILE` | Verge Rev 配置路径 | 读取控制器 `secret:` 的文件 |
| `AI_GUARD_STATE_DIR` | `~/.local/state/ai-guard` | 状态与日志目录 |

环境变量可在 service 文件里加 `Environment=` 设置。

## 使用

```sh
systemctl --user status ai-guard        # 服务状态
python3 ~/.local/bin/ai-guard.py --status   # 守护状态（当前节点/健康度/计数器）
python3 ~/.local/bin/ai-guard.py --once     # 单次检查
python3 ~/.local/bin/ai-guard.py --once --dry-run   # 只看动作不实际切换
tail -f ~/.local/state/ai-guard/guard.log   # 实时日志
```

通知时间线（以默认参数为例）：

1. 节点第 1 次测速失败 → **立刻**桌面预警
2. 连续 2 次失败（约 20~30s）→ 切到 REJECT，断开 AI 组内全部连接，桌面弹窗
3. 节点连续 3 次测速恢复（约 30~40s）→ 自动切回，桌面弹窗

## 卸载 / 回滚

```sh
systemctl --user disable --now ai-guard.service
rm ~/.config/systemd/user/ai-guard.service ~/.local/bin/ai-guard.py
systemctl --user daemon-reload
rm -rf ~/.local/state/ai-guard
```

## 可选：Antigravity fail-closed 启动器

[extras/antigravity-guard](extras/antigravity-guard) 是一个启动包装器：强制 Antigravity 走 Clash 混合端口（默认 `http://127.0.0.1:7897`），Clash 没运行时应用无直连回退，同样 fail-closed。按需修改其中的 `APP_BIN` 路径后放到 `~/.local/bin/antigravity` 替换原启动入口。

## 设计取舍

- **恢复故意比切断慢**：切断 2 次确认，恢复要 3 次连续健康，防止节点抖动时来回横跳
- **多测速地址取"或"**：单个测速域名抽风不会误杀健康节点；节点真挂时两个地址同时失败
- **只动 selector 选择，不改配置**：守卫通过控制器 API 切换分组，不写 Clash 配置文件，Clash 重启后选择由 Verge 持久化机制接管
- **手动选 REJECT 不会被覆盖**：如果你手动把分组切到 REJECT，守卫识别为人工操作，不干预

## License

[MIT](LICENSE)
