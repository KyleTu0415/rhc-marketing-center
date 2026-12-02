---
AIGC:
    Label: "1"
    ContentProducer: 001191110102MACQD9K64018705
    ProduceID: 2279712231790320_0-drive/224992943124597712/商机信号测试/上系统_任务书/任务书_05_接入SerpAPI.md
    ReservedCode1: ""
    ContentPropagator: 001191110102MACQD9K64028705
    PropagateID: 2279712231790320#1796175051244
    ReservedCode2: ""
---
# 任务书 05：接入 SerpAPI，替换四个旧引擎

## 一、背景

### 1.1 现在系统里有什么

系统里有四个搜索引擎，按顺序尝试：Tavily、Brave、DuckDuckGo、Bing。

对应的解析函数：

1. `_brave_api_search()`：解析 JSON 的 web.results
2. `_tavily_api_search()`：解析 JSON 的 results
3. `_parse_ddg_html_results()`：解析 HTML 的 class result__a
4. `_parse_bing_html_results()`：解析 HTML 的 class b_algo h2>a

调度入口是 `_multi_engine_search()`。

### 1.2 问题在哪

四个引擎里没有一个是 Google。

而之前做 74 词测试时，用的是 Google（`gl: tr`、`hl: tr`），搜回 381 个域名、124 家进池、直接相关 18 家，规则识别准确率 93.8%。

现在系统里换成这四个引擎，等于把验证过的搜索源换掉了。搜出来的东西和测试基准对不上，判型结果也就没法复现。

### 1.3 结论

接 SerpAPI。它代理 Google，参数能对齐之前的测试（`gl: tr`、`hl: tr`、`google_domain: google.com.tr`），结果可复现。

四个旧引擎删掉。

## 二、目标

1. 接入 SerpAPI，作为唯一搜索引擎
2. 删掉 Brave、Tavily、DuckDuckGo、Bing 四个引擎的代码
3. 保持搜索流程的其他环节不变：去重、写库、判型、推送
4. 跑一次 74 条词，对比基准，确认结果可复现

## 三、第一步：先回答三个问题（不要改代码）

### 3.1 `_multi_engine_search()` 的输入输出是什么

它接收什么参数，返回什么结构。返回的每一条有哪些字段，字段名叫什么。

### 3.2 谁在调 `_multi_engine_search()`

把调用点全部列出来，包括文件、函数名、行号。

### 3.3 四个引擎函数有没有被其他地方单独调用

`_brave_api_search()`、`_tavily_api_search()`、`_parse_ddg_html_results()`、`_parse_bing_html_results()` 这四个函数，除了 `_multi_engine_search()` 之外，还有没有别的地方在调。

有的话列出来，没有的话明确说没有。

这三个问题回答完，再往下做。

## 四、改动一：新增 SerpAPI 调用函数

### 4.1 函数签名

在 `backend/app/main.py` 新增：

```python
def _serpapi_search(query: str, num: int = 10, page: int = 0) -> list[dict]:
```

参数说明：

1. `query`：查询词
2. `num`：每页条数，默认 10
3. `page`：页码，从 0 开始，第 2 页传 1

### 4.2 请求参数

端点：`https://serpapi.com/search`

查询参数：

1. `engine=google`
2. `q=查询词`
3. `api_key=从环境变量 SERPAPI_KEY 读`
4. `gl=tr`
5. `hl=tr`
6. `google_domain=google.com.tr`
7. `num=每页条数`
8. `start=页码 × 每页条数`

### 4.3 返回结构

SerpAPI 返回 JSON，取 `organic_results` 数组，每一项转成系统内部格式：

1. `title` 对应 `title`
2. `url` 对应 `link`
3. `snippet` 对应 `snippet`

字段名要和现在 `_multi_engine_search()` 返回的一致。如果现有格式不是这三个字段名，按现有格式转换。

### 4.4 错误处理

1. 环境变量 `SERPAPI_KEY` 没配：抛异常，日志写「SERPAPI_KEY 未配置」
2. HTTP 401：抛异常，日志写「SerpAPI Key 无效」
3. HTTP 429：抛异常，日志写「SerpAPI 配额已用完」
4. 其他 HTTP 错误：重试 1 次，还失败就抛异常，日志写状态码
5. 返回 JSON 里没有 `organic_results`：返回空列表，日志写「SerpAPI 无结果」

不要吞异常。抛出去，让上层知道这轮搜索失败了。

### 4.5 超时

单次请求超时 20 秒。

## 五、改动二：改 `_multi_engine_search()`

### 5.1 改成什么

