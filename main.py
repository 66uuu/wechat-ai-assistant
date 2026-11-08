# -*- coding: utf-8 -*-
"""
main.py —— 微信AI助手 v4 主程序

启动顺序
--------
1. 读配置
2. 起安全内核：单实例锁 + 紧急停止热键 + 状态文件 + 抢焦点禁令
3. 起 SQLite 存储
4. 起微信引擎（读消息 → 判断 → 生成 → 发送），独立线程
5. 起 Web 控制面板，自动打开浏览器
6. 主循环，直到收到停止信号（热键 / 面板按钮 / Ctrl+C / stop.bat）

怎么关（三个途径，任选其一）
--------------------------
  - 按全局热键 Ctrl+Alt+Shift+Q  （任何时候都有效，不用切窗口）
  - 在 Web 面板点「■ 立即停止」
  - 双击 stop.bat
"""

import os
import sys
import io
import json
import time
import subprocess
import webbrowser

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace',
                              line_buffering=True)
sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8', errors='replace',
                              line_buffering=True)

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from safety import (SafetyKernel, EV, hotkey_text,        # noqa: E402
                    set_exit_log, note_exit, install_console_handler,
                    last_exit_reason, set_clean_exit_marker, write_clean_exit,
                    clear_clean_exit, kernel32, set_crash_log, spawn_detached,
                    first_exit_reason)
from store import Store                                    # noqa: E402
from webui import WebUI                                    # noqa: E402
from replier import KIND_POLICY_DEFAULT                    # noqa: E402
import secret as secret_mod                                # noqa: E402

CONFIG_FILE = os.path.join(HERE, 'config.json')
EXIT_LOG = os.path.join(HERE, 'data', 'exit.log')
CRASH_LOG = os.path.join(HERE, 'data', 'crash.log')
CLEAN_EXIT = os.path.join(HERE, 'data', 'clean_exit')
WATCHDOG_SCRIPT = os.path.join(HERE, 'watchdog.py')
WATCHDOG_STATE = os.path.join(HERE, 'data', 'watchdog.json')
WATCHDOG_LOG = os.path.join(HERE, 'data', 'watchdog.log')

# ★★ 黑匣子 + 原生崩溃捕获（2026-09-29 新增）★★
#
# 用户报障："网页总是忽然回复完两条消息之后就说程序退出了，
#           每次都要重开，很神经病。"
#
# 排查时发现真正难的不是修 bug，而是**没有证据**：程序有 5 条退出路径
# （面板按钮 / stop.bat / 热键 / Ctrl+C / 关黑窗口），全都只 print 到
# 控制台 —— 黑窗口一关、或用户重启一次，上次怎么死的就查不出来了，
# 只剩 DB 里一句 `stop | 正常退出`。
#
# 所以这里做两件事：
#   1) faulthandler：捕获 Python 抓不到的原生崩溃（段错误/栈溢出），
#      它会把 Python 栈写进 crash.log。有 traceback 的崩溃 = 好查的崩溃。
#   2) 控制台事件处理器：把"黑窗口被关 / Ctrl+C / 注销 / 关机"记进
#      exit.log —— 这是最可能发生、又最没痕迹的一条路径。
#
# ★ 必须在最早期启用：越早装，能覆盖的崩溃窗口越大。
try:
    import faulthandler
    os.makedirs(os.path.dirname(CRASH_LOG), exist_ok=True)
    _crash_fp = open(CRASH_LOG, 'a', encoding='utf-8', errors='replace')
    faulthandler.enable(_crash_fp)
except Exception:
    pass

# ★ 把路径登记到 safety —— 看门狗要按这个路径去读崩溃日志。
#   两边各写一份常量的话，改一处忘一处就会静默失效。
set_crash_log(CRASH_LOG)
set_exit_log(EXIT_LOG)
try:
    install_console_handler()
except Exception:
    pass

