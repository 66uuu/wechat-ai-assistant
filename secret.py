# -*- coding: utf-8 -*-
"""secret.py —— 让密钥不落盘

为什么有这个文件
----------------
原来 `api.api_key` 明文写在 `config.json` 里，而且这个项目目录里
还有几份历史备份（`config.json.bak_*`、`_bak_config_*.json`），
等于同一个密钥在磁盘上躺着 5 份明文。任何人拿到这台电脑（或者任何
一个能读文件的程序、任何一次误上传/误打包）就直接拿到了密钥。

改法
----
真实密钥只放在**用户环境变量**里，`config.json` 里留空。

    优先级：环境变量 > config.json（兼容老配置）

★ 为什么保留 config.json 这条退路
    如果直接不认配置文件，那么"升级后突然不能用 AI 了"会很难查。
    所以老配置仍然能跑，但程序会在日志里提示"你的密钥还是明文，
    建议迁移到环境变量"，迁移脚本见 `_migrate_apikey.py`。

★ 只读、只算，不写任何文件
"""

import os

# 按优先级排列：本项目的专用名放最前，其余是常见的通用名，
# 这样同一个环境里跑别的 AI 工具也能复用同一个密钥。
ENV_NAMES = ('WXAI_API_KEY', 'DEEPSEEK_API_KEY', 'OPENAI_API_KEY')

MASK = '****'


def looks_masked(v):
    """这个值是不是"打码显示"而不是真密钥。

    ★ 为什么必须判这个（2026-10-26 自测发现）：
      面板给用户看的是 `sk-a****8a08`。如果用户把这串**打码值**
      复制回 config.json（或者将来面板做了"保存"按钮把打码值写回去），
      程序就会拿 `Bearer sk-a****8a08` 去调接口 → 401，
      而且报错信息里看不出是"你把打码值填进来了"，极难排查。
      真密钥里不可能出现连续四个星号，所以用这个判据很安全。
    """
    return MASK in (v or '')


def from_env():
    """返回 (key, 变量名)。没配返回 ('', '')。"""
    for n in ENV_NAMES:
        v = (os.environ.get(n) or '').strip()
        # 环境变量里偶尔会被写成 "sk-xxx " 或带引号，顺手清一下
        if v and not looks_masked(v):
            return v.strip().strip('"\''), n
    return '', ''


def resolve(api_cfg=None):
    """拿到真正可用的密钥。返回 (key, source)。

    source 取值：
      'env:WXAI_API_KEY'  从环境变量来的（推荐）
      'config'            从 config.json 明文来的（老配置，能用但不安全）
      ''                  都没有
    """
    k, n = from_env()
    if k:
        return k, 'env:' + n
    v = ((api_cfg or {}).get('api_key') or '').strip()
    if v and not looks_masked(v):
        return v, 'config'
    return '', ''


def is_plaintext_in_config(api_cfg=None):
    """配置里是不是还躺着明文密钥（用来提示迁移）。"""
    return resolve(api_cfg)[1] == 'config'


def mask(v):
    """给面板显示用的打码形式。"""
    v = (v or '').strip()
    if not v:
        return ''
    if len(v) <= 12:
        return MASK
    return v[:4] + MASK + v[-4:]
