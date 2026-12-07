# 剧场排练室预约与封场换房

Radicale 的 `[venue]` 扩展把每间排练室映射为一个已有的
`multifilesystem` 专用 `VCALENDAR`。申请人通过本机 HTTP JSON 接口提交
“一个主题 + 一组互不重叠的未来 UTC 档期 + 按偏好排序的房间”；服务端
保证整组档期始终在同一间房，并把每个档期写成该房间日历中的一个普通
`VEVENT`。场务继续使用标准 CalDAV `PUT`、`MOVE`、`DELETE` 维护封场
条目；封场变更会触发全局重排，且只有在能保住全部预约时才提交。

本功能不增加外部服务，也不替换 Radicale 存储后端。

## 1. 配置

在 Radicale 配置中增加 `[venue]`：

```ini
[venue]
# JSON 对象：房间 ID -> 已存在的专用 VCALENDAR 逻辑路径。
# 每个房间必须对应不同日历；房间 ID 会出现在预约 API 中。
rooms = {"rehearsal-a": "venue/room-a", "rehearsal-b": "venue/room-b", "rehearsal-c": "venue/room-c"}

# 预约状态和恢复日志目录。
# 留空时使用 <storage.filesystem_folder>/.Radicale.venue
state_folder = /var/lib/radicale/venue-state
```

完整示例也放在：

* [`examples/venue/config.example.ini`](../examples/venue/config.example.ini)
* [`examples/venue/rights.example.ini`](../examples/venue/rights.example.ini)

`rooms` 的值必须是 Radicale 集合路径（去掉开头 `/`），并且对应集合的
`.Radicale.props` 中 `tag = VCALENDAR`。生产环境应先建好这些日历，例如：

```bash
STORAGE_ROOT=/var/lib/radicale/collections/collection-root
for room in rehearsal-a rehearsal-b rehearsal-c; do
  install -d -m 750 "$STORAGE_ROOT/venue/$room"
  cat > "$STORAGE_ROOT/venue/$room/.Radicale.props" <<JSON
{"tag": "VCALENDAR", "D:displayname": "排练室 $room"}
JSON
done
chown -R radicale:radicale /var/lib/radicale/collections
```

也可以由管理员通过带相应写权限的 `MKCALENDAR` 创建；已经存在的专用
场地日历不允许再通过 `MKCALENDAR`/`MKCOL` 覆盖。

### Rights

场地日历的读取仍完全沿用 `[rights]`。建议把“场务”账号的规则放在前面，
使其只能写 `venue/<room>` 日历；所有登录用户（或匿名只读客户端）可读：

```ini
[venue-stage-maintenance]
user: stage
collection: venue/[^/]+
permissions: rw

[venue-calendar-read]
user: .+
collection: venue/[^/]+
permissions: r

[venue-principal-read]
user: .+
collection: venue
permissions: R

# 可选：允许 Radicale 为登录用户创建其自己的空 principal。
# 该规则不匹配 venue/ 下的房间日历；上面的场地规则仍优先匹配。
[local-user-principal]
user: .+
collection: {user}
permissions: RW
```

`from_file` rights 按文件中的第一节匹配，因此场务规则必须位于通用只读
规则之前。`/.venue/...` 预约接口不使用集合 rights；它只要求通过 Radicale
认证，并在服务端校验预约归属。生产环境不要使用 `auth.type = none`；
应使用 `htpasswd`、`remote_user`、SSO 等现有认证后端。

即使场务拥有日历写权限，扩展仍会拒绝直接写入、移动或删除预约条目，也会
拒绝替换或删除整个场地日历。场务通过 CalDAV 写入的任何合法单项 UTC
`VEVENT` 都被视为该房间的维护条目；维护条目之间允许重叠。

## 2. 数据与时间规则

* 时间区间一律按半开区间处理：`[start, end)`。
* 两个区间仅在 `start_a < end_b && start_b < end_a` 时冲突；首尾相接
  （例如一个 `18:00-19:00`，另一个 `19:00-20:00`）不冲突。
* 预约 API 接受严格 UTC 紧凑格式 `YYYYMMDDTHHMMSSZ`，也接受带 `Z` 或
  `+00:00` 的 RFC 3339 秒级时间。写入 CalDAV 的事件统一使用
  `YYYYMMDDTHHMMSSZ`。
* 提交时所有档期都必须在当前时间之后；同一组档期排序后不得重叠。
* 房间偏好必须是 `[venue].rooms` 中配置的房间 ID，且按优先顺序排列。
  重复项会去重。