# ★ 「干净退出」标记（2026-09-29 新增，配合 watchdog.py）★
#
#   看门狗靠它区分两种情况：
#     · 用户主动停止（面板按钮 / stop.bat / 热键 / Ctrl+C / 关黑窗口）
#       → 会写这个标记 → 看门狗**不重启**，自己也退出
#     · 被 TerminateProcess 强杀 / 原生崩溃 / 被 job object 收走
#       → 没有标记 → 看门狗判定"意外死亡" → 取证 + 自动重启
#
#   ★ 启动时必须**先清掉上一次留下的标记**。不清的话，程序这次真崩了，
#     看门狗会拿着上一次的旧标记以为"是用户自己停的"，于是不重启 ——
#     那就等于白装。
set_clean_exit_marker(CLEAN_EXIT)
clear_clean_exit()


def _pid_alive(pid):
    """进程还活着吗（Windows，不依赖 psutil）。"""
    try:
        pid = int(pid)
        if pid <= 0:
            return False
        import ctypes
        h = kernel32.OpenProcess(0x1000, False, pid)   # QUERY_LIMITED_INFORMATION
        if not h:
            return False
        try:
            code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(h, ctypes.byref(code)):
                return code.value == 259               # STILL_ACTIVE
            return False
        finally:
            kernel32.CloseHandle(h)
    except Exception:
        return False


def ensure_watchdog(cfg):
    """确保看门狗在跑（没有就拉起来）。返回 (ok, 人话说明)。

    ★ 为什么由主程序来拉：用户只需要双击一个快捷方式。
      主程序和看门狗**互相看护** —— 主程序启动时保证看门狗在跑，
      看门狗发现主程序没了就把它拉回来。任一方单独活着都能自愈。

    ★ 必须用 DETACHED_PROCESS：看门狗要**独立于主程序**。否则主程序
      一被强杀，作为子进程的看门狗会被一起收走，那就白装了。
    """
    wcfg = (cfg or {}).get('watchdog') or {}
    if not bool(wcfg.get('enabled', True)):
        return False, '配置里关闭了（watchdog.enabled = false）'
    if not os.path.isfile(WATCHDOG_SCRIPT):
        return False, '找不到 watchdog.py'

    # 已经在跑？（看门狗每轮都更新 data/watchdog.json 心跳）
    try:
        with open(WATCHDOG_STATE, encoding='utf-8') as f:
            ws = json.load(f)
        age = time.time() - float(ws.get('_updated') or 0)
        if age < 20 and _pid_alive(ws.get('pid')):
            return True, '看门狗已在运行（pid=%s，%d 次重启记录）' % (
                ws.get('pid'), int(ws.get('total_restarts') or 0))
    except Exception:
        pass

    exe = sys.executable
    if os.path.basename(exe).lower() == 'pythonw.exe':
        cand = os.path.join(os.path.dirname(exe), 'python.exe')
        if os.path.exists(cand):
            exe = cand
    # ★ 用 safety.spawn_detached：它带 CREATE_BREAKAWAY_FROM_JOB。
    #   只用 DETACHED_PROCESS 是不够的 —— 实测过：主程序被 taskkill /F 强杀时，
    #   同在一个 job object 里的看门狗会被一起回收，等于白装。
    if spawn_detached([exe, WATCHDOG_SCRIPT], cwd=HERE, new_console=False):
        return True, '已拉起看门狗（程序万一没了会自动拉回来）'
    return False, '拉起看门狗失败（CreateProcess 被系统拒绝）'


def _watchdog_status():
    """看门狗心跳（给面板显示用）。"""
    try:
        with open(WATCHDOG_STATE, encoding='utf-8') as f:
            ws = json.load(f)
    except Exception:
        return {'running': False,
                'hint': '没有看门狗心跳文件（可能没启用）'}
    age = time.time() - float(ws.get('_updated') or 0)
    ws['running'] = (age < 20) and _pid_alive(ws.get('pid'))
    ws['heartbeat_age_s'] = round(age, 1)
    return ws


