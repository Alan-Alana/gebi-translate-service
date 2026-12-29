# translate-proxy（浏览器翻译中转服务）

把 Google 翻译网页接口（`translate.googleapis.com`）做成可自托管的中转：
插件把接口地址改成你的服务域名即可，本机不用再开代理。

## 接口

| 路径 | 说明 |
|---|---|
| `/translate_a/*`（GET/POST） | **原样透传**到 Google，查询串、表单体、返回结构都不改动，插件零改代码（只改域名） |
| `/api/translate`（POST JSON） | 便捷接口：`{"q":"hello","to":"zh-CN","from":"auto"}` → `{"translated":"你好","source":"en","target":"zh-CN"}` |
| `/healthz` | 健康检查，`{"ok":true}`（不鉴权、不计限流） |
| `/stats` | 运行计数：请求数、缓存命中、上游 429/错误数、限流次数（不含 token） |
| `/` | 服务自述与端点列表 |

## 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `PORT` | `8080` | 监听端口（平台注入的 PORT 会生效） |
| `HOST` | `0.0.0.0` | 监听地址 |
| `UPSTREAMS` | `https://translate.googleapis.com,https://translate.google.com` | 上游列表（逗号分隔，按顺序尝试/轮换） |
| `PROXY_URL` | 空 | 可选：出站 HTTP 代理，如 `http://user:pass@host:port` |
| `ACCESS_TOKEN` | 空（不鉴权） | 设了后必须带 token；支持 3 种传法：`X-API-Key` 头、`?key=`/`?token=`、路径前缀 `/t/<token>/...` |
| `ALLOW_ORIGINS` | `*` | CORS `Access-Control-Allow-Origin` |
| `RATE_LIMIT_PER_MIN` | `120` | 每 IP 每分钟请求上限，`0` 关闭 |
| `CACHE_TTL` | `21600`（6h） | 译文缓存时长（秒） |
| `CACHE_MAX` | `2000` | 缓存条目上限（LRU） |
| `MAX_BODY` | `65536` | 单请求体上限（字节），超出 413 |
| `MAX_UPSTREAM_BODY` | `4194304` | 上游响应上限（字节） |
| `UPSTREAM_TIMEOUT` | `12` | 单次上游请求超时（秒） |
| `RETRIES_PER_UPSTREAM` | `2` | 每个上游对 429/5xx/超时的重试次数 |
| `TRUST_X_FORWARDED_FOR` | `1` | 是否用 `X-Forwarded-For` 首段作为限流键（放在反代后面时保持 1） |
| `UPSTREAM_UA` | Chrome 120 UA | 请求谷歌时使用的 User-Agent |

## 本地运行与自测

```bash
# 直接跑（需要能访问谷歌的网络）
python server.py

# 离线冒烟测试（mock 上游，不依赖外网）
python tests/smoke_test.py
```

冒烟测试覆盖：健康检查、401 鉴权、GET/POST 透传、缓存命中、路径前缀 token、`/api/translate`、
上游 503 重试、上游 429 透传、CORS 预检、请求体超限 413、限流与 `Retry-After`、`/stats` 不泄露 token。

## 部署到 DeployVera

1. 把本目录推到 GitHub 仓库（只推代码即可，`tests/` 可不推）。
2. DeployVera 面板 → 连接该仓库 → 选择分支 → 构建方式选 Dockerfile（默认就是本目录 `Dockerfile`）。
3. 在面板的 Environment Variables 里至少设：
   - `ACCESS_TOKEN`：随机串（例如 `openssl rand -hex 16` 生成），**不设就是裸奔服务**
   - `RATE_LIMIT_PER_MIN`：个人自用 60–120 足够
   - 其余用默认
4. 部署完成后访问 `https://<你的服务域名>/healthz`，应返回 `{"ok": true, ...}`。

## 上线后验证

```bash
# 1) 看服务是否活着
curl -s https://<域名>/healthz

# 2) 用真实谷歌测一次透传（带 token，看是否返回中文）
curl -s -H "X-API-Key: <token>" \
  "https://<域名>/translate_a/single?client=gtx&sl=auto&tl=zh-CN&dt=t&q=hello"
# 期望形如 [[["你好","hello",null,null,10]],null,"en",...]

# 3) 看限流/429 计数
curl -s https://<域名>/stats
```

## 插件侧怎么接

- **有“自定义接口/镜像地址”设置的插件**：把地址填成 `https://<域名>/t/<token>/`
  （路径前缀法把 token 藏进地址，插件不用支持自定义请求头）。
  若插件只接受域名：填 `https://<域名>`，并把 token 通过它支持的 header/参数带上。
- **自建插件（源码在本机）**：把发往 `translate.googleapis.com` 的 URL 基地址换成 `https://<域名>`，
  其余参数不动即可。
- 注意：Chrome 浏览器**内置**的网页翻译不走这个地址，只有插件/扩展可以改。

## 风险提示

- 谷歌免费接口按 **IP** 限流，云主机 IP 更容易 429；本服务用缓存 + 重试 + 多出口延缓，不能根治。
  上线后先看 `/stats` 里 `upstream_429`：偶发可忽略，持续增长就要加出口或改用官方 Cloud Translation API。
- 这是**公开入口**：务必设置 `ACCESS_TOKEN` 并保留限流，否则别人会拿它白嫖、加速封 IP。
- 服务会看到被翻译的文本，别把他人流量接入。
