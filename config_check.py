# -*- coding: utf-8 -*-
"""config_check.py —— 配置校验与密钥来源报告（2026-10-29 升级任务书 P0-2）

为什么有这个文件
----------------
升级任务书红线："错误配置不能静默启动"。
以前 config.json 写错了（端口拼错、超时填 0、频率填负数）程序照样跑，
跑出什么行为全靠运气。现在启动时先过一遍硬校验：

  * errors   → 启动必须中止（main.py 会以退出码 2 结束）
  * warnings → 不拦启动，但要在控制台和面板里亮出来

原则
----
  * 只读不写：本模块绝不修改 config.json。
  * 无第三方依赖：不用 jsonschema，纯手写规则，规则少而硬。
  * 密钥只显示掩码和来源，永不显示原文（配合 secret.py）。

用法
----
  独立命令行：  python config_check.py [config.json路径]
  程序内调用：  errors, warnings, info = validate(cfg_dict)
"""

import os
import sys

try:
    import secret as _secret          # 掩码 / 来源判定复用既有模块
except Exception:                     # 单独跑校验时允许没有项目环境
    _secret = None


# ---------------------------------------------------------------- 工具

def _num(v):
    """能安全转 float 就转，否则返回 None。"""
    try:
        if isinstance(v, bool):
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


def _is_host_safe(host):
    """面板只允许绑本机回环；要暴露到局域网必须显式写 0.0.0.0 并自担风险。"""
    return (host or '') in ('127.0.0.1', 'localhost', '::1')


# ---------------------------------------------------------------- 校验器

