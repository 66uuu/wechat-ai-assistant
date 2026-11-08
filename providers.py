# -*- coding: utf-8 -*-
"""providers.py —— 模型调用统一抽象层（升级任务书 P1 / 第三阶段）

升级前的问题
------------
replier._call_ai 里直接 requests.post：
  * 超时 / 断网 / 429 / 5xx / 401 全都变成一句模糊的 'HTTP xxx' 或
    '请求异常: ...'，分不清"该重试"还是"该报警"；
  * 429 的 Retry-After 头被无视（限流时傻等下轮）；
  * 401（密钥错）和 500（服务抖动）待遇一样，密钥错了还会一直撞；
  * 想单测？一进这个函数就发真请求，根本没法离线测。

现在
----
  * ChatProvider.chat(messages, ...) → (text, err)；
  * _post() 可注入：测试里换成一个假函数，不发真请求；
  * 错误统一归类，err 字符串带 [类别] 前缀，调用方一看就知道怎么办：
      [timeout]    网络超时   → 可重试
      [network]    连接失败   → 可重试
      [rate_limit] 429 限流   → 按 Retry-After 等待后可重试
      [server]     5xx 服务端 → 可重试（通常是临时抖动）
      [auth]       401/403 密钥 → 不重试，先修密钥
      [bad_request] 400/404/413/422 参数错 → 不重试，先改配置
      [empty]      200 但没有内容 → 可重试一次
      [refusal]    模型拒答（安全原因）→ 不重试，换话题/放弃本轮
      [parse]      响应不是预期 JSON → 可重试
  * 所有类别在 err 里原样可读，不吞异常栈（截断到合理长度）。
"""

import time


# 模型爱用的拒答话术（命中即归类 [refusal]，不重试）
REFUSAL_PAT = (
    '抱歉', '对不起', '无法回答', '不能提供', '我无法', '作为AI',
    '作为一个AI', '违反', '不当内容', ' Sorry', 'I cannot', "I can't",
)


class ChatProvider(object):
    """OpenAI 兼容 /chat/completions 调用器（可注入 HTTP，便于离线测试）。"""

    name = 'openai_compatible'

    def __init__(self, base_url, api_key, model, timeout=20.0,
                 extra_headers=None, log=None):
        self.base_url = (base_url or '').rstrip('/')
        self.api_key = api_key or ''
        self.model = model or 'deepseek-chat'
        self.timeout = float(timeout or 20)
        self.extra_headers = dict(extra_headers or {})
        self.log = log or (lambda m: print('[providers]', m, flush=True))
        # 简单统计（面板可读）
        self.stat_calls = 0
        self.stat_errors = 0
        self.last_error = ''
        self.last_latency = 0.0

    # ------------------------------------------------------------ HTTP 注入点

    def _post(self, url, headers, payload, timeout):
        """HTTP POST。独立成方法：测试里替换它就能离线跑全部分支。

        返回 (status_code:int|None, text:str, headers:dict, exc:Exception|None)
        """
        import requests
        try:
            r = requests.post(url, headers=headers, json=payload,
                              timeout=timeout)
            return r.status_code, (r.text or ''), dict(r.headers or {}), None
        except Exception as e:
            return None, '', {}, e

    # ------------------------------------------------------------ 主入口

    def chat(self, messages, temperature=1.0, max_tokens=260,
             presence_penalty=0.0, retry=1):
        """调一次模型。返回 (text, err)；成功 err=''。

        retry>0 时，对"可重试"类错误（timeout/network/rate_limit/server/
        parse/empty）自动再试一次；auth/refusal/bad_request 不重试。
        """
        if not self.base_url:
            return '', '[bad_request] 未配置 api.base_url'
        if not self.api_key:
            return '', '[auth] 未配置密钥（环境变量 WXAI_API_KEY 或 api.api_key）'

        url = self.base_url + '/chat/completions'
        payload = {
            'model': self.model,
            'messages': messages,
            'temperature': temperature,
            'presence_penalty': presence_penalty,
            'max_tokens': max_tokens,
            'stream': False,
        }
        headers = {'Content-Type': 'application/json',
                   'Authorization': 'Bearer ' + self.api_key}
        headers.update(self.extra_headers)

        attempts = 1 + max(0, int(retry))
        last_err = ''
        for i in range(attempts):
            self.stat_calls += 1
            t0 = time.time()
            status, body, hdrs, exc = self._post(
                url, headers, payload, self.timeout)
            self.last_latency = time.time() - t0

            # ---- 异常（超时/断网）----
            if exc is not None:
                emsg = ('%s %s' % (type(exc).__name__, exc)).lower()
                if 'timeout' in emsg.replace(' ', '') or \
                        'timed out' in emsg:
                    last_err = '[timeout] %.1fs 内模型未响应' % self.timeout
                else:
                    last_err = '[network] 连接失败: %s' % repr(exc)[:160]
                self._note_err(last_err)
                continue

            # ---- HTTP 状态分类 ----
            if status == 200:
                text, perr = self._parse(body)
                if perr:
                    last_err = perr
                    self._note_err(last_err)
                    continue
                if not (text or '').strip():
                    last_err = '[empty] 模型返回空内容'
                    self._note_err(last_err)
                    continue
                if self._is_refusal(text):
                    return '', ('[refusal] 模型拒答：%s' % text[:80])
                self.last_error = ''
                return text, ''

            if status == 429:
                ra = (hdrs.get('Retry-After')
                      or hdrs.get('retry-after') or '')
                try:
                    wait_s = max(1.0, float(ra))
                except (TypeError, ValueError):
                    wait_s = 0.0
                last_err = ('[rate_limit] 429 限流%s'
                            % ('，服务端要求等 %ds' % int(wait_s) if wait_s
                               else ''))
                self._note_err(last_err)
                if wait_s and wait_s <= 30 and i < attempts - 1:
                    time.sleep(wait_s)      # 服务端说了等多久，就等多久
                continue

            if status in (401, 403):
                last_err = ('[auth] HTTP %d：密钥无效或无权限（不要重试，'
                            '先检查 WXAI_API_KEY）：%s'
                            % (status, body[:120]))
                self._note_err(last_err)
                return '', last_err         # 重试没意义

            if status in (400, 404, 413, 422):
                last_err = ('[bad_request] HTTP %d：请求被拒绝（检查 model 名/'
                            '参数）：%s' % (status, body[:120]))
                self._note_err(last_err)
                return '', last_err         # 配置错，重试也没用

            if status is not None and status >= 500:
                last_err = '[server] HTTP %d：服务端错误（通常临时）：%s' % (
                    status, body[:120])
                self._note_err(last_err)
                continue

            last_err = '[server] HTTP %s：%s' % (status, body[:120])
            self._note_err(last_err)

        return '', last_err

    # ------------------------------------------------------------ 内部

    def _parse(self, body):
        try:
            import json as _json
            data = _json.loads(body)
            txt = data['choices'][0]['message']['content']
            return txt, ''
        except Exception as e:
            return '', '[parse] 响应解析失败: %s | 原文: %s' % (
                repr(e)[:80], body[:120])

    @staticmethod
    def _is_refusal(text):
        t = (text or '')[:120]
        return any(p.lower() in t.lower() for p in
                   ('无法回答', '不能提供', '我无法', '作为一个ai',
                    'as an ai', 'i cannot', "i can't"))

    def _note_err(self, err):
        self.stat_errors += 1
        self.last_error = err
        self.log('模型调用失败：%s' % err)
