# -*- coding: utf-8 -*-
"""migrate_to_runtime.py —— P0-1 目录分层迁移（只复制、不删除；删除需用户确认）

任务书要求
----------
把 data/ 里的运行时数据分层到 runtime/（运行时）、diagnostics/（诊断）、
backups/（备份），源码发布路径不再携带真实聊天数据。

本脚本的策略（升级任务书边界："不删除任何用户数据库、日志、截图；
需要清理时只能先复制到带日期的备份目录并由用户确认"）：

  第 1 步  把 data/ **整目录复制** 到 backups/pre_migration_<日期>/   （原件保全）
  第 2 步  把运行时文件复制到 runtime/（db、队列、状态、游标）
  第 3 步  把日志/截图类复制到 diagnostics/raw_<日期>/（仍为原件，未脱敏，
           因为脱敏诊断包由 export_diagnostics.py 按需生成）
  第 4 步  **不删 data/** —— 打印"确认无误后手工删除 data/"的指引。
           程序此时仍读 data/（store.db_file 未改），零风险回滚：
           直接删除 runtime/ diagnostics/ 即回到迁移前。

用 --switch 才会把 config.json 的 store.db_file 改为 runtime/assistant.db
（改前自动备份 config.json 到 backups/）。

用法
----
  python migrate_to_runtime.py             # 只复制，不改任何现有行为
  python migrate_to_runtime.py --switch    # 复制 + 切换 config 到 runtime/
  python migrate_to_runtime.py --dry-run   # 只打印计划
"""

import os
import re
import sys
import json
import shutil
import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, 'data')
RUNTIME = os.path.join(HERE, 'runtime')
DIAG = os.path.join(HERE, 'diagnostics')
BACKUPS = os.path.join(HERE, 'backups')

# data/ 里的文件分类：runtime=程序运行要读写的；diag=历史日志/截图（只留档）
RUNTIME_PAT = re.compile(
    r'^(assistant\.db.*|.*queue.*\.json|.*cursor.*\.json|watchdog\.json|'
    r'clean_exit|stop_request|.*\.db-journal)$', re.I)
# 明确的测试/临时库不搬进 runtime，直接留在备份里
JUNK_PAT = re.compile(r'^(_test|_live_|_bench).*\.db$', re.I)


def classify(name):
    if JUNK_PAT.match(name):
        return 'backup_only'
    if RUNTIME_PAT.match(name):
        return 'runtime'
    return 'diag'          # 截图 png / 日志 log / 其余一切


def plan():
    if not os.path.isdir(DATA):
        return {}, 0
    out = {'runtime': [], 'diag': [], 'backup_only': []}
    for f in sorted(os.listdir(DATA)):
        p = os.path.join(DATA, f)
        if os.path.isfile(p):
            out[classify(f)].append(f)
    return out, len(out['runtime']) + len(out['diag']) + len(out['backup_only'])


def main():
    dry = '--dry-run' in sys.argv
    switch = '--switch' in sys.argv
    today = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')

    groups, total = plan()
    print('=== data/ 目录分层迁移计划（共 %d 个文件）===' % total)
    for g, names in groups.items():
        print('\n[%s] %d 个' % (g, len(names)))
        for n in names:
            print('   ', n)

    if dry or total == 0:
        print('\n(dry-run 或无文件，未做任何改动)')
        return 0

    # 第 1 步：整目录备份
    bdir = os.path.join(BACKUPS, 'pre_migration_' + today)
    shutil.copytree(DATA, bdir)
    print('\n[1/3] data/ 已整体备份到 %s（%d 文件）' % (bdir, total))

    # 第 2/3 步：分类复制
    for g, dest in (('runtime', RUNTIME), ('diag', os.path.join(DIAG, 'raw_' + today))):
        os.makedirs(dest, exist_ok=True)
        for n in groups[g]:
            shutil.copy2(os.path.join(DATA, n), os.path.join(dest, n))
        if groups[g]:
            print('[2/3] %d 个 %s 类文件 -> %s' % (len(groups[g]), g, dest))
    print('[3/3] 未删除 data/ 任何内容（按任务书边界，删除需你手工确认）')

    if switch:
        cfgp = os.path.join(HERE, 'config.json')
        cfgbak = os.path.join(BACKUPS, 'config_before_switch_%s.json' % today)
        shutil.copy2(cfgp, cfgbak)
        with open(cfgp, encoding='utf-8') as f:
            cfg = json.load(f)
        db_rel = 'runtime/assistant.db'
        src_db = os.path.join(RUNTIME, 'assistant.db')
        if os.path.exists(src_db):
            cfg.setdefault('store', {})['db_file'] = db_rel
            with open(cfgp, 'w', encoding='utf-8') as f:
                json.dump(cfg, f, ensure_ascii=False, indent=2)
            print('\n[switch] config.json 的 store.db_file -> %s（原配置备份在 %s）'
                  % (db_rel, cfgbak))
        else:
            print('\n[switch] runtime/ 里没有 assistant.db，未改配置')

    print('\n回滚：删除 runtime/、diagnostics/raw_%s 即回到迁移前；'
          'data/ 原样未动。' % today)
    print('确认新位置可用后：手工删除 data/（任务书要求删除须由你确认，脚本不代删）。')
    return 0


if __name__ == '__main__':
    sys.exit(main())
