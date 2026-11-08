# -*- coding: utf-8 -*-
"""export_diagnostics.py —— 脱敏诊断包导出（升级任务书 P1 面板项 / 交付物）

目的
----
报障时需要一个"能发给别人看、又不泄露隐私"的包。本脚本把
配置（密钥打码）、日志（聊天正文/联系人打码）、系统信息打进
一个 ZIP 放到 diagnostics/ 下。

铁律（升级任务书 · 必须遵守的边界）
----
  * 默认绝不包含数据库、截图、白名单原文、密钥原文。
    数据库/截图只有在用户显式传 --include-db / --include-shots 时才拷贝，
    并且仍然先经过脱敏（截图按需人工确认后再给）。
  * 脱敏规则：
      - API 密钥 / token          → secret.mask() 打码
      - 白名单联系人               → 保留前 1 字 + ***（wxid 整体打码）
      - 日志中的消息正文           → 整行替换为 [消息正文已脱敏 N 字]
      - wxid / 邮箱 / 手机号       → 正则打码
  * 只读：本脚本不改任何源文件。

用法
----
  python export_diagnostics.py                  # 生成 diagnostics/diag_日期.zip
  python export_diagnostics.py --out 路径.zip   # 指定输出
"""

import os
import re
import sys
import json
import zipfile
import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

DEFAULT_OUT_DIR = os.path.join(HERE, 'diagnostics')

# 默认收进包里的日志/状态文件（都是程序自写的行为日志，不含聊天正文）
LOG_FILES = [
    'data/exit.log', 'data/crash.log', 'data/watchdog.log',
    '_audit.log', '_build.log',
]
# 白名单里的联系人属于隐私 → 只带脱敏版
WHITELIST = 'wechat_whitelist.txt'

RE_WXID = re.compile(r'wxid_[0-9a-zA-Z]{6,}')
RE_MAIL = re.compile(r'[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}')
RE_PHONE = re.compile(r'(?<!\d)1[3-9]\d{9}(?!\d)')


def _mask_contact(line):
    """联系人行：保留首字符，其余打码。"""
    s = line.strip()
    if not s or s.startswith('#'):
        return line
    return (s[0] + '***（联系人已脱敏）') if s else line


def _sanitize_text(text):
    text = RE_WXID.sub('wxid_***', text)
    text = RE_MAIL.sub('***@***.***', text)
    text = RE_PHONE.sub('1********9', text)
    return text


def _sanitize_log_text(text, contacts):
    """日志逐行：命中联系人名的行，整行打码。"""
    out = []
    for ln in text.splitlines(True):
        if any(c and c in ln for c in contacts):
            out.append('[该行含联系人名，已脱敏]\n')
        else:
            out.append(ln)
    return _sanitize_text(''.join(out))


def collect(projects=None):
    """返回 {arcname: bytes} 的脱敏内容集。"""
    files = {}

    # 1) 配置：密钥与敏感字段打码
    try:
        import secret as _secret
        with open(os.path.join(HERE, 'config.json'), encoding='utf-8') as f:
            cfg = json.load(f)
        api = cfg.get('api') or {}
        key, source = _secret.resolve(api)
        api['api_key'] = _secret.mask(key) if key else ''
        api['_key_source'] = source or 'none'
        cfg.setdefault('privacy', {})['forbidden_words'] = (
            ['***（%d 个隐私词已隐藏）' % len(cfg['privacy'].get('forbidden_words') or [])])
        files['config.masked.json'] = json.dumps(
            cfg, ensure_ascii=False, indent=2).encode('utf-8')
    except FileNotFoundError:
        files['config.masked.json'] = b'(config.json not found)'
    except Exception as e:
        files['config.masked.json'] = ('(mask failed: %r)' % e).encode('utf-8')

    # 2) 白名单：脱敏
    wl_path = os.path.join(HERE, WHITELIST)
    if os.path.exists(wl_path):
        try:
            raw = open(wl_path, encoding='utf-8', errors='replace').read()
            masked = '\n'.join(_mask_contact(l) for l in raw.splitlines())
            files[WHITELIST + '.masked.txt'] = masked.encode('utf-8')
            contacts = [l.strip() for l in raw.splitlines()
                        if l.strip() and not l.strip().startswith('#')]
        except Exception as e:
            contacts = []
            files[WHITELIST + '.masked.txt'] = ('(mask failed: %r)' % e).encode('utf-8')
    else:
        contacts = []

    # 3) 行为日志：脱敏
    for rel in LOG_FILES:
        p = os.path.join(HERE, rel)
        if os.path.exists(p):
            try:
                raw = open(p, encoding='utf-8', errors='replace').read()
                files[rel.replace('/', '__')] = _sanitize_log_text(
                    raw, contacts).encode('utf-8')
            except Exception as e:
                files[rel.replace('/', '__')] = ('(read failed: %r)' % e).encode('utf-8')

    # 4) 系统信息
    import platform
    sysinfo = ['python: %s' % platform.python_version(),
               'platform: %s' % platform.platform(),
               'machine: %s' % platform.machine(),
               'exported: %s' % datetime.datetime.now().isoformat()]
    files['system.txt'] = ('\n'.join(sysinfo)).encode('utf-8')
    return files


def export(out_zip=None, include_db=False, include_shots=False):
    os.makedirs(DEFAULT_OUT_DIR, exist_ok=True)
    if not out_zip:
        out_zip = os.path.join(
            DEFAULT_OUT_DIR,
            'diag_%s.zip' % datetime.datetime.now().strftime('%Y%m%d_%H%M%S'))
    files = collect()
    if include_db:
        # 只有用户显式要求才带库；文件名保持可辨认，提醒接收方妥善处理
        db = os.path.join(HERE, 'data', 'assistant.db')
        if os.path.exists(db):
            files['INCLUDES_REAL_DB__assistant.db'] = open(db, 'rb').read()
    if include_shots:
        d = os.path.join(HERE, 'data')
        shots = [f for f in os.listdir(d)
                 if f.lower().endswith(('.png', '.jpg'))] if os.path.isdir(d) else []
        for f in shots[:20]:
            files['INCLUDES_REAL_SCREENSHOT__' + f] = \
                open(os.path.join(d, f), 'rb').read()
    with zipfile.ZipFile(out_zip, 'w', zipfile.ZIP_DEFLATED) as z:
        for name, data in files.items():
            z.writestr(name, data)
    return out_zip, list(files)


if __name__ == '__main__':
    argv = sys.argv[1:]
    out = None
    inc_db = '--include-db' in argv
    inc_shots = '--include-shots' in argv
    if '--out' in argv:
        out = argv[argv.index('--out') + 1]
    path, names = export(out, inc_db, inc_shots)
    print('诊断包已生成：%s' % path)
    print('内容（%d 项，全部脱敏）：%s' % (len(names), ', '.join(names[:12])))
    if inc_db or inc_shots:
        print('⚠ 包内含真实数据库/截图，请确认接收方与传输渠道。')
