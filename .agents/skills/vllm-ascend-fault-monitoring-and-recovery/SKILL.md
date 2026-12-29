---
name: vllm-ascend-fault-monitoring-and-recovery
description: 为已验收的部署的模型服务初始化故障监控，持续探测容器或裸机进程、NPU、readiness、日志和业务状态，并由 Agent 复核事件、选择恢复范围、执行恢复和完成验收。
---

# vLLM-Ascend 故障监控与恢复技能

本 skill 面向已经部署完成、已经通过验收，或需要接管已有部署的 vLLM-Ascend 服务。它负责监控初始化、故障证据收集、事件通知、Agent 诊断、恢复和恢复后验收；不负责首次部署，也不把恢复动作交给常驻监控进程。

监控进程只执行探测、状态持久化和 HTTP 事件上报。基础探针连续 3 个完整巡检轮次健康，且历史事件中的真实 `business_failed` 已由相关业务探针至少成功确认一次时，监控进程可以将 `detected`、`failed` 或 `waiting_for_user` 事件标记为 `recovered_observed` 并释放故障合并组；这不是 Agent 的完整验收结论，`recovered` 仍只由 Agent 完成完整验收后写入。Agent 必须复核事件证据后，决定是原地重启服务进程、恢复实例组、重建容器、迁移节点、降级恢复还是等待用户裁决。

## 适用入口

- 多机部署 Skill 完成普通多机或 PD 分离部署并通过服务验收后接入监控；
- 用户要求为已经运行的服务接入监控时，先核对实际部署命令、节点、deployment_mode、容器或进程、设备和服务角色，再初始化监控；
- Pi 会话恢复后，重新登记 deployment key、对账未解决事件并接管监控处理。

## 执行流程

1. 确认部署已经通过验收，或完成已有部署的实机核对和接入验收；
2. 生成独立的 `monitor-manifest.json`，为每个可独立恢复的模型服务分配 `deployment_key`；
3. 按清单配置 deployment_mode、进程、容器或裸机进程、NPU、readiness、日志和业务探针；需要定时上下线的服务再配置 `availability_schedule`，没有该字段的服务按常驻在线服务监控；
4. 登记 Pi Fault Events 路由并确认 `/health` 返回当前 deployment key；看板使用 SSH Pull 时不登记 Collector 地址；
5. 复制并启动 systemd 监控单元，确认 `monitor-state.json` 和心跳正常；
6. 收到事件后读取 incident、部署报告和命令记录，重新复核现场，并按本 Skill 的历史复盘要求检查以前的相似事件；
7. 选择最小安全恢复范围，执行恢复并完成 readiness、通信、模型身份和真实 completion 验收；
8. 更新 incident 状态：通过控制宿主机上的 `vllm_fault_monitor.py --update-incident` 共享入口写入 Agent 字段。该入口会按 incident 加锁、重新读取最新文件，只更新 `agent_status`、`diagnosis`、`recovery_plan`、`recovery` 和 `validation`，并保留 Monitor 的 `monitor_status`、signals、观测和证据。中央看板由 SSH Pull 在下一轮读取事件文件更新；当 Agent 状态相对上一次拉取发生变化时，Collector 同步追加一条 `pi_agent` 时间线，不再从 Agent 直接推送状态。服务停止时先停监控，再按逆依赖顺序停止服务。

需要汇聚多个控制宿主机的状态时，在中央机器启动 Collector 模式：

~~~bash
python3 dashboard/ssh_pull_collector.py \
  --config /etc/boom-dashboard/ssh-pull-config.json \
  --database ./dashboard-data/collector.db

python3 dashboard/dashboard_server.py --source collector --database ./dashboard-data/collector.db --bind 0.0.0.0 --port 8787
~~~

中央服务器每 30 秒按独立配置主动 SSH 到各控制宿主机，调用监控脚本的只读
`--export-dashboard` 导出并写入 Collector SQLite，不使用 `root` 的 `~/.ssh/config`，也不要求
被监控机器能够连接中央服务器。Pi 可以连接中央服务器，因此收到新 incident 后立即把故障事件
转发给 Agent，后续诊断、恢复方案和验收状态先写入事件文件，再由中央 SSH Pull 读取；网页每 10 秒只读取中央
SQLite。SSH 失败只标记采集链路不可达并保留上次数据，不直接判定模型服务故障。
本地离线排查可使用 `--source files --root <path>`。面板不执行探测、不执行恢复，也不采集真实
业务吞吐、请求量或网关指标。

详细字段契约、探测规则、事件状态、恢复策略和会话恢复流程见 [故障监控与恢复](references/fault-monitoring-and-recovery.md)。

## 目录职责

- `scripts/vllm_fault_monitor.py`：常驻探测进程，只探测和上报，不执行服务恢复；
- `dashboard/dashboard_server.py`：中央 Collector 和只读面板后端，接收多集群状态并提供网页/API；
- `dashboard/collector_store.py`：SQLite 快照、事件当前状态和事件时间线存储；
- `dashboard/ssh_pull_collector.py`：中央 SSH 定时拉取进程，使用程序独立配置读取远程脱敏快照；
- `dashboard/ssh-pull-config.example.json`：中央 SSH 拉取配置示例；
- `dashboard/web/`：面板静态页面，展示部署、服务、探针和故障事件；
- `references/fault-monitoring-and-recovery.md`：监控清单、systemd、事件处理和恢复规则；
- `tests/test_fault_monitor.py`：探测、事件状态、证据追加和依赖抑制测试；
- `tests/test_ssh_pull_collector.py`：SSH 命令隔离、定时拉取和采集链路状态测试；
- `.pi/extensions/vllm-fault-events.ts`：Pi 会话侧的事件接收和 Agent 唤醒扩展，不属于本 skill 的脚本目录。

## 与多机部署 Skill 的交接

多机部署 Skill 负责输出已验收的部署事实，包括节点、角色、deployment_mode、容器或进程、端口、设备、原始启动命令、服务入口和验收结果。本 skill 消费这些事实并生成监控清单；不重新猜测部署拓扑，也不覆盖部署 Skill 的清理和报告规则。

同一 deployment 不得同时启动本 skill 的故障监控和另一套会自动重启相同实例的监控器，避免重复重启和事件竞争。