* 每个预约有一个服务端生成的 32 位十六进制 `id`。每个档期对应一个稳定
  CalDAV 资源名：

  ```text
  radicale-venue-booking-<booking-id>-<slot-index>.ics
  ```

  换房时旧房间中的这些 href 被删除，同一 href 上传到新房间；因此
  `sync-collection` 能在旧日历看到删除、在新日历看到新增。

预约事件带有以下服务端标记：

```text
X-RADICALE-VENUE-CATEGORY:booking
X-RADICALE-VENUE-BOOKING-ID:<booking-id>
X-RADICALE-VENUE-SLOT:<index>
X-RADICALE-VENUE-ROOM:<room-id>
X-RADICALE-VENUE-ACCOUNT:<account>
```

维护事件不需要这些标记。位于配置场地日历中的其他单个合法 UTC
`VEVENT` 均按维护条目处理。

## 3. 预约 HTTP 接口

所有接口都在 Radicale 同一端口上，前缀为 `/.venue`，请求和响应均为
JSON。除 `OPTIONS` 外都要求有效登录用户。

### 3.1 创建预约

```http
POST /.venue/reservations HTTP/1.1
Authorization: Basic <credentials>
Content-Type: application/json; charset=utf-8
```

请求体：

```json
{
  "request_id": "theatre-2026-12-08-macbeth-001",
  "topic": "《麦克白》全组联排",
  "slots": [
    {"start": "20261208T190000Z", "end": "20261208T200000Z"},
    {"start": "20261209T190000Z", "end": "20261209T203000Z"}
  ],
  "rooms": ["rehearsal-a", "rehearsal-b", "rehearsal-c"]
}
```

也接受：

* 字段名 `request_key` 作为 `request_id` 的别名；
* `slots` 中使用 `{"from": ..., "to": ...}` 或 `[start, end]`；
* 房间字段名 `preferred_rooms` 或 `preferences`。

成功创建返回 `201 Created`：

```json
{
  "reservation": {
    "id": "6451ce0f85c14c663485911a974ea1d6",
    "request_id": "theatre-2026-12-08-macbeth-001",
    "account": "alice",
    "topic": "《麦克白》全组联排",
    "status": "active",
    "room_id": "rehearsal-a",
    "room": {
      "id": "rehearsal-a",
      "calendar": "venue/room-a",
      "href": "/venue/room-a/"
    },
    "slots": [
      {
        "start": "20261208T190000Z",
        "end": "20261208T200000Z",
        "href": "radicale-venue-booking-6451ce0f85c14c663485911a974ea1d6-0.ics"
      }
    ],
    "preferences": ["rehearsal-a", "rehearsal-b", "rehearsal-c"],
    "accepted_at": "20261207T040000Z",
    "cancelled_at": null,
    "move_count": 0,
    "moved_at": null,
    "cancellable": true
  },
  "replayed": false
}
```

选房规则：按 `rooms` 顺序检查，选择第一个能让**整组所有档期**同时避开
全部维护条目和其他有效预约的房间。创建新预约不会移动任何已有预约。
没有房间可完整安排时返回：

```http
HTTP/1.1 409 Conflict
Content-Type: application/json

{"error": {"tag": "venue-no-room", "message": "..."}}
```

### 3.2 请求号幂等

幂等范围是“同一认证账号 + `request_id`”：

* 相同请求号且规范化后的主题、档期、房间偏好完全相同：返回原预约 ID，
  HTTP `200`，响应中 `"replayed": true`；
* 相同请求号但内容不同：返回 `409` 和
  `venue-request-key-conflict`；
* 失败的申请不保存请求号，因此无房间冲突后可以修正内容重试。

### 3.3 查询

```http
GET /.venue/reservations
GET /.venue/reservations/<reservation-id>
```

列表只返回当前登录账号自己的预约，按受理顺序倒序。详情接口对其他账号
返回 `404 venue-not-found`，避免泄露预约是否存在。

响应中的 `room_id`、`room.href` 和每个 `slot.href` 始终表示服务端当前
安排；封场重排后再次查询即可看到新房间。

短路径 `GET /.venue/<reservation-id>` 也受支持。

### 3.4 取消

```http
POST /.venue/reservations/<reservation-id>/cancel
```

或：

```http
DELETE /.venue/reservations/<reservation-id>
```

取消要求调用者是预约所有人，并且第一场开始时间仍晚于当前 UTC 时间。
成功后：

* 预约状态变为 `cancelled`；
* 删除当前房间日历中的全部档期 `VEVENT`；
* 返回 `200` 和 `{"reservation": ..., "changed": true}`。

