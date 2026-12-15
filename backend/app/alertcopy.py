"""内置通知文案（按消息模板页签）。

模板页上每个分类都有一份「内置文案」：用户没写、或只写了一部分时，邮件与
飞书就用这里的措辞。写在同一处的理由和页面上的分类一一对应 —— 改一句话
不必再去翻各个巡检模块，也不会出现「邮件一套、飞书一套」的口气。

写法约定（改文案时请一起守住）：

* 一条通知按「触发场景 → 关键信息 → 建议操作」排列，读者扫一眼就知道
  *为什么发*、*发生了什么*、*该做什么*；
* 邮件正文是纯文本，每行不超过一屏，手机上看不会来回横向滚动；
* 飞书正文是 lark_md：只用 ``**加粗**`` 与换行，不堆标题与表情；
* 变量一律用 ``{name}``，只用 ``ALERT_TEMPLATE_PLACEHOLDERS`` 里有的名字；
  不适用的行由 :func:`alerting.render_alert_template` 整行省略，
  所以「内存用量」这种行写在 CPU 文案里也不会变成空心行；
* 来源族（端口 / SSH / 备份 / 配额）的真实细节在 ``{text}`` 里，各自模块已经
  写了处置建议，这里只补标题与时间，不硬塞一句放之四海皆准的空话。

中英两版放在同一个元组里（``(zh, en)``），由 :func:`i18n.pick` 按收件人语言
二选一；目录通过 API 一次性返回双语，前端切语言时不必重新拉取。
"""

from __future__ import annotations

from typing import Dict, Tuple

from . import i18n

