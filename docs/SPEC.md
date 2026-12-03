# 绿化断枝灾后补种目录接口约定

## 查询

请求使用 JSON 对象。`request_id` 在同一读者下唯一，完全相同的重试读取已签发回执。`subject` 关联同一次业务，`text` 是原始查询。`district`、`category` 可限制地区与育苗方式，`units` 描述请求规格。`amount` 与 `limit` 为正整数。`from_request` 关联本读者同一业务的前序回执。

`at` 是 UTC Unix 秒，可省略。目录、词典和观测取当时版本。历史请求仍需通过现在的授权和禁令。目录条目、关闭令和有效期均使用 `[opens, closes)`。

## 目录与限制

一个目录条目由 `identifier`、`title`、`detail`、`source`、`district`、`category`、`tags`、`audience`、`opens`、`closes`、`capacity`、`units`、`quality`、`fallback`、`flags` 和 `partner` 给出。`sequence` 为来源端单调游标，`upsert` 替换条目，`withdraw` 保留游标并移出当前目录。`fallback` 的单位为 unit，在没有可用观测时使用。灾后补植排除异地检疫未通过的苗木批次。

`POST /api/admin/stage` 使用 `draft, expected_generation, changes` 准备增量，`publish` 使用 `draft, effective_at` 签发，`restore` 使用 `target_generation, expected_generation, effective_at` 恢复旧内容并保留当前游标。相同编号和版本的相同操作可重试，提交到旧世代会得到 409。`restrictions` 用 `rules` 全量替换现行限制，包含 `kind, selector, subject, opens, closes, reason`。授权的 `subject` 为 `principal:role`，角色须出现在条目 `audience`。

签发以苗批 `identifier` 与来源游标 `sequence` 为冲突粒度。草稿按某世代暂存后，若签发时目录头已前进，签发端把草稿中已通过行内校验的意图 rebase 到当前头：与新头互不相交的苗批直接叠加。两份同版草稿各改互不相干的苗批时，即使并发签发，两边改动也都会进入目录链（先后各占一个世代）。同一苗批被双方改动即冲突；草稿游标不超过新头游标的旧登记，尤其是对已 `withdraw` 苗批的迟到 `upsert`，不得覆盖墓碑重新出现，原因码为 `late_registration_after_withdrawal`（撤回侧过期为 `stale_withdrawal_against_newer_record`，同内容重复为 `duplicate_concurrent_change`，其余为 `concurrent_batch_conflict`）。

一张草稿里的 `撤旧补新` 换批是原子影响单元：换批关系可由变更行上的 `swap`/`swap_id`/`swap_group`/`group` 等分组字段、`replaces`/`replaced_by`/`replacement` 等链接字段，或 stage 文档顶层的 `swaps: [{"old": "旧苗批", "new": "新苗批"}]`（亦接受 `replacements`、`groups`）声明；没有显式标记时，源、合作方、地区、品类与文本高度同源的撤回/新增对会被保守识别为同一换批。单元内任一苗批冲突时，整个换批挂起，不拆成“只撤旧”或“只挂新”，以免同一份苗在报价中挂两次；草稿中互不相关的苗批照常提交，形成部分签发。`publish` 答复在原有 `draft, edition` 之外给出 `applied`（同 `updated/committed`）、`conflicts`（每项含 `reason/code`、`identifier`、`affected` 与别名 `affected_identifiers/batches`、逐腿 `legs`）、`affected/blocked`、`impact`、`units`、`partial`、`rebased`、`rejected`。若没有任何可提交苗批，仍抛 `stale_generation` 409 并在详情中给出当前头世代（保留 TRAP-26 栅栏）。相同 `draft` 的签发重试（含线程并发重试）回放首次答复并复用其世代，不新增目录版本；重试表单的 `effective_at` 与首次生效时间不一致仍为 `publication_conflict`。`publish` 可选 `conflict_policy: "fail"`，对任何草稿基线落后于目录头的签发直接返回 409。

## 检索与在线特征

主通道采用TF-IDF 余弦，只统计可见且通过准入的目录。第二候选来源为 `title_neighborhood`。系统以 `weight / (rrf_floor + rank)` 合并两个通道，原始分数不跨通道直接比较。名次和平分按标识稳定打破。

`observations` 用 `rows` 追加 `available`，包含 `identifier, field, sampled, received, schema, unit, value, origin`。`lexicon` 用 `entries` 提交 `source, target, priority, scope`。两者均带 `expected_generation` 与 `effective_at`。第 2 版使用 unit，第 1 版的 tray 按 `legacy_factor` 转换。采样与交付两时刻都不晚于查询时才可用，并受 `feature_ttl` 约束。选择最近截面中的保守分位点，不将单个延迟事件重复计入。

## 签发与反馈

`planting_sources` 是最终列表，`selection` 是给公共绿地苗源协调员的业务摘要。`rejected` 给出过滤原因汇总，未授权条目不参与候选统计。`binding` 记录目录、词典、限制和观测版本。上游换版后旧回执返回 `edition_changed`，客户端以新请求编号重新查询。反馈字段为 `request_id, action_id, kind, item_id, note`，同一 `action_id` 可安全重试。