现在是四个引擎顺序尝试，改成只调 `_serpapi_search()`。

**函数名不改**，因为上游在调它，改名要动更多地方。

### 5.2 分页逻辑

如果现在的逻辑是每词搜多页，保持页数不变。

之前 74 词测试是每词 2 页，共 148 次请求。如果现在代码里是每词 1 页，改成 2 页。

先看清楚现在的页数逻辑再改，不要凭猜。

### 5.3 保留什么

调用方看到的东西不变：还是拿到一个列表，每条有 title、url、snippet。

## 六、改动三：删掉四个旧引擎

### 6.1 删哪些函数

1. `_brave_api_search()`
2. `_tavily_api_search()`
3. `_parse_ddg_html_results()`
4. `_parse_bing_html_results()`

### 6.2 删之前必须确认

第三部分 3.3 那个问题的答案。

如果有别的地方在调这四个函数，先告诉我，不要直接删。

### 6.3 顺带清掉的东西

1. 这四个引擎相关的环境变量读取（BRAVE_API_KEY、TAVILY_API_KEY 之类）
2. 相关的熔断日志写入逻辑（Brave 熔断日志表还在，但不再写新记录）
3. 相关的常量定义

**不要删飞书里的「Brave熔断日志」这张表**，只是不再写新数据。

## 七、改动四：环境变量

### 7.1 本地

`.env` 加一行：

```
SERPAPI_KEY=你的key
```

`.env.example` 也加一行，值留空：

```
SERPAPI_KEY=
```

### 7.2 线上

Railway 的环境变量里加 `SERPAPI_KEY`。

这一步我会自己做，你只需要在代码里读这个变量。

## 八、验证：跑一次 74 条词

### 8.1 基准数据

之前 Google 测试的结果：

1. 搜回域名：381 个
2. 进池家数：124 家
3. 直接相关：18 家
4. 待确认：20 家
5. 不相关：87 家

### 8.2 怎么跑

用 `tr_market.yaml` 里的 74 条词，跑一轮完整搜索。

**跑之前先清空商机线索表**，否则去重逻辑会跳过已有的 124 家，测不出来。

清空之前先备份。备份路径：`backup/商机线索_backup_跑SerpAPI前.json`。

### 8.3 对比什么

1. 搜回域名数：和 381 比，差 10% 以内算正常（342 到 419）
2. 进池家数：和 124 比，差 10% 以内算正常（112 到 136）
3. 直接相关家数：和 18 比，差 2 家以内算正常（16 到 20）

### 8.4 差太多怎么办

如果域名数差超过 10%，先查这三个参数对不对：

1. `gl` 是不是 `tr`
2. `hl` 是不是 `tr`
3. `google_domain` 是不是 `google.com.tr`

如果参数都对但结果还是差很多，把前 5 条搜索词的实际返回结果打出来，我来看。

## 九、不做什么

1. 不改判型规则
2. 不改判型程序
3. 不改去重逻辑
4. 不改写库逻辑
5. 不改前端
6. 不做定时任务
7. 不删五张配置表
8. 不删飞书里的 Brave 熔断日志表
9. 不动认领和信号库相关代码

## 十、成本

### 10.1 请求量

74 条词 × 2 页 = 148 次请求。

### 10.2 SerpAPI 套餐

1. Free：250 次/月，免费
2. Starter：25 美元/月，1000 次
3. Developer：75 美元/月，5000 次
4. Production：150 美元/月，15000 次

### 10.3 建议

先用 Free 跑验证。148 次，一个月能跑一轮半。

验证通过后，按实际搜索频率决定买哪档。如果每天搜一轮，一个月 30 轮 × 148 次 = 4440 次，需要 Developer 档。

## 十一、验收标准

1. `_serpapi_search()` 能正常返回结果，字段和现有格式一致
2. 四个旧引擎函数已删除，全库搜不到引用
3. `.env.example` 里有 `SERPAPI_KEY` 这一行
4. 74 条词跑完，域名数、进池家数、直接相关家数都在基准范围内
5. 搜回来的线索自动带判型标签
6. 信号库能看到新搜的线索
7. 日志里能看到每轮搜索的请求数和耗时

## 十二、交付

改完报告这五项：

1. 第三部分三个问题的答案
2. 改了哪些文件、增删多少行
3. 74 条词的跑批结果，和基准对比
4. 有没有报错、报错是什么
5. 有没有需要我确认的地方

---

> 本内容由 Coze AI 生成，请遵循相关法律法规及《人工智能生成合成内容标识办法》使用与传播。