def validate(cfg):
    """校验合并后的配置字典。

    返回 (errors, warnings, info)：
      errors   : list[str]  必须中止启动的问题
      warnings : list[str]  提示但不拦
      info     : list[str]  启动横幅用的关键信息（密钥来源/掩码等）
    """
    errors, warnings, info = [], [], []

    if not isinstance(cfg, dict):
        return ['配置根节点不是 dict，无法校验'], [], info

    api = cfg.get('api') or {}
    safety = cfg.get('safety') or {}
    engine = cfg.get('engine') or {}
    web = cfg.get('web') or {}
    reply = cfg.get('reply') or {}
    store = cfg.get('store') or {}
    privacy = cfg.get('privacy') or {}

    # ---------- api ----------
    base = str(api.get('base_url') or '')
    if not base:
        errors.append('api.base_url 为空（AI 模式不可用；纯本地规则模式可忽略此条）')
    elif not base.startswith(('http://', 'https://')):
        errors.append('api.base_url 必须以 http:// 或 https:// 开头，当前：%r' % base)

    t = _num(api.get('timeout'))
    if t is None or t < 3 or t > 120:
        errors.append('api.timeout 必须在 3~120 秒之间，当前：%r' % api.get('timeout'))

    model = str(api.get('model') or '').strip()
    if not model:
        errors.append('api.model 为空（AI 模式不可用）')

    # 密钥：只报来源 + 掩码，永不报原文
    if _secret is not None:
        key, source = _secret.resolve(api)
        if not key:
            info.append('密钥来源：无 —— 将以本地规则模式运行（不发 AI 请求）')
        elif source.startswith('env:'):
            info.append('密钥来源：%s（掩码 %s）' % (source, _secret.mask(key)))
        else:
            info.append('密钥来源：config.json 明文（掩码 %s）—— 建议迁移到环境变量 WXAI_API_KEY'
                        % _secret.mask(key))
            warnings.append('API 密钥仍是 config.json 明文，任何能读该文件的程序都能拿到；'
                            '请运行 _migrate_apikey.py 迁移到环境变量')

    # ---------- safety ----------
    if not (safety.get('hotkey') or '').strip():
        errors.append('safety.hotkey 为空 —— 全局急停键不能没有')

    # ---------- engine ----------
    idle = _num(engine.get('idle_threshold'))
    if idle is None or idle < 0:
        errors.append('engine.idle_threshold 必须是非负数字，当前：%r' % engine.get('idle_threshold'))
    elif idle < 5:
        warnings.append('engine.idle_threshold=%s 秒过小：用户刚放手程序就抢前台，'
                        '容易「人机抢鼠标」；建议 ≥30（当前主力机推荐 90）' % engine.get('idle_threshold'))

    n = _num(engine.get('max_sessions_per_cycle'))
    if n is None or n < 1 or n > 10:
        errors.append('engine.max_sessions_per_cycle 必须在 1~10 之间，当前：%r'
                      % engine.get('max_sessions_per_cycle'))

    mode = engine.get('mode')
    if mode not in ('current', 'auto'):
        errors.append("engine.mode 只能是 'current' 或 'auto'，当前：%r" % mode)

    # ---------- web ----------
    port = _num(web.get('port'))
    if port is None or port < 1024 or port > 65535 or int(port) != port:
        errors.append('web.port 必须是 1024~65535 的整数，当前：%r' % web.get('port'))
    host = str(web.get('host') or '')
    if host and not _is_host_safe(host):
        warnings.append('web.host=%s 会把控制面板暴露到局域网 —— '
                        '面板能读消息记录、能触发真实发送，务必确认你清楚后果' % host)

    # ---------- reply ----------
    gap = _num(reply.get('min_reply_gap'))
    if gap is None or gap < 5:
        errors.append('reply.min_reply_gap 必须 ≥5 秒（防止连环轰炸），当前：%r'
                      % reply.get('min_reply_gap'))
    mph = _num(reply.get('max_replies_per_hour'))
    if mph is None or mph < 1 or mph > 300:
        errors.append('reply.max_replies_per_hour 必须在 1~300 之间，当前：%r'
                      % reply.get('max_replies_per_hour'))
    mpd = _num(reply.get('max_replies_per_day'))
    if mpd is not None and mpd < 0:
        errors.append('reply.max_replies_per_day 不能为负，当前：%r' % mpd)
    ctx = _num(reply.get('context_rounds'))
    if ctx is None or ctx < 0 or ctx > 50:
        errors.append('reply.context_rounds 必须在 0~50 之间（防上下文爆炸），当前：%r'
                      % reply.get('context_rounds'))
    mm = _num(reply.get('messages_max'))
    mn = _num(reply.get('messages_min'))
    if mm is not None and (mm < 1 or mm > 10):
        errors.append('reply.messages_max 必须在 1~10 之间，当前：%r' % reply.get('messages_max'))
    if mn is not None and mm is not None and mn > mm:
        errors.append('reply.messages_min(%r) 不能大于 messages_max(%r)' % (mn, mm))

    qh = reply.get('quiet_hours')
    if qh is not None:
        if not isinstance(qh, list) or not all(
                isinstance(x, int) and 0 <= x <= 23 for x in qh):
            errors.append('reply.quiet_hours 必须是 0~23 的整数列表，当前：%r' % (qh,))

    for fkey in ('whitelist_file', 'style_file'):
        fv = str(reply.get(fkey) or '')
        if fv and not os.path.isabs(fv):
            # ★ 相对路径必须相对项目根（本文件所在目录）判断，
            #   不能相对"当前是谁在哪个目录跑的"CWD。
            fv_abs = os.path.join(os.path.dirname(os.path.abspath(__file__)), fv)
            if not os.path.exists(fv_abs):
                warnings.append('reply.%s 指向的文件不存在：%s（首次运行可忽略）' % (fkey, fv))

    # ---------- store ----------
    dbf = str(store.get('db_file') or '')
    if not dbf:
        errors.append('store.db_file 为空 —— 没有持久化等于全部白跑')
    elif '://' in dbf or any(c in dbf for c in '*?<>|'):
        errors.append('store.db_file 含非法字符：%r' % dbf)

    # ---------- 策略组合（高风险叠加要提醒） ----------
    if reply.get('proactive_chat') and not privacy.get('enabled', False):
        warnings.append('主动聊天(proactive_chat)已开、但隐私护栏(privacy.enabled)关闭 —— '
                        '模型可能在主动消息里说出不该说的信息，强烈建议开启隐私护栏')
    if engine.get('mode') == 'auto' and not safety.get('allow_foreground_steal', False):
        warnings.append('engine.mode=auto 需要短暂借用前台发消息，'
                        '但 safety.allow_foreground_steal=false —— 发送可能反复失败')

    return errors, warnings, info


def report(cfg, source='config'):
    """打印人话报告。返回 True 表示可以继续启动。"""
    errors, warnings, info = validate(cfg)
    for m in info:
        print('  [配置] %s' % m)
    for m in warnings:
        print('  [配置警告] %s' % m)
    for m in errors:
        print('  [配置错误] %s' % m)
    if errors:
        print('  [配置] 共 %d 个硬错误，按任务书要求不静默启动。' % len(errors))
        print('         修正 %s 后重新运行；独立自检命令：python config_check.py' % source)
    return not errors


if __name__ == '__main__':
    path = sys.argv[1] if len(sys.argv) > 1 else os.path.join(
        os.path.dirname(os.path.abspath(__file__)), 'config.json')
    print('校验配置：%s' % path)
    try:
        import json
        with open(path, encoding='utf-8') as f:
            data = json.load(f)
    except Exception as e:
        print('  [配置错误] 读不到/解析不了配置文件：%r' % e)
        sys.exit(2)
    ok = report(data, path)
    sys.exit(0 if ok else 2)