重复取消返回 `changed: false` 和同一已取消预约。第一场已经开始（含
开始时刻）后取消返回 `409 venue-cancel-too-late`。取消不会触发其他
预约换房。

### 3.5 错误标签

| HTTP | `error.tag` | 含义 |
| --- | --- | --- |
| 400 | `venue-invalid-request` | JSON、时间、档期、主题或房间列表不合法 |
| 403 | `venue-managed-resource` | 试图通过 CalDAV 直接写预约条目或场地日历 |
| 404 | `venue-not-found` / `venue-not-owner` | 预约不存在或不属于当前账号 |
| 409 | `venue-no-room` | 首次预约或封场重排找不到完整方案 |
| 409 | `venue-request-key-conflict` | 同账号同请求号提交了不同内容 |
| 409 | `venue-cancel-too-late` | 第一场已开始，不能取消 |
| 409 | `venue-calendar-unavailable` | 配置的房间日历缺失或不是 `VCALENDAR` |
| 409 | `venue-not-configured` | 未配置 `[venue].rooms` |

CalDAV 写请求被扩展拒绝时返回 Radicale WebDAV XML 错误，例如
`403 RADICALE:venue-managed`；封场导致无法保住全部预约时返回
`409 RADICALE:venue-no-room`。

## 4. 场务 CalDAV 维护流程

房间日历 URL 为配置路径加尾斜杠，例如：

```text
https://radicale.example/venue/rehearsal-a/
```

### 4.1 新增封场维护

```bash
curl -u stage:password -X PUT \
  'https://radicale.example/venue/rehearsal-a/maintenance-20261208-closure.ics' \
  -H 'Content-Type: text/calendar; charset=utf-8' \
  --data-binary @maintenance.ics
```

`maintenance.ics` 必须是单个 `VEVENT`，使用明确 UTC：

```ics
BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Theatre//Maintenance//EN
BEGIN:VEVENT
UID:maintenance-room-a-20261208
DTSTAMP:20261207T040000Z
DTSTART:20261208T183000Z
DTEND:20261209T210000Z
SUMMARY:A 厅临时封场
END:VEVENT
END:VCALENDAR
```

新资源成功返回 `201 Created`；更新已有维护资源返回 `204 No Content`
并带 `ETag`。

### 4.2 修改、移动和删除

* 修改维护条目：对同一 href 发 `PUT`，可使用 `If-Match` 做乐观并发。
* 重命名或把维护条目移到另一间房：

  ```http
  MOVE /venue/rehearsal-a/maintenance.ics
  Destination: https://radicale.example/venue/rehearsal-b/maintenance.ics
  Overwrite: F
  ```

  跨房间 `MOVE` 等价于“旧房间删除该维护时段、新房间增加该维护时段”，
  同样触发全局重排。维护条目不能移出配置的场地日历范围。
* 删除维护条目：

  ```bash
  curl -u stage:password -X DELETE \
    'https://radicale.example/venue/rehearsal-a/maintenance.ics'
  ```

这些请求先经过 Radicale 原有认证和 rights 检查，再进入场地扩展。

### 4.3 封场重排算法

每次维护 `PUT`/`MOVE`/`DELETE` 在真正修改 CalDAV 资源之前，扩展会先
根据“变更后的完整维护集合”和当前预约状态计算方案：

1. 只考虑状态为 `active` 且至少有一个档期尚未结束（`end > now`）的预约。
2. 第一场已经开始（最早档期 `start <= now`）的预约固定在当前房间；
   它的后续档期仍留在该房间。
3. 第一场尚未开始的预约可以整体分配到其原始 `rooms` 偏好列表中的任意
   房间；不要求它直接撞上维护才移动。
4. 每个房间中的所有预约档期和维护时段按半开区间检查，不得重叠。
5. 搜索完整分配方案，目标按字典序最小化：
   1. 本次需要换房的预约数量（新房间不同于当前房间）；
   2. 若换房数相同，按预约受理顺序（持久化 `sequence`）比较各单所分
      房间在其原始偏好列表中的下标向量，下标越小越优先。
6. 找不到完整方案时，CalDAV 维护变更在写入前被拒绝；原维护条目和预约
   均保持不变。
7. 维护删除只减少约束；当前安排本身仍可行，因此最优方案是零换房，
   “还能继续使用当前房间”的预约留在原房间。