#: 页签 → 字段 → (中文, English)
_COPY: Dict[str, Dict[str, Tuple[str, str]]] = {
    # ------------------------------------------------------------ 指标例外
    "mem": {
        "subject": (
            "【{severity}】{kind} {target} 内存使用率 {value}{unit}",
            "[{severity}] {kind} {target} memory usage {value}{unit}",
        ),
        "body": (
            "{kind} {target} 的内存使用率已超过设定阈值，可能是业务突发，也可能是内存泄漏。\n"
            "\n"
            "· 当前使用率：{value}{unit}（{used} / {total}）\n"
            "· 触发阈值：{threshold}{unit}\n"
            "· 所在节点：{node}\n"
            "· 运行状态：{status}\n"
            "\n"
            "建议：确认是否有异常进程或内存泄漏；持续偏高时，为它扩容内存或迁移到更空闲的节点。\n"
            "\n"
            "告警规则：{rule}\n"
            "触发时间：{time}",
            "{kind} {target} has been above its memory threshold — a traffic spike "
            "or a memory leak.\n"
            "\n"
            "· Current usage: {value}{unit} ({used} / {total})\n"
            "· Threshold: {threshold}{unit}\n"
            "· Node: {node}\n"
            "· Status: {status}\n"
            "\n"
            "Suggested action: check for runaway processes or a memory leak; if it "
            "stays high, add memory or move it to a less loaded node.\n"
            "\n"
            "Rule: {rule}\n"
            "Triggered at: {time}",
        ),
        "feishu": (
            "**当前使用率**：{value}{unit}（阈值 {threshold}{unit}）\n"
            "**内存用量**：{used} / {total}\n"
            "**节点**：{node}　**状态**：{status}\n"
            "\n"
            "**建议**：确认是否有异常进程或内存泄漏；持续偏高时扩容内存或迁移到更空闲的节点。",
            "**Current usage**: {value}{unit} (threshold {threshold}{unit})\n"
            "**Memory used**: {used} / {total}\n"
            "**Node**: {node}　**Status**: {status}\n"
            "\n"
            "**Suggested**: check for runaway processes or a memory leak; add memory "
            "or move it to a less loaded node if it stays high.",
        ),
    },
    "cpu": {
        "subject": (
            "【{severity}】{kind} {target} CPU 使用率 {value}{unit}",
            "[{severity}] {kind} {target} CPU usage {value}{unit}",
        ),
        "body": (
            "{kind} {target} 的 CPU 使用率持续偏高，同机服务的响应可能变慢。\n"
            "\n"
            "· 当前使用率：{value}{unit}\n"
            "· 触发阈值：{threshold}{unit}\n"
            "· 所在节点：{node}\n"
            "· 运行状态：{status}\n"
            "\n"
            "建议：定位占用最高的进程（top / htop），确认是正常业务还是异常循环；"
            "长期偏高时为它限制核心数或迁移到更空闲的节点。\n"
            "\n"
            "告警规则：{rule}\n"
            "触发时间：{time}",
            "{kind} {target} has been using a lot of CPU — other services on the same "
            "node may slow down.\n"
            "\n"
            "· Current usage: {value}{unit}\n"
            "· Threshold: {threshold}{unit}\n"
            "· Node: {node}\n"
            "· Status: {status}\n"
            "\n"
            "Suggested action: find the busiest process (top / htop) and tell normal "
            "load from a runaway loop; if it stays high, cap its cores or move it to a "
            "less loaded node.\n"
            "\n"
            "Rule: {rule}\n"
            "Triggered at: {time}",
        ),
        "feishu": (
            "**当前使用率**：{value}{unit}（阈值 {threshold}{unit}）\n"
            "**节点**：{node}　**状态**：{status}\n"
            "\n"
            "**建议**：定位占用最高的进程，确认是正常业务还是异常循环；长期偏高时"
            "限制核心数或迁移到更空闲的节点。",
            "**Current usage**: {value}{unit} (threshold {threshold}{unit})\n"
            "**Node**: {node}　**Status**: {status}\n"
            "\n"
            "**Suggested**: find the busiest process and tell normal load from a runaway "
            "loop; cap its cores or move it to a less loaded node if it stays high.",
        ),
    },
    "disk": {
        "subject": (
            "【{severity}】{kind} {target} 磁盘使用率 {value}{unit}",
            "[{severity}] {kind} {target} disk usage {value}{unit}",
        ),
        "body": (
            "{kind} {target} 的磁盘空间接近写满，继续增长会导致新数据写入失败。\n"
            "\n"
            "· 当前使用率：{value}{unit}（{used} / {total}）\n"
            "· 触发阈值：{threshold}{unit}\n"
            "· 所在节点：{node}\n"
            "· 运行状态：{status}\n"
            "\n"
            "建议：先清理临时文件、日志与旧快照；确需保留的数据，请扩容磁盘或"
            "迁移到更大的存储。\n"
            "\n"
            "告警规则：{rule}\n"
            "触发时间：{time}",
            "{kind} {target} is running out of disk space — new writes will start "
            "failing once it fills up.\n"
            "\n"
            "· Current usage: {value}{unit} ({used} / {total})\n"
            "· Threshold: {threshold}{unit}\n"
            "· Node: {node}\n"
            "· Status: {status}\n"
            "\n"
            "Suggested action: clear temporary files, logs and old snapshots first; if "
            "the data is needed, grow the disk or move it to larger storage.\n"
            "\n"
            "Rule: {rule}\n"
            "Triggered at: {time}",
        ),
        "feishu": (
            "**当前使用率**：{value}{unit}（阈值 {threshold}{unit}）\n"
            "**磁盘用量**：{used} / {total}\n"
            "**节点**：{node}　**状态**：{status}\n"
            "\n"
            "**建议**：清理临时文件、日志与旧快照；确需保留的数据请扩容或迁移到更大的存储。",
            "**Current usage**: {value}{unit} (threshold {threshold}{unit})\n"
            "**Disk used**: {used} / {total}\n"
            "**Node**: {node}　**Status**: {status}\n"
            "\n"
            "**Suggested**: clear temporary files, logs and old snapshots; grow the disk "
            "or move the data if it must be kept.",
        ),
    },
    "offline": {
        "subject": (
            "【{severity}】{kind} {target} 已离线",
            "[{severity}] {kind} {target} is offline",
        ),
        "body": (
            "{kind} {target} 当前已离线，相关业务可能已经中断。\n"
            "\n"
            "· 当前状态：{status}\n"
            "· 所在节点：{node}\n"
            "· IP 地址：{ip}\n"
            "\n"
            "建议：登录 PVE 确认电源与运行状态，必要时手动启动；反复离线时，"
            "检查宿主节点负载、存储与网络。\n"
            "\n"
            "告警规则：{rule}\n"
            "触发时间：{time}\n"
            "恢复后会自动再发一条通知。",
            "{kind} {target} is offline — services on it may already be down.\n"
            "\n"
            "· Status: {status}\n"
            "· Node: {node}\n"
            "· IP address: {ip}\n"
            "\n"
            "Suggested action: check power and run state in PVE and start it manually "
            "if needed; if it keeps dropping, inspect the host's load, storage and "
            "network.\n"
            "\n"
            "Rule: {rule}\n"
            "Triggered at: {time}\n"
            "You will get another notice once it recovers.",
        ),
        "feishu": (
            "**当前状态**：{status}\n"
            "**节点**：{node}　**IP**：{ip}\n"
            "\n"
            "**建议**：登录 PVE 确认电源与运行状态，必要时手动启动；反复离线时检查"
            "宿主节点负载、存储与网络。",
            "**Status**: {status}\n"
            "**Node**: {node}　**IP**: {ip}\n"
            "\n"
            "**Suggested**: check power and run state in PVE and start it manually if "
            "needed; if it keeps dropping, inspect the host's load, storage and network.",
        ),
    },
    "backup": {
        "subject": (
            "【{severity}】{kind} {target} 备份失败",
            "[{severity}] {kind} {target} backup failed",
        ),
        "body": (
            "{kind} {target} 的备份任务没有成功，最新恢复点可能已经过期。\n"
            "\n"
            "· 任务状态：{status}\n"
            "· 所在节点：{node}\n"
            "\n"
            "建议：到 PVE 的备份任务里查看日志，确认存储空间与挂载正常；"
            "处理完成后手动补跑一次备份。\n"
            "\n"
            "告警规则：{rule}\n"
            "触发时间：{time}",
            "The backup job for {kind} {target} did not succeed — the latest restore "
            "point may be out of date.\n"
            "\n"
            "· Job status: {status}\n"
            "· Node: {node}\n"
            "\n"
            "Suggested action: check the job log in PVE and confirm storage space and "
            "mounts are fine; then run the backup once by hand.\n"
            "\n"
            "Rule: {rule}\n"
            "Triggered at: {time}",
        ),
        "feishu": (
            "**任务状态**：{status}\n"
            "**节点**：{node}\n"
            "\n"
            "**建议**：到 PVE 备份任务里查看日志，确认存储空间与挂载正常；处理完成后"
            "手动补跑一次。",
            "**Job status**: {status}\n"
            "**Node**: {node}\n"
            "\n"
            "**Suggested**: check the job log in PVE and confirm storage space and "
            "mounts; then run the backup once by hand.",
        ),
    },
    # ------------------------------------------------------------ 资源域
    "domain_availability": {
        "subject": (
            "【{severity}】{kind} {target}：{metric} 异常",
            "[{severity}] {kind} {target}: {metric} problem",
        ),
        "body": (
            "{kind} {target} 出现可用性问题（{metric}），需要尽快确认。\n"
            "\n"
            "{text}\n"
            "\n"
            "建议：先确认对象是否还能正常访问；无法恢复时按预案切换到备用节点，"
            "并检查依赖的网络与存储。\n"
            "\n"
            "告警规则：{rule}\n"
            "触发时间：{time}",
            "{kind} {target} has an availability problem ({metric}) — please confirm "
            "as soon as possible.\n"
            "\n"
            "{text}\n"
            "\n"
            "Suggested action: check whether the target is still reachable; if not, "
            "switch to the standby node as planned and inspect the network and storage "
            "it depends on.\n"
            "\n"
            "Rule: {rule}\n"
            "Triggered at: {time}",
        ),
        "feishu": (
            "**指标**：{metric}\n"
            "**当前状态**：{status}\n"
            "**节点**：{node}　**IP**：{ip}\n"
            "\n"
            "**建议**：先确认对象是否还能正常访问；无法恢复时按预案切换备用节点，"
            "并检查网络与存储。",
            "**Metric**: {metric}\n"
            "**Status**: {status}\n"
            "**Node**: {node}　**IP**: {ip}\n"
            "\n"
            "**Suggested**: check whether the target is still reachable; if not, switch "
            "to the standby node as planned and inspect its network and storage.",
        ),
    },
    "domain_performance": {
        "subject": (
            "【{severity}】{kind} {target}：{metric} {value}{unit}",
            "[{severity}] {kind} {target}: {metric} {value}{unit}",
        ),
        "body": (
            "{metric} 持续偏高，可能影响同机其它服务。\n"
            "\n"
            "{text}\n"
            "\n"
            "建议：定位占用最高的进程或请求来源，确认是正常业务还是异常；"
            "长期偏高时限制配额或迁移到更空闲的节点。\n"
            "\n"
            "告警规则：{rule}\n"
            "触发时间：{time}",
            "{metric} on {kind} {target} has been running high and may slow down "
            "other services on the same node.\n"
            "\n"
            "{text}\n"
            "\n"
            "Suggested action: find the busiest process or request source and tell "
            "normal load from an anomaly; if it stays high, cap its quota or move it "
            "to a less loaded node.\n"
            "\n"
            "Rule: {rule}\n"
            "Triggered at: {time}",
        ),
        "feishu": (
            "**指标**：{metric}\n"
            "**当前值**：{value}{unit}（阈值 {threshold}{unit}）\n"
            "**节点**：{node}　**状态**：{status}\n"
            "\n"
            "**建议**：定位占用最高的进程或请求来源；长期偏高时限制配额或迁移到"
            "更空闲的节点。",
            "**Metric**: {metric}\n"
            "**Current**: {value}{unit} (threshold {threshold}{unit})\n"
            "**Node**: {node}　**Status**: {status}\n"
            "\n"
            "**Suggested**: find the busiest process or request source; cap its quota or "
            "move it to a less loaded node if it stays high.",
        ),
    },
    "domain_capacity": {
        "subject": (
            "【{severity}】{kind} {target}：{metric} {value}{unit}",
            "[{severity}] {kind} {target}: {metric} {value}{unit}",
        ),
        "body": (
            "{metric} 接近容量上限，继续增长会导致写入失败。\n"
            "\n"
            "{text}\n"
            "\n"
            "建议：先清理临时文件、日志与旧快照；确需保留的数据，请扩容或迁移到"
            "更大的存储。\n"
            "\n"
            "告警规则：{rule}\n"
            "触发时间：{time}",
            "{metric} on {kind} {target} is close to its capacity limit — writes will "
            "fail once it fills up.\n"
            "\n"
            "{text}\n"
            "\n"
            "Suggested action: clear temporary files, logs and old snapshots first; if "
            "the data is needed, grow the storage or move it elsewhere.\n"
            "\n"
            "Rule: {rule}\n"
            "Triggered at: {time}",
        ),
        "feishu": (
            "**指标**：{metric}\n"
            "**当前值**：{value}{unit}（阈值 {threshold}{unit}）\n"
            "**节点**：{node}　**状态**：{status}\n"
            "\n"
            "**建议**：清理临时文件、日志与旧快照；确需保留的数据请扩容或迁移。",
            "**Metric**: {metric}\n"
            "**Current**: {value}{unit} (threshold {threshold}{unit})\n"
            "**Node**: {node}　**Status**: {status}\n"
            "\n"
            "**Suggested**: clear temporary files, logs and old snapshots; grow the "
            "storage or move the data if it must be kept.",
        ),
    },
    "domain_backup": {
        "subject": (
            "【{severity}】{kind} {target}：{metric} 异常",
            "[{severity}] {kind} {target}: {metric} problem",
        ),
        "body": (
            "{metric} 出现异常，最新恢复点可能已经过期。\n"
            "\n"
            "{text}\n"
            "\n"
            "建议：确认备份任务与存储状态，处理完成后补跑一次备份，并检查备份计划"
            "是否仍适用。\n"
            "\n"
            "告警规则：{rule}\n"
            "触发时间：{time}",
            "{metric} on {kind} {target} is not healthy — the latest restore point may "
            "be out of date.\n"
            "\n"
            "{text}\n"
            "\n"
            "Suggested action: check the backup job and storage status, run a backup "
            "once after fixing it, and confirm the backup schedule still fits.\n"
            "\n"
            "Rule: {rule}\n"
            "Triggered at: {time}",
        ),
        "feishu": (
            "**指标**：{metric}\n"
            "**当前状态**：{status}\n"
            "**节点**：{node}\n"
            "\n"
            "**建议**：确认备份任务与存储状态，处理完成后补跑一次备份。",
            "**Metric**: {metric}\n"
            "**Status**: {status}\n"
            "**Node**: {node}\n"
            "\n"
            "**Suggested**: check the backup job and storage status, then run a backup "
            "once after fixing it.",
        ),
    },
    # ------------------------------------------------------------ 来源族
    #
    # 端口 / SSH、备份 / 平台、配额 / 根因这三族的细节（主机、端口、卷、额度）
    # 都在各模块拼好的 {text} 里，且已经带了处置建议。这里只补一层统一的
    # 「标题 + 细节 + 时间」版式，不另写建议，免得和具体场景对不上；
    # 飞书卡片的标题已经在卡头上，正文只放细节与时间，避免重复。
    "source_security": {
        "subject": ("{title}", "{title}"),
        "body": (
            "{title}\n"
            "\n"
            "{text}\n"
            "\n"
            "触发时间：{time}",
            "{title}\n"
            "\n"
            "{text}\n"
            "\n"
            "Triggered at: {time}",
        ),
        "feishu": (
            "{text}\n\n**时间**：{time}",
            "{text}\n\n**Time**: {time}",
        ),
    },
    "source_platform": {
        "subject": ("{title}", "{title}"),
        "body": (
            "{title}\n"
            "\n"
            "{text}\n"
            "\n"
            "触发时间：{time}",
            "{title}\n"
            "\n"
            "{text}\n"
            "\n"
            "Triggered at: {time}",
        ),
        "feishu": (
            "{text}\n\n**时间**：{time}",
            "{text}\n\n**Time**: {time}",
        ),
    },
    "source_quota": {
        "subject": ("{title}", "{title}"),
        "body": (
            "{title}\n"
            "\n"
            "{text}\n"
            "\n"
            "触发时间：{time}",
            "{title}\n"
            "\n"
            "{text}\n"
            "\n"
            "Triggered at: {time}",
        ),
        "feishu": (
            "{text}\n\n**时间**：{time}",
            "{text}\n\n**Time**: {time}",
        ),
    },
    # frps 网关：实体是「服务端 / 代理」，没有客户机的 % 与容量。
    #
    # 邮件与飞书都给了内置文案，模板页可以直接改。变量以
    # ``ALERT_TEMPLATE_PLACEHOLDERS`` 为准，其中 ``{advice}`` 是这一类专属：
    # 五条告警的处置建议各不相同，写死在模板里没法兼顾（见 frpalerts.advice_for）。
    #
    # 飞书这边**正文就是最终正文**：``dispatch`` 会用渲染结果整段替换卡片正文区，
    # 卡头（标题 / 副标题 / 严重度色）与页脚由 frpalerts.build_frp_card 生成。
    #
    # 版式按「结论 → 事实 → 定位 → 建议」分层，段与段之间用独占一行的
    # ``---``（渲染成卡片分隔线，见 alerting.CARD_DIVIDER）：
    #
    #   **17.4 MB/s 下行**　代理流量突增      ← {headline} 独占一行，加粗即主次
    #   ─────────────────────────────────
    #   代理 xxx 的流量达到 …
    #   ─────────────────────────────────
    #   服务端 :: 腾讯云 frps 节点          ← 两列字段块，标签灰、值加粗
    #   阈值 :: 4.0 MB/s                    宽屏两列并排、窄屏自动堆叠
    #   ─────────────────────────────────
    #   **建议**　…                          ← 单独一段
    #
    # 为什么定位信息用 ``键 :: 值`` 而不是「服务端：xxx」竖排：竖排的标签长短
    # 不一，冒号对不齐，手机上还要多滑两屏。``fields`` 是飞书原生两列布局，
    # 卡片 1.0 就有，老客户端不会整块不渲染（``column_set`` 会），正好对上
    # 「不同终端与分辨率都要好读」。
    #
    # 首行用 {headline} 而不是 {value}{unit}：后者单独念是「3 次」，读不出
    # 是什么的 3 次（见 frpalerts.headline_for）。也不写二级标题（``##``）：
    # 飞书 lark_md 不认，会原样显示成井号。
    "source_frp": {
        "subject": (
            "【{severity}】{title}",
            "[{severity}] {title}",
        ),
        "body": (
            "{headline}\n"
            "\n"
            "{text}\n"
            "\n"
            "服务端：{node}\n"
            "建议：{advice}\n"
            "\n"
            "告警规则：{rule}\n"
            "触发时间：{time}",
            "{headline}\n"
            "\n"
            "{text}\n"
            "\n"
            "Server: {node}\n"
            "Suggested action: {advice}\n"
            "\n"
            "Rule: {rule}\n"
            "Triggered at: {time}",
        ),
        "feishu": (
            "**{headline}**　{metric}\n"
            "---\n"
            "{text}\n"
            "---\n"
            "服务端 :: {node}\n"
            "告警规则 :: {rule}\n"
            "---\n"
            "**建议**　{advice}",
            "**{headline}**　{metric}\n"
            "---\n"
            "{text}\n"
            "---\n"
            "Server :: {node}\n"
            "Rule :: {rule}\n"
            "---\n"
            "**Suggested**　{advice}",
        ),
    },
    # ------------------------------------------------------------ 恢复通知
    "recovery": {
        "subject": (
            "✅ {kind} {target} 已恢复",
            "✅ {kind} {target} recovered",
        ),
        "body": (
            "{kind} {target} 的相关指标已回到正常范围，本次告警结束。\n"
            "\n"
            "· 恢复指标：{metric}\n"
            "· 当前值：{value}{unit}（阈值 {threshold}{unit}）\n"
            "· 所在节点：{node}\n"
            "· 当前状态：{status}\n"
            "\n"
            "无需额外操作。若同一对象短期内反复告警，建议检查它的资源配额与运行负载。\n"
            "\n"
            "告警规则：{rule}\n"
            "恢复时间：{time}",
            "The metrics for {kind} {target} are back to normal — this alert is closed.\n"
            "\n"
            "· Metric: {metric}\n"
            "· Current: {value}{unit} (threshold {threshold}{unit})\n"
            "· Node: {node}\n"
            "· Status: {status}\n"
            "\n"
            "No action needed. If the same target keeps alerting, check its quota and "
            "running load.\n"
            "\n"
            "Rule: {rule}\n"
            "Recovered at: {time}",
        ),
        "feishu": (
            "**对象**：{kind} {target}\n"
            "**恢复指标**：{metric}\n"
            "**当前值**：{value}{unit}（阈值 {threshold}{unit}）\n"
            "**节点**：{node}　**状态**：{status}\n"
            "\n"
            "**说明**：无需额外操作。若短期内反复告警，建议检查它的资源配额与负载。",
            "**Target**: {kind} {target}\n"
            "**Metric**: {metric}\n"
            "**Current**: {value}{unit} (threshold {threshold}{unit})\n"
            "**Node**: {node}　**Status**: {status}\n"
            "\n"
            "**Note**: No action needed. If it keeps alerting, check its quota and load.",
        ),
    },
}

#: 有内置文案的页签（顺序与页签一致；``*`` 兜底页不写，避免来源族被误套）。
SECTIONS: Tuple[str, ...] = tuple(_COPY)

_FIELDS = ("subject", "body", "feishu")


def section_copy(section: str) -> Dict[str, str]:
    """当前语言下某个页签的 ``{subject, body, feishu}``；没有该页签返回空字典。"""
    entry = _COPY.get(str(section or ""))
    if not entry:
        return {}
    return {field: i18n.pick(*entry[field]) for field in _FIELDS}


def has_section(section: str) -> bool:
    return str(section or "") in _COPY


def catalog() -> Dict[str, Dict[str, Dict[str, str]]]:
    """双语目录：``{"zh": {页签: {...}}, "en": {页签: {...}}}``。

    前端一次拿到两份，切换界面语言时不必重新请求；后端投递仍按收件人语言
    用 :func:`section_copy`。
    """
    return {
        lang: {
            section: {field: entry[field][index] for field in _FIELDS}
            for section, entry in _COPY.items()
        }
        for index, lang in enumerate(("zh", "en"))
    }