DEFAULTS = {
    'api': {'base_url': 'https://api.deepseek.com/v1', 'api_key': '',
            'model': 'deepseek-chat', 'timeout': 20},
    'safety': {'hotkey': 'ctrl+alt+shift+q', 'allow_foreground_steal': True},
    'engine': {'mode': 'current', 'idle_threshold': 2.0,
               'max_sessions_per_cycle': 2, 'use_mouse_click': False,
               'reply_to_pending_on_start': False, 'warmup_ocr': True,
               'revive_hidden_window': False,
               'restore_session_after_switch': True},
    'web': {'host': '127.0.0.1', 'port': 8765, 'auto_open_browser': True},
    'reply': {'poll_interval': 0.5, 'idle_poll_interval': 1.5,
              'min_reply_gap': 45, 'max_replies_per_hour': 20,
              'max_replies_per_day': 120, 'dedup_window': 90,
              'context_rounds': 12, 'quiet_hours': [1, 2, 3, 4, 5, 6],
              'whitelist_file': 'wechat_whitelist.txt',
              'style_file': 'wechat_style.txt', 'reply_to_unknown': False,
              # 按消息类型决定策略：ai / generic / skip。
              # 这里放一份完整默认值，用户 config.json 里的同名键会覆盖它，
              # 所以用户可以只写 {"image": "ai"} 而其余保持默认。
              'kind_policy': dict(KIND_POLICY_DEFAULT)},
    'store': {'db_file': 'data/assistant.db', 'keep_days': 90},
    'dry_run': True,
}


def load_config():
    cfg = json.loads(json.dumps(DEFAULTS))
    try:
        with open(CONFIG_FILE, encoding='utf-8') as f:
            user = json.load(f)
        for k, v in user.items():
            if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                cfg[k].update(v)
            else:
                cfg[k] = v
    except FileNotFoundError:
        print('[配置] 没找到 config.json，使用内置默认值')
    except Exception as e:
        print('[配置] 读取失败（用默认值继续）：%r' % e)

    # ★ 升级任务书 P0-2（2026-10-29）：配置硬校验，错误不能静默启动。
    #   校验结果同时挂在 cfg['_config_check'] 上，main() 里据此决定放行或退出，
    #   面板也能读到。这里只收集不退出 —— 真正退出在 main()，避免影响
    #   --config 测试等编程式调用。
    try:
        import config_check as _cc
        _errors, _warns, _info = _cc.validate(cfg)
        for _m in _warns:
            print('[配置警告] %s' % _m)
        cfg['_config_check'] = {'errors': _errors, 'warnings': _warns, 'info': _info}
    except Exception as _e:                      # 校验器本身坏了不能拦住主流程
        print('[配置] 校验器异常（放行并继续）：%r' % _e)
        cfg['_config_check'] = {'errors': [], 'warnings': [], 'info': []}
    return cfg


STOP_FILE = os.path.join(HERE, 'data', 'stop_request')


def _resolve_stop_file():
    """停止标记文件放在**配置文件所在目录**的 data/ 下。

    ★ 为什么要跟着配置文件走：用 --config 指向另一份配置时（跑测试、
      或者想同时开两套配置），如果停止标记写死在项目根目录，
      两个实例会互相把对方的停止标记删掉/触发。
    """
    global STOP_FILE
    d = os.path.join(os.path.dirname(CONFIG_FILE) or HERE, 'data')
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        pass
    STOP_FILE = os.path.join(d, 'stop_request')
    return STOP_FILE


def banner(cfg):
    print()
    print('=' * 62)
    print('  微信AI助手  v4')
    print('=' * 62)
    print('  配置：%s' % CONFIG_FILE)
    dry = bool(cfg.get('dry_run', True))
    print('  演练模式(dry_run)：%s'
          % ('是 —— 只识别、只生成，不会真发出去' if dry
             else '否 —— 会真正回复微信'))
    print('  工作模式(mode)：%s'
          % ('current —— 只回复当前打开的会话'
             if (cfg.get('engine') or {}).get('mode') == 'current'
             else 'auto —— 自动扫描未读并切换会话'))
    print()