维护变更成功写入后，服务端在同一个 Radicale 全局存储写锁内提交新的
预约房间状态和日历复制操作。若预检通过但提交阶段发生存储错误，CalDAV
处理器会尽力回滚刚才的维护条目；启动恢复和对账会继续把状态、日志和
日历文件收敛到同一完整安排。

## 5. CalDAV 客户端增量同步

每个预约档期都位于其当前房间日历中。客户端可以用标准
`REPORT sync-collection` 获取增量：

```xml
<?xml version="1.0" encoding="utf-8"?>
<D:sync-collection xmlns:D="DAV:">
  <D:prop><D:getetag /></D:prop>
  <D:sync-token>上次同步返回的 token</D:sync-token>
</D:sync-collection>
```

换房后：

* 旧房间的同步响应中，两个 `radicale-venue-booking-...-<i>.ics`
  href 以 `404` 表示删除；
* 新房间的同步响应中，相同 href 以 `200` 返回新的 `VEVENT`；
* 取消预约时，当前房间同步会报告对应 href 删除；
* 维护条目的增删改也通过同一套 sync token 和 ETag 机制暴露给普通
  CalDAV 客户端，无需专用客户端。

## 6. 并发与崩溃恢复

* 预约创建、取消和维护变更后的重排都持有 Radicale multifilesystem 的
  全局文件写锁；普通 CalDAV 写请求也使用同一把锁，因此请求之间串行化。
* 预约状态保存在 `<state_folder>/venue-state.json`，每次状态变更先写
  WAL journal，再写状态，再应用日历上传/删除，最后删除 journal。
* 日历操作是幂等的：重复上传相同事件会跳过，删除不存在的资源按成功处理。
* Radicale 启动时回放未完成的 venue journal，并比较维护集合指纹与状态
  中记录的指纹；若维护 CalDAV 变更已落盘但重排事务中断，启动对账会按
  当前维护集合重新计算并提交完整安排。
* 因此并发请求和进程重启后，维护条目、预约状态和各房间日历文件会收敛
  到同一套完整安排。

## 7. 可复跑 HTTP 用例

仓库提供仅使用 Python 标准库的真实 HTTP 验收脚本：

```bash
python3 examples/venue/run_http_cases.py
```

保留现场（配置、rights、日历、状态和服务日志）：

```bash
python3 examples/venue/run_http_cases.py \
  --workdir /tmp/radicale-venue-http-case
```

调试日志：

```bash
python3 examples/venue/run_http_cases.py --debug
```

脚本会启动真实的 `python3 -m radicale -C <workdir>/config.ini`，并完成：

1. 验证未认证访问 `/.venue/reservations` 返回 `401`；Alice 提交两档期、三房间偏好的组预约，首次落入 `room-a`；
2. 同账号同请求号重放返回同一 ID，不同内容返回 `409`；
3. Bob 的重叠档期使他在创建时落入 `room-b`；
4. 捕获三个房间的初始 sync token；
5. 验证直接 PUT/DELETE 预约条目或场地日历被 `403` 拒绝；
6. 场务向 `room-a` PUT 覆盖 Alice 两个档期的封场维护；
7. 最优方案只移动 Alice 一人到 `room-c`（若把 Alice 放到 `room-b`，
   就必须同时移动 Bob，换房数为 2）；
8. 核对旧 `room-a` 项 `404`、新 `room-c` 项 `200` 且带房间标记；
9. 用旧 sync token 核对 `room-a` 删除、`room-c` 新增、`room-b` 无误增；
10. 提交一个只接受 `room-c` 的 Carol 预约，再尝试覆盖她的封场；
    服务返回 `409 RADICALE:venue-no-room`，维护未写入，Carol 不变；
11. Bob 取消并核对 `room-b` 增量删除；
12. 删除 Alice 的封场维护，Alice 按最小换房策略留在 `room-c`；
13. 重启 Radicale，核对预约状态和 `room-c` 日历事件仍一致。

成功时最后一行类似：

```text
SUCCESS: 66 passed, 0 failed
```

对应的进程内 WSGI/领域测试：

```bash
pytest -q radicale/tests/test_venue.py
```

## 8. 边界与非目标

* 本实现不发送邮件或 iTIP 调度消息；预约人通过 API 和 CalDAV 读取结果。
* 不支持修改已有预约的档期/房间；当前接口只提供创建、查询和首场前取消。
* 不实现重复档期、时区规则或外部房间系统同步。
* `[venue]` 的品类保护只作用于 `rooms` 中配置的专用日历；其他 Radicale
  日历和既有 meetings/reminders/federation 功能不受影响。