def main():
    global CONFIG_FILE
    argv = sys.argv[1:]

    # --config <路径>：用别的配置文件启动（方便存多份配置 / 跑测试）
    cfg_override = None
    for i, a in enumerate(argv):
        if a == '--config' and i + 1 < len(argv):
            cfg_override = argv[i + 1]
        elif a.startswith('--config='):
            cfg_override = a.split('=', 1)[1]
    if cfg_override:
        CONFIG_FILE = (cfg_override if os.path.isabs(cfg_override)
                       else os.path.join(HERE, cfg_override))

    if '--help' in argv or '-h' in argv:
        print('用法: python main.py [选项]')
        print()
        print('  --no-browser        不自动打开浏览器（面板地址照样会打印出来）')
        print('  --config <文件>     用指定的配置文件启动（默认 config.json）')
        print('  --help              显示这个帮助')
        print()
        print('不带选项直接运行即可。')
        return 0
    no_browser = '--no-browser' in argv

    _resolve_stop_file()
    cfg = load_config()
    banner(cfg)

    # ★ 升级任务书 P0-2：硬错误的配置不允许静默启动（--skip-config-check 可救急）
    _ck = cfg.get('_config_check') or {}
    if _ck.get('errors') and '--skip-config-check' not in argv:
        for _m in _ck['errors']:
            print('[配置错误] %s' % _m)
        print('[配置] 启动中止。请修正 config.json 后重试；'
              '确属校验器误报可用 --skip-config-check 救急启动。')
        return 2

    try:
        if os.path.exists(STOP_FILE):
            os.remove(STOP_FILE)
    except Exception:
        pass

    # ---- 1. 安全内核 ----
    kernel = SafetyKernel(cfg, HERE)
    ok, msgs = kernel.start()
    for m in msgs:
        print('[安全] ' + m)
    if not ok:
        # ★★ 二次启动不再说"程序退出"（2026-09-29 修）★★
        #
        # 用户报障："网页总是忽然就说这个程序因为某些原因退出去了。"
        # 他看到的很可能就是这里的旧文案：一句"程序退出"，
        # 后面还建议他去删 data/status.json 再试。
        # 用户双击桌面快捷方式想看一眼面板时，如果 _open_panel.py 那次探测
        # 恰好没成功（面板正忙、端口还没写进 status.json），它就会再拉一个
        # 实例起来 —— 这个新实例必然拿不到单实例锁，于是打印"程序退出"。
        # 结果：**明明程序好好的，却当面告诉用户它退出了。**
        #
        # 现在的行为：明确说"已经在运行"，并且**顺手把面板打开** ——
        # 二次启动变成一个无害甚至有用的动作。
        print()
        print('程序已经在运行了 —— 不需要重复启动。')
        prev = last_exit_reason(EXIT_LOG)
        port = 0
        try:
            with open(os.path.join(HERE, 'data', 'status.json'),
                      encoding='utf-8') as f:
                sj = json.load(f)
            port = int(sj.get('web_port') or 0)
        except Exception:
            port = 0
        if port:
            print('正在为你打开控制面板：http://127.0.0.1:%d/' % port)
            if not no_browser:
                try:
                    webbrowser.open('http://127.0.0.1:%d/' % port)
                except Exception:
                    pass
        else:
            print('面板地址请看原来那个黑窗口，或双击「打开控制面板」。')
        return 0
    print()

    # ★ 开机就把"上次为什么退出"打出来（2026-09-29 新增）。
    #   用户抱怨"用一会儿就退出、只能重开"，但重开之后线索全没了 ——
    #   控制台是新的、DB 里只有一句"正常退出"。
    #   现在黑匣子会在每次启动时把上一次的原因顶到最前面，
    #   用户一眼就能看到（也能在面板上看到）。
    _prev_exit = last_exit_reason(EXIT_LOG)
    if _prev_exit:
        print('[上次退出] %s' % _prev_exit)
        print('[上次退出] 详细记录：%s' % EXIT_LOG)
        print()

    # ★ 升级任务书 P0-1：生命周期状态机（lifecycle.py）。
    #   全程序唯一实例：谁停的（用户/看门狗）、停在哪个阶段，
    #   都落盘到 data/lifecycle.json，供看门狗决策"要不要拉回来"。
    _lc = None
    try:
        import lifecycle as _lcmod
        _lc = _lcmod.Lifecycle(
            os.path.join(HERE, 'data', 'lifecycle.json'), pid=os.getpid())
        _lc.fire(_lcmod.EV_START_OK, 'main startup')
        print('[生命周期] 状态机就绪（data/lifecycle.json）')
    except Exception as e:
        print('[生命周期] 初始化失败（不影响运行，看门狗回退旧判定）：%r' % e)

    # ---- 2. 存储 ----
    store = None
    try:
        db = os.path.join(HERE, cfg['store'].get('db_file', 'data/assistant.db'))
        store = Store(db)
        print('[存储] SQLite 就绪：%s' % db)
    except Exception as e:
        print('[存储] 初始化失败（不影响启动）：%r' % e)

    # ---- 3. 微信 + 回复器 + 引擎 ----
    wc = None
    replier = None
    engine = None

    # ★ 引擎日志同时落盘（2026-09-29 新增）。
    #   为什么必须写文件：程序是用 DETACHED_PROCESS 起来的，stdout 挂在一个
    #   看不见的 console 上。一旦出现"对面发消息了它却没回"，光看面板的
    #   事件表只能看到结论（replied / send_failed），看不到**决策过程**
    #   （哪一路信号命中了、哪道闸门拦下了、主动巡检有没有跑）。
    #   实测踩过：排查"主动聊天有没有触发"时完全无从下手。
    #   文件固定在 data/engine.log，超过 2MB 就轮转一次（只留一代 .1）。
    _log_path = os.path.join(HERE, 'data', 'engine.log')

    def _log_write(line):
        try:
            if os.path.exists(_log_path) and os.path.getsize(_log_path) > 2 * 1024 * 1024:
                bak = _log_path + '.1'
                try:
                    if os.path.exists(bak):
                        os.remove(bak)
                    os.replace(_log_path, bak)
                except Exception:
                    pass
            with open(_log_path, 'a', encoding='utf-8', errors='replace') as f:
                f.write(line + '\n')
        except Exception:
            pass

    def elog(m):
        line = '%s  %s' % (time.strftime('%Y-%m-%d %H:%M:%S'), m)
        _log_write(line)
        print('[引擎] ' + m, flush=True)

    try:
        import wechat as wechat_mod
        import replier as replier_mod
        from engine import Engine

        wc = wechat_mod.WeChat(cfg, log=elog)
        if wc.ensure():
            info = wc.shot()
            size = info[0].size if info[0] is not None else None
            print('[微信] 已连上主窗口 hwnd=%d%s'
                  % (wc.hwnd, ('  窗口 %dx%d' % size) if size else ''))
        else:
            print('[微信] 没找到微信主窗口 —— 请先把微信打开并登录（可以是最小化状态）')
            print('       引擎会持续重试，你打开微信后它会自动接上。')

        replier = replier_mod.Replier(cfg, store, log=elog)
        if replier.api_ready():
            _k, _src = secret_mod.resolve(replier.api)
            print('[回复] AI 已就绪：%s / %s'
                  % (replier.api.get('model'), replier.api.get('base_url')))
            print('[回复] 密钥来源：%s' % _src)
        else:
            print('[回复] 未配置密钥 —— 将使用本地规则库（不联网）。')
            print('       想用 AI 回复，设置环境变量 WXAI_API_KEY 即可'
                  '（不要写进 config.json，那是明文）')
            print('       临时设置：set WXAI_API_KEY=sk-xxx'
                  '    永久设置：跑一次 _migrate_apikey.py')

        engine = Engine(cfg, store, wc, replier, log=elog)
        engine.start()
        print('[引擎] 已启动（独立线程）')

        # 后台预热 OCR，免得第一条消息来的时候卡一秒多
        if (cfg.get('engine') or {}).get('warmup_ocr', True):
            import threading

            def _warm():
                try:
                    import ocr
                    t0 = time.time()
                    ocr.warmup()
                    elog('OCR 预热完成（%.1fs）' % (time.time() - t0))
                except Exception as e:
                    elog('OCR 预热失败：%r' % (e,))

            threading.Thread(target=_warm, daemon=True).start()
    except Exception as e:
        import traceback
        print('[引擎] 启动失败：%r' % (e,))
        traceback.print_exc()

    # ---- 4. Web 面板 ----
    started_at = time.time()

    def cfg_get():
        """返回配置给面板显示。★ 2026-10-26：敏感值必须脱敏。

        原来这里原样返回整份 config.json —— 里面有 api_key 明文，
        还有 privacy.forbidden_words（用户的真名、单位、学校、家人名）。
        面板虽然只监听 127.0.0.1，但**浏览器里的任何网页都能向本机端口
        发请求**（fetch 跨域读响应虽然受限，但 DNS rebinding 之类绕法不少），
        本机其他进程更是随便读。用户明确要求"不能暴露关于我的任何信息"，
        这一条必须堵。

        只做脱敏、不动配置文件本身：面板仍然能看到"填了几个词"，
        要看完整内容请直接打开 config.json（那是本地文件）。
        """
        try:
            with open(CONFIG_FILE, encoding='utf-8') as f:
                cfg = json.load(f)
        except Exception:
            return {}
        try:
            api = dict(cfg.get('api') or {})
            # ★ 2026-10-26：密钥现在放环境变量，配置文件里是空的。
            #   所以不能只看配置文件 —— 否则面板会显示"没配密钥"，
            #   而实际是在正常调 AI，用户会以为坏了。
            k, src = secret_mod.resolve(api)
            if k:
                api['api_key'] = secret_mod.mask(k)
                api['_api_key_set'] = True
                api['_api_key_source'] = src        # env:XXX / config
            else:
                api['api_key'] = ''
                api['_api_key_set'] = False
                api['_api_key_source'] = ''
            cfg['api'] = api
        except Exception:
            pass
        try:
            pv = dict(cfg.get('privacy') or {})
            w = pv.get('forbidden_words') or []
            if w:
                pv['forbidden_words'] = ['****'] * len(w)
                pv['_forbidden_count'] = len(w)
                cfg['privacy'] = pv
        except Exception:
            pass
        return cfg

    def status():
        st = {
            'alive': not EV.stop.is_set(),
            'state': 'running' if not EV.pause.is_set() else 'paused',
            'paused': EV.pause.is_set(),
            'pid': os.getpid(),
            'uptime_s': int(time.time() - started_at),
            'hotkey': hotkey_text(kernel.hotkey_spec),
            'hotkey_ok': bool(kernel.hotkey and kernel.hotkey.registered),
            'dry_run': bool(cfg.get('dry_run', True)),
            'focus_steal': bool((cfg.get('safety') or {}).get(
                'allow_foreground_steal', False)),
            # ★ 上次运行的退出原因（黑匣子），面板上直接显示。
            #   用户报"用一会儿就说程序退出"，重开后面板必须能告诉他
            #   **上次是怎么死的**，否则永远只能"重开一次试试"。
            'last_exit': last_exit_reason(EXIT_LOG),
            'exit_log_path': EXIT_LOG,
            # ★ 看门狗状态（2026-09-29 新增）。
            #   用户报"用一会儿就说程序退出了，还得我自己重开"——
            #   面板必须能告诉他"有人在替你守着，已经自动拉回来 N 次"。
            'watchdog': _watchdog_status(),
            # ★ 生命周期快照（2026-10-29，P0-1）：面板可见"程序现在处于什么状态、
            #   上次是谁停的"。
            'lifecycle': (_lc.snapshot() if _lc is not None else None),
        }
        if engine is not None:
            try:
                st['engine'] = engine.stats()
            except Exception as e:
                st['engine'] = {'err': repr(e)}
        if wc is not None:
            try:
                st['wechat'] = wc.stats()
            except Exception:
                pass
        if replier is not None:
            try:
                st['replier'] = replier.stats()
            except Exception:
                pass
        st['idle_s'] = None
        try:
            import winenv
            st['idle_s'] = round(winenv.seconds_since_user_input(), 1)
        except Exception:
            pass
        return st

    # ★ 待发队列视图（2026-10-29，P0-4）：给面板 /api/queue 用。
    #   任务里的 parts 不下发明文（面板隐私面），只给条数。
    def _queue_api():
        q = engine._sq if engine is not None \
            and getattr(engine, '_sq', None) is not None else None
        if q is None:
            return {'stats': {}, 'tasks': [], 'available': False}
        try:
            return {'stats': q.stats(), 'tasks': q.list_tasks(50),
                    'available': True}
        except Exception as e:
            return {'stats': {}, 'tasks': [], 'available': False,
                    'err': repr(e)}

    ctx = {
        'status': status,
        'stats': lambda: (store.stats() if store else {}),
        'messages': lambda: (store.recent_messages(80) if store else []),
        'events': lambda: (store.recent_events(80) if store else []),
        'config': cfg_get,
        'stop': lambda: kernel.emergency_stop('web-panel'),
        'pause': lambda: kernel.request_pause(True),
        'resume': lambda: kernel.request_pause(False),
        'reload': lambda: EV.reload.set(),
        # ★ 待发队列（2026-10-29，P0-4）：面板可见/可暂停/可重试/可取消
        'queue': _queue_api,
        'queue_get': lambda: (engine._sq if engine is not None
                              and getattr(engine, '_sq', None) is not None
                              else None),
    }

    web = None
    url = None
    try:
        wcfg = cfg.get('web', {}) or {}
        web = WebUI(wcfg.get('host', '127.0.0.1'), int(wcfg.get('port', 8765)), ctx)
        url = web.start()
        print('[面板] 控制面板已启动：%s' % url)
        # ★ 把**真实**端口写进状态文件，供 _open_panel.py 定位面板。
        #   为什么必须写：那边原本只能盲扫 8765~8776，而本机防火墙对
        #   未监听端口是**静默丢包**（不回 RST），于是每个端口都要硬等满
        #   超时 —— 实测扫一遍 14.5 秒。用户双击快捷方式后要干等十几秒
        #   才看到反应，体感就是"它没反应 / 坏了"。
        #   写进去之后，探测变成"读一个文件 + 打一次 HTTP"，毫秒级。
        kernel.status.write(web_url=url,
                            web_port=getattr(web, 'actual_port', None))
        if store:
            store.add_event('start', 'Web 面板 %s' % url)
        if wcfg.get('auto_open_browser', True) and not no_browser:
            try:
                webbrowser.open(url)
                print('[面板] 已尝试打开浏览器')
            except Exception:
                pass
        elif no_browser:
            print('[面板] --no-browser：没有自动打开浏览器')
    except Exception as e:
        print('[面板] 启动失败：%r' % e)

    # ---- 4.5 看门狗（2026-09-29 新增）----
    #
    # 用户报障的真正痛点不是"程序偶尔出问题"，而是
    # **"出问题还得我自己退出去重新进来，很神经病"**。
    # 所以起一个独立进程盯着：主程序没了 / 卡死了 → 自动拉回来。
    # 它同时是"主程序被强杀"时**唯一**能留下证据的东西
    # （被 TerminateProcess 时主程序自己什么都执行不了）。
    try:
        wd_ok, wd_msg = ensure_watchdog(cfg)
        print('[看门狗] ' + wd_msg)
    except Exception as e:
        print('[看门狗] 启动失败：%r' % e)

    print()
    # ★ 每次启动打一条醒目的"本次启动"标记（2026-09-29 加）。
    #   为什么需要：从这一版开始，启动不再弹黑窗口了，输出会**追加**到
    #   data/console.log。程序被看门狗反复重启后，那个文件里会堆着
    #   很多次运行的输出混在一起 —— 没有这条分隔标记的话，
    #   翻日志时分不清"这一行是哪一次启动说的"。
    print('=' * 62)
    print('  本次启动 %s   pid=%s'
          % (time.strftime('%Y-%m-%d %H:%M:%S'), os.getpid()))
    print('=' * 62)
    print('-' * 62)
    print('  怎么关（三个途径，任选其一）：')
    print('    1) 按 %s        —— 任何时候都有效' % hotkey_text(kernel.hotkey_spec))
    if url:
        print('    2) 在控制面板点「■ 立即停止」  —— %s' % url)
    print('    3) 双击 stop.bat')
    print('-' * 62)
    print()

    kernel.status.write(state='running', started_at=started_at)

    # ---- 5. 主循环 ----
    last_heartbeat = 0
    try:
        while not EV.stop.is_set():
            if os.path.exists(STOP_FILE):
                print('[退出] 收到停止请求（来自 stop.bat）')
                note_exit('收到 data/stop_request 标记文件（有人双击了 stop.bat，'
                          '或点了桌面上的「停止微信助手」）')
                try:
                    os.remove(STOP_FILE)
                except Exception:
                    pass
                break

            now = time.time()
            if now - last_heartbeat > 3:
                last_heartbeat = now
                kernel.status.write(state='running', paused=EV.pause.is_set(),
                                    uptime_s=int(now - started_at))

            if EV.reload.is_set():
                EV.reload.clear()
                _new_cfg = load_config()
                _ck2 = _new_cfg.get('_config_check') or {}
                if _ck2.get('errors'):
                    # ★ 热重载遇硬错误：拒绝生效、保留旧配置（运行中的系统
                    #   不能因为一次手滑保存的坏配置当场翻车）
                    for _m in _ck2['errors']:
                        print('[配置错误] 重载拒绝（保留旧配置）：%s' % _m)
                    if store:
                        store.add_event('reload_rejected', '; '.join(_ck2['errors']))
                else:
                    cfg.clear()
                    cfg.update(_new_cfg)
                    print('[配置] 已重载')
                    if store:
                        store.add_event('reload', '配置已重载')

            time.sleep(0.2)
    except KeyboardInterrupt:
        print()
        print('[退出] 收到 Ctrl+C')
        note_exit('在黑窗口里按了 Ctrl+C')
    finally:
        # ★ 生命周期收尾（2026-10-29，P0-1）：走到 finally 说明是
        #   **我们自己决定的退出**（面板停止 / stop.bat / 热键 / Ctrl+C）——
        #   统一记 user_stop。粘性设计保证 stop_done 不会覆盖"是用户停的"
        #   这个事实，看门狗看到就绝不拉起（历史事故"用户停了还自动重启"
        #   的根治点）。进程被强杀时这里执行不到，lifecycle.json 保持
        #   running，看门狗照旧按意外死亡处理。
        if _lc is not None:
            try:
                _lc.fire(_lcmod.EV_USER_STOP, first_exit_reason() or 'main exit')
            except Exception:
                pass
            try:
                _lc.fire(_lcmod.EV_STOP_DONE, 'main finally')
            except Exception:
                pass
        print()
        print('[退出] 正在清理…')
        # ★ 黑匣子兜底：走到这里说明主循环退出了。如果前面几条路径
        #   都没记过原因，那就是"EV.stop 被置位"（热键或面板按钮）。
        #   note_exit 只认第一条，所以这里不会覆盖更具体的原因。
        if EV.stop.is_set():
            note_exit('EV.stop 被置位 —— 面板上的「立即停止」按钮，'
                      '或全局热键 %s' % hotkey_text(kernel.hotkey_spec))
        else:
            note_exit('主循环退出（原因未明确）')
        # ★ 写「干净退出」标记（2026-09-29 新增）。
        #   走到这里说明是**我们自己的退出流程**（面板停止 / stop.bat /
        #   热键 / Ctrl+C），看门狗看到这个标记就**不会**把程序拉回来 ——
        #   否则用户点"停止"之后程序又自己起来，那就成了跟用户对着干。
        #   反过来，如果进程是被强杀的，这里根本执行不到，标记不存在，
        #   看门狗就会判定"意外死亡"并重启 —— 正是我们要的行为。
        #
        #   ★ 原因要用 first_exit_reason()（**本进程**记的第一条），
        #     不能用 last_exit_reason()（那是"上一次运行"的，会写成"未明确"）。
        try:
            write_clean_exit('主程序走完了自己的退出流程：%s'
                             % (first_exit_reason() or '未明确'))
        except Exception:
            pass
        EV.stop.set()
        kernel.status.write(state='stopped')
        if engine is not None:
            try:
                engine.join(timeout=3.0)
            except Exception:
                pass
        if web:
            try:
                web.stop()
            except Exception:
                pass
        if store:
            try:
                store.add_event('stop', '正常退出')
                store.cleanup(cfg['store'].get('keep_days', 90))
                store.close()
            except Exception:
                pass
        kernel.shutdown()
        print('[退出] 已停止。热键已注销，锁已释放。')
    return 0


if __name__ == '__main__':
    sys.exit(main())
